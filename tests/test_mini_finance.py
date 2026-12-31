"""Exercise the Mini App finance endpoints against the real ledger without Telegram or AI."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from family_bot.config import Settings
from family_bot.mini import principal, router
from family_bot.models import (
    AuditLog,
    Base,
    BudgetCycle,
    Household,
    LedgerEntry,
    SavingsGoal,
)
from family_bot.services.cycles import get_current_cycle, seed_household
from family_bot.services.expense_ai import ExpenseInterpreter
from family_bot.services.ledger import get_category, post_expense, post_income
from family_bot.services.money import RateQuote
from family_bot.services.receipts import ReceiptService
from family_bot.telegram.handlers import TelegramDependencies


class FixedRates:
    async def get_quote(self, session: AsyncSession, currency: str, requested_date: date):
        rate = {"KZT": 1, "THB": 15}[currency]
        return RateQuote(currency, requested_date, Decimal(1), Decimal(rate))


@dataclass
class Mini:
    client: httpx.AsyncClient
    factory: async_sessionmaker[AsyncSession]
    household_id: str
    purchase: LedgerEntry
    previous: LedgerEntry
    foreign: LedgerEntry
    foreign_goal: SavingsGoal
    owner: bool = True

    async def get(self, path: str = "state", **params) -> dict:
        response = await self.client.get(path, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    async def action(self, action: str, *, rejected: bool = False, **fields):
        payload = {"action": action, "request_id": str(uuid4()), **fields}
        response = await self.client.post("action", json=payload)
        if rejected:
            assert 400 <= response.status_code < 500, response.text
        else:
            assert response.status_code == 200, response.text
            assert response.json()["answer"]
        return response


@pytest.fixture
async def mini():
    url = "sqlite+aiosqlite:///:memory:"
    settings = Settings(database_url=url, telegram_owner_user_id=42, telegram_member_user_id=43)
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    rates = FixedRates()
    now = datetime.now(settings.timezone)
    past = now - timedelta(days=40)
    async with factory.begin() as session:
        family = await seed_household(session, settings, -101, 42, 43)
        other = await seed_household(session, settings, -102, 55)
        category = await get_category(session, family.id, "cafe")
        old = await get_current_cycle(session, family, past.date(), 5)
        previous = await post_expense(
            session, rates, family, old, category, Decimal(20), "THB", "Кофе", past, 42
        )
        old.status = "closed"
        old.spending_limit_kzt = Decimal(12345)
        await session.flush()
        cycle = await get_current_cycle(session, family, now.date(), 5)
        purchase = await post_expense(
            session, rates, family, cycle, category, Decimal(40), "THB", "Чай", now, 43
        )
        await post_income(session, rates, family, cycle, Decimal(100000), "KZT", "Доход", now, 42)
        foreign_cycle = await get_current_cycle(session, other, now.date(), 5)
        foreign = await post_expense(
            session,
            rates,
            other,
            foreign_cycle,
            await get_category(session, other.id, "cafe"),
            Decimal(10),
            "THB",
            "Кофе другой семьи",
            now,
            55,
        )
        foreign_goal = await session.scalar(
            select(SavingsGoal).where(
                SavingsGoal.household_id == other.id, SavingsGoal.key == "car"
            )
        )

    app = FastAPI()
    app.include_router(router)
    interpreter = Mock(spec=ExpenseInterpreter)
    app.state.deps = TelegramDependencies(
        settings, factory, rates, Mock(spec=ReceiptService), interpreter
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/mini/"
        ) as client:
            api = Mini(
                client,
                factory,
                family.id,
                purchase.entry,
                previous.entry,
                foreign.entry,
                foreign_goal,
            )

            async def authenticated_member():
                async with factory() as session:
                    household = await session.get_one(Household, family.id)
                return household, (42 if api.owner else 43), api.owner

            app.dependency_overrides[principal] = authenticated_member
            yield api
            interpreter.interpret.assert_not_called()
    finally:
        await engine.dispose()


def annual_plan() -> dict:
    return {
        "budget": "80000",
        "next_budget": "91000",
        "income": "180000",
        "opening_estimate": "5000",
        "goals": [{"key": "trip", "name": "Отпуск", "target": "64000", "due": "2032-07-01"}],
    }


def num(value) -> Decimal:
    return Decimal(str(value))


async def test_owner_plan_changes_targets_without_posting_income_or_opening_balance(mini):
    assert (await mini.get())["budget"] is None
    mini.owner = False
    denied = await mini.action("plan", plan=annual_plan(), rejected=True)
    assert denied.status_code == 403
    assert (await mini.get())["budget"] is None

    mini.owner = True
    fields = {"request_id": str(uuid4()), "plan": annual_plan()}
    await mini.action("plan", **fields)
    await mini.action("plan", **fields)
    state = await mini.get()
    assert num(state["planned_income"]) == 180000
    assert num(state["income"]) == 100000
    assert num(state["budget"]) == 80000
    assert num(state["spent"]) == 600
    assert num(state["remaining"]) == 79400
    assert num(state["all_spent"]) == 900
    assert num(state["saved"]) == 0
    (trip,) = [goal for goal in state["goals"] if goal["name"] == "Отпуск"]
    assert trip["due"] == "2032-07-01"
    assert num(trip["saved"]) == 0 and num(trip["target"]) == 64000
    async with mini.factory() as session:
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 4
        assert (
            await session.scalar(
                select(func.count(AuditLog.id)).where(AuditLog.action == "annual_plan")
            )
            == 1
        )
        old = await session.get_one(BudgetCycle, mini.previous.cycle_id)
        assert old.spending_limit_kzt == 12345 and old.status == "closed"


async def test_plan_reuses_existing_savings_and_tracks_payments_separately(mini):
    await mini.action("goal", text="Билеты", amount="5000", due="2032-07-01")
    old = next(g for g in (await mini.get())["goals"] if g["name"] == "Билеты")
    await mini.action("contribute", id=old["id"], amount="4500")
    plan = annual_plan()
    plan["goals"][0].update(aliases=["билеты"], group="purchase")
    await mini.action("plan", plan=plan)
    await mini.action("spend_goal", id=old["id"], amount="2000")
    state = await mini.get()
    (trip,) = [g for g in state["goals"] if g["name"] in {"Билеты", "Отпуск"}]
    assert trip["name"] == "Отпуск" and trip["id"] == old["id"]
    assert num(trip["paid"]) == 2000 and num(trip["saved"]) == 2500
    assert num(state["spent"]) == 600 and num(state["all_spent"]) == 2900


async def test_bad_plan_rolls_back_even_the_first_updated_goal(mini):
    plan = annual_plan()
    goal = dict(plan["goals"][0], key="car", name="Другая машина")
    plan["goals"] = [goal, dict(goal, target="35000")]
    await mini.action("plan", plan=plan, rejected=True)
    async with mini.factory() as session:
        car = await session.scalar(
            select(SavingsGoal).where(
                SavingsGoal.household_id == mini.household_id, SavingsGoal.key == "car"
            )
        )
        assert car.name == "Автомобиль" and car.next_due_date is None
        assert (await session.get_one(Household, mini.household_id)).spending_plan is None
        assert (
            await session.get_one(BudgetCycle, mini.purchase.cycle_id)
        ).spending_limit_kzt is None
        assert await session.scalar(select(func.count(AuditLog.id))) == 0


async def test_contribute_and_spend_are_not_daily_expenses_or_additional_income(mini):
    await mini.action("budget", amount="10000")
    await mini.action("goal", text="Книга", amount="6000", due="2032-08-05")
    goal = next(g for g in (await mini.get())["goals"] if g["name"] == "Книга")
    fields = {"id": goal["id"], "amount": "3000", "request_id": str(uuid4())}
    await mini.action("contribute", **fields)
    await mini.action("contribute", **fields)
    await mini.action("spend_goal", id=goal["id"], amount="700")
    await mini.action("spend_goal", id=goal["id"], amount="2300.01", rejected=True)
    await mini.action("goal", id=goal["id"], text="Книги", amount="6500", due="2033-02-15")

    state = await mini.get()
    updated = next(g for g in state["goals"] if g["id"] == goal["id"])
    assert updated["name"] == "Книги" and updated["due"] == "2033-02-15"
    assert num(updated["target"]) == 6500 and num(updated["saved"]) == 2300
    assert num(state["saved"]) == 3000
    assert num(state["spent"]) == 600 and num(state["remaining"]) == 9400
    assert num(state["income"]) == 100000
    entries = (await mini.get("history"))["entries"]
    for kind in ("saving", "goal_expense"):
        (row,) = [entry for entry in entries if entry["kind"] == kind]
        assert not row["editable"] and num(row["refundable"] or 0) == 0


async def test_edit_then_partial_refund_keeps_currency_and_excludes_reversed_entry(mini):
    data = dict(
        id=mini.purchase.id, text="Манго", amount="50", category="fruit", request_id=str(uuid4())
    )
    await mini.action("edit", **data)
    await mini.action("edit", **data)
    entries = (await mini.get("history", kind="expense"))["entries"]
    assert all(e["id"] != mini.purchase.id for e in entries)
    (fruit,) = [entry for entry in entries if entry["title"] == "Манго"]
    assert fruit["editable"] and fruit["currency"] == "THB"
    assert num(fruit["kzt"]) == 750 and num(fruit["refundable"]) == 50
    fields = {"id": fruit["id"], "amount": "10", "request_id": str(uuid4())}
    await mini.action("refund", **fields)
    await mini.action("refund", **fields)
    await mini.action("refund", id=fruit["id"], amount="40.01", rejected=True)
    await mini.action("edit", id=fruit["id"], text="Груша", amount="40", rejected=True)
    state = await mini.get()
    assert num(state["spent"]) == 600 and num(state["income"]) == 100000
    assert num(state["all_spent"]) == 900
    result = await mini.get("history", kind="expense", q="Манго")
    (updated,) = result["entries"]
    assert not updated["editable"] and num(updated["refundable"]) == 40
    (refund,) = (await mini.get("history", kind="refund"))["entries"]
    assert not refund["editable"] and num(refund["refundable"] or 0) == 0


async def test_old_purchase_refund_is_an_open_period_credit(mini):
    result = await mini.get("history", kind="expense", offset=0, q="Кофе")
    (coffee,) = result["entries"]
    assert coffee["id"] == mini.previous.id and not coffee["editable"]
    assert num(coffee["refundable"]) == 20
    await mini.action("edit", id=coffee["id"], amount="30", text="Латте", rejected=True)
    await mini.action("refund", id=coffee["id"], amount="20")
    state = await mini.get()
    assert num(state["spent"]) == 300 and num(state["all_spent"]) == 600
    async with mini.factory() as session:
        (old,) = (
            await session.scalars(
                select(LedgerEntry).where(LedgerEntry.cycle_id == mini.previous.cycle_id)
            )
        ).all()
        assert old.id == mini.previous.id and old.amount_kzt == 300 and old.status == "posted"
        credit = await session.scalar(
            select(LedgerEntry).where(LedgerEntry.reversal_of_id == old.id)
        )
        assert credit.cycle_id == mini.purchase.cycle_id and credit.amount_kzt == -300


async def test_history_and_writes_stay_in_authenticated_household(mini):
    entries = (await mini.get("history"))["entries"]
    assert len(entries) == 3 and not any(e["id"] == mini.foreign.id for e in entries)
    page = await mini.get("history", kind="expense", offset=1)
    assert [e["id"] for e in page["entries"]] == [mini.previous.id]
    assert not page["more"]
    await mini.action(
        "edit", id=mini.foreign.id, amount="1", category="fruit", text="Манго", rejected=True
    )
    await mini.action("refund", id=mini.foreign.id, amount="1", rejected=True)
    await mini.action("goal", id=mini.foreign_goal.id, text="Дом", amount="800", rejected=True)
    for action in ("contribute", "spend_goal"):
        await mini.action(action, id=mini.foreign_goal.id, amount="800", rejected=True)

    async with mini.factory() as session:
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 4
        other = await session.get_one(LedgerEntry, mini.foreign.id)
        assert other.original_amount == 10 and other.status == "posted"
        goal = await session.get_one(SavingsGoal, mini.foreign_goal.id)
        assert (
            goal.name == mini.foreign_goal.name
            and goal.target_amount == mini.foreign_goal.target_amount
        )
