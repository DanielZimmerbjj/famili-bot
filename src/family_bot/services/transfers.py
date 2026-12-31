"""Record transfers between the family's own accounts. Caller owns the transaction."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from family_bot.models import AuditLog, BankTransfer, BudgetCycle, Household, LedgerEntry, utcnow
from family_bot.services.adjustments import refunded_amounts
from family_bot.services.ledger import LedgerError, get_category, lock_for_update, post_expense
from family_bot.services.money import normalize_currency, quantize
from family_bot.services.plan import Amount, money
from family_bot.services.rates import RateService


class TransferInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: str = Field(min_length=1, max_length=100)
    destination: str = Field(min_length=1, max_length=100)
    debited: Amount
    source_currency: str
    received: Amount
    destination_currency: str
    fee: Decimal = Field(default=Decimal(0), ge=0, le=10**13, decimal_places=2)
    fee_currency: str | None = None
    fee_included: bool = True

    @field_validator("fee_currency")
    @classmethod
    def commission_currency(cls, value: str | None) -> str | None:
        return normalize_currency(value) if value else None

    @field_validator("source_currency", "destination_currency")
    @classmethod
    def currency(cls, value: str) -> str:
        return normalize_currency(value)


def exchanged(data: TransferInput | BankTransfer) -> tuple[Decimal, Decimal]:
    """The ATM converts the cash plus its local fee when both are on the card debit."""
    debit, payout = data.debited, data.received
    if data.fee_included:
        if not data.fee_currency or data.fee_currency == data.source_currency:
            debit -= data.fee
        else:
            payout += data.fee
    return debit, payout


def actual_rate(data: TransferInput | BankTransfer) -> Decimal:
    debit, payout = exchanged(data)
    return quantize(debit / payout)


async def quote_transfer(
    session: AsyncSession, rate_service: RateService, data: TransferInput, day: date
) -> dict[str, Decimal]:
    """Value a fee at NBK in its own currency and compare the exchange leg separately."""
    fee = data.fee
    currency = data.fee_currency or data.source_currency
    if currency not in (data.source_currency, data.destination_currency):
        raise LedgerError("Укажите комиссию в валюте списания или получения.")
    debit, payout = exchanged(data)
    if debit <= 0:
        raise LedgerError("Комиссия должна быть меньше общей суммы списания.")
    same = data.source_currency == data.destination_currency
    if same:
        difference = data.debited - data.received
        if not data.fee_included and difference:
            raise LedgerError("При отдельной комиссии списание и выдача должны совпадать.")
        if difference < 0 or (data.fee_included and fee and fee != difference):
            raise LedgerError("В одной валюте списание должно равняться выдаче плюс комиссия.")
        if data.fee_included:
            fee = difference
        debit = payout
    source = await rate_service.get_quote(session, data.source_currency, day)
    destination = (
        source if same else await rate_service.get_quote(session, data.destination_currency, day)
    )
    fee_kzt = (source if currency == data.source_currency else destination).to_kzt(fee)
    loss_kzt = max(Decimal(0), source.to_kzt(debit) - destination.to_kzt(payout))
    reference = quantize(
        destination.rate_kzt * source.nominal / (source.rate_kzt * destination.nominal)
    )
    actual = quantize(debit / payout)
    if fee_kzt + loss_kzt >= 10**16 or not 0 < reference < 10**16 or not actual:
        raise LedgerError("Проверьте суммы и валюты перевода.")
    return dict(
        fee=fee,
        fee_kzt=fee_kzt,
        loss_kzt=loss_kzt,
        actual_rate=actual,
        reference_rate=reference,
    )


def _snapshot(row: BankTransfer) -> dict:
    keys = (*TransferInput.model_fields, "reference_rate", "loss_kzt", "fee_kzt", "entry_id")
    return {key: str(getattr(row, key)) for key in keys}


def _rate(value: Decimal) -> str:
    return f"{value:.8f}".rstrip("0").rstrip(".").replace(".", ",")


async def save_transfer(
    session: AsyncSession,
    rate_service: RateService,
    household: Household,
    cycle: BudgetCycle,
    actor: int,
    data: TransferInput,
    transfer_id: str | None = None,
    *,
    version_id: str | None = None,
    occurred_at: datetime | None = None,
) -> str:
    current = await lock_for_update(
        session, BudgetCycle, id=cycle.id, household_id=household.id, status="open"
    )
    if current is None:
        raise LedgerError("Месяц уже закрыт. Обновите историю.")
    category = await get_category(session, household.id, "bank_costs")
    before = old = None
    if transfer_id is not None:
        transfer = await session.scalar(
            select(BankTransfer)
            .filter_by(id=transfer_id, household_id=household.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if transfer is None:
            raise LedgerError("Перевод не найден.")
        if transfer.cycle_id != cycle.id:
            raise LedgerError("Можно исправить только перевод текущего месяца.")
        if version_id and transfer.entry_id != version_id:
            raise LedgerError("Перевод уже изменён. Обновите историю и откройте его заново.")
        old = await session.scalar(
            select(LedgerEntry)
            .filter_by(
                household_id=household.id,
                cycle_id=cycle.id,
                id=transfer.entry_id,
                category_id=category.id,
                entry_type="expense",
                status="posted",
                original_currency="KZT",
                receipt_id=None,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if old is None or old.original_amount < 0:
            raise LedgerError("Операция уже изменилась. Обновите историю.")
        if await refunded_amounts(session, household.id, [old.id]):
            raise LedgerError("Перевод с возвратом нельзя изменить.")
        before = _snapshot(transfer)
    else:
        transfer = BankTransfer(
            household_id=household.id, cycle_id=cycle.id, created_by_user_id=actor
        )

    occurred = old.occurred_at if old else occurred_at or utcnow()
    if occurred.tzinfo is None:
        occurred = occurred.replace(tzinfo=UTC)
    local = occurred.astimezone(ZoneInfo(household.timezone))
    quote = await quote_transfer(session, rate_service, data, local.date())
    fee_kzt, loss = quote["fee_kzt"], quote["loss_kzt"]
    total = fee_kzt + loss
    title = f"{data.source} → {data.destination}"
    commission = f"{money(fee_kzt)} ₸"
    fee_currency = data.fee_currency or data.source_currency
    if fee_currency != "KZT" and quote["fee"]:
        commission = f"{money(quote['fee'])} {fee_currency} ({commission})"
    if quote["fee"]:
        commission += " в сумме списания" if data.fee_included else " сверх списания"
    costs = f"комиссия {commission} · потери на курсе {money(loss)} ₸"
    description = f"{title} · {costs}"
    if total:
        posted = await post_expense(
            session,
            rate_service,
            household,
            cycle,
            category,
            total,
            "KZT",
            description,
            occurred,
            actor,
        )
        entry = posted.entry
    else:
        # A cost-free movement is still visible and editable in the family journal.
        entry = LedgerEntry(
            household_id=household.id,
            cycle_id=cycle.id,
            category_id=category.id,
            entry_type="expense",
            description=description,
            original_amount=0,
            original_currency="KZT",
            amount_kzt=0,
            envelope_amount=0,
            envelope_currency=category.envelope_currency,
            occurred_at=occurred,
            created_by_user_id=actor,
        )
        session.add(entry)
        await session.flush()
    if old:
        old.status = "reversed"
        entry.reversal_of_id = old.id
    for key, value in data.model_dump().items():
        setattr(transfer, key, value)
    transfer.fee = quote["fee"]
    transfer.fee_currency = fee_currency
    transfer.fee_kzt = fee_kzt
    transfer.loss_kzt = loss
    transfer.reference_rate = quote["reference_rate"]
    transfer.entry_id = entry.id
    session.add(transfer)
    await session.flush()
    session.add(
        AuditLog(
            household_id=household.id,
            actor_user_id=actor,
            action="transfer_edit" if old else "transfer_create",
            entity_type="bank_transfer",
            entity_id=transfer.id,
            before_data=before,
            after_data=_snapshot(transfer),
        )
    )
    await session.flush()
    lines = [
        title,
        f"Списано {money(data.debited)} {data.source_currency}, "
        f"получено {money(data.received)} {data.destination_currency}.",
    ]
    if data.source_currency != data.destination_currency:
        lines.append(
            f"За 1 {data.destination_currency} — {_rate(quote['actual_rate'])} "
            f"{data.source_currency}, по НБК — {_rate(quote['reference_rate'])} "
            f"{data.source_currency}."
        )
    lines.append(f"В расходах {money(total)} ₸, в том числе {costs}.")
    return "\n".join(lines)
