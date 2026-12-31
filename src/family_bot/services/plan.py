"""Single spending allowance. Saving targets are plans, never ledger postings."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from family_bot.models import AuditLog, BudgetCycle, Household, LedgerEntry, SavingsGoal
from family_bot.services.ledger import LedgerError

Amount = Annotated[Decimal, Field(gt=0, le=10**13, decimal_places=2)]


class GoalSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")
    name: str = Field(min_length=1, max_length=120)
    aliases: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=10
    )
    target: Amount
    group: Literal["capital", "purchase", "other"] = "other"
    due: date


class AnnualPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    budget: Amount
    next_budget: Amount | None = None
    income: Amount
    first_month: str | None = Field(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    first_month_income: Amount | None = None
    opening_estimate: Amount | None = None
    goals: list[GoalSpec] = Field(min_length=1, max_length=36)


def apply_limits(household: Household, cycle: BudgetCycle) -> None:
    plan = household.spending_plan or {}
    if plan.get("budget"):
        cycle.spending_limit_kzt = Decimal(plan["budget"])
    if plan.get("income"):
        # The plan refers to the month containing most of the financial cycle.
        month = (cycle.start_date + (cycle.end_date - cycle.start_date) // 2).strftime("%Y-%m")
        first = plan.get("first_month_income") if plan.get("first_month") == month else None
        cycle.expected_income_kzt = Decimal(first or plan["income"])


def set_budget(household: Household, cycle: BudgetCycle, amount: Decimal) -> None:
    household.spending_plan = {**(household.spending_plan or {}), "budget": str(amount)}
    apply_limits(household, cycle)


async def import_plan(
    session: AsyncSession, household: Household, cycle: BudgetCycle, plan: AnnualPlan, actor_id: int
) -> None:
    existing = list(
        await session.scalars(
            select(SavingsGoal).where(SavingsGoal.household_id == household.id).with_for_update()
        )
    )
    seen = set()
    groups = {}
    for spec in plan.goals:
        names = {name.casefold() for name in (spec.name, *spec.aliases)}
        matches = [g for g in existing if g.key == spec.key or g.name.casefold().strip() in names]
        if len(matches) > 1 or spec.key == "reserve":
            raise LedgerError(f"Проверьте совпадения для цели «{spec.name}».")
        goal = (
            matches[0]
            if matches
            else SavingsGoal(
                household_id=household.id, key=spec.key, name=spec.name, currency="KZT"
            )
        )
        if goal in seen or goal.currency != "KZT" or goal.key == "reserve":
            raise LedgerError("Повтор цели или несовпадение валюты.")
        seen.add(goal)
        groups[goal.key] = spec.group
        if not matches:
            existing.append(goal)
            session.add(goal)
        goal.name, goal.target_amount, goal.next_due_date = spec.name, spec.target, spec.due
        goal.monthly_target = 0
        goal.active = True
    before = household.spending_plan
    household.spending_plan = plan.model_dump(mode="json", exclude={"goals"}, exclude_none=True)
    household.spending_plan["groups"] = groups
    apply_limits(household, cycle)
    session.add(
        AuditLog(
            household_id=household.id,
            actor_user_id=actor_id,
            action="annual_plan",
            entity_type="household",
            entity_id=household.id,
            before_data=before,
            after_data=plan.model_dump(mode="json"),
        )
    )
    await session.flush()


async def totals(session: AsyncSession, household_id: str, cycle_id: str | None = None) -> dict:
    query = select(LedgerEntry.entry_type, func.sum(LedgerEntry.amount_kzt)).where(
        LedgerEntry.household_id == household_id, LedgerEntry.status == "posted"
    )
    if cycle_id:
        query = query.where(LedgerEntry.cycle_id == cycle_id)
    rows = await session.execute(query.group_by(LedgerEntry.entry_type))
    return dict(rows.all())


def savings_progress(
    household: Household, cycle: BudgetCycle, amounts: dict[str, Decimal]
) -> dict[str, Decimal | None]:
    """Compare this cycle's actual deposits with the plan, never the cash balance."""
    budget = cycle.spending_limit_kzt
    income = cycle.expected_income_kzt
    if not (household.spending_plan or {}).get("income") or not budget or income is None:
        return dict(savings_plan=None, savings_left=None, savings_excess=None, income_gap=None)
    zero = Decimal(0)
    target = max(zero, income - budget)
    saved = amounts.get("goal_contribution", zero)
    return dict(
        savings_plan=target,
        savings_left=max(zero, target - saved),
        savings_excess=max(zero, saved - target),
        income_gap=max(zero, budget - income),
    )


async def purchase_payments(session: AsyncSession, household: Household) -> dict[str, Decimal]:
    """Count paid purchases toward milestones but never toward spendable savings."""
    purchases = [
        key
        for key, group in (household.spending_plan or {}).get("groups", {}).items()
        if group == "purchase"
    ]
    if not purchases:
        return {}
    rows = await session.execute(
        select(LedgerEntry.goal_id, func.sum(LedgerEntry.amount_kzt))
        .join(SavingsGoal, SavingsGoal.id == LedgerEntry.goal_id)
        .where(
            LedgerEntry.household_id == household.id,
            SavingsGoal.household_id == household.id,
            LedgerEntry.entry_type == "goal_expense",
            LedgerEntry.status == "posted",
            SavingsGoal.key.in_(purchases),
        )
        .group_by(LedgerEntry.goal_id)
    )
    return dict(rows.all())


def money(value: Decimal) -> str:
    return f"{value:,.2f}".replace(",", " ").removesuffix(".00")


async def budget_line(session: AsyncSession, cycle_id: str) -> str:
    cycle = await session.get_one(BudgetCycle, cycle_id)
    spent = (await totals(session, cycle.household_id, cycle_id)).get("expense", Decimal(0))
    limit = cycle.spending_limit_kzt
    if not limit:
        return f"Расходы за месяц {money(spent)} ₸. Задайте общий бюджет в приложении."
    left = limit - spent
    status = "Осталось" if left >= 0 else "Перерасход"
    warning = "⚠️ " if spent >= limit * Decimal("0.8") else ""
    return (
        f"За месяц {money(spent)} из {money(limit)} ₸. "
        f"{warning}{status} <b>{money(abs(left))} ₸</b>."
    )
