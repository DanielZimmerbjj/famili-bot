from datetime import UTC, date, datetime
from decimal import Decimal
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from family_bot.config import Settings
from family_bot.models import Base, BudgetCycle, Household, LedgerEntry, SavingsGoal
from family_bot.services.cycles import get_current_cycle, seed_household
from family_bot.services.ledger import (
    get_category,
    post_expense,
    post_goal_contribution,
    post_goal_expense,
    post_income,
)
from family_bot.services.money import RateQuote
from family_bot.services.reports import build_chart, build_report, build_spending_answer

TODAY = date(2026, 8, 29)
NOW = datetime(2026, 8, 29, 12, tzinfo=UTC)


class FixedRates:
    async def get_quote(self, session: object, currency: str, on_date: date) -> RateQuote:
        rate = Decimal("1") if currency == "KZT" else Decimal("14")
        return RateQuote(currency, on_date, Decimal("1"), rate)


@pytest.fixture
async def family():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(_env_file=None, app_timezone="Asia/Bangkok")
    async with factory.begin() as session:
        household = await seed_household(session, settings, -100777, 42)
        cycle = await get_current_cycle(session, household, TODAY, 5)
        yield session, household, cycle
    await engine.dispose()


async def test_daily_report_separates_goals_from_one_monthly_budget(family) -> None:
    session, household, cycle = family
    rates = FixedRates()
    cycle.spending_limit_kzt = Decimal("10000")
    cycle.expected_income_kzt = Decimal("500000")
    household.spending_plan = {"income": "500000"}
    groceries = await get_category(session, household.id, "groceries_household")
    await post_expense(
        session, rates, household, cycle, groceries, Decimal("100"), "THB", "молоко", NOW, 42
    )
    laptop = SavingsGoal(
        household_id=household.id,
        key="custom_laptop",
        name="Ноутбук <A&B>",
        icon="💻",
        target_amount=Decimal("1000000"),
        currency="KZT",
    )
    session.add(laptop)
    await session.flush()
    await post_income(
        session,
        rates,
        household,
        cycle,
        Decimal("450000"),
        "KZT",
        "Доход",
        NOW,
        42,
    )
    await post_goal_contribution(
        session,
        rates,
        household,
        cycle,
        laptop.key,
        Decimal("300000"),
        "KZT",
        NOW,
        42,
    )
    await post_goal_expense(
        session,
        rates,
        household,
        cycle,
        laptop.key,
        Decimal("20000"),
        "KZT",
        "Аванс",
        NOW,
        42,
    )

    report = await build_report(session, rates, household, cycle, TODAY)
    assert "Продукты и бытовая химия · 1 400 ₸" in report
    assert "1 400 из 10 000 ₸" in report and "8 600 ₸" in report
    assert "450 000 ₸" in report and "500 000 ₸" in report
    assert "300 000 ₸" in report and "20 000 ₸" in report
    assert "Ноутбук &lt;A&amp;B&gt; · 280 000 из 1 000 000 ₸ · осталось 720 000 ₸" in report
    assert "฿" not in report and "Плановый остаток" not in report
    assert "SIM-карты" not in report

    savings = await build_spending_answer(session, household, cycle, TODAY, "today", "savings")
    assert "300 000 ₸" in savings and "20 000 ₸" in savings and "280 000" in savings


async def test_unset_budget_no_legacy_plan_or_automatic_close(family) -> None:
    session, household, cycle = family
    cycle.expected_income_kzt = Decimal("999999")
    report = await build_report(session, FixedRates(), household, cycle, date(2026, 9, 5))
    assert "Месяц всё ещё открыт" in report and "вручную" in report
    assert "Задайте общий бюджет" in report and "приложении" in report
    assert "999 999" not in report and "Финансовый месяц завершён" not in report
    assert cycle.status == "open"
    with Image.open(BytesIO(await build_chart(session, cycle))) as image:
        assert image.format == "PNG"


async def test_periods_refunds_and_escaped_category(family) -> None:
    session, household, cycle = family
    category = await get_category(session, household.id, "mobile")
    category.name = "Связь <A&B>"
    past = BudgetCycle(
        household_id=household.id,
        start_date=date(2026, 7, 5),
        end_date=date(2026, 8, 4),
        status="closed",
    )
    other = Household(name="Other")
    session.add_all([past, other])
    await session.flush()
    unrelated = BudgetCycle(
        household_id=other.id, start_date=cycle.start_date, end_date=cycle.end_date
    )
    session.add(unrelated)
    await session.flush()

    def add(target, kind, thb, when=NOW, status="posted", category_id=None):
        session.add(
            LedgerEntry(
                household_id=target.household_id,
                cycle_id=target.id,
                category_id=category_id,
                entry_type=kind,
                description="<Сумма> & перевод",
                original_amount=thb,
                original_currency="THB",
                amount_kzt=thb * 14,
                envelope_amount=thb,
                envelope_currency="THB",
                occurred_at=when,
                status=status,
            )
        )

    # Bangkok midnight is 17:00 UTC on the previous day.
    add(cycle, "expense", 100, datetime(2026, 8, 28, 17, tzinfo=UTC), category_id=category.id)
    add(cycle, "expense", -25, category_id=category.id)
    add(cycle, "expense", 35, datetime(2026, 8, 28, 16, 59, tzinfo=UTC))
    add(cycle, "expense", 1000, status="reversed")
    add(past, "expense", 50, datetime(2026, 7, 20, 10, tzinfo=UTC))
    add(cycle, "income", 210)
    add(past, "income", 100, datetime(2026, 7, 20, 10, tzinfo=UTC))
    add(unrelated, "income", 50000)
    add(unrelated, "expense", 50000)
    await session.flush()

    async def answer(period, focus, category_key=None):
        return await build_spending_answer(
            session, household, cycle, TODAY, period, focus, category_key
        )

    mobile = await answer("current_cycle", "category_status", "mobile")
    assert "Связь &lt;A&amp;B&gt;" in mobile and "75 THB" in mobile and "1 050 ₸" in mobile
    assert "осталось" not in mobile.lower()
    assert "1 050 ₸" in await answer("today", "largest_category")
    assert "Вчера потрачено <b>490 ₸" in await answer("yesterday", "summary")
    assert "Сегодня расходы с учётом возвратов" in await answer("today", "summary")
    assert "1 540 ₸" in await answer("current_cycle", "category_breakdown")
    assert "2 240 ₸" in await answer("all_time", "summary")
    assert "2 940 ₸" in await answer("current_cycle", "income")
    assert "4 340 ₸" in await answer("all_time", "income")
    assert "&lt;Сумма&gt; &amp; перевод" in await answer("today", "recent_expenses")
    report = await build_report(session, FixedRates(), household, cycle, TODAY)
    assert "1 050 ₸" in report and "1 540 ₸" in report
    with Image.open(BytesIO(await build_chart(session, cycle))) as image:
        assert image.width > image.height
