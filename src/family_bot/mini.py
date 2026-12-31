"""Telegram Mini App. No household or actor identifiers are accepted from the client."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from starlette.datastructures import UploadFile

from family_bot.models import (
    BankTransfer,
    BudgetCycle,
    Category,
    ConversationTurn,
    Household,
    LedgerEntry,
    Member,
    MiniSession,
    Receipt,
    ReceiptImage,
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
    savings_progress,
    set_budget,
    totals,
)
from family_bot.services.receipt_images import ReceiptImageError, normalize_receipt_image
from family_bot.services.receipts import receipt_details
from family_bot.services.transfers import TransferInput, actual_rate, quote_transfer, save_transfer

router = APIRouter(prefix="/api/mini")
logger = logging.getLogger(__name__)
MAX_AUDIO = 8 * 1024 * 1024
MAX_PHOTO = 16 * 1024 * 1024


SESSION_HEADER = "X-Mini-Session"
SESSION_LIFETIME = timedelta(hours=24)
EXPIRED = "Срок входа истёк. Закройте мини-приложение и откройте бюджет снова в Telegram."


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def _join_group(request: Request, actor: int) -> bool:
    """Accept only Telegram's confirmation for the configured group, never a launch URL."""
    deps = request.app.state.deps
    chat_id = deps.settings.telegram_allowed_chat_id
    bot = getattr(getattr(request.app.state, "runtime", None), "bot", None)
    if not bot or not chat_id or chat_id >= 0:
        return False
    try:
        async with asyncio.timeout(5):
            result = await bot.get_chat_member(chat_id, actor)
        if result.user.id != actor or result.status not in {"creator", "administrator", "member"}:
            return False
    except Exception as exc:
        logger.warning("Group membership lookup unavailable (%s)", type(exc).__name__)
        return False
    async with deps.session_factory.begin() as session:
        household = await session.scalar(
            select(Household).filter_by(active=True, telegram_chat_id=chat_id).with_for_update()
        )
        if not household:
            return False
        member = await session.scalar(
            select(Member).filter_by(household_id=household.id, telegram_user_id=actor)
        )
        if member is not None:
            return member.active
        session.add(Member(household_id=household.id, telegram_user_id=actor, role="member"))
        return True


async def principal(request: Request, response: Response) -> tuple[Household, int, bool]:
    deps = request.app.state.deps
    settings = deps.settings
    data = request.headers.get("X-Telegram-Init-Data", "")
    try:
        if not data or not settings.bot_token:
            raise ValueError
        auth = safe_parse_webapp_init_data(settings.bot_token, data)
        now = datetime.now(UTC)
        age = (now - auth.auth_date).total_seconds()
        if not auth.user or auth.user.is_bot or age < -30:
            raise ValueError
    except (ValueError, TypeError, KeyError, UnicodeError, AttributeError):
        raise HTTPException(401, "Откройте бюджет заново из меню бота в Telegram.") from None
    actor = auth.user.id
    launch = _digest(data)
    token = request.headers.get(SESSION_HEADER, "")
    opening = request.url.path == "/api/mini/state"
    query = (
        select(Household, Member)
        .join(Member)
        .where(
            Household.active.is_(True), Member.active.is_(True), Member.telegram_user_id == actor
        )
    )
    if settings.telegram_allowed_chat_id is not None:
        query = query.where(Household.telegram_chat_id == settings.telegram_allowed_chat_id)
    async with deps.session_factory.begin() as session:
        member_id = None
        if token:
            member_id = await session.scalar(
                select(MiniSession.member_id)
                .filter_by(token_digest=_digest(token), launch_digest=launch)
                .where(MiniSession.expires_at > now)
            )
        if age > 3600 and not member_id:
            raise HTTPException(401, EXPIRED)
        if member_id:
            query = query.where(Member.id == member_id)
        rows = (await session.execute(query.limit(2))).all()
    if not rows and opening and not member_id and await _join_group(request, actor):
        async with deps.session_factory() as session:
            rows = (await session.execute(query.limit(2))).all()
    if len(rows) != 1:
        raise HTTPException(
            403, "Нет доступа к бюджету. Напишите «Бюджет» в семейной группе и откройте его снова."
        )
    household, member = rows[0]
    if opening and not member_id:
        # Issue only for fresh signed launch data. Repeated reads never extend expiry.
        token = secrets.token_urlsafe(32)
        async with deps.session_factory.begin() as session:
            await session.execute(delete(MiniSession).where(MiniSession.expires_at <= now))
            session.add(
                MiniSession(
                    token_digest=_digest(token),
                    launch_digest=launch,
                    member_id=member.id,
                    expires_at=now + SESSION_LIFETIME,
                )
            )
            session.add(member)
            member.display_name = auth.user.first_name.strip()[:120] or member.display_name
        response.headers[SESSION_HEADER] = token
    return household, actor, member.role == "owner"


Identity = Annotated[tuple[Household, int, bool], Depends(principal)]


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    action: Literal[
        "message",
        "refund",
        "edit",
        "goal",
        "contribute",
        "spend_goal",
        "budget",
        "plan",
        "transfer",
    ]
    text: str | None = Field(None, min_length=1, max_length=4000)
    amount: Amount | None = None
    id: str | None = Field(None, max_length=36)
    category: str | None = Field(None, max_length=64)
    due: date | None = None
    plan: AnnualPlan | None = None
    transfer: TransferInput | None = None
    version_id: str | None = Field(None, min_length=1, max_length=36)


async def entries(session, household, cycle, *, actor=None, q="", kind="", offset=0, size=50):
    entry = LedgerEntry
    query = (
        select(entry, Category.name, BankTransfer)
        .outerjoin(Category, Category.id == entry.category_id)
        .outerjoin(
            BankTransfer,
            (BankTransfer.entry_id == entry.id) & (BankTransfer.household_id == household.id),
        )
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
    refunds = await refunded_amounts(session, household.id, [row.id for row, _, _ in rows])
    authors = dict(
        (
            await session.execute(
                select(Member.telegram_user_id, Member.display_name).filter_by(
                    household_id=household.id
                )
            )
        ).all()
    )
    ids = {row.receipt_id for row, _, _ in rows[:size] if row.receipt_id}
    details = {}
    if ids:
        names = dict(
            (
                await session.execute(
                    select(Category.id, Category.name).where(Category.household_id == household.id)
                )
            ).all()
        )
        receipts = await session.scalars(
            select(Receipt)
            .where(Receipt.household_id == household.id, Receipt.id.in_(ids))
            .options(selectinload(Receipt.items))
        )
        details = {r.id: plain(receipt_details(r, names)) for r in receipts if r.items}
    result = []
    for row, category, transfer in rows[:size]:
        kind = "saving" if row.entry_type == "goal_contribution" else row.entry_type
        if row.original_amount < 0 and kind == "expense":
            kind = "refund"
        when = row.occurred_at
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        current = bool(cycle and cycle.status == "open" and cycle.id == row.cycle_id)
        metadata = {}
        if transfer:
            metadata["transfer"] = dict(
                **TransferInput.model_validate(transfer, from_attributes=True).model_dump(),
                id=transfer.id,
                entry_id=transfer.entry_id,
                editable=current and row.id not in refunds,
                loss_kzt=transfer.loss_kzt,
                fee_kzt=transfer.fee_kzt,
                reference_rate=transfer.reference_rate,
                actual_rate=actual_rate(transfer),
            )
        if row.receipt_id in details:
            metadata["receipt_text"] = details[row.receipt_id]
        result.append(
            dict(
                **metadata,
                id=row.id,
                author=(
                    "Вы"
                    if actor and row.created_by_user_id == actor
                    else authors.get(row.created_by_user_id) or "Участник семьи"
                ),
                title=row.description,
                kind=kind,
                category=category,
                date=when.astimezone(ZoneInfo(household.timezone)).date(),
                amount=abs(row.original_amount),
                currency=row.original_currency,
                kzt=abs(row.amount_kzt),
                refundable=row.original_amount - refunds.get(row.id, 0)
                if kind == "expense" and not transfer
                else 0,
                editable=bool(
                    current
                    and not transfer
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
    family, actor, _ = user
    async with request.app.state.deps.session_factory() as session:
        cycle = await session.scalar(
            select(BudgetCycle).where(
                BudgetCycle.household_id == family.id, BudgetCycle.status == "open"
            )
        )
        return await entries(session, family, cycle, actor=actor, q=q, kind=kind, offset=offset)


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
        members = list(
            await session.scalars(
                select(Member)
                .filter_by(household_id=family.id, active=True)
                .order_by(Member.created_at, Member.id)
            )
        )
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
            family_name=family.name,
            member_count=len(members),
            members=[
                dict(name=m.display_name or "Участник семьи", me=m.telegram_user_id == actor)
                for m in members
            ],
            **savings_progress(family, cycle, current),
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
            entries=(await entries(session, family, cycle, size=10, actor=actor))["entries"],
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
    if op == "transfer":
        if not command.transfer or command.id == "":
            raise LedgerError("Укажите суммы и валюты перевода.")
        if command.id and not command.version_id:
            raise LedgerError("Обновите историю и откройте перевод заново.")
        answer = await save_transfer(
            session,
            deps.rate_service,
            family,
            cycle,
            actor,
            command.transfer,
            command.id,
            version_id=command.version_id,
        )
        return answer + "\n" + await budget_line(session, cycle.id)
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


@router.post("/transfer/quote")
async def preview_transfer(
    request: Request, user: Identity, data: TransferInput, id: UUID | None = None
):
    family, _, _ = user
    deps = request.app.state.deps
    zone = ZoneInfo(family.timezone)
    day = datetime.now(zone).date()
    try:
        # A successful preview may cache an official quote, never post a ledger entry.
        async with deps.session_factory() as session, session.begin():
            if id is not None:
                occurred = await session.scalar(
                    select(LedgerEntry.occurred_at)
                    .join(BankTransfer, BankTransfer.entry_id == LedgerEntry.id)
                    .where(
                        BankTransfer.household_id == family.id,
                        BankTransfer.id == str(id),
                        LedgerEntry.status == "posted",
                        LedgerEntry.household_id == family.id,
                    )
                )
                if occurred is None:
                    raise HTTPException(404, "Перевод не найден.")
                if occurred.tzinfo is None:
                    occurred = occurred.replace(tzinfo=UTC)
                day = occurred.astimezone(zone).date()
            return await quote_transfer(session, deps.rate_service, data, day)
    except (LedgerError, CurrencyError) as exc:
        raise HTTPException(422, str(exc)) from None


async def _receipt_result(session, receipt: Receipt) -> dict:
    turn = await session.get(ConversationTurn, f"receipt:{receipt.id}")
    if receipt.status in {"posted", "translated", "atm_pending", "atm_recorded"}:
        status = "posted" if receipt.status == "atm_recorded" else receipt.status
        answer = plain(turn.answer) if turn else "Чек уже обработан."
    elif receipt.status in {"received", "analyzing", "retrying"}:
        status = "processing"
        answer = (
            "Распознаём и переводим позиции…"
            if receipt.status == "analyzing"
            else "Фото принято. Готовим к распознаванию…"
        )
    else:
        status = "failed"
        answer = (
            plain(turn.answer)
            if turn and receipt.status == "mini_failed"
            else "Чек не учтён. Проверьте историю операций."
        )
    return dict(receipt_id=receipt.id, status=status, answer=answer)


@router.get("/receipt/{receipt_id}")
async def receipt_status(request: Request, user: Identity, receipt_id: UUID):
    family, actor, _ = user
    async with request.app.state.deps.session_factory() as session:
        receipt = await session.scalar(
            select(Receipt).filter_by(
                id=str(receipt_id), household_id=family.id, created_by_user_id=actor
            )
        )
        if receipt is None or not receipt.mini_upload:
            raise HTTPException(404, "Чек не найден.")
        return await _receipt_result(session, receipt)


async def _read_photo(request: Request):
    try:
        if int(request.headers.get("content-length", "0")) > MAX_PHOTO + 32768:
            raise HTTPException(413, "Размер фотографии не должен превышать 16 МБ.")
        async with request.form(max_files=1, max_fields=3, max_part_size=4096) as form:
            upload = form.get("photo")
            if not isinstance(upload, UploadFile) or not upload.size:
                raise HTTPException(422, "Выберите фотографию чека.")
            if upload.size > MAX_PHOTO:
                raise HTTPException(413, "Размер фотографии не должен превышать 16 МБ.")
            rid = UUID(str(form.get("request_id")))
            caption = str(form.get("caption", "")).strip()
            translate = form.get("translate_only", "false")
            if len(caption) > 500 or translate not in ("true", "false") or "\0" in caption:
                raise HTTPException(422, "Проверьте режим и подпись к чеку (до 500 символов).")
            data = await upload.read(MAX_PHOTO + 1)
        normalized = await asyncio.to_thread(normalize_receipt_image, data)
        return rid, caption, translate == "true", hashlib.sha256(data).hexdigest(), normalized
    except ReceiptImageError as exc:
        raise HTTPException(422, str(exc)) from None
    except (ValueError, TypeError, OSError):
        raise HTTPException(422, "Не удалось прочитать фотографию чека.") from None


def _store_photo(path: Path, image: bytes) -> None:
    # Never use client filenames. A row is only published after the write completes.
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(image)


@router.post("/receipt")
async def upload_receipt(request: Request, user: Identity):
    family, actor, _ = user
    deps = request.app.state.deps
    rid, caption, translate, digest, (image, mime, suffix) = await _read_photo(request)
    receipt_uuid = uuid5(NAMESPACE_URL, f"mini:{family.id}:{actor}:photo:{rid}")
    receipt_id = str(receipt_uuid)
    meta = dict(caption=caption, translate_only=translate, sha256=digest)
    try:
        async with deps.session_factory() as session, session.begin():
            family = await session.scalar(
                select(Household).filter_by(id=family.id, active=True).with_for_update()
            )
            if not family or not family.telegram_chat_id:
                raise HTTPException(403, "Семейный бюджет недоступен.")
            replay = await session.get(Receipt, receipt_id)
            if replay is not None:
                if replay.mini_upload != meta:
                    raise HTTPException(409, "Для нового фото создайте новую отправку.")
                return await _receipt_result(session, replay)
            if not translate:
                candidates = await session.scalars(
                    select(Receipt)
                    .join(ReceiptImage)
                    .where(
                        Receipt.household_id == family.id,
                        ReceiptImage.sha256 == digest,
                        Receipt.status.in_(
                            ("posted", "atm_recorded", "received", "analyzing", "retrying")
                        ),
                    )
                )
                for existing in candidates:
                    if (existing.mini_upload or {}).get("translate_only"):
                        continue
                    if (
                        existing.status not in {"posted", "atm_recorded"}
                        and existing.mini_upload
                        and (existing.created_by_user_id == actor)
                    ):
                        return await _receipt_result(session, existing)
                    message = (
                        "Чек уже учтён. Повторно деньги не списаны."
                        if existing.status in {"posted", "atm_recorded"}
                        else "Это фото уже обрабатывается."
                    )
                    return dict(receipt_id=existing.id, status="duplicate", answer=message)
            now = datetime.now(ZoneInfo(family.timezone))
            cycle = await open_cycle(session, family, deps.settings, now)
            path = Path(deps.settings.receipt_storage_path) / receipt_id / ("1" + suffix)
            await asyncio.to_thread(_store_photo, path, image)
            # Telegram message IDs are positive. Use a separate negative namespace
            # to preserve the existing queue's unique chat/message constraint.
            receipt = Receipt(
                id=receipt_id,
                household_id=family.id,
                created_by_user_id=actor,
                telegram_chat_id=family.telegram_chat_id,
                cycle_id=cycle.id,
                telegram_message_id=-(receipt_uuid.int % (2**63 - 1) + 1),
                mini_upload=meta,
                status="received",
                confirmation_status="app",
                images=[
                    ReceiptImage(
                        telegram_file_id=f"mini:{receipt_id}",
                        telegram_file_unique_id=f"mini:{receipt_id}",
                        mime_type=mime,
                        storage_path=str(path),
                        sha256=digest,
                    )
                ],
            )
            session.add(receipt)
            await session.flush()
            return await _receipt_result(session, receipt)
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from None
    except OSError:
        raise HTTPException(503, "Фото не сохранено. Повторите отправку.") from None
    except IntegrityError:
        raise HTTPException(409, "Проверьте историю. Возможно, чек уже принят.") from None
