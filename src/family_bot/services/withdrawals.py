"""Cash withdrawal receipts with a bank debit supplied now or later in chat."""

from datetime import timedelta
from decimal import Decimal
from html import escape

from pydantic import ValidationError
from sqlalchemy import select

from family_bot.models import Receipt, ReceiptImage, utcnow
from family_bot.services.ledger import LedgerError
from family_bot.services.money import normalize_currency
from family_bot.services.plan import budget_line, money
from family_bot.services.receipt_ai import ReceiptExtraction
from family_bot.services.transfers import TransferInput, save_transfer


async def check_duplicate(session, receipt):
    # Caller holds the household lock, including on a later reply.
    digests = select(ReceiptImage.sha256).where(ReceiptImage.receipt_id == receipt.id)
    if await session.scalar(
        select(ReceiptImage.id)
        .join(Receipt)
        .where(
            Receipt.household_id == receipt.household_id,
            Receipt.status.in_(("posted", "atm_recorded")),
            ReceiptImage.receipt_id != receipt.id,
            ReceiptImage.sha256.in_(digests),
        )
        .limit(1)
    ):
        raise LedgerError("Этот чек уже учтён. Повторного списания нет.")


def slip_fields(extraction: ReceiptExtraction) -> dict:
    slip = extraction.withdrawal
    if not slip or extraction.document_type != "withdrawal" or extraction.items:
        raise LedgerError("Не удалось прочитать чек снятия. Пришлите фото целиком.")
    return dict(
        source="Карта",
        destination="Наличные",
        received=extraction.total,
        destination_currency=normalize_currency(extraction.currency),
        **slip.model_dump(exclude_none=True),
    )


def describe_slip(fields: dict) -> str:
    result = [f"Выдано {money(fields['received'])} {fields['destination_currency']}."]
    if "fee" in fields:
        suffix = " " + fields["fee_currency"] if fields.get("fee_currency") else ""
        result.append(f"Комиссия {money(fields['fee'])}{suffix}.")
    if fields.get("debited") and fields.get("source_currency"):
        result.append(f"Списано {money(fields['debited'])} {fields['source_currency']}.")
    return escape(" ".join(result))


async def pending_slip(session, family_id, actor):
    # A short follow-up can only apply to the latest slip from this person.
    row = await session.scalar(
        select(Receipt)
        .filter_by(household_id=family_id, created_by_user_id=actor)
        .where(Receipt.created_at >= utcnow() - timedelta(hours=12))
        .order_by(Receipt.created_at.desc())
        .limit(1)
    )
    return row if row and row.status == "atm_pending" else None


async def record_slip(session, rates, household, cycle, receipt, fields, reply=None):
    if not cycle or cycle.status != "open" or cycle.id != receipt.cycle_id:
        raise LedgerError("Месяц уже закрыт. Проверьте историю операций.")
    await check_duplicate(session, receipt)
    if reply:
        # Restore printed amounts as decimals. Only fill gaps from the reply.
        fields = dict(fields)
        for key in ("debited", "fee", "received"):
            if key in fields:
                fields[key] = Decimal(fields[key])
        for name in ("debited", "source_currency", "fee", "fee_currency", "fee_included"):
            value = getattr(reply, name)
            if value is not None and name not in fields:
                fields[name] = Decimal(str(value)) if name in {"debited", "fee"} else value
        if reply.source:
            fields["source"] = reply.source
        if reply.fee_included is False:
            fields["fee_included"] = False
    missing = []
    if not fields.get("debited") or not fields.get("source_currency"):
        missing.append("Сколько всего списали с карты и в какой валюте?")
    if "fee" not in fields:
        missing.append("Какая комиссия и в какой валюте? Если её нет, скажите «без комиссии».")
    elif fields["fee"] and not fields.get("fee_currency"):
        missing.append("В какой валюте комиссия?")
    if missing:
        receipt.status = "atm_pending"
        receipt.extraction = {
            "fields": {k: str(v) if isinstance(v, Decimal) else v for k, v in fields.items()}
        }
        return describe_slip(fields) + " Пока ничего не записано. " + " ".join(missing)
    try:
        data = TransferInput.model_validate(fields)
    except ValidationError:
        raise LedgerError("Проверьте суммы и валюты на чеке снятия.") from None
    summary = await save_transfer(
        session,
        rates,
        household,
        cycle,
        receipt.created_by_user_id,
        data,
        occurred_at=receipt.purchased_at,
    )
    receipt.status = "atm_recorded"
    receipt.posted_at = utcnow()
    receipt.extraction = {"fields": data.model_dump(mode="json")}
    return "Снятие записано.\n" + escape(summary) + "\n" + await budget_line(session, cycle.id)
