from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from family_bot.models import Base, BudgetCycle, Household, LedgerEntry
from family_bot.services.plan import apply_limits, savings_progress
from family_bot.services.rates import RateService
from family_bot.services.reports import build_report, build_spending_answer


@pytest.mark.parametrize(
    ("plan", "limit"),
    [(None, 100), ({"budget": "100"}, 100), ({"income": "300"}, None)],
)
def test_incomplete_plan_does_not_use_legacy_income_or_balances(plan, limit):
    family = Household(spending_plan=plan)
    cycle = BudgetCycle(expected_income_kzt=Decimal(300), spending_limit_kzt=limit)
    assert savings_progress(family, cycle, {"goal_contribution": Decimal(10)}) == dict(
        savings_plan=None, savings_left=None, savings_excess=None, income_gap=None
    )


def test_first_cycle_uses_reduced_income_and_shows_budget_gap():
    family = Household(
        spending_plan={
            "income": "300",
            "budget": "100",
            "first_month": "2030-01",
            "first_month_income": "75",
        }
    )
    cycle = BudgetCycle(start_date=date(2030, 1, 5), end_date=date(2030, 2, 4))
    apply_limits(family, cycle)
    assert savings_progress(family, cycle, {}) == dict(
        savings_plan=0, savings_left=0, savings_excess=0, income_gap=25
    )


@pytest.mark.parametrize(
    ("deposit", "left", "excess"),
    [("80", "120.50", "0"), ("200.50", "0", "0"), ("212.75", "0", "12.25")],
)
def test_only_contributions_count_towards_savings(deposit, left, excess):
    family = Household(spending_plan={"income": "300.50"})
    cycle = BudgetCycle(expected_income_kzt=Decimal("300.50"), spending_limit_kzt=Decimal(100))
    amounts = {
        "income": Decimal(185),
        "expense": Decimal(33),
        "goal_expense": Decimal(15),
        "goal_contribution": Decimal(deposit),
    }
    assert savings_progress(family, cycle, amounts) == dict(
        savings_plan=Decimal("200.50"),
        savings_left=Decimal(left),
        savings_excess=Decimal(excess),
        income_gap=Decimal(0),
    )


async def test_reports_apply_plan_to_current_cycle_only():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    today = date(2030, 1, 7)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine).begin() as session:
            family = Household(spending_plan={"income": "300", "budget": "100"})
            session.add(family)
            await session.flush()
            cycle = BudgetCycle(
                household_id=family.id, start_date=date(2030, 1, 5), end_date=date(2030, 2, 4)
            )
            apply_limits(family, cycle)
            session.add(cycle)
            await session.flush()
            for status in ("posted", "reversed"):
                session.add(
                    LedgerEntry(
                        household_id=family.id,
                        cycle_id=cycle.id,
                        entry_type="goal_contribution",
                        description="Вклад",
                        original_amount=70,
                        original_currency="KZT",
                        amount_kzt=70,
                        status=status,
                    )
                )
            await session.flush()

            async def answer(period):
                return await build_spending_answer(session, family, cycle, today, period, "savings")

            report = await build_report(session, RateService(), family, cycle, today)
            for message in (report, await answer("current_cycle")):
                assert "План накоплений 200 ₸" in message
                assert "осталось отложить <b>130 ₸</b>" in message
            for period in ("today", "yesterday", "all_time"):
                assert "План накоплений" not in await answer(period)

            cycle.expected_income_kzt = Decimal(125)
            assert "сверх плана 45 ₸" in await answer("current_cycle")
            cycle.expected_income_kzt = Decimal(70)
            assert "плановый доход ниже бюджета на 30 ₸" in await answer("current_cycle")
    finally:
        await engine.dispose()
