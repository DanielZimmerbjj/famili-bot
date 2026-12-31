from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from family_bot.config import Settings
from family_bot.models import BudgetCycle, Household, SavingsGoal, ScheduledRun, utcnow
from family_bot.services.cycles import get_current_cycle
from family_bot.services.ledger import cycle_close_breakdown
from family_bot.services.plan import budget_line, money, totals
from family_bot.services.rates import RateService
from family_bot.services.reports import build_report
from family_bot.telegram.keyboards import cycle_close_keyboard
from family_bot.telegram.launch import response_keyboard

logger = logging.getLogger(__name__)

_LEVELS = (100, 90, 80)


async def _reserve(
    session: AsyncSession,
    household_id: str,
    run_date: date,
    run_type: str,
    higher_levels: tuple[str, ...] = (),
) -> ScheduledRun | None:
    """Claim a delivery until the transaction commits. Failed sends roll back for retry."""
    rows = list(
        await session.scalars(
            select(ScheduledRun)
            .where(
                ScheduledRun.household_id == household_id,
                ScheduledRun.run_date == run_date,
                ScheduledRun.run_type.in_((run_type, *higher_levels)),
            )
            .with_for_update()
        )
    )
    if any(row.status == "completed" for row in rows):
        return None
    existing = next((row for row in rows if row.run_type == run_type), None)
    if existing:
        return existing
    run = ScheduledRun(household_id=household_id, run_date=run_date, run_type=run_type)
    try:
        async with session.begin_nested():
            session.add(run)
            await session.flush()
    except IntegrityError:
        # Another scheduler reserved the same (household, date, type).
        return None
    return run


def _completed(run: ScheduledRun) -> None:
    run.status = "completed"
    run.completed_at = utcnow()
    run.error_message = None


class ReportScheduler:
    def __init__(
        self,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        bot: Bot,
        rate_service: RateService,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.bot = bot
        self.rate_service = rate_service
        self.stop_event = asyncio.Event()

    async def run(self) -> None:
        logger.info("Report scheduler started")
        while not self.stop_event.is_set():
            try:
                await self._tick()
            except Exception:
                logger.exception("Report scheduler tick failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(self.stop_event.wait(), timeout=30)
        logger.info("Report scheduler stopped")

    async def stop(self) -> None:
        self.stop_event.set()

    async def _tick(self) -> None:
        async with self.session_factory() as session:
            query = select(Household).where(
                Household.active.is_(True), Household.telegram_chat_id.is_not(None)
            )
            if self.settings.telegram_allowed_chat_id is not None:
                query = query.where(
                    Household.telegram_chat_id == self.settings.telegram_allowed_chat_id
                )
            households = list(await session.scalars(query))
        for household in households:
            now = datetime.now(ZoneInfo(household.timezone))
            jobs = [self._alert_once]
            if (now.hour, now.minute) >= (
                self.settings.daily_report_hour,
                self.settings.daily_report_minute,
            ):
                jobs.extend([self._send_once, self._close_prompt_once])
            for job in jobs:
                try:
                    async with self.session_factory.begin() as session:
                        await job(session, household, now)
                except Exception:
                    # Each message is independent. Retry this one on the next tick.
                    logger.exception("Failed to deliver %s for %s", job.__name__, household.id)

    async def _alert_once(self, session: AsyncSession, household: Household, now: datetime) -> None:
        cycle = await session.scalar(
            select(BudgetCycle).where(
                BudgetCycle.household_id == household.id,
                BudgetCycle.status == "open",
                BudgetCycle.spending_limit_kzt > 0,
            )
        )
        if not cycle:
            return
        amounts = await totals(session, household.id, cycle.id)
        spent = amounts.get("expense", Decimal(0))
        for index, level in enumerate(_LEVELS):
            if spent * 100 < cycle.spending_limit_kzt * level:
                continue
            # After jumping straight to 90% or 100%, a later refund must not
            # trigger a belated notification for a lower threshold.
            run = await _reserve(
                session,
                household.id,
                cycle.start_date,
                f"budget_{level}",
                tuple(f"budget_{higher}" for higher in _LEVELS[:index]),
            )
            if run:
                await self.bot.send_message(
                    household.telegram_chat_id,
                    f"<b>Достигли {level}% бюджета месяца</b>\n"
                    + await budget_line(session, cycle.id),
                    reply_markup=await response_keyboard(self.bot, self.settings),
                )
                _completed(run)
            return

    async def _send_once(self, session: AsyncSession, household: Household, now: datetime) -> None:
        run = await _reserve(session, household.id, now.date(), "daily_report")
        if not run:
            return
        cycle = await get_current_cycle(
            session, household, now.date(), self.settings.financial_cycle_start_day
        )
        text = await build_report(session, self.rate_service, household, cycle, now.date())
        await self.bot.send_message(
            household.telegram_chat_id,
            text,
            reply_markup=await response_keyboard(self.bot, self.settings),
        )
        _completed(run)

    async def _close_prompt_once(
        self, session: AsyncSession, household: Household, now: datetime
    ) -> None:
        cycle = await session.scalar(
            select(BudgetCycle).where(
                BudgetCycle.household_id == household.id,
                BudgetCycle.status == "open",
                BudgetCycle.end_date <= now.date(),
            )
        )
        if not cycle:
            return
        run = await _reserve(session, household.id, cycle.start_date, "close_prompt")
        if not run:
            return
        amount = (await cycle_close_breakdown(session, cycle)).transferable_kzt
        goals = await session.scalars(
            select(SavingsGoal)
            .where(
                SavingsGoal.household_id == household.id,
                SavingsGoal.active.is_(True),
                SavingsGoal.key != "reserve",
            )
            .order_by(SavingsGoal.goal_type, SavingsGoal.name)
        )
        options = [(goal.id, goal.name, goal.icon) for goal in goals]
        detail = (
            f"Можно отложить <b>{money(amount)} ₸</b>. Куда направить остаток?"
            if amount
            else "Свободного остатка для переноса нет."
        )
        await self.bot.send_message(
            household.telegram_chat_id,
            f"Плановая дата закрытия месяца — {cycle.end_date:%d.%m.%Y}. "
            f"Месяц останется открытым, пока вы не закроете его вручную.\n{detail}",
            reply_markup=cycle_close_keyboard(cycle.id, options, has_remainder=bool(amount)),
        )
        _completed(run)
