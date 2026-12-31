"""Corrections, purchase refunds and reimbursements in the caller's transaction."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from family_bot.models import (
    AuditLog,
    BankTransfer,
    BudgetCycle,
    Category,
    Household,
    LedgerEntry,
    Member,
    Receipt,
    utcnow,
)
from family_bot.services.ledger import (
    LedgerError,
    get_category,
    lock_for_update,
    match_income_source,
)
from family_bot.services.money import normalize_currency, quantize
from family_bot.services.rates import RateService, RateUnavailableError


def _refunds(household_id: str, entry_ids: list[str]):
    # A positive replacement from a correction also has reversal_of_id.
    return (
        select(
            LedgerEntry.reversal_of_id,
            -func.sum(LedgerEntry.original_amount),
            -func.sum(LedgerEntry.amount_kzt),
            -func.sum(LedgerEntry.envelope_amount),
        )
        .where(
            LedgerEntry.household_id == household_id,
            LedgerEntry.reversal_of_id.in_(entry_ids),
            LedgerEntry.entry_type == "expense",
            LedgerEntry.status == "posted",
            LedgerEntry.original_amount < 0,
        )
        .group_by(LedgerEntry.reversal_of_id)
    )


async def refunded_amounts(
    session: AsyncSession, household_id: str, entry_ids: list[str]
) -> dict[str, Decimal]:
    """Return positive refunded totals in each purchase's original currency."""
    if not entry_ids:
        return {}
    rows = await session.execute(_refunds(household_id, entry_ids))
    return {entry_id: amount for entry_id, amount, _, _ in rows}


async def ensure_receipt_adjustable(
    session: AsyncSession, household_id: str, receipt_id: str
) -> None:
    """Do not detach a refund by rebuilding or reversing its source receipt."""
    receipt = await lock_for_update(session, Receipt, household_id=household_id, id=receipt_id)
    if receipt is None:
        raise LedgerError("Чек не найден.")
    ids = await session.scalars(
        select(LedgerEntry.id)
        .where(
            LedgerEntry.household_id == household_id,
            LedgerEntry.receipt_id == receipt_id,
            LedgerEntry.status == "posted",
        )
        .with_for_update()
    )
    if await refunded_amounts(session, household_id, list(ids)):
        raise LedgerError("Чек с возвратом нельзя изменить или удалить.")


async def _lock_cycle(
    session: AsyncSession, household: Household, cycle: BudgetCycle, event_key: str
) -> None:
    if not event_key.strip() or len(event_key) > 200:
        raise LedgerError("Некорректный идентификатор операции.")
    current = await lock_for_update(
        session, BudgetCycle, household_id=household.id, id=cycle.id, status="open"
    )
    if current is None:
        raise LedgerError("Финансовый месяц уже закрыт. Обновите список операций.")


async def _target(
    session: AsyncSession,
    household: Household,
    cycle: BudgetCycle,
    entry_id: str,
    actor_id: int,
    event_key: str,
    *,
    is_refund: bool,
) -> tuple[LedgerEntry, LedgerEntry | None]:
    await _lock_cycle(session, household, cycle, event_key)
    original = await session.scalar(
        select(LedgerEntry)
        .where(LedgerEntry.household_id == household.id, LedgerEntry.id == entry_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if original is None:
        raise LedgerError("Операция не найдена.")
    if await session.scalar(select(BankTransfer.id).filter_by(entry_id=original.id)):
        raise LedgerError("Измените комиссию и суммы в самом переводе через историю.")
    previous = await session.scalar(
        select(LedgerEntry).where(
            LedgerEntry.source_event_key == event_key, LedgerEntry.source_item_index == 0
        )
    )
    # A replayed edit points to the now reversed original. Check it first.
    if previous is not None:
        if (
            previous.household_id != household.id
            or previous.created_by_user_id != actor_id
            or previous.reversal_of_id != entry_id
            or (previous.original_amount < 0) != is_refund
        ):
            raise LedgerError("Этот запрос уже использован для другой операции.")
    elif original.status != "posted" or original.original_amount <= 0:
        raise LedgerError("Операция уже отменена или является возвратом.")
    return original, previous


def _amount(value: Decimal) -> Decimal:
    if not value.is_finite() or not 0 < value < 10**16 or value != quantize(value):
        raise LedgerError("Укажите положительную сумму с точностью до 8 знаков после запятой.")
    return quantize(value)


def _proportion(value: Decimal, part: Decimal, total: Decimal) -> Decimal:
    if part == total:
        return value
    scaled = value * part / total
    if scaled >= 10**16:
        raise LedgerError("Сумма после пересчёта слишком велика.")
    return quantize(scaled)


def _snapshot(entry: LedgerEntry) -> dict:
    return {
        "entry_id": entry.id,
        "cycle_id": entry.cycle_id,
        "description": entry.description,
        "amount": str(entry.original_amount),
        "currency": entry.original_currency,
        "amount_kzt": str(entry.amount_kzt),
        "category_id": entry.category_id,
        "income_source_id": entry.income_source_id,
        "envelope_amount": str(entry.envelope_amount)
        if entry.envelope_amount is not None
        else None,
        "envelope_currency": entry.envelope_currency,
        "exchange_rate_id": entry.exchange_rate_id,
    }


async def _record(
    session: AsyncSession, original: LedgerEntry | None, entry: LedgerEntry, action: str
) -> LedgerEntry:
    session.add(entry)
    await session.flush()
    session.add(
        AuditLog(
            household_id=entry.household_id,
            actor_user_id=entry.created_by_user_id,
            action=action,
            entity_type="ledger_entry",
            entity_id=entry.id,
            before_data=_snapshot(original) if original is not None else None,
            after_data=_snapshot(entry),
        )
    )
    await session.flush()
    return entry


async def reimburse(
    session: AsyncSession,
    household: Household,
    cycle: BudgetCycle,
    *,
    rate_service: RateService,
    actor_id: int,
    amount: Decimal,
    currency: str,
    category: Category | None,
    description: str,
    event_key: str,
    local_now: datetime,
    distinct: bool = False,
    item_index: int = 0,
) -> tuple[LedgerEntry, bool]:
    """Credit spending in the currency actually received, without changing any purchase."""
    amount = _amount(amount)
    currency = normalize_currency(currency)
    await _lock_cycle(session, household, cycle, event_key)
    if not await session.scalar(
        select(Member.id).filter_by(
            household_id=household.id, telegram_user_id=actor_id, active=True
        )
    ):
        raise LedgerError("Нет доступа к семейному бюджету.")
    if category and (category.household_id != household.id or not category.active):
        raise LedgerError("Категория не найдена.")

    # Check exact replays even when the user explicitly names a second payment.
    match = select(LedgerEntry).filter_by(
        household_id=household.id,
        cycle_id=cycle.id,
        status="posted",
        entry_type="expense",
        original_amount=-amount,
        original_currency=currency,
        reversal_of_id=None,
        receipt_id=None,
    )
    previous = await session.scalar(
        select(LedgerEntry).filter_by(source_event_key=event_key, source_item_index=item_index)
    )
    if previous:
        if previous.created_by_user_id != actor_id or not await session.scalar(
            match.filter_by(id=previous.id)
        ):
            raise LedgerError("Этот запрос уже использован для другой операции.")
        return previous, False

    zone = ZoneInfo(household.timezone)
    day = local_now.astimezone(zone).date()
    if not distinct:
        start = datetime.combine(day, time.min, tzinfo=zone)
        # A follow-up can supply a missing category or come from the other family member.
        duplicate = await session.scalar(
            match.where(
                LedgerEntry.source_event_key.is_distinct_from(event_key),
                LedgerEntry.occurred_at >= start.astimezone(UTC),
                LedgerEntry.occurred_at < (start + timedelta(days=1)).astimezone(UTC),
            )
            .order_by(LedgerEntry.created_at.desc())
            .limit(1)
        )
        if duplicate:
            return duplicate, False

    rate = await rate_service.get_quote(session, currency, day)
    amount_kzt = _amount(rate.to_kzt(amount))
    envelope_amount = None
    if category:
        if category.envelope_currency == currency:
            envelope_amount = -amount
        else:
            # The optional display conversion must not prevent crediting a known KZT value.
            try:
                envelope = await rate_service.get_quote(session, category.envelope_currency, day)
            except RateUnavailableError:
                pass
            else:
                envelope_amount = -envelope.from_kzt(amount_kzt)
    entry = LedgerEntry(
        household_id=household.id,
        cycle_id=cycle.id,
        entry_type="expense",
        category_id=category.id if category else None,
        description=description.strip()[:500] or "Возмещение расходов",
        original_amount=-amount,
        original_currency=currency,
        amount_kzt=-amount_kzt,
        envelope_amount=envelope_amount,
        envelope_currency=category.envelope_currency if category else None,
        exchange_rate_id=rate.rate_id,
        occurred_at=local_now.astimezone(UTC),
        created_by_user_id=actor_id,
        source_event_key=event_key,
        source_item_index=item_index,
    )
    return await _record(session, None, entry, "ledger_reimbursement"), True


async def refund(
    session: AsyncSession,
    household: Household,
    cycle: BudgetCycle,
    *,
    entry_id: str,
    actor_id: int,
    amount: Decimal | None,
    event_key: str,
) -> LedgerEntry:
    original, previous = await _target(
        session, household, cycle, entry_id, actor_id, event_key, is_refund=True
    )
    if previous is not None:
        return previous
    if original.entry_type != "expense":
        raise LedgerError("Возврат возможен только для покупки.")

    totals = (await session.execute(_refunds(household.id, [entry_id]))).one_or_none()
    _, paid, paid_kzt, paid_envelope = totals or (None, Decimal(0), Decimal(0), Decimal(0))
    remaining = original.original_amount - paid
    if remaining <= 0:
        raise LedgerError("Сумма покупки уже возвращена полностью.")
    amount = remaining if amount is None else _amount(amount)
    if amount > remaining:
        raise LedgerError("Сумма возврата превышает невозвращённый остаток покупки.")

    # Round the cumulative total once. The final refund clears both stored balances
    # exactly, including any residual from previous partial refunds.
    cumulative = paid + amount
    amount_kzt = paid_kzt - _proportion(original.amount_kzt, cumulative, original.original_amount)
    envelope_amount = None
    if original.envelope_amount is not None:
        envelope_amount = (paid_envelope or Decimal(0)) - _proportion(
            original.envelope_amount, cumulative, original.original_amount
        )
    entry = LedgerEntry(
        household_id=household.id,
        cycle_id=cycle.id,
        entry_type="expense",
        category_id=original.category_id,
        description=f"Возврат · {original.description}"[:500],
        original_amount=-amount,
        original_currency=original.original_currency,
        amount_kzt=amount_kzt,
        envelope_amount=envelope_amount,
        envelope_currency=original.envelope_currency,
        exchange_rate_id=original.exchange_rate_id,
        occurred_at=utcnow(),
        created_by_user_id=actor_id,
        reversal_of_id=entry_id,
        source_event_key=event_key,
        source_item_index=0,
    )
    return await _record(session, original, entry, "ledger_refund")


async def edit(
    session: AsyncSession,
    household: Household,
    cycle: BudgetCycle,
    *,
    entry_id: str,
    actor_id: int,
    amount: Decimal | None,
    category_key: str | None,
    title: str | None,
    event_key: str,
) -> LedgerEntry:
    original, previous = await _target(
        session, household, cycle, entry_id, actor_id, event_key, is_refund=False
    )
    if previous is not None:
        return previous
    if original.cycle_id != cycle.id or original.entry_type not in ("expense", "income"):
        raise LedgerError("Изменить можно только расход или доход текущего месяца.")
    if original.receipt_id:
        raise LedgerError("Позиции чека исправляются через бот.")
    if await refunded_amounts(session, household.id, [entry_id]):
        raise LedgerError("Покупку с возвратом нельзя изменить.")

    description = original.description if title is None else title.strip()
    if not description or len(description) > 500:
        raise LedgerError("Укажите название длиной от 1 до 500 символов.")
    amount = original.original_amount if amount is None else _amount(amount)
    amount_kzt = _proportion(original.amount_kzt, amount, original.original_amount)
    category_id = original.category_id
    income_source_id = original.income_source_id
    envelope_amount = original.envelope_amount
    if original.entry_type == "income":
        if category_key is not None:
            raise LedgerError("У дохода нет расходной категории.")
        if amount != original.original_amount:
            source = await match_income_source(session, household.id, amount_kzt)
            income_source_id = source.id if source else None
    else:
        if category_key is not None:
            try:
                category = await get_category(session, household.id, category_key)
            except LedgerError as exc:
                raise LedgerError("Категория не найдена.") from exc
            if category.envelope_currency != original.envelope_currency:
                raise LedgerError("Выберите категорию с той же валютой бюджета.")
            category_id = category.id
        if envelope_amount is not None:
            envelope_amount = _proportion(envelope_amount, amount, original.original_amount)
    if (
        description == original.description
        and amount == original.original_amount
        and category_id == original.category_id
    ):
        raise LedgerError("Укажите, что изменить в операции.")

    original.status = "reversed"
    entry = LedgerEntry(
        household_id=household.id,
        cycle_id=cycle.id,
        entry_type=original.entry_type,
        category_id=category_id,
        income_source_id=income_source_id,
        description=description,
        original_amount=amount,
        original_currency=original.original_currency,
        amount_kzt=amount_kzt,
        envelope_amount=envelope_amount,
        envelope_currency=original.envelope_currency,
        exchange_rate_id=original.exchange_rate_id,
        occurred_at=original.occurred_at,
        created_by_user_id=actor_id,
        reversal_of_id=entry_id,
        source_event_key=event_key,
        source_item_index=0,
    )
    return await _record(session, original, entry, "ledger_edit")
