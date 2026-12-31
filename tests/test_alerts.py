from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from family_bot.config import Settings
from family_bot.models import Base, BudgetCycle, Household, LedgerEntry, ScheduledRun
from family_bot.services.rates import RateService
from family_bot.services.scheduler import ReportScheduler


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 8, 29, 6, tzinfo=UTC).astimezone(tz)


@pytest.fixture
async def alerts(monkeypatch):
    monkeypatch.setattr("family_bot.services.scheduler.datetime", Clock)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    settings = Settings(_env_file=None, daily_report_hour=23, daily_report_minute=0)
    bot = AsyncMock()
    scheduler = ReportScheduler(settings, factory, bot, RateService())
    async with factory.begin() as session:
        household = Household(telegram_chat_id=-100777, timezone="Asia/Bangkok")
        session.add(household)
        await session.flush()
        cycle = BudgetCycle(
            household_id=household.id,
            start_date=date(2026, 8, 5),
            end_date=date(2026, 9, 4),
            spending_limit_kzt=Decimal(1000),
        )
        session.add(cycle)

    async def add(amount, kind="expense", status="posted", target=None):
        async with factory.begin() as session:
            session.add(
                LedgerEntry(
                    household_id=household.id,
                    cycle_id=target or cycle.id,
                    entry_type=kind,
                    description="Тест",
                    original_amount=Decimal(str(amount)),
                    original_currency="KZT",
                    amount_kzt=Decimal(str(amount)),
                    status=status,
                    occurred_at=Clock.now(UTC),
                )
            )
        await scheduler._tick()

    yield scheduler, cycle, add
    await engine.dispose()


async def test_thresholds_run_before_report_time_and_rearm_next_cycle(alerts) -> None:
    scheduler, cycle, add = alerts
    await add(1500, "income")
    await add(1000, "goal_contribution")
    await add(900, "goal_expense")
    await add(2000, status="reversed")
    await add("799.99")
    scheduler.bot.send_message.assert_not_awaited()

    await add("0.01")
    await scheduler._tick()
    await add(100)
    await add(-150)
    await add(150)
    await add(155)
    messages = [call.args[1] for call in scheduler.bot.send_message.await_args_list]
    assert len(messages) == 3
    assert "80%" in messages[0] and "200 ₸" in messages[0]
    assert "90%" in messages[1] and "100 ₸" in messages[1]
    assert "100%" in messages[2] and "Перерасход" in messages[2] and "55 ₸" in messages[2]
    async with scheduler.session_factory.begin() as session:
        runs = list(await session.scalars(select(ScheduledRun)))
        assert len(runs) == 3
        assert all(r.run_date == cycle.start_date and r.status == "completed" for r in runs)
        existing = await session.get_one(BudgetCycle, cycle.id)
        existing.status = "closed"
        await session.flush()
        next_cycle = BudgetCycle(
            household_id=cycle.household_id,
            start_date=date(2026, 9, 5),
            end_date=date(2026, 10, 4),
            spending_limit_kzt=1000,
        )
        session.add(next_cycle)
    await add(800, target=next_cycle.id)
    assert scheduler.bot.send_message.await_count == 4


async def test_jump_skips_lower_levels_even_after_refund_or_restart(alerts) -> None:
    scheduler, _, add = alerts
    await add(1000)
    await add(-160)
    await add(60)
    await add(100)
    restarted = ReportScheduler(
        scheduler.settings, scheduler.session_factory, scheduler.bot, scheduler.rate_service
    )
    await restarted._tick()
    scheduler.bot.send_message.assert_awaited_once()
    assert "100%" in scheduler.bot.send_message.await_args.args[1]


@pytest.mark.parametrize("closed", [True, False])
async def test_no_alert_without_budget_or_open_cycle(alerts, closed) -> None:
    scheduler, cycle, add = alerts
    async with scheduler.session_factory.begin() as session:
        existing = await session.get_one(BudgetCycle, cycle.id)
        if closed:
            existing.status = "closed"
        else:
            existing.spending_limit_kzt = None
    await add(1200)
    scheduler.bot.send_message.assert_not_awaited()


async def test_failed_alert_retries_without_repeating_report_or_manual_prompt(alerts) -> None:
    scheduler, cycle, add = alerts
    scheduler.settings.daily_report_hour = 0
    async with scheduler.session_factory.begin() as session:
        existing = await session.get_one(BudgetCycle, cycle.id)
        existing.end_date = date(2026, 8, 28)
    scheduler.bot.send_message.side_effect = [RuntimeError("offline"), None, None, None]
    await add(910)
    await scheduler._tick()
    await scheduler._tick()
    calls = scheduler.bot.send_message.await_args_list
    assert len(calls) == 4
    assert "90%" in calls[0].args[1] and calls[0].args == calls[-1].args
    assert "Итоги" in calls[1].args[1]
    assert "вручную" in calls[2].args[1] and calls[2].kwargs["reply_markup"].inline_keyboard
    async with scheduler.session_factory() as session:
        current = await session.get_one(BudgetCycle, cycle.id)
        assert current.status == "open"
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 1
        assert (
            await session.scalar(
                select(func.count(ScheduledRun.id)).where(ScheduledRun.status == "completed")
            )
            == 3
        )
