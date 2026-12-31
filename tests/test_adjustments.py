import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from family_bot.config import Settings
from family_bot.models import (
    AuditLog,
    Base,
    ExchangeRate,
    Household,
    IncomeSource,
    LedgerEntry,
    Receipt,
    SavingsGoal,
)
from family_bot.services.adjustments import (
    edit,
    ensure_receipt_adjustable,
    refund,
    refunded_amounts,
    reimburse,
)
from family_bot.services.cycles import get_current_cycle, seed_household
from family_bot.services.ledger import (
    LedgerError,
    allocation_and_spend,
    cycle_cash_remainder_kzt,
    cycle_close_breakdown,
    get_category,
    goal_balance,
    post_expense,
    post_goal_contribution,
    post_goal_expense,
    post_income,
)
from family_bot.services.rates import RateService, RateUnavailableError

NOW = datetime(2026, 8, 29, 12, tzinfo=UTC)


@pytest.fixture
async def budget(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'budget.db'}"
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory.begin() as session:
        household = await seed_household(session, Settings(database_url=url), -100123, 42, 43)
        cycle = await get_current_cycle(session, household, NOW.date(), 5)
        category = await get_category(session, household.id, "cafe")
        session.add_all(
            [
                ExchangeRate(currency="THB", rate_date=NOW.date(), rate_kzt=Decimal("15")),
                ExchangeRate(currency="USD", rate_date=NOW.date(), rate_kzt=Decimal("500")),
            ]
        )
        await session.flush()
        purchase = await post_expense(
            session,
            RateService(),
            household,
            cycle,
            category,
            Decimal("3"),
            "USD",
            "Кофе",
            NOW,
            42,
        )
    try:
        yield factory, household, cycle, purchase.entry
    finally:
        await engine.dispose()


async def test_reimbursement_deduplication_uses_family_day_and_preserves_audit(budget):
    factory, household, cycle, _ = budget
    opts = dict(
        amount=Decimal("270"),
        currency="KZT",
        description="Доля",
        actor_id=42,
        event_key="original",
        local_now=NOW,
        rate_service=RateService(),
        category=None,
    )
    async with factory.begin() as session:

        async def post(**changes):
            return await reimburse(session, household, cycle, **(opts | changes))

        first, created = await post()
        assert created and first.amount_kzt == -270
        assert await post(distinct=True) == (first, False)
        assert await post(event_key="repeat", actor_id=43) == (first, False)
        with pytest.raises(LedgerError):
            await post(event_key="foreign", actor_id=999)
        # The calendar day changes at 17:00 UTC in Bangkok.
        other, created = await post(event_key="midnight", local_now=NOW + timedelta(hours=5))
        assert created and other.id != first.id
        audits = list(
            await session.scalars(select(AuditLog).filter_by(action="ledger_reimbursement"))
        )
        assert {log.entity_id for log in audits} == {first.id, other.id}


async def test_display_rate_outage_preserves_exact_kzt_credit_but_never_guesses_source(budget):
    factory, household, cycle, _ = budget

    class Offline:
        async def fetch(self, currency, requested_date):
            raise RateUnavailableError

    async with factory.begin() as session:
        category = await get_category(session, household.id, "cafe")
        opts = dict(
            amount=Decimal("50"),
            description="Доля",
            actor_id=42,
            local_now=NOW + timedelta(days=9),
            rate_service=RateService(Offline()),
            category=category,
        )
        entry, created = await reimburse(
            session, household, cycle, currency="KZT", event_key="known", **opts
        )
        assert created and entry.amount_kzt == -50 and entry.envelope_amount is None
        with pytest.raises(RateUnavailableError):
            await reimburse(session, household, cycle, currency="USD", event_key="unknown", **opts)
        assert not await session.scalar(
            select(LedgerEntry.id).filter_by(source_event_key="unknown")
        )


async def test_partial_refund_preserves_rounding_and_cycle_totals(budget):
    factory, household, cycle, purchase = budget
    async with factory.begin() as session:
        # Force fractional allocations in both currencies, as on a split receipt.
        original = await session.get_one(LedgerEntry, purchase.id)
        original.amount_kzt = Decimal("1500.01")
        original.envelope_amount = Decimal("100.01")
        await session.flush()
        installments = []
        for i, amount in enumerate((Decimal("1"), Decimal("1"), None)):
            opts = dict(entry_id=purchase.id, actor_id=43, amount=amount, event_key=f"r{i}")
            entry = await refund(session, household, cycle, **opts)
            assert (await refund(session, household, cycle, **opts)).id == entry.id
            assert entry.reversal_of_id == purchase.id and entry.status == "posted"
            assert entry.original_currency == "USD" and entry.original_amount == -1
            assert entry.exchange_rate_id == purchase.exchange_rate_id
            assert entry.category_id == purchase.category_id
            installments.append(entry)
        assert installments[0].amount_kzt == Decimal("-500.00333333")
        assert sum(e.amount_kzt for e in installments) == -original.amount_kzt
        assert sum(e.envelope_amount for e in installments) == -original.envelope_amount
        assert await refunded_amounts(session, household.id, [purchase.id]) == {purchase.id: 3}
        assert await refunded_amounts(session, "other", [purchase.id]) == {}
        assert all(spent == 0 for _, _, spent in await allocation_and_spend(session, cycle.id))
        assert await session.scalar(select(func.count(AuditLog.id))) == 3
        with pytest.raises(LedgerError, match="полностью"):
            await refund(
                session,
                household,
                cycle,
                entry_id=purchase.id,
                actor_id=43,
                amount=None,
                event_key="another",
            )


async def test_refund_of_closed_month_is_posted_to_open_month(budget):
    factory, household, cycle, purchase = budget
    async with factory.begin() as session:
        session.add(cycle)
        cycle.status = "closed"
        await session.flush()
        current = await get_current_cycle(session, household, date(2026, 9, 10), 5)
        with pytest.raises(LedgerError, match="текущего"):
            await edit(
                session,
                household,
                current,
                entry_id=purchase.id,
                actor_id=42,
                amount=Decimal("1"),
                title=None,
                category_key=None,
                event_key="e",
            )
        with pytest.raises(LedgerError, match="закрыт"):
            await refund(
                session,
                household,
                cycle,
                entry_id=purchase.id,
                actor_id=43,
                amount=None,
                event_key="closed",
            )
        result = await refund(
            session,
            household,
            current,
            entry_id=purchase.id,
            actor_id=43,
            amount=None,
            event_key="r",
        )
        assert result.cycle_id == current.id
        assert await cycle_cash_remainder_kzt(session, current.id) == Decimal("1500")
        assert sum(x[2] for x in await allocation_and_spend(session, cycle.id)) == 100
        assert sum(x[2] for x in await allocation_and_spend(session, current.id)) == -100


async def test_edit_creates_audited_replacement_at_original_rate(budget):
    factory, household, cycle, purchase = budget
    async with factory.begin() as session:
        rate = await session.get_one(ExchangeRate, purchase.exchange_rate_id)
        rate.rate_kzt = Decimal("600")
        await session.flush()
        opts = dict(
            entry_id=purchase.id,
            actor_id=43,
            amount=Decimal("6"),
            title="  Яблоки  ",
            category_key="fruit",
            event_key="edit",
        )
        replacement = await edit(session, household, cycle, **opts)
        assert replacement.id == (await edit(session, household, cycle, **opts)).id
        original = await session.get_one(LedgerEntry, purchase.id)
        assert original.status == "reversed" and replacement.status == "posted"
        assert replacement.reversal_of_id == purchase.id
        assert replacement.occurred_at == original.occurred_at
        assert replacement.category_id == (await get_category(session, household.id, "fruit")).id
        assert replacement.description == "Яблоки"
        assert replacement.amount_kzt == 3000 and replacement.envelope_amount == 200
        assert await refunded_amounts(session, household.id, [purchase.id]) == {}
        audit = (await session.scalars(select(AuditLog))).one()
        assert audit.entity_id == replacement.id and audit.actor_user_id == 43
        assert audit.before_data["entry_id"] == original.id
        assert audit.after_data["description"] == "Яблоки"
        with pytest.raises(LedgerError, match="отменена"):
            await edit(session, household, cycle, **(opts | {"event_key": "new"}))
        partial = await refund(
            session,
            household,
            cycle,
            entry_id=replacement.id,
            actor_id=42,
            amount=Decimal(1),
            event_key="refund",
        )
        assert partial.amount_kzt == -500
        with pytest.raises(LedgerError, match="возвратом"):
            await edit(
                session,
                household,
                cycle,
                **(opts | {"entry_id": replacement.id, "event_key": "edit2"}),
            )
        with pytest.raises(LedgerError, match="возвратом"):
            await refund(
                session,
                household,
                cycle,
                entry_id=partial.id,
                actor_id=42,
                amount=None,
                event_key="rr",
            )


async def test_income_rematches_source_and_rejects_refunds(budget):
    factory, household, cycle, _ = budget
    async with factory.begin() as session:
        income = await post_income(
            session, RateService(), household, cycle, Decimal("660000"), "KZT", "Зарплата", NOW, 42
        )
        opts = dict(entry_id=income.entry.id, actor_id=42, amount=Decimal("840000"), event_key="e")
        with pytest.raises(LedgerError, match="покупки"):
            await refund(session, household, cycle, **opts)
        with pytest.raises(LedgerError, match="категории"):
            await edit(session, household, cycle, category_key="cafe", title=None, **opts)
        result = await edit(session, household, cycle, category_key=None, title=None, **opts)
        source = await session.get_one(IncomeSource, result.income_source_id)
        assert (
            result.entry_type == "income" and result.amount_kzt == source.expected_amount == 840000
        )
        assert result.envelope_amount is None and result.category_id is None


async def test_invalid_amounts_and_other_household_do_not_write(budget):
    factory, household, cycle, purchase = budget
    async with factory.begin() as session:
        other = Household()
        session.add(other)
        await session.flush()
        other_cycle = await get_current_cycle(session, other, NOW.date(), 5)
        opts = dict(entry_id=purchase.id, actor_id=42, event_key="invalid")
        for value in ("NaN", "Infinity", "0", "-1", "0.000000001", "4", "1E100"):
            with pytest.raises(LedgerError):
                await refund(session, household, cycle, amount=Decimal(value), **opts)
        with pytest.raises(LedgerError, match="не найдена"):
            await refund(session, other, other_cycle, amount=None, **opts)
        with pytest.raises(LedgerError, match="Категория"):
            await edit(
                session, household, cycle, amount=None, category_key="bad", title=None, **opts
            )
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 1
        assert await session.scalar(select(func.count(AuditLog.id))) == 0


async def test_refund_blocks_receipt_rebuild_and_is_not_a_receipt_row(budget):
    factory, household, cycle, purchase = budget
    async with factory.begin() as session:
        receipt = Receipt(
            household_id=household.id,
            cycle_id=cycle.id,
            telegram_chat_id=-100123,
            telegram_message_id=1,
            created_by_user_id=42,
            status="posted",
        )
        session.add(receipt)
        await session.flush()
        original = await session.get_one(LedgerEntry, purchase.id)
        original.receipt_id = receipt.id
        await session.flush()
        await ensure_receipt_adjustable(session, household.id, receipt.id)
        opts = dict(entry_id=purchase.id, actor_id=42, amount=Decimal(1), event_key="r")
        with pytest.raises(LedgerError, match="чека"):
            await edit(session, household, cycle, title=None, category_key=None, **opts)
        result = await refund(session, household, cycle, **opts)
        assert result.receipt_id is None and result.reversal_of_id == purchase.id
        with pytest.raises(LedgerError, match="возвратом"):
            await ensure_receipt_adjustable(session, household.id, receipt.id)


async def test_concurrent_refunds_cannot_exceed_purchase(budget):
    factory, household, cycle, purchase = budget

    async def attempt(key):
        async with factory.begin() as session:
            return await refund(
                session,
                household,
                cycle,
                entry_id=purchase.id,
                actor_id=42,
                amount=Decimal("2"),
                event_key=key,
            )

    results = await asyncio.gather(attempt("one"), attempt("two"), return_exceptions=True)
    assert sum(isinstance(result, LedgerError) for result in results) == 1
    assert sum(isinstance(result, LedgerEntry) for result in results) == 1
    async with factory() as session:
        assert await refunded_amounts(session, household.id, [purchase.id]) == {purchase.id: 2}


async def test_concurrent_identical_refunds_share_one_entry_and_audit(budget):
    factory, household, cycle, purchase = budget

    async def retry():
        async with factory.begin() as session:
            return await refund(
                session,
                household,
                cycle,
                entry_id=purchase.id,
                actor_id=42,
                amount=Decimal("1"),
                event_key="same-request",
            )

    first, second = await asyncio.gather(retry(), retry())
    assert first.id == second.id
    async with factory() as session:
        assert await refunded_amounts(session, household.id, [purchase.id]) == {purchase.id: 1}
        assert await session.scalar(select(func.count(AuditLog.id))) == 1


async def test_rollback_restores_original_and_discards_audit(budget):
    factory, household, cycle, purchase = budget
    async with factory() as session:
        await edit(
            session,
            household,
            cycle,
            entry_id=purchase.id,
            actor_id=42,
            title="Латте",
            category_key=None,
            amount=None,
            event_key="edit",
        )
        await session.rollback()
    async with factory() as session:
        assert (await session.get_one(LedgerEntry, purchase.id)).status == "posted"
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 1
        assert await session.scalar(select(func.count(AuditLog.id))) == 0


async def test_concurrent_spending_cannot_overdraw_goal(budget):
    factory, household, cycle, _ = budget
    rates = RateService()
    async with factory.begin() as session:
        await post_goal_contribution(
            session, rates, household, cycle, "car", Decimal("100"), "KZT", NOW, 42
        )

    async def spend(actor):
        async with factory.begin() as session:
            return await post_goal_expense(
                session, rates, household, cycle, "car", Decimal("60"), "KZT", "Бензин", NOW, actor
            )

    results = await asyncio.gather(spend(42), spend(43), return_exceptions=True)
    assert sum(isinstance(result, LedgerError) for result in results) == 1
    async with factory() as session:
        goal_id = await session.scalar(select(SavingsGoal.id).where(SavingsGoal.key == "car"))
        assert await goal_balance(session, household.id, goal_id) == Decimal("40")


async def test_custom_spending_limit_leaves_real_cash_free_of_template_reserves(budget):
    factory, household, cycle, purchase = budget
    async with factory.begin() as session:
        session.add(cycle)
        cycle.spending_limit_kzt = Decimal("90000")
        await post_income(
            session, RateService(), household, cycle, Decimal("300000"), "KZT", "Доход", NOW, 42
        )
        result = await cycle_close_breakdown(session, cycle)
        assert result.gross_remainder_kzt == Decimal("300000") - purchase.amount_kzt
        assert result.transferable_kzt == result.gross_remainder_kzt
        assert result.mandatory_reserved_kzt == result.border_contribution_kzt == 0
