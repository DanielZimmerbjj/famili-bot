"""Telegram Mini App. No household or actor identifiers are accepted from the client."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from family_bot.models import (
    BudgetCycle,
    Category,
    ConversationTurn,
    Household,
    LedgerEntry,
    Member,
    SavingsGoal,
)
from family_bot.services.adjustments import edit, refund, refunded_amounts
from family_bot.services.conversation import (
    custom_goal_key,
    open_cycle,
    plain,
    process_message,
    turns,
)
from family_bot.services.cycles import get_current_cycle
from family_bot.services.ledger import (
    LedgerError,
    goal_balance,
    post_goal_contribution,
    post_goal_expense,
)
from family_bot.services.money import CurrencyError
from family_bot.services.plan import (
    Amount,
    AnnualPlan,
    budget_line,
    import_plan,
    money,
    purchase_payments,
    set_budget,
    totals,
)

router = APIRouter(prefix="/api/mini")
logger = logging.getLogger(__name__)
MAX_AUDIO = 8 * 1024 * 1024


async def principal(request: Request) -> tuple[Household, int, bool]:
    deps = request.app.state.deps
    settings = deps.settings
    data = request.headers.get("X-Telegram-Init-Data", "")
    try:
        if not data or not settings.bot_token:
            raise ValueError
        auth = safe_parse_webapp_init_data(settings.bot_token, data)
        age = (datetime.now(UTC) - auth.auth_date).total_seconds()
        if not auth.user or auth.user.is_bot or not -30 <= age <= 3600:
            raise ValueError
    except (ValueError, TypeError, KeyError, UnicodeError, AttributeError):
        raise HTTPException(401, "Откройте бюджет заново из меню бота в Telegram.") from None
    actor = auth.user.id
    query = (
        select(Household, Member.role)
        .join(Member)
        .where(
            Household.active.is_(True), Member.active.is_(True), Member.telegram_user_id == actor
        )
    )
    if settings.telegram_allowed_chat_id is not None:
        query = query.where(Household.telegram_chat_id == settings.telegram_allowed_chat_id)
    async with deps.session_factory() as session:
        rows = (await session.execute(query.limit(2))).all()
    if len(rows) != 1:
        raise HTTPException(
            403, "Нет доступа к семейному бюджету. Напишите боту в семейной группе."
        )
    household, role = rows[0]
    return household, actor, role == "owner"


Identity = Annotated[tuple[Household, int, bool], Depends(principal)]


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    action: Literal[
        "message", "refund", "edit", "goal", "contribute", "spend_goal", "budget", "plan"
    ]
    text: str | None = Field(None, min_length=1, max_length=4000)
    amount: Amount | None = None
    id: str | None = Field(None, max_length=36)
    category: str | None = Field(None, max_length=64)
    due: date | None = None
    plan: AnnualPlan | None = None


async def entries(session, household, cycle, *, q="", kind="", offset=0, size=50):
    entry = LedgerEntry
    query = (
        select(entry, Category.name)
        .outerjoin(Category, Category.id == entry.category_id)
        .where(entry.household_id == household.id, entry.status == "posted")
    )
    if kind == "refund":
        query = query.where(entry.entry_type == "expense", entry.original_amount < 0)
    elif kind == "expense":
        query = query.where(entry.entry_type == "expense", entry.original_amount > 0)
    elif kind:
        query = query.where(
            entry.entry_type == "goal_contribution"
            if kind == "saving"
            else entry.entry_type == kind
        )
    if q.strip():
        query = query.where(
            or_(
                entry.description.icontains(q.strip(), autoescape=True),
                Category.name.icontains(q.strip(), autoescape=True),
            )
        )
    rows = (
        await session.execute(
            query.order_by(entry.occurred_at.desc(), entry.created_at.desc(), entry.id.desc())
            .offset(offset)
            .limit(size + 1)
        )
    ).all()
    refunds = await refunded_amounts(session, household.id, [row.id for row, _ in rows])
    result = []
    for row, category in rows[:size]:
        kind = "saving" if row.entry_type == "goal_contribution" else row.entry_type
        if row.original_amount < 0 and kind == "expense":
            kind = "refund"
        when = row.occurred_at
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        result.append(
            dict(
                id=row.id,
                title=row.description,
                kind=kind,
                category=category,
                date=when.astimezone(ZoneInfo(household.timezone)).date(),
                amount=abs(row.original_amount),
                currency=row.original_currency,
                kzt=abs(row.amount_kzt),
                refundable=row.original_amount - refunds.get(row.id, 0) if kind == "expense" else 0,
                editable=bool(
                    cycle
                    and cycle.status == "open"
                    and cycle.id == row.cycle_id
                    and not row.receipt_id
                    and kind in {"expense", "income"}
                    and row.id not in refunds
                ),
            )
        )
    return {"entries": result, "more": len(rows) > size}


@router.get("/history")
async def history(
    request: Request,
    user: Identity,
    q: Annotated[str, Query(max_length=100)] = "",
    kind: Literal["", "refund", "expense", "saving", "goal_expense", "income"] = "",
    offset: Annotated[int, Query(ge=0)] = 0,
):
    family, _, _ = user
    async with request.app.state.deps.session_factory() as session:
        cycle = await session.scalar(
            select(BudgetCycle).where(
                BudgetCycle.household_id == family.id, BudgetCycle.status == "open"
            )
        )
        return await entries(session, family, cycle, q=q, kind=kind, offset=offset)


@router.get("/state")
async def state(request: Request, user: Identity):
    deps = request.app.state.deps
    family, actor, owner = user
    today = datetime.now(ZoneInfo(family.timezone)).date()
    async with deps.session_factory() as session, session.begin():
        family = await session.scalar(select(Household).filter_by(id=family.id).with_for_update())
        cycle = await get_current_cycle(
            session, family, today, deps.settings.financial_cycle_start_day
        )
        current = await totals(session, family.id, cycle.id)
        all_time = await totals(session, family.id)
        spent = current.get("expense", 0)
        budget = cycle.spending_limit_kzt
        categories = await session.scalars(
            select(Category)
            .filter_by(household_id=family.id, active=True)
            .order_by(Category.sort_order)
        )
        goals = await session.scalars(
            select(SavingsGoal)
            .filter_by(household_id=family.id, active=True)
            .order_by(SavingsGoal.next_due_date, SavingsGoal.name)
        )
        plan = family.spending_plan or {}
        paid = await purchase_payments(session, family)
        messages = []
        for item in await turns(session, family.id, actor):
            messages.extend(
                [
                    {"role": "user", "text": item.question},
                    {"role": "assistant", "text": plain(item.answer)},
                ]
            )
        return dict(
            owner=owner,
            today=today,
            start=cycle.start_date,
            end=cycle.end_date,
            status=cycle.status,
            budget=budget,
            next_budget=plan.get("next_budget"),
            spent=spent,
            remaining=budget - spent if budget else None,
            income=current.get("income", 0),
            saved=current.get("goal_contribution", 0),
            planned_income=cycle.expected_income_kzt if plan.get("income") else None,
            all_spent=all_time.get("expense", 0) + all_time.get("goal_expense", 0),
            entries=(await entries(session, family, cycle, size=10))["entries"],
            categories=[dict(key=c.key, name=c.name) for c in categories],
            goals=[
                dict(
                    id=g.id,
                    name=g.name,
                    currency=g.currency,
                    target=g.target_amount,
                    due=g.next_due_date,
                    group=plan.get("groups", {}).get(g.key, "other"),
                    paid=paid.get(g.id, 0),
                    saved=await goal_balance(session, family.id, g.id),
                )
                for g in goals
            ],
            messages=messages,
        )


async def change(session, deps, family, cycle, actor, owner, command, now, key):
    op = command.action
    value = command.amount
    if op == "plan":
        if not owner:
            raise HTTPException(403, "Только владелец может загрузить план.")
        if not command.plan:
            raise LedgerError("Выберите план.")
        await import_plan(session, family, cycle, command.plan, actor)
        return "План и цели обновлены. Операции и остатки накоплений сохранены."
    if op not in {"refund", "edit"} and value is None:
        raise LedgerError("Укажите сумму.")
    if op == "budget":
        set_budget(family, cycle, value)
        return "Бюджет обновлён. " + await budget_line(session, cycle.id)
    if op in {"refund", "edit"}:
        params = dict(actor_id=actor, entry_id=command.id, amount=value, event_key=key)
        if op == "edit":
            await edit(
                session, family, cycle, category_key=command.category, title=command.text, **params
            )
            answer = "Операция исправлена."
        else:
            credit = await refund(session, family, cycle, **params)
            answer = f"Возвращено {money(-credit.original_amount)} {credit.original_currency}."
        return answer + " " + await budget_line(session, cycle.id)
    goals = list(
        await session.scalars(select(SavingsGoal).filter_by(household_id=family.id, active=True))
    )
    goal = next((g for g in goals if g.id == command.id), None)
    if not goal and (command.id or op != "goal"):
        raise LedgerError("Цель не найдена.")
    if op == "goal":
        if not command.text or len(command.text) > 120:
            raise LedgerError("Укажите название цели до 120 знаков.")
        if any(g != goal and g.name.strip().casefold() == command.text.casefold() for g in goals):
            raise LedgerError("Такая цель уже есть.")
        if not goal:
            goal = SavingsGoal(household_id=family.id, key=custom_goal_key(command.text))
            session.add(goal)
        goal.name = command.text
        goal.target_amount = value
        goal.next_due_date = command.due
        return f"Цель «{goal.name}» сохранена. План {money(value)} ₸."
    params = dict(
        goal_key=goal.key,
        amount=value,
        currency="KZT",
        occurred_at=now,
        user_id=actor,
        source_event_key=key,
        source_item_index=0,
    )
    if op == "contribute":
        await post_goal_contribution(session, deps.rate_service, family, cycle, **params)
    else:
        await post_goal_expense(
            session,
            deps.rate_service,
            family,
            cycle,
            description=f"Покупка из цели «{goal.name}»",
            **params,
        )
    balance = await goal_balance(session, family.id, goal.id)
    return f"На цели «{goal.name}» теперь {money(balance)} ₸."


async def perform(deps, user, command):
    family, actor, owner = user
    key = f"mini:{family.id}:{actor}:{command.request_id}"
    if command.action == "message":
        if not command.text:
            raise LedgerError("Напишите сообщение.")
        return await process_message(deps, family, actor, command.text, key)
    now = datetime.now(ZoneInfo(family.timezone))
    async with deps.session_factory() as session, session.begin():
        family = await session.scalar(
            select(Household).filter_by(id=family.id, active=True).with_for_update()
        )
        if not family:
            raise HTTPException(403, "Бюджет недоступен.")
        replay = await session.get(ConversationTurn, key)
        if replay:
            return replay.answer
        cycle = await open_cycle(session, family, deps.settings, now)
        turn = ConversationTurn(
            event_key=key, household_id=family.id, actor_id=actor, question="", answer=""
        )
        session.add(turn)
        await session.flush()
        answer = await change(session, deps, family, cycle, actor, owner, command, now, key)
        turn.answer = answer
        return answer


@router.post("/action")
async def action(request: Request, user: Identity, command: Action):
    try:
        answer = await perform(request.app.state.deps, user, command)
        return {"answer": plain(answer)}
    except (LedgerError, CurrencyError) as exc:
        raise HTTPException(422, str(exc)) from None
    except IntegrityError:
        raise HTTPException(409, "Запись уже изменилась. Проверьте историю.") from None
    except ValidationError:
        raise HTTPException(
            502, "Не удалось разобрать ответ помощника. Повторите запрос."
        ) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Mini App action failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Помощник временно недоступен. Повторите запрос.") from None


@router.post("/voice")
async def voice(request: Request, user: Identity):
    try:
        if int(request.headers.get("content-length", "0")) > MAX_AUDIO + 32768:
            raise HTTPException(413, "Запись слишком большая.")
        async with request.form(max_files=1, max_fields=1, max_part_size=MAX_AUDIO) as form:
            audio = form.get("audio")
            request_id = UUID(str(form.get("request_id")))
            mime = getattr(audio, "content_type", "").split(";")[0].lower()
            ext = {
                "audio/ogg": "ogg",
                "audio/mp4": "m4a",
                "audio/webm": "webm",
                "audio/mpeg": "mp3",
                "audio/x-m4a": "m4a",
                "audio/wav": "wav",
            }.get(mime)
            if not ext or not getattr(audio, "size", 0) or audio.size > MAX_AUDIO:
                raise HTTPException(422, "Проверьте запись. Нужен непустой аудиофайл до 8 МБ.")
            payload = await audio.read(MAX_AUDIO + 1)
    except (ValueError, AttributeError):
        raise HTTPException(422, "Не удалось прочитать аудиофайл.") from None
    deps = request.app.state.deps
    key = f"mini:{user[0].id}:{user[1]}:{request_id}"
    async with deps.session_factory() as session:
        replay = await session.get(ConversationTurn, key)
        if replay:
            return {"answer": plain(replay.answer)}
    try:
        text = await deps.expense_interpreter.transcribe(
            payload, filename=f"voice.{ext}", mime_type=mime
        )
        command = Action(request_id=request_id, action="message", text=text)
    except Exception:
        raise HTTPException(
            502, "Не удалось разобрать запись. Повторите или напишите текстом."
        ) from None
    return await action(request, user, command)
