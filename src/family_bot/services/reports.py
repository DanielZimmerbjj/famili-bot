from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from html import escape
from io import BytesIO
from threading import Lock
from typing import NamedTuple
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from family_bot.models import BudgetCycle, Category, Household, LedgerEntry, SavingsGoal
from family_bot.services.plan import budget_line, purchase_payments, savings_progress, totals
from family_bot.services.rates import RateService
from family_bot.services.receipts import format_money

_chart_lock = Lock()


def progress_bar(spent: Decimal, limit: Decimal, width: int = 10) -> str:
    if limit <= 0:
        return "░" * width
    fraction = max(Decimal("0"), min(spent / limit, Decimal("1")))
    filled = min(width, int(fraction * width))
    return "█" * filled + "░" * (width - filled)


def status_icon(spent: Decimal, limit: Decimal) -> str:
    if limit <= 0 or spent / limit < Decimal("0.7"):
        return "🟢"
    if spent / limit < Decimal("0.9"):
        return "🟡"
    return "🔴"


def _period(household: Household, cycle: BudgetCycle, local_date: date, period: str):
    filters = [
        LedgerEntry.household_id == household.id,
        LedgerEntry.status == "posted",
        LedgerEntry.original_amount != 0,
    ]
    if period in {"today", "yesterday"}:
        day = local_date if period == "today" else local_date - timedelta(days=1)
        start = datetime.combine(day, time.min, tzinfo=ZoneInfo(household.timezone))
        filters.extend(
            [
                LedgerEntry.occurred_at >= start.astimezone(UTC),
                LedgerEntry.occurred_at < (start + timedelta(days=1)).astimezone(UTC),
            ]
        )
        return ("Сегодня" if period == "today" else "Вчера"), filters
    if period == "all_time":
        return "За всё время", filters
    filters.append(LedgerEntry.cycle_id == cycle.id)
    return "В этом финансовом месяце", filters


class _CategoryTotal(NamedTuple):
    name: str
    icon: str
    amount_kzt: Decimal
    amount: Decimal | None
    currency: str | None
    has_refund: bool

    @property
    def label(self) -> str:
        return f"{escape(self.icon)} {escape(self.name)}"

    @property
    def value(self) -> str:
        kzt = f"{format_money(self.amount_kzt)} ₸"
        if self.amount is None or self.currency in {None, "KZT"}:
            return kzt
        return f"{format_money(self.amount)} {escape(self.currency)} (≈ {kzt})"


async def _categories(session: AsyncSession, filters: list) -> list[_CategoryTotal]:
    # A deleted category must not erase the expense from the total. The signed
    # amounts include refunds at their original exchange rate.
    net = func.sum(LedgerEntry.amount_kzt)
    envelope = case(
        (
            func.count(LedgerEntry.envelope_amount) == func.count(LedgerEntry.id),
            func.sum(LedgerEntry.envelope_amount),
        )
    )
    rows = await session.execute(
        select(
            func.coalesce(Category.name, "Без категории"),
            func.coalesce(Category.icon, "💳"),
            net,
            envelope,
            Category.envelope_currency,
            func.min(LedgerEntry.amount_kzt) < 0,
        )
        .select_from(LedgerEntry)
        .outerjoin(
            Category,
            and_(
                Category.id == LedgerEntry.category_id,
                Category.household_id == LedgerEntry.household_id,
            ),
        )
        .where(*filters, LedgerEntry.entry_type == "expense", LedgerEntry.original_amount != 0)
        .group_by(Category.id, Category.name, Category.icon, Category.envelope_currency)
        .order_by(net.desc(), Category.name)
    )
    return [_CategoryTotal(*row) for row in rows]


async def _goal_lines(session: AsyncSession, household_id: str) -> list[str]:
    family = await session.get_one(Household, household_id)
    paid = await purchase_payments(session, family)
    balance = func.sum(
        case(
            (LedgerEntry.entry_type == "goal_contribution", LedgerEntry.amount_kzt),
            (LedgerEntry.entry_type == "goal_expense", -LedgerEntry.amount_kzt),
            else_=0,
        )
    )
    rows = await session.execute(
        select(SavingsGoal, balance)
        .outerjoin(
            LedgerEntry,
            and_(
                LedgerEntry.goal_id == SavingsGoal.id,
                LedgerEntry.household_id == household_id,
                LedgerEntry.status == "posted",
            ),
        )
        .where(SavingsGoal.household_id == household_id, SavingsGoal.active.is_(True))
        .group_by(SavingsGoal.id)
        .order_by(SavingsGoal.next_due_date.asc().nulls_last(), SavingsGoal.name)
    )
    lines = []
    for goal, actual in rows:
        actual += paid.get(goal.id, 0)
        line = f"{escape(goal.icon)} {escape(goal.name)} · {format_money(actual)}"
        if goal.target_amount > 0:
            remaining = max(goal.target_amount - actual, Decimal(0))
            line += f" из {format_money(goal.target_amount)} ₸ · осталось {format_money(remaining)}"
        detail = f" · оплачено {format_money(paid[goal.id])} ₸" if goal.id in paid else ""
        lines.append(line + " ₸" + detail)
    return lines


async def _with_goals(session: AsyncSession, household_id: str, lines: list[str]) -> str:
    goals = await _goal_lines(session, household_id)
    if goals:
        lines.extend(["", "<b>Сейчас на целях</b>"])
    # Leave room for a continuation hint without cutting Telegram HTML in the middle.
    for index, line in enumerate(goals):
        if len("\n".join([*lines, line]).encode("utf-16-le")) > 7800:
            lines.append(f"Ещё целей в приложении — {len(goals) - index}.")
            break
        lines.append(line)
    return "\n".join(lines)


def _savings(amounts: dict) -> str:
    saved = format_money(amounts.get("goal_contribution"))
    spent = format_money(amounts.get("goal_expense"))
    return f"Отложили на цели {saved} ₸ · потратили из накоплений {spent} ₸"


def _savings_plan(household: Household, cycle: BudgetCycle, amounts: dict) -> str:
    progress = savings_progress(household, cycle, amounts)
    target = progress["savings_plan"]
    if target is None:
        return "План накоплений не задан."
    line = f"План накоплений {format_money(target)} ₸"
    if gap := progress["income_gap"]:
        return f"{line} · плановый доход ниже бюджета на {format_money(gap)} ₸"
    if left := progress["savings_left"]:
        return f"{line} · осталось отложить <b>{format_money(left)} ₸</b>"
    if excess := progress["savings_excess"]:
        return f"{line} · сверх плана {format_money(excess)} ₸"
    return f"{line} · план выполнен" if target else line


async def build_report(
    session: AsyncSession,
    rate_service: RateService,
    household: Household,
    cycle: BudgetCycle,
    local_date: date,
) -> str:
    _, day_filters = _period(household, cycle, local_date, "today")
    day_spent, has_refund = (
        await session.execute(
            select(func.sum(LedgerEntry.amount_kzt), func.min(LedgerEntry.amount_kzt) < 0).where(
                *day_filters, LedgerEntry.entry_type == "expense"
            )
        )
    ).one()
    day_label = "Расходы за день с учётом возвратов" if has_refund else "Сегодня потрачено"
    amounts = await totals(session, household.id, cycle.id)
    _, month_filters = _period(household, cycle, local_date, "current_cycle")
    categories = await _categories(session, month_filters)
    income = f"Получили <b>{format_money(amounts.get('income'))} ₸</b>"
    if (household.spending_plan or {}).get("income"):
        income += f" из запланированных {format_money(cycle.expected_income_kzt)} ₸"
    lines = [
        f"<b>Итоги за {local_date:%d.%m.%Y}</b>",
        f"{day_label} <b>{format_money(day_spent)} ₸</b>",
        "",
        f"<b>Месяц с {cycle.start_date:%d.%m.%Y}</b>",
        await budget_line(session, cycle.id),
        income,
        _savings(amounts),
        _savings_plan(household, cycle, amounts),
    ]
    if local_date > cycle.end_date and cycle.status == "open":
        lines.append("Месяц всё ещё открыт. Закройте его вручную, когда будете готовы.")
    if categories:
        lines.extend(["", "<b>Основные категории месяца</b>"])
        lines.extend(f"{row.label} · {format_money(row.amount_kzt)} ₸" for row in categories[:3])
    return await _with_goals(session, household.id, lines)


async def build_spending_answer(
    session: AsyncSession,
    household: Household,
    cycle: BudgetCycle,
    local_date: date,
    period: str,
    focus: str,
    category_key: str | None = None,
) -> str:
    """Build a short answer from posted operations in the requested period."""
    label, filters = _period(household, cycle, local_date, period)
    if focus in {"income", "savings"}:
        rows = await session.execute(
            select(LedgerEntry.entry_type, func.sum(LedgerEntry.amount_kzt))
            .where(*filters)
            .group_by(LedgerEntry.entry_type)
        )
        amounts = dict(rows.all())
        if focus == "income":
            return f"{label} получили <b>{format_money(amounts.get('income'))} ₸</b>."
        lines = [label, _savings(amounts)]
        if period == "current_cycle":
            lines.append(_savings_plan(household, cycle, amounts))
        return await _with_goals(session, household.id, lines)

    if category_key:
        filters.append(Category.key == category_key)
    categories = await _categories(session, filters)
    if period == "all_time" and not category_key:
        amount = (await totals(session, household.id)).get("goal_expense", Decimal(0))
        if amount:
            categories.append(
                _CategoryTotal("Покупки из накоплений", "🎯", amount, None, None, False)
            )
            categories.sort(key=lambda row: row.amount_kzt, reverse=True)
    if not categories:
        if category_key:
            category = await session.scalar(
                select(Category).where(
                    Category.household_id == household.id,
                    Category.key == category_key,
                )
            )
            if category:
                return f"{label} по статье «{escape(category.name)}» расходов нет."
        return f"{label} расходов пока нет."

    total = sum((row.amount_kzt for row in categories), Decimal(0))
    refunds = " с учётом возвратов" if any(row.has_refund for row in categories) else ""
    summary = f"Всего{refunds} <b>{format_money(total)} ₸</b>."
    first = categories[0]
    if category_key:
        return f"{label} по статье {first.label}{refunds} — <b>{first.value}</b>."
    if focus == "recent_expenses":
        recent = await session.scalars(
            select(LedgerEntry)
            .where(*filters, LedgerEntry.entry_type == "expense")
            .order_by(LedgerEntry.occurred_at.desc(), LedgerEntry.created_at.desc())
            .limit(5)
        )
        title = "последние покупки и возвраты" if refunds else "последние покупки"
        lines = [f"{label} · {title}"]
        lines.extend(
            f"• {escape(entry.description[:120])} · "
            f"{format_money(entry.original_amount)} {escape(entry.original_currency)}"
            for entry in recent
        )
        return "\n".join([*lines, summary])
    if focus == "category_breakdown":
        lines = [f"{label} · расходы по категориям"]
        lines.extend(f"• {row.label} — {row.value}" for row in categories[:7])
        return "\n".join([*lines, summary])
    spent_label = f"расходы{refunds}" if refunds else "потрачено"
    spent = f"{label} {spent_label} <b>{format_money(total)} ₸</b>."
    if first.amount_kzt <= 0:
        return spent
    if focus == "largest_category":
        return f"{label} больше всего ушло на {first.label} — {first.value}.\n{summary}"
    return f"{spent}\nБольше всего — {first.label} · {first.value}."


async def build_chart(session: AsyncSession, cycle: BudgetCycle) -> bytes:
    categories = await _categories(
        session,
        [
            LedgerEntry.household_id == cycle.household_id,
            LedgerEntry.cycle_id == cycle.id,
            LedgerEntry.status == "posted",
        ],
    )
    return await asyncio.to_thread(_render_chart, categories)


def _render_chart(categories: list[_CategoryTotal]) -> bytes:
    # Load fonts only when needed, off the bot's event loop. Matplotlib uses
    # shared state even with a non-interactive backend.
    with _chart_lock:
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure

        fig = Figure(figsize=(10, max(3, 1.5 + len(categories) * 0.55)))
        FigureCanvasAgg(fig)
        axis = fig.subplots()
        fig.set_facecolor("#050507")
        axis.set_facecolor("#050507")
        axis.tick_params(colors="#fcfbff")
        refunds = " с учётом возвратов" if any(row.has_refund for row in categories) else ""
        axis.set_title(f"Расходы за месяц{refunds}, ₸", loc="left", pad=16, color="#fcfbff")
        if categories:
            positions = range(len(categories))
            bars = axis.barh(
                positions,
                [float(row.amount_kzt) for row in categories],
                color=["#955cf7" if row.amount_kzt >= 0 else "#e2c8ff" for row in categories],
                height=0.65,
            )
            axis.bar_label(
                bars,
                labels=[format_money(row.amount_kzt) for row in categories],
                padding=5,
                color="#fcfbff",
            )
            axis.set_yticks(positions, labels=[row.name for row in categories])
            axis.invert_yaxis()
            axis.axvline(0, color="#8892a0", linewidth=0.7)
            axis.margins(x=0.2)
            axis.tick_params(length=0)
            axis.set_xticks([])
            axis.spines[:].set_visible(False)
        else:
            axis.set_axis_off()
            axis.text(
                0.5, 0.5, "За месяц расходов пока нет", ha="center", va="center", color="#fcfbff"
            )
        fig.tight_layout()
        stream = BytesIO()
        fig.savefig(stream, format="png", dpi=150, bbox_inches="tight")
        return stream.getvalue()
