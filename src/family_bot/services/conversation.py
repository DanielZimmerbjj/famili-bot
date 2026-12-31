from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from html import escape, unescape

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from family_bot.models import (
    AuditLog,
    BankTransfer,
    BudgetCycle,
    Category,
    ConversationTurn,
    Household,
    IncomeSource,
    LedgerEntry,
    Receipt,
    ReceiptItem,
    SavingsGoal,
)
from family_bot.services.adjustments import (
    ensure_receipt_adjustable,
    refund,
    refunded_amounts,
    reimburse,
)
from family_bot.services.cycles import get_current_cycle
from family_bot.services.expense_ai import (
    ExpenseInterpretation,
    InterpretedExpenseItem,
)
from family_bot.services.ledger import (
    LedgerError,
    PostedEntry,
    goal_balance,
    lock_for_update,
    post_expense,
    post_goal_contribution,
    post_goal_expense,
    post_income,
)
from family_bot.services.money import normalize_currency, quantize
from family_bot.services.plan import budget_line, purchase_payments, set_budget, totals
from family_bot.services.rates import RateService
from family_bot.services.receipts import format_money
from family_bot.services.reports import build_report, build_spending_answer
from family_bot.services.transfers import TransferInput, save_transfer
from family_bot.services.withdrawals import pending_slip, record_slip

TRANSFER_EDIT = "Чтобы изменить перевод, откройте его в истории операций."


def plain(text: str) -> str:
    return unescape(re.sub(r"</?(?:b|i|code)>", "", text))


async def turns(session: AsyncSession, household_id: str, actor: int, limit: int = 15):
    result = await session.scalars(
        select(ConversationTurn)
        .where(
            ConversationTurn.household_id == household_id,
            ConversationTurn.actor_id == actor,
            ConversationTurn.question != "",
        )
        .order_by(ConversationTurn.created_at.desc())
        .limit(limit)
    )
    return list(reversed(result.all()))


async def open_cycle(session, household, settings, now):
    cycle = await get_current_cycle(
        session, household, now.date(), settings.financial_cycle_start_day
    )
    if cycle.status != "open":
        raise LedgerError("Месяц закрыт. Новые операции доступны со следующего периода.")
    active = await lock_for_update(
        session, BudgetCycle, id=cycle.id, status="open", household_id=household.id
    )
    if not active:
        raise LedgerError("Месяц уже закрыт. Обновите бюджет.")
    return active


async def process_message(
    deps, household: Household, user_id: int, text: str, source_event_key: str, *, telegram=False
) -> str:
    """Plan outside the write transaction. Commit the reply and ledger updates together."""
    local_now = datetime.now(deps.settings.timezone)
    async with deps.session_factory() as session:
        existing = await session.get(ConversationTurn, source_event_key)
        if existing and existing.actor_id == user_id and existing.household_id == household.id:
            return "ℹ️ Это сообщение уже учтено." if telegram else existing.answer
        already = await session.scalar(
            select(LedgerEntry.id).where(LedgerEntry.source_event_key == source_event_key).limit(1)
        )
        if already:
            return "ℹ️ Это сообщение уже учтено."
        categories = await session.scalars(
            select(Category).where(Category.household_id == household.id, Category.active.is_(True))
        )
        names = {c.key: c.name for c in categories}
        goal_info = {}
        paid = await purchase_payments(session, household)
        for goal in await session.scalars(
            select(SavingsGoal).where(
                SavingsGoal.household_id == household.id, SavingsGoal.active.is_(True)
            )
        ):
            balance = await goal_balance(session, household.id, goal.id)
            goal_info[goal.key] = (
                f"{goal.name}, target={goal.target_amount} KZT, "
                f"saved={balance}, paid={paid.get(goal.id, 0)}, due={goal.next_due_date}"
            )
        ctx = await recent_financial_context(session, household.id)
        history = await turns(session, household.id, user_id, 8)
        context = [f"Today {local_now.date()} in {household.timezone}"]
        for turn in history:
            context.append(
                f"Earlier {turn.created_at.isoformat()}: "
                f"{turn.question[:500]} / {plain(turn.answer)[:500]}"
            )
        cycle = await session.scalar(
            select(BudgetCycle).where(
                BudgetCycle.household_id == household.id, BudgetCycle.status == "open"
            )
        )
        if cycle:
            context.append(plain(await budget_line(session, cycle.id)))
            if (household.spending_plan or {}).get("income"):
                context.append(f"Planned income KZT {cycle.expected_income_kzt} (not received)")
            context.append(
                f"Actual totals KZT this cycle: {await totals(session, household.id, cycle.id)}"
            )
        context.append(f"Actual totals KZT all time: {await totals(session, household.id)}")
        if household.spending_plan:
            context.append(f"Planning assumptions only, KZT: {household.spending_plan}")
        context.append(ctx.prompt or "No transactions")
        credits = await session.execute(
            select(LedgerEntry, Category.key)
            .outerjoin(
                Category,
                (Category.id == LedgerEntry.category_id) & (Category.household_id == household.id),
            )
            .where(
                LedgerEntry.household_id == household.id,
                LedgerEntry.status == "posted",
                LedgerEntry.entry_type == "expense",
                LedgerEntry.original_amount < 0,
            )
            .order_by(LedgerEntry.created_at.desc())
            .limit(8)
        )
        for credit, key in credits:
            context.append(
                f"Already credited (read-only) {credit.occurred_at.isoformat()} | "
                f"{credit.description[:100]} | {-credit.original_amount} "
                f"{credit.original_currency} | category={key or 'none'}"
            )
        pending = await pending_slip(session, household.id, user_id)
        if pending and pending.extraction:
            context.append(
                "PENDING_ATM: " + json.dumps(pending.extraction["fields"], ensure_ascii=False)
            )
            ctx = FinancialConversationContext(ctx.prompt, ctx.entry_ids_by_ref, pending.id)
    interpretation = await deps.expense_interpreter.interpret(
        text, names, previous_context="\n".join(context), goals=goal_info
    )
    async with deps.session_factory() as session, session.begin():
        family = await session.scalar(
            select(Household)
            .where(Household.id == household.id, Household.active.is_(True))
            .with_for_update()
        )
        if family is None:
            raise LedgerError("Бюджет недоступен.")
        replay = await session.get(ConversationTurn, source_event_key)
        if replay:
            if replay.actor_id != user_id or replay.household_id != family.id:
                raise LedgerError("Уже обработано.")
            return replay.answer
        turn = ConversationTurn(
            event_key=source_event_key,
            household_id=family.id,
            actor_id=user_id,
            question=text,
            answer="",
        )
        session.add(turn)
        await session.flush()
        turn.answer = await execute(
            session, deps, family, user_id, interpretation, ctx, local_now, source_event_key
        )
        if len(turn.answer.encode("utf-16-le")) > 8000:
            turn.answer = escape(plain(turn.answer)[:680]) + "… Подробности в истории операций."
        return turn.answer


async def apply_reimbursements(
    session,
    deps,
    household,
    cycle,
    user_id,
    interpretation,
    category_by_key,
    local_now,
    source_event_key,
    *,
    default_category=None,
):
    items = interpretation.items
    if interpretation.full_refund or not items or len(items) > 30:
        return "Сколько именно вернули и в какой валюте? Пока ничего не менял."
    # Validate the whole split before writing even the first line.
    for item in items:
        if item.amount is None or item.currency is None:
            if item.amount is not None:
                return "В какой валюте вернули деньги?"
            return "Какую сумму вернули?" if item.currency else "Сколько вернули и в какой валюте?"
        if item.category_key is not None and item.category_key not in category_by_key:
            return "Не нашёл эту категорию. Вычесть из общих расходов?"
    lines = []
    for index, item in enumerate(items):
        category = category_by_key.get(item.category_key, default_category)
        title = (item.description or "").strip()
        credit, created = await reimburse(
            session,
            household,
            cycle,
            rate_service=deps.rate_service,
            actor_id=user_id,
            amount=Decimal(str(item.amount)),
            currency=item.currency,
            category=category,
            description=f"Возмещение · {title}" if title else "Возмещение расходов",
            event_key=source_event_key,
            local_now=local_now,
            distinct=interpretation.distinct_reimbursement is True,
            item_index=index,
        )
        value = f"{format_money(-credit.amount_kzt)} ₸"
        if credit.original_currency != "KZT":
            value = f"{format_money(-credit.original_amount)} {credit.original_currency} ({value})"
        if not created:
            lines.append(
                f"{value} уже учтено сегодня. Повторно не вычитал. "
                "Если это ещё один перевод, так и скажите."
            )
            continue
        source = f"категории «{escape(category.name)}»" if category else "общих расходов"
        lines.append(f"Вычел {value} из {source}.")
    return "\n".join([*lines, await budget_line(session, cycle.id)])


async def execute(
    session, deps, household, user_id, interpretation, ctx, local_now, source_event_key
):
    kind = interpretation.kind
    if interpretation.overall_confidence < 0.55 or kind == "other":
        return escape(
            interpretation.assistant_reply
            or "Не уверен, что правильно понял. Ничего не записал. Уточните сумму и действие."
        )
    categories = await session.scalars(
        select(Category).where(Category.household_id == household.id, Category.active.is_(True))
    )
    category_by_key = {c.key: c for c in categories}
    if kind == "report":
        focus = interpretation.report_focus or "full"
        if focus == "dialogue":
            return escape(
                interpretation.assistant_reply or "Что именно сравнить? Уточните период или цель."
            )
        cycle = await get_current_cycle(
            session, household, local_now.date(), deps.settings.financial_cycle_start_day
        )
        if focus == "remaining":
            return await budget_line(session, cycle.id)
        key = interpretation.report_category_key
        if key and key not in category_by_key:
            return "Не нашёл такую статью. Как она называется в бюджете?"
        period = interpretation.report_period or "current_cycle"
        if focus == "full" and not key and period == "current_cycle":
            return await build_report(
                session, deps.rate_service, household, cycle, local_now.date()
            )
        return await build_spending_answer(
            session, household, cycle, local_now.date(), period, focus, key
        )
    if kind == "goal_target":
        if not interpretation.items or any(
            not (item.goal_key or item.goal_name or "").strip() for item in interpretation.items
        ):
            return "На что хотите накопить и какую сумму?"
        if any(item.target_amount is None for item in interpretation.items):
            return "Сколько нужно накопить? Укажите сумму и валюту."
    cycle = await open_cycle(session, household, deps.settings, local_now)
    if kind == "reimbursement":
        return await apply_reimbursements(
            session,
            deps,
            household,
            cycle,
            user_id,
            interpretation,
            category_by_key,
            local_now,
            source_event_key,
        )
    if kind == "transfer":
        ref = (interpretation.target_entry_ref or "").strip().upper()
        if ref and ref != "ATM":
            return TRANSFER_EDIT
        if len(interpretation.items) != 1:
            return "Уточните один перевод. Откуда и куда, сколько списали и сколько получили?"
        item = interpretation.items[0]
        if ref == "ATM":
            pending = await pending_slip(session, household.id, user_id)
            if pending is None or pending.id != ctx.pending_receipt:
                return "Чек уже обработан или устарел. Проверьте историю снятий."
            return await record_slip(
                session,
                deps.rate_service,
                household,
                cycle,
                pending,
                pending.extraction["fields"],
                item,
            )
        if item.fee and not item.fee_currency and item.source_currency != item.destination_currency:
            return "В какой валюте взяли комиссию? Пока ничего не записал."
        fields = item.model_dump(include=set(TransferInput.model_fields), exclude_none=True)
        fields.setdefault("source", "Карта")
        fields.setdefault("destination", "Наличные")
        try:
            data = TransferInput.model_validate(fields)
        except ValidationError:
            return (
                "Уточните, откуда и куда переводили, сколько списали с комиссией и сколько "
                "получили. Укажите валюты и комиссию."
            )
        summary = await save_transfer(session, deps.rate_service, household, cycle, user_id, data)
        label = "Снятие записано" if data.destination == "Наличные" else "Перевод записан"
        return (
            f"✅ <b>{label}</b>\n" + escape(summary) + "\n" + await budget_line(session, cycle.id)
        )
    if kind in {"refund", "correction"}:
        ref = (interpretation.target_entry_ref or "").strip().upper()
        if (
            not ref
            and kind == "correction"
            and len(ctx.entry_ids_by_ref) == 1
            and interpretation.merchant
            and not interpretation.assistant_reply
        ):
            ref = "T1"
        target = ctx.entry_ids_by_ref.get(ref)
        if not target:
            return escape(
                interpretation.assistant_reply
                or "Уточните покупку и сумму или выберите операцию в истории. Ничего не изменил."
            )
        entry = await session.get(LedgerEntry, target)
        if await session.scalar(
            select(BankTransfer.id).filter_by(household_id=household.id, entry_id=target)
        ):
            return TRANSFER_EDIT
        if (
            not entry
            or entry.household_id != household.id
            or entry.status != "posted"
            or entry.original_amount <= 0
        ):
            raise LedgerError("Операция уже изменилась. Обновите историю.")
        if kind == "correction":
            if entry.cycle_id != cycle.id:
                raise LedgerError("Эта операция в уже закрытом месяце.")
            return await correct(
                session,
                deps,
                household,
                user_id,
                interpretation,
                source_event_key,
                entry,
                category_by_key,
            )
        item = interpretation.items[0] if len(interpretation.items) == 1 else None
        if item and item.currency and normalize_currency(item.currency) != entry.original_currency:
            if entry.entry_type != "expense" or interpretation.full_refund:
                raise LedgerError("Уточните сумму возмещения и валюту.")
            category = next(
                (c for c in category_by_key.values() if c.id == entry.category_id), None
            )
            return await apply_reimbursements(
                session,
                deps,
                household,
                cycle,
                user_id,
                interpretation,
                category_by_key,
                local_now,
                source_event_key,
                default_category=category,
            )
        if entry.receipt_id:
            others = await session.scalar(
                select(LedgerEntry.id)
                .where(
                    LedgerEntry.receipt_id == entry.receipt_id,
                    LedgerEntry.status == "posted",
                    LedgerEntry.id != entry.id,
                    LedgerEntry.original_amount > 0,
                )
                .limit(1)
            )
            if others:
                raise LedgerError(
                    "У чека несколько списаний. Выберите конкретное в истории для возврата."
                )
        amount = Decimal(str(item.amount)) if item and item.amount else None
        if len(interpretation.items) > 1 or (not interpretation.full_refund and not amount):
            raise LedgerError("Сколько денег вернули? Укажите сумму или скажите «полностью».")
        posted = await refund(
            session,
            household,
            cycle,
            entry_id=entry.id,
            actor_id=user_id,
            amount=amount,
            event_key=source_event_key,
        )
        return (
            f"Возврат за «{escape(entry.description)}» учтён. "
            f"{format_money(-posted.original_amount)} {posted.original_currency} "
            f"({format_money(-posted.amount_kzt)} ₸).\n" + await budget_line(session, cycle.id)
        )
    if not interpretation.items or len(interpretation.items) > 30:
        raise LedgerError("Уточните суммы операций.")
    if kind == "budget":
        item = interpretation.items[0]
        if (
            len(interpretation.items) != 1
            or not item.amount
            or item.currency != "KZT"
            or item.amount > 10**13
        ):
            raise LedgerError("Укажите общий бюджет на месяц в тенге.")
        set_budget(household, cycle, Decimal(str(item.amount)))
        return "Бюджет обновлён. " + await budget_line(session, cycle.id)
    goals = await session.scalars(
        select(SavingsGoal).where(
            SavingsGoal.household_id == household.id, SavingsGoal.active.is_(True)
        )
    )
    goal_by_key = {g.key: g for g in goals}
    if interpretation.kind == "expense":
        posted_expenses: list[tuple[PostedEntry, Category]] = []
        for item_index, item in enumerate(interpretation.items):
            if (
                item.amount is None
                or item.currency is None
                or item.category_key not in category_by_key
            ):
                raise ValueError("не хватает суммы, валюты или категории")
            category = category_by_key[item.category_key]
            description = (item.description or "").strip()
            if not description:
                description = (
                    f"Покупка в {interpretation.merchant}"
                    if interpretation.merchant
                    else category.name
                )
            posted = await post_expense(
                session,
                deps.rate_service,
                household,
                cycle,
                category,
                Decimal(str(item.amount)),
                normalize_currency(item.currency),
                description,
                local_now,
                user_id,
                source_event_key=source_event_key,
                source_item_index=item_index,
            )
            posted_expenses.append((posted, category))
        response = await build_expense_response(session, cycle.id, posted_expenses)
    elif interpretation.kind == "income":
        lines = ["✅ <b>Доход записан</b>"]
        for item_index, item in enumerate(interpretation.items):
            if item.amount is None or item.currency is None or not item.description:
                raise ValueError("не хватает описания дохода, суммы или валюты")
            posted = await post_income(
                session,
                deps.rate_service,
                household,
                cycle,
                Decimal(str(item.amount)),
                normalize_currency(item.currency),
                item.description,
                local_now,
                user_id,
                source_event_key=source_event_key,
                source_item_index=item_index,
            )
            source = (
                await session.get(IncomeSource, posted.entry.income_source_id)
                if posted.entry.income_source_id
                else None
            )
            lines.append(
                f"• {escape(item.description)}: "
                f"{format_money(posted.entry.original_amount)} "
                f"{posted.entry.original_currency} → "
                f"<b>{format_money(posted.entry.amount_kzt)} ₸</b>"
                f"{f' · {escape(source.name)}' if source else ''}"
            )
        response = "\n".join(lines)
    elif interpretation.kind in {
        "goal_contribution",
        "goal_expense",
        "goal_target",
        "goal_update",
    }:
        heading = {
            "goal_contribution": "Добавлено в накопления",
            "goal_expense": "Списано из накоплений",
            "goal_target": "Цель сохранена" if len(interpretation.items) == 1 else "Цели сохранены",
            "goal_update": "Цель обновлена" if len(interpretation.items) == 1 else "Цели обновлены",
        }[kind]
        lines = [f"✅ <b>{heading}</b>"]
        for item_index, item in enumerate(interpretation.items):
            if interpretation.kind == "goal_update":
                goal = await load_existing_savings_goal(
                    session,
                    household,
                    item,
                    goal_by_key,
                )
                old_name = goal.name
                new_name = (item.new_goal_name or "").strip()
                changed = False
                if new_name and new_name.casefold() != old_name.casefold():
                    normalized_name = " ".join(new_name.casefold().split())
                    duplicate = next(
                        (
                            existing
                            for existing in goal_by_key.values()
                            if existing.id != goal.id
                            and " ".join(existing.name.casefold().split()) == normalized_name
                        ),
                        None,
                    )
                    if duplicate is not None:
                        raise ValueError(
                            f"цель «{new_name}» уже существует; уточните, какую из целей изменить"
                        )
                    goal.name = new_name[:160]
                    changed = True
                if item.goal_due_date is not None:
                    goal.next_due_date = item.goal_due_date
                    changed = True
                if item.target_amount is not None:
                    await update_goal_target(
                        session,
                        deps.rate_service,
                        goal,
                        item,
                        local_now.date(),
                    )
                    changed = True
                if not changed:
                    raise ValueError("уточните новое название, сумму или срок цели")
                balance = await goal_balance(session, household.id, goal.id)
                target = Decimal(goal.target_amount)
                paid = (await purchase_payments(session, household)).get(goal.id, 0)
                remaining = max(target - balance - paid, Decimal("0"))
                title = (
                    f"{escape(old_name)} → <b>{escape(goal.name)}</b>"
                    if old_name != goal.name
                    else f"<b>{escape(goal.name)}</b>"
                )
                lines.append(
                    f"• {goal.icon} {title}: цель "
                    f"{format_money(target)} ₸ · накоплено "
                    f"{format_money(balance)} ₸ · осталось "
                    f"{format_money(remaining)} ₸{goal_deadline(goal)}"
                )
                continue
            goal = await resolve_savings_goal(
                session,
                deps.rate_service,
                household,
                item,
                goal_by_key,
                local_now.date(),
            )
            if kind in {"goal_target", "goal_contribution"} and item.goal_due_date is not None:
                goal.next_due_date = item.goal_due_date
            if kind == "goal_target":
                balance = await goal_balance(session, household.id, goal.id)
                remaining = max(
                    Decimal(goal.target_amount)
                    - balance
                    - (await purchase_payments(session, household)).get(goal.id, 0),
                    Decimal("0"),
                )
                lines.append(
                    f"• {goal.icon} {escape(goal.name)}: "
                    f"{format_money(balance)} / "
                    f"<b>{format_money(goal.target_amount)} ₸</b> · "
                    f"осталось {format_money(remaining)} ₸{goal_deadline(goal)}"
                )
                continue
            if item.amount is None or item.currency is None:
                raise ValueError("не хватает суммы или валюты")
            amount = Decimal(str(item.amount))
            currency = normalize_currency(item.currency)
            if interpretation.kind == "goal_contribution":
                posted = await post_goal_contribution(
                    session,
                    deps.rate_service,
                    household,
                    cycle,
                    goal.key,
                    amount,
                    currency,
                    local_now,
                    user_id,
                    source_event_key=source_event_key,
                    source_item_index=item_index,
                )
            else:
                posted = await post_goal_expense(
                    session,
                    deps.rate_service,
                    household,
                    cycle,
                    goal.key,
                    amount,
                    currency,
                    item.description or f"Расход из цели «{goal.name}»",
                    local_now,
                    user_id,
                    source_event_key=source_event_key,
                    source_item_index=item_index,
                )
            balance = await goal_balance(session, household.id, goal.id)
            target = Decimal(goal.target_amount)
            if target > 0:
                paid = (await purchase_payments(session, household)).get(goal.id, 0)
                remaining = max(target - balance - paid, Decimal("0"))
                progress = (
                    f"на цели {format_money(balance)} ₸ · оплачено {format_money(paid)} ₸ · цель "
                    f"{format_money(target)} ₸ · осталось "
                    f"{format_money(remaining)} ₸"
                )
            else:
                progress = f"накоплено {format_money(balance)} ₸ · напишите общую стоимость цели"
            lines.append(
                f"• {goal.icon} {escape(goal.name)}: "
                f"{format_money(posted.entry.original_amount)} "
                f"{posted.entry.original_currency} → "
                f"<b>{format_money(posted.entry.amount_kzt)} ₸</b> · "
                f"{progress}{goal_deadline(goal)}"
            )
        response = "\n".join(lines)
    else:
        raise ValueError("неизвестный тип финансовой операции")
    return response


@dataclass(frozen=True, slots=True)
class FinancialConversationContext:
    """Safe, human-readable references the model can use to select ledger records."""

    prompt: str | None
    entry_ids_by_ref: dict[str, str]
    pending_receipt: str | None = None


def custom_goal_key(name: str) -> str:
    normalized = " ".join(name.casefold().split())
    return f"custom_{sha256(normalized.encode()).hexdigest()[:16]}"


def goal_deadline(goal: SavingsGoal) -> str:
    return f" · срок {goal.next_due_date:%d.%m.%Y}" if goal.next_due_date else ""


async def resolve_savings_goal(
    session: AsyncSession,
    rate_service: RateService,
    household: Household,
    item: InterpretedExpenseItem,
    goal_by_key: dict[str, SavingsGoal],
    on_date: date,
) -> SavingsGoal:
    candidate = find_existing_savings_goal(item, goal_by_key)
    goal = None
    if candidate is not None:
        goal = await session.scalar(
            select(SavingsGoal).where(
                SavingsGoal.id == candidate.id,
                SavingsGoal.household_id == household.id,
                SavingsGoal.active.is_(True),
            )
        )
    requested_name = (item.goal_name or "").strip()
    if goal is None:
        requested_name = requested_name or (item.goal_key or "").strip()
        if not requested_name:
            raise ValueError("не понял название цели накопления")
        key = custom_goal_key(requested_name)
        goal = await session.scalar(
            select(SavingsGoal).where(
                SavingsGoal.household_id == household.id,
                SavingsGoal.key == key,
            )
        )
        if goal is None:
            goal = SavingsGoal(
                household_id=household.id,
                key=key,
                name=requested_name[:160],
                icon="🎯",
                goal_type="goal",
                target_amount=Decimal("0"),
                monthly_target=Decimal("0"),
                currency="KZT",
            )
            session.add(goal)
            await session.flush()
        else:
            goal.active = True
        goal_by_key[goal.key] = goal

    if item.target_amount is not None:
        await update_goal_target(session, rate_service, goal, item, on_date)
    return goal


def find_existing_savings_goal(
    item: InterpretedExpenseItem,
    goal_by_key: dict[str, SavingsGoal],
) -> SavingsGoal | None:
    goal = goal_by_key.get(item.goal_key or "")
    requested_name = (item.goal_name or "").strip()
    if goal is not None or not requested_name:
        return goal
    normalized_name = " ".join(requested_name.casefold().split())
    return next(
        (
            existing
            for existing in goal_by_key.values()
            if " ".join(existing.name.casefold().split()) == normalized_name
        ),
        None,
    )


async def load_existing_savings_goal(
    session: AsyncSession,
    household: Household,
    item: InterpretedExpenseItem,
    goal_by_key: dict[str, SavingsGoal],
) -> SavingsGoal:
    candidate = find_existing_savings_goal(item, goal_by_key)
    if candidate is None:
        requested = (item.goal_name or item.goal_key or "").strip()
        suffix = f" «{requested}»" if requested else ""
        raise ValueError(
            f"не нашёл существующую цель{suffix}; назовите её так, как она указана "
            "в разделе «Накопления»"
        )
    goal = await session.scalar(
        select(SavingsGoal).where(
            SavingsGoal.id == candidate.id,
            SavingsGoal.household_id == household.id,
            SavingsGoal.active.is_(True),
        )
    )
    if goal is None:
        raise ValueError("существующая цель больше недоступна")
    return goal


async def update_goal_target(
    session: AsyncSession,
    rate_service: RateService,
    goal: SavingsGoal,
    item: InterpretedExpenseItem,
    on_date: date,
) -> None:
    if item.target_amount is None:
        return
    target_currency = normalize_currency(item.target_currency or "KZT")
    target_quote = await rate_service.get_quote(session, target_currency, on_date)
    goal.target_amount = target_quote.to_kzt(Decimal(str(item.target_amount)))
    goal.currency = "KZT"


async def recent_financial_context(
    session: AsyncSession,
    household_id: str,
) -> FinancialConversationContext:
    entries = (
        await session.execute(
            select(LedgerEntry, BankTransfer)
            .outerjoin(
                BankTransfer,
                (BankTransfer.entry_id == LedgerEntry.id)
                & (BankTransfer.household_id == household_id),
            )
            .where(
                LedgerEntry.household_id == household_id,
                LedgerEntry.entry_type.in_(("expense", "income")),
                LedgerEntry.status == "posted",
                (LedgerEntry.original_amount > 0) | BankTransfer.id.is_not(None),
            )
            .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc())
            .limit(40)
        )
    ).all()
    if not entries:
        return FinancialConversationContext(prompt=None, entry_ids_by_ref={})

    categories = (
        await session.scalars(select(Category).where(Category.household_id == household_id))
    ).all()
    category_keys = {category.id: category.key for category in categories}
    receipt_ids = {entry.receipt_id for entry, _ in entries if entry.receipt_id}
    receipts = (
        (
            await session.scalars(
                select(Receipt)
                .where(Receipt.id.in_(receipt_ids))
                .options(selectinload(Receipt.items))
            )
        ).all()
        if receipt_ids
        else []
    )
    receipts_by_id = {receipt.id: receipt for receipt in receipts}

    lines: list[str] = []
    entry_ids_by_ref: dict[str, str] = {}
    seen_receipts: set[str] = set()
    for entry, transfer in entries:
        if len(lines) >= 24:
            break
        if entry.receipt_id and entry.receipt_id in seen_receipts:
            continue
        ref = f"T{len(lines) + 1}"
        entry_ids_by_ref[ref] = entry.id
        if transfer:
            lines.append(
                f"{ref} | transfer | {entry.description} | "
                f"debited={format_money(transfer.debited)} {transfer.source_currency} | "
                f"received={format_money(transfer.received)} {transfer.destination_currency} | "
                f"expense={format_money(entry.amount_kzt)} KZT | at={entry.occurred_at.isoformat()}"
            )
            continue
        if not entry.receipt_id:
            category = category_keys.get(entry.category_id, "none")
            lines.append(
                f"{ref} | {entry.entry_type} | {entry.description} | "
                f"{format_money(entry.original_amount)} {entry.original_currency} | "
                f"category={category} | at={entry.occurred_at.isoformat()}"
            )
            continue

        seen_receipts.add(entry.receipt_id)
        receipt = receipts_by_id.get(entry.receipt_id)
        if receipt is None:
            lines.append(
                f"{ref} | expense receipt | {entry.description} | "
                f"{format_money(entry.original_amount)} {entry.original_currency} | "
                f"category={category_keys.get(entry.category_id, 'unknown')} | "
                f"at={entry.occurred_at.isoformat()}"
            )
            continue
        items = sorted(receipt.items, key=lambda item: item.created_at)
        item_context = "; ".join(
            f"{index}. {item.display_name} "
            f"{format_money(item.display_line_total)} "
            f"category={category_keys.get(item.category_id, 'unknown')}"
            for index, item in enumerate(items[:30], 1)
        )
        lines.append(
            f"{ref} | expense receipt | merchant={receipt.merchant or 'unknown'} | "
            f"total={format_money(receipt.original_total or entry.original_amount)} "
            f"{receipt.original_currency or entry.original_currency} | "
            f"items=[{item_context}] | at={entry.occurred_at.isoformat()}"
        )
    return FinancialConversationContext(
        prompt="\n".join(lines),
        entry_ids_by_ref=entry_ids_by_ref,
    )


async def build_expense_response(
    session: AsyncSession,
    cycle_id: str,
    posted_items: list[tuple[PostedEntry, Category]],
) -> str:
    lines = ["✅ <b>Расход записан</b>"]
    for posted, category in posted_items:
        entry = posted.entry
        rate = posted.source_rate.rate_kzt / posted.source_rate.nominal
        lines.append(
            f"• {escape(entry.description)}: {format_money(entry.original_amount)} "
            f"{entry.original_currency} → <b>{format_money(entry.amount_kzt)} ₸</b>"
        )
        if entry.original_currency != "KZT":
            lines.append(f"  Курс: 1 {entry.original_currency} = {format_money(rate)} ₸")
        lines.append(f"  {category.icon} {escape(category.name)}")
    lines.append(await budget_line(session, cycle_id))
    lines.append("Если что-то неверно, напишите или скажите: <i>«нет, это было молоко»</i>.")
    return "\n".join(lines)


def correction_has_changes(interpretation: ExpenseInterpretation) -> bool:
    if interpretation.merchant or interpretation.receipt_total or interpretation.receipt_currency:
        return True
    return any(
        item.description or item.amount is not None or item.currency or item.category_key
        for item in interpretation.items
    )


def resolve_corrected_receipt_item(
    items: list[ReceiptItem],
    correction: InterpretedExpenseItem,
) -> tuple[int, ReceiptItem]:
    if correction.target_item_number is not None:
        index = correction.target_item_number - 1
        if not 0 <= index < len(items):
            raise ValueError("Неверный номер позиции чека")
        return index + 1, items[index]
    if correction.target_item_name:
        target_name = " ".join(
            re.sub(r"[^\w]+", " ", correction.target_item_name.casefold()).split()
        )
        matches: list[tuple[int, ReceiptItem]] = []
        for index, item in enumerate(items, 1):
            names = (item.display_name, item.raw_name)
            normalized_names = [
                " ".join(re.sub(r"[^\w]+", " ", name.casefold()).split()) for name in names
            ]
            if any(
                target_name == name or target_name in name or name in target_name
                for name in normalized_names
                if name
            ):
                matches.append((index, item))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError("Название подходит к нескольким позициям; укажите номер")
        raise ValueError("Не нашёл такую позицию в последнем чеке; укажите её номер")
    if len(items) == 1:
        return 1, items[0]
    raise ValueError(
        "В чеке несколько позиций. Укажите номер или название, например: «позиция 2 — молоко»"
    )


def reallocate_receipt_total(items: list[ReceiptItem], new_total: Decimal) -> None:
    current_total = sum((Decimal(item.line_total) for item in items), Decimal("0"))
    if new_total <= 0 or current_total <= 0:
        raise ValueError("Итог чека и сумма позиций должны быть положительными")
    allocations = [quantize(new_total * Decimal(item.line_total) / current_total) for item in items]
    residual = quantize(new_total) - sum(allocations, Decimal("0"))
    if residual:
        largest_index = max(range(len(items)), key=lambda index: Decimal(items[index].line_total))
        allocations[largest_index] = quantize(allocations[largest_index] + residual)
    for item, allocation in zip(items, allocations, strict=True):
        item.line_total = allocation


async def correct(
    session, deps, household, user_id, interpretation, source_event_key, last_entry, category_by_key
):
    if not correction_has_changes(interpretation):
        return escape(interpretation.assistant_reply or "Уточните, что именно изменить.")
    correction = interpretation.items[0] if interpretation.items else None
    receipt = await session.get(Receipt, last_entry.receipt_id) if last_entry.receipt_id else None
    if receipt:
        await ensure_receipt_adjustable(session, household.id, receipt.id)
        locked_receipt = await session.scalar(
            select(Receipt)
            .where(
                Receipt.id == receipt.id,
                Receipt.household_id == household.id,
                Receipt.status == "posted",
            )
            .options(selectinload(Receipt.items))
            .with_for_update()
        )
        if locked_receipt is None:
            raise ValueError("Чек уже изменён или удалён")
        items = sorted(locked_receipt.items, key=lambda item: item.created_at)
        if not items:
            raise ValueError("В чеке нет позиций")
        before_data = {
            "merchant": locked_receipt.merchant,
            "total": str(locked_receipt.original_total),
            "currency": locked_receipt.original_currency,
            "items": [
                {
                    "id": item.id,
                    "name": item.display_name,
                    "line_total": str(item.line_total),
                    "category_id": item.category_id,
                }
                for item in items
            ],
        }
        changes: list[str] = []
        old_merchant = locked_receipt.merchant
        if interpretation.merchant:
            new_merchant = interpretation.merchant.strip()[:200]
            if new_merchant and new_merchant != old_merchant:
                locked_receipt.merchant = new_merchant
                changes.append(
                    f"магазин: <b>{escape(old_merchant or 'не указан')}</b> → "
                    f"<b>{escape(new_merchant)}</b>"
                )

        target_number: int | None = None
        target: ReceiptItem | None = None
        whole_receipt_category = bool(
            correction
            and correction.category_key
            and interpretation.correction_scope != "receipt_item"
            and correction.target_item_number is None
            and not correction.target_item_name
        )
        if whole_receipt_category and correction is not None:
            corrected_category = category_by_key.get(correction.category_key or "")
            if corrected_category is None:
                raise ValueError("Категория не найдена")
            for item in items:
                item.category_id = corrected_category.id
                item.subcategory_id = None
            changes.append(
                f"весь чек перенесён в {corrected_category.icon} {escape(corrected_category.name)}"
            )
        if correction is not None and any(
            (
                correction.description,
                correction.amount is not None,
                correction.currency,
                correction.category_key and not whole_receipt_category,
            )
        ):
            target_number, target = resolve_corrected_receipt_item(items, correction)
            if correction.description:
                target.display_name_ru = correction.description[:500]
            if correction.amount is not None:
                corrected_amount = quantize(Decimal(str(correction.amount)))
                target.printed_line_total = corrected_amount
                target.line_total = corrected_amount
            if correction.currency and len(items) > 1:
                raise ValueError("Валюту отдельной позиции нельзя менять внутри общего чека")
            if correction.category_key:
                corrected_category = category_by_key.get(correction.category_key)
                if corrected_category is None:
                    raise ValueError("Категория не найдена")
                target.category_id = corrected_category.id
                target.subcategory_id = None

        if interpretation.receipt_total is not None:
            corrected_total = quantize(Decimal(str(interpretation.receipt_total)))
            reallocate_receipt_total(items, corrected_total)
            corrected_currency = normalize_currency(
                interpretation.receipt_currency or locked_receipt.original_currency or "KZT"
            )
            changes.append(
                f"итог чека: <b>{format_money(corrected_total)} {corrected_currency}</b>"
            )

        currency = normalize_currency(
            interpretation.receipt_currency
            or (correction.currency if correction else None)
            or locked_receipt.original_currency
            or "KZT"
        )
        occurred_at = locked_receipt.purchased_at or locked_receipt.created_at
        local_date = occurred_at.astimezone(deps.settings.timezone).date()
        source_rate = await deps.rate_service.get_quote(session, currency, local_date)
        for item in items:
            item_category = await session.get(Category, item.category_id)
            if item_category is None:
                raise ValueError("Категория позиции не найдена")
            item.amount_kzt = source_rate.to_kzt(Decimal(item.line_total))
            envelope_rate = await deps.rate_service.get_quote(
                session, item_category.envelope_currency, local_date
            )
            item.envelope_amount = envelope_rate.from_kzt(item.amount_kzt)
            item.envelope_currency = item_category.envelope_currency

        locked_receipt.original_currency = currency
        locked_receipt.original_total = quantize(
            sum((Decimal(item.line_total) for item in items), Decimal("0"))
        )
        locked_receipt.total_kzt = source_rate.to_kzt(locked_receipt.original_total)
        locked_receipt.exchange_rate_id = source_rate.rate_id
        if locked_receipt.extraction:
            stored_extraction = dict(locked_receipt.extraction)
            stored_extraction.update(
                {
                    "merchant": locked_receipt.merchant,
                    "currency": currency,
                    "total": str(locked_receipt.original_total),
                }
            )
            locked_receipt.extraction = stored_extraction
        await rebuild_receipt_ledger(
            session,
            household,
            locked_receipt,
            user_id,
            source_event_key=source_event_key,
        )
        session.add(
            AuditLog(
                household_id=household.id,
                actor_user_id=user_id,
                action="receipt_natural_correction",
                entity_type="receipt",
                entity_id=locked_receipt.id,
                before_data=before_data,
                after_data={
                    "merchant": locked_receipt.merchant,
                    "total": str(locked_receipt.original_total),
                    "currency": locked_receipt.original_currency,
                    "items": [
                        {
                            "id": item.id,
                            "name": item.display_name,
                            "line_total": str(item.line_total),
                            "category_id": item.category_id,
                        }
                        for item in items
                    ],
                },
            )
        )
        if target is not None and target_number is not None:
            corrected_category = await session.get(Category, target.category_id)
            changes.append(
                f"позиция {target_number}: <b>{escape(target.display_name)}</b> — "
                f"{format_money(target.display_line_total)} {currency} → "
                f"{corrected_category.icon if corrected_category else ''} "
                f"{escape(corrected_category.name) if corrected_category else 'категория'}"
            )
        response = "✅ <b>Исправил чек</b>"
        if changes:
            response += "\n" + "\n".join(f"• {change}" for change in changes)
        response += (
            f"\nНовый итог: <b>{format_money(locked_receipt.original_total)} "
            f"{currency}</b> · {format_money(locked_receipt.total_kzt)} ₸. "
            "Расходы и остатки в базе пересчитаны."
        )
        await session.flush()
        response += "\n" + await budget_line(session, locked_receipt.cycle_id)
    else:
        if last_entry is None or correction is None:
            raise ValueError("Финансовая операция не найдена")
        locked_entry = await session.scalar(
            select(LedgerEntry).where(LedgerEntry.id == last_entry.id).with_for_update()
        )
        if locked_entry is None or locked_entry.status != "posted":
            raise LedgerError("Операция уже изменена или удалена.")
        if locked_entry.original_amount <= 0 or await refunded_amounts(
            session, household.id, [locked_entry.id]
        ):
            raise LedgerError("Покупку с возвратом изменить нельзя.")
        cycle = await session.get_one(BudgetCycle, locked_entry.cycle_id)
        locked_entry.status = "reversed"
        corrected_amount = (
            Decimal(str(correction.amount))
            if correction.amount is not None
            else Decimal(locked_entry.original_amount)
        )
        corrected_currency = normalize_currency(
            correction.currency or locked_entry.original_currency
        )
        corrected_description = correction.description or locked_entry.description
        if locked_entry.entry_type == "income":
            if correction.category_key:
                raise ValueError("У дохода нет расходной категории")
            new_posted = await post_income(
                session,
                deps.rate_service,
                household,
                cycle,
                corrected_amount,
                corrected_currency,
                corrected_description,
                locked_entry.occurred_at.astimezone(deps.settings.timezone),
                user_id,
                source_event_key=source_event_key,
                source_item_index=0,
            )
            action = "ledger_income_natural_correction"
        else:
            category = (
                category_by_key.get(correction.category_key)
                if correction.category_key
                else await session.get(Category, locked_entry.category_id)
            )
            if category is None:
                raise ValueError("Категория не найдена")
            new_posted = await post_expense(
                session,
                deps.rate_service,
                household,
                cycle,
                category,
                corrected_amount,
                corrected_currency,
                corrected_description,
                locked_entry.occurred_at.astimezone(deps.settings.timezone),
                user_id,
                source_event_key=source_event_key,
                source_item_index=0,
            )
            action = "ledger_expense_natural_correction"
        new_posted.entry.reversal_of_id = locked_entry.id
        session.add(
            AuditLog(
                household_id=household.id,
                actor_user_id=user_id,
                action=action,
                entity_type="ledger_entry",
                entity_id=new_posted.entry.id,
                before_data={
                    "entry_id": locked_entry.id,
                    "description": locked_entry.description,
                    "amount": str(locked_entry.original_amount),
                    "currency": locked_entry.original_currency,
                    "category_id": locked_entry.category_id,
                },
                after_data={
                    "description": new_posted.entry.description,
                    "amount": str(new_posted.entry.original_amount),
                    "currency": new_posted.entry.original_currency,
                    "category_id": new_posted.entry.category_id,
                },
            )
        )
        if locked_entry.entry_type == "income":
            response = (
                "✅ <b>Исправил доход</b>\n"
                f"• {escape(new_posted.entry.description)}: "
                f"{format_money(new_posted.entry.original_amount)} "
                f"{new_posted.entry.original_currency} → "
                f"<b>{format_money(new_posted.entry.amount_kzt)} ₸</b>\n"
                "Старая запись отменена, новая сохранена в базе."
            )
        else:
            response = await build_expense_response(session, cycle.id, [(new_posted, category)])
    return response


async def rebuild_receipt_ledger(
    session: AsyncSession,
    household: Household,
    receipt: Receipt,
    user_id: int,
    *,
    source_event_key: str | None = None,
) -> None:
    await session.execute(
        update(LedgerEntry)
        .where(LedgerEntry.receipt_id == receipt.id, LedgerEntry.status == "posted")
        .values(status="reversed")
    )
    grouped: dict[str, list[ReceiptItem]] = defaultdict(list)
    for item in receipt.items:
        if item.category_id:
            grouped[item.category_id].append(item)
    categories = (
        await session.scalars(select(Category).where(Category.id.in_(grouped.keys())))
    ).all()
    category_by_id = {category.id: category for category in categories}
    for source_item_index, (category_id, items) in enumerate(grouped.items()):
        category = category_by_id[category_id]
        session.add(
            LedgerEntry(
                household_id=household.id,
                cycle_id=receipt.cycle_id,
                category_id=category_id,
                receipt_id=receipt.id,
                entry_type="expense",
                description=f"{receipt.merchant or 'Чек'} · исправлено",
                original_amount=quantize(sum((Decimal(i.line_total) for i in items), Decimal(0))),
                original_currency=receipt.original_currency or "KZT",
                amount_kzt=quantize(sum((Decimal(i.amount_kzt or 0) for i in items), Decimal(0))),
                envelope_amount=quantize(
                    sum((Decimal(i.envelope_amount or 0) for i in items), Decimal(0))
                ),
                envelope_currency=category.envelope_currency,
                exchange_rate_id=receipt.exchange_rate_id,
                occurred_at=receipt.purchased_at or receipt.created_at,
                created_by_user_id=user_id,
                source_event_key=source_event_key,
                source_item_index=source_item_index if source_event_key else None,
            )
        )
