from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal, InvalidOperation
from html import escape
from io import BytesIO

from aiogram import F, Router
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    Message,
)
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from family_bot.config import Settings
from family_bot.models import (
    AuditLog,
    BudgetCycle,
    CategoryAlias,
    ExchangeRate,
    Household,
    LedgerEntry,
    Member,
    Receipt,
    SavingsGoal,
)
from family_bot.services.adjustments import ensure_receipt_adjustable
from family_bot.services.conversation import process_message, rebuild_receipt_ledger
from family_bot.services.cycles import (
    get_current_cycle,
    get_household_by_chat,
    seed_household,
)
from family_bot.services.expense_ai import (
    ExpenseInterpreter,
)
from family_bot.services.ledger import (
    cycle_close_breakdown,
    get_category,
    post_goal_contribution,
)
from family_bot.services.money import CurrencyError, normalize_currency
from family_bot.services.plan import totals
from family_bot.services.rates import RateService, RateUnavailableError
from family_bot.services.receipt_images import infer_document_image_mime
from family_bot.services.receipts import (
    ReceiptService,
    format_money,
    receipt_progress_text,
)
from family_bot.services.reports import build_chart, build_report, build_spending_answer
from family_bot.services.text_parser import match_category
from family_bot.telegram.keyboards import cycle_close_keyboard, main_menu_keyboard
from family_bot.telegram.launch import launch_keyboard, launch_text, response_keyboard

FIX_RE = re.compile(
    r"^/(?:fix|исправить)\s+(?P<receipt>[0-9a-f-]{36})\s+(?P<item>\d+)\s+(?P<category>.+)$",
    re.IGNORECASE,
)
RATE_RE = re.compile(
    r"^/(?:rate|курс)\s+(?P<currency>[A-Za-z]{3})\s+(?P<rate>\d+(?:[.,]\d+)?)"
    r"(?:\s+(?P<nominal>\d+(?:[.,]\d+)?))?$",
    re.IGNORECASE,
)


def simple_command_pattern(
    *commands: str,
    plain: tuple[str, ...] = (),
) -> re.Pattern[str]:
    """Match a Telegram command even when a user adds harmless punctuation."""

    slash_names = "|".join(re.escape(command) for command in commands)
    alternatives = [rf"/(?:{slash_names})(?:@\w+)?"]
    if plain:
        plain_names = "|".join(re.escape(command) for command in plain)
        alternatives.append(rf"(?:{plain_names})")
    return re.compile(
        rf"^(?:{'|'.join(alternatives)})\s*[.!?,;:…]*\s*$",
        re.IGNORECASE,
    )


IDS_COMMAND_RE = simple_command_pattern("ids", "айди")
SETUP_COMMAND_RE = simple_command_pattern("setup", "настроить")
JOIN_COMMAND_RE = simple_command_pattern("join", "войти")
BALANCE_COMMAND_RE = simple_command_pattern(
    "balance",
    "report",
    "остаток",
    "отчет",
    plain=("остаток", "отчет", "💰 Баланс"),
)
TODAY_COMMAND_RE = simple_command_pattern("today", "сегодня", plain=("сегодня", "🧾 Сегодня"))
INCOME_COMMAND_RE = simple_command_pattern("income", "доходы", plain=("доходы", "💵 Доходы"))
CHART_COMMAND_RE = simple_command_pattern("chart", "график", plain=("график", "📊 График"))
GOAL_COMMAND_RE = simple_command_pattern(
    "goal",
    "goals",
    "цель",
    plain=("цель", "накопления", "🎯 Накопления"),
)
HELP_COMMAND_RE = simple_command_pattern("start", "help", "помощь", plain=("помощь", "❓ Помощь"))
APP_COMMAND_RE = simple_command_pattern("app", plain=("бюджет", "открыть бюджет"))
CLOSE_COMMAND_RE = simple_command_pattern(
    "close",
    "rollover",
    "закрыть",
    plain=(
        "закрыть",
        "закрыть месяц",
        "🔒 Закрыть месяц",
        "закрой месяц",
        "завершить месяц",
        "заверши месяц",
        "месяц закончен",
        "месяц закончился",
        "все, месяц закончен",
        "всё, месяц закончен",
        "все месяц закончен",
        "всё месяц закончен",
    ),
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class TelegramDependencies:
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    rate_service: RateService
    receipt_service: ReceiptService
    expense_interpreter: ExpenseInterpreter


async def _message_keyboard(message: Message, settings: Settings):
    if not settings.webapp_url:
        return main_menu_keyboard()
    return await response_keyboard(message.bot, settings, private=message.chat.type == "private")


def build_router(deps: TelegramDependencies) -> Router:
    router = Router(name="family-budget")

    @router.message(F.left_chat_member)
    async def member_left(message: Message) -> None:
        # A link or an open WebView must not keep a former participant signed in.
        departed = message.left_chat_member
        if (
            not departed
            or departed.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id != deps.settings.telegram_allowed_chat_id
        ):
            return
        async with deps.session_factory.begin() as session:
            family = await session.scalar(
                select(Household).filter_by(telegram_chat_id=message.chat.id).with_for_update()
            )
            if family:
                await session.execute(
                    update(Member)
                    .filter_by(household_id=family.id, telegram_user_id=departed.id)
                    .values(active=False)
                )

    @router.message(F.text.regexp(IDS_COMMAND_RE))
    async def setup_ids(message: Message) -> None:
        if not deps.settings.setup_mode:
            return
        user_id = message.from_user.id if message.from_user else 0
        await message.answer(
            f"chat_id: <code>{message.chat.id}</code>\nuser_id: <code>{user_id}</code>\n"
            "После настройки выключите SETUP_MODE."
        )

    @router.message(F.text.regexp(SETUP_COMMAND_RE))
    async def setup_group(message: Message) -> None:
        if not deps.settings.setup_mode or message.from_user is None:
            return
        if message.chat.type not in {"group", "supergroup"}:
            await message.reply(
                "Добавьте бота в семейную группу и отправьте <code>/setup</code> там."
            )
            return
        owner_id = deps.settings.telegram_owner_user_id
        if owner_id is None or message.from_user.id != owner_id:
            await message.reply("Первичную настройку может запустить только владелец.")
            return
        if await authorize_message(message, deps, owner_only=True) is None:
            return
        await message.reply(
            "✅ <b>Семейная группа подключена.</b>\n"
            "Теперь любой участник группы может присылать чеки, голосовые или "
            "писать финансовые операции обычным текстом.",
            reply_markup=await _message_keyboard(message, deps.settings),
        )

    @router.message(F.text.regexp(JOIN_COMMAND_RE))
    async def join_household(message: Message) -> None:
        if not deps.settings.setup_mode or message.from_user is None:
            return
        if message.chat.type not in {"group", "supergroup"}:
            await message.reply("Напишите «Бюджет» в семейной группе.")
            return
        if await authorize_message(message, deps) is None:
            return
        await message.reply(
            "✅ Вы подключены к семейному бюджету.",
            reply_markup=await _message_keyboard(message, deps.settings),
        )

    @router.message(F.voice)
    async def voice_expense(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None or message.voice is None:
            return
        household, user_id = authorization
        if message.voice.duration > deps.settings.telegram_voice_max_seconds:
            await message.reply(
                f"Голосовое слишком длинное. Максимум — "
                f"{deps.settings.telegram_voice_max_seconds} секунд."
            )
            return
        progress = await message.reply(receipt_progress_text(15, "голосовое принял, загружаю"))
        try:
            stream = BytesIO()
            await message.bot.download(message.voice.file_id, destination=stream)
            await progress.edit_text(receipt_progress_text(40, "расшифровываю голос"))
            transcript = await deps.expense_interpreter.transcribe(
                stream.getvalue(),
                filename="voice.ogg",
                mime_type=message.voice.mime_type or "audio/ogg",
            )
            await progress.edit_text(
                receipt_progress_text(75, "распознал, разбираю запрос")
                + f"\n📝 <i>{escape(transcript)}</i>"
            )
            if CLOSE_COMMAND_RE.fullmatch(transcript.strip()):
                if user_id != deps.settings.telegram_owner_user_id:
                    await progress.edit_text(
                        receipt_progress_text(
                            100,
                            "запрос распознан, но нет прав на закрытие месяца",
                            done=True,
                        )
                    )
                    await message.reply("Закрыть месяц может только владелец.")
                    return
                await prompt_cycle_close(message, deps, household)
                await progress.edit_text(
                    receipt_progress_text(100, "голосовой запрос обработан", done=True)
                    + f"\n📝 <i>{escape(transcript)}</i>"
                )
                return
            await handle_natural_operation(message, deps, household, user_id, transcript)
            await progress.edit_text(
                receipt_progress_text(100, "голосовой запрос обработан", done=True)
                + f"\n📝 <i>{escape(transcript)}</i>"
            )
        except Exception as exc:
            try:
                await progress.edit_text(
                    receipt_progress_text(
                        100,
                        "голосовой запрос не обработан",
                        done=True,
                    )
                )
            except Exception:
                logger.warning("Could not update voice progress", exc_info=True)
            logger.warning("Voice processing failed (%s)", type(exc).__name__)
            await message.reply("Не удалось обработать голосовое. Проверьте историю операций.")

    @router.message(F.photo | F.document)
    async def receipt_upload(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None:
            return
        household, user_id = authorization
        if message.photo:
            file = message.photo[-1]
            file_id = file.file_id
            file_unique_id = file.file_unique_id
            mime_type = "image/jpeg"
        elif message.document and (
            inferred_mime := infer_document_image_mime(
                message.document.mime_type,
                message.document.file_name,
            )
        ):
            file_id = message.document.file_id
            file_unique_id = message.document.file_unique_id
            mime_type = inferred_mime
        else:
            await message.reply("Пришлите чек фотографией или изображением-файлом.")
            return

        progress = await message.reply(receipt_progress_text(10, "фото чека получил"))
        try:
            local_now = datetime.now(deps.settings.timezone)
            async with deps.session_factory() as session, session.begin():
                cycle = await get_current_cycle(
                    session,
                    household,
                    local_now.date(),
                    deps.settings.financial_cycle_start_day,
                )
                result = await deps.receipt_service.enqueue(
                    session=session,
                    household=household,
                    cycle_id=cycle.id,
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    user_id=user_id,
                    file_id=file_id,
                    file_unique_id=file_unique_id,
                    mime_type=mime_type,
                    media_group_id=message.media_group_id,
                    progress_message_id=progress.message_id,
                    caption=message.caption,
                )
            if result.outcome == "created":
                response = receipt_progress_text(25, "чек сохранён, ждёт распознавания")
                response += f" · <code>{result.receipt.id[:8]}</code>"
            elif result.outcome == "page_added":
                response = receipt_progress_text(25, "страница добавлена, жду остальные")
                response += f" · <code>{result.receipt.id[:8]}</code>"
            elif result.outcome == "requeued":
                response = receipt_progress_text(25, "повторно запустил распознавание")
                response += f" · <code>{result.receipt.id[:8]}</code>"
            elif result.outcome == "already_posted":
                response = "ℹ️ Этот чек уже учтён. Повторно расход не списываю."
            elif result.outcome == "atm_pending":
                response = "Чек уже прочитан. Ответьте на вопрос о снятии в предыдущем сообщении."
            else:
                response = "⏳ Этот чек уже находится в обработке."
            await progress.edit_text(response)
        except Exception:
            logger.exception("Could not enqueue Telegram receipt")
            try:
                await progress.edit_text(
                    "❌ Не удалось поставить чек в обработку. Попробуйте отправить ещё раз."
                )
            except Exception:
                logger.exception("Could not notify Telegram about receipt enqueue failure")

    @router.message(F.text.regexp(BALANCE_COMMAND_RE))
    async def balance(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None:
            return
        household, _ = authorization
        local_now = datetime.now(deps.settings.timezone)
        async with deps.session_factory() as session:
            cycle = await get_current_cycle(
                session,
                household,
                local_now.date(),
                deps.settings.financial_cycle_start_day,
            )
            report = await build_report(
                session, deps.rate_service, household, cycle, local_now.date()
            )
            await session.commit()
        await message.answer(report, reply_markup=await _message_keyboard(message, deps.settings))

    @router.message(F.text.regexp(TODAY_COMMAND_RE))
    async def today(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None:
            return
        household, _ = authorization
        local_now = datetime.now(deps.settings.timezone)
        day_start = datetime.combine(local_now.date(), time.min, deps.settings.timezone)
        day_end = datetime.combine(local_now.date(), time.max, deps.settings.timezone)
        async with deps.session_factory() as session:
            cycle = await get_current_cycle(
                session,
                household,
                local_now.date(),
                deps.settings.financial_cycle_start_day,
            )
            entries = (
                await session.scalars(
                    select(LedgerEntry)
                    .where(
                        LedgerEntry.cycle_id == cycle.id,
                        LedgerEntry.entry_type == "expense",
                        LedgerEntry.status == "posted",
                        LedgerEntry.occurred_at >= day_start.astimezone(UTC),
                        LedgerEntry.occurred_at <= day_end.astimezone(UTC),
                    )
                    .order_by(LedgerEntry.occurred_at.desc())
                    .limit(30)
                )
            ).all()
        lines = ["<b>Последние расходы</b>"]
        lines.extend(
            f"• {escape(entry.description)}: {format_money(entry.original_amount)} "
            f"{entry.original_currency} · {format_money(entry.amount_kzt)} ₸"
            for entry in entries
        )
        await message.answer(
            "\n".join(lines) if entries else "Сегодня расходов пока нет.",
            reply_markup=await _message_keyboard(message, deps.settings),
        )

    @router.message(F.text.regexp(INCOME_COMMAND_RE))
    async def incomes(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None:
            return
        household, _ = authorization
        local_now = datetime.now(deps.settings.timezone)
        async with deps.session_factory() as session:
            cycle = await get_current_cycle(
                session,
                household,
                local_now.date(),
                deps.settings.financial_cycle_start_day,
            )
            received = (await totals(session, household.id, cycle.id)).get("income", Decimal(0))
            lines = ["<b>Доходы текущего месяца</b>", f"Получено {format_money(received)} ₸"]
            if (household.spending_plan or {}).get("income"):
                lines.append(f"План {format_money(cycle.expected_income_kzt)} ₸")
            await session.commit()
        await message.answer(
            "\n".join(lines), reply_markup=await _message_keyboard(message, deps.settings)
        )

    @router.message(F.text.regexp(CHART_COMMAND_RE))
    async def chart(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None:
            return
        household, _ = authorization
        local_now = datetime.now(deps.settings.timezone)
        async with deps.session_factory() as session:
            cycle = await get_current_cycle(
                session,
                household,
                local_now.date(),
                deps.settings.financial_cycle_start_day,
            )
            payload = await build_chart(session, cycle)
            await session.commit()
        await message.answer_photo(
            BufferedInputFile(payload, filename="family-budget.png"),
            caption="Расходы текущего финансового месяца",
            reply_markup=await _message_keyboard(message, deps.settings),
        )

    @router.message(F.text.regexp(GOAL_COMMAND_RE))
    async def goals(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None:
            return
        household, _ = authorization
        now = datetime.now(deps.settings.timezone)
        async with deps.session_factory() as session, session.begin():
            cycle = await get_current_cycle(
                session, household, now.date(), deps.settings.financial_cycle_start_day
            )
            answer = await build_spending_answer(
                session, household, cycle, now.date(), "current_cycle", "savings"
            )
        await message.answer(answer, reply_markup=await _message_keyboard(message, deps.settings))

    @router.message(F.text.regexp(APP_COMMAND_RE))
    @router.message(F.text == "/start app")
    @router.message(F.text.regexp(HELP_COMMAND_RE))
    async def help_message(message: Message) -> None:
        authorization = await authorize_message(message, deps, notify=False)
        if authorization is None:
            if message.chat.type == "private" and deps.settings.webapp_url:
                await message.answer("Для доступа напишите «Бюджет» в своей семейной группе.")
            elif deps.settings.setup_mode:
                await message.answer(
                    "Для настройки владелец бюджета отправляет в семейной группе "
                    "<code>/setup</code>. Остальные участники подключаются автоматически."
                )
            return
        if deps.settings.webapp_url:
            try:
                keyboard = await launch_keyboard(
                    message.bot, deps.settings, private=message.chat.type == "private"
                )
            except Exception as exc:
                logger.warning("Telegram Mini App button unavailable (%s)", type(exc).__name__)
                await message.answer("Не удалось получить ссылку. Откройте бюджет в меню бота.")
                return
            await message.answer(launch_text(keyboard), reply_markup=keyboard)
            return
        await message.answer(
            "<b>Как пользоваться</b>\n"
            "• Пришлите фотографию чека.\n"
            "• Или наговорите расход голосом.\n"
            "• <code>такси 180 бат</code> — ручной расход.\n"
            "• <code>в 7-Eleven купил колу за 35 бат</code> — расход свободной фразой.\n"
            "• <code>нет, это было молоко</code> — исправление последнего расхода.\n"
            "• <code>прошлый чек был не 7-Eleven, а Big C</code> — смена магазина.\n"
            "• <code>итог прошлого чека был 220 бат</code> — исправление суммы чека.\n"
            "• <code>кафе 500000 донгов</code> — расход в другой валюте.\n"
            "• <code>получена зарплата 840000 тенге</code> — доход.\n"
            "• <code>отложил 600000 тенге на машину</code> — накопление.\n"
            "• <code>ноутбук стоит миллион, отложил 300000 тенге</code> — новая цель.\n"
            "• <code>отложил 50000 тенге на бордерран</code> — фонд.\n\n"
            "• <code>купил билет на бордерран 300000 тенге</code> — списание фонда.\n\n"
            "Используйте кнопки внизу чата — слеш-команды запоминать не нужно.",
            reply_markup=await _message_keyboard(message, deps.settings),
        )

    @router.message(F.text.regexp(CLOSE_COMMAND_RE))
    async def close_cycle(message: Message) -> None:
        authorization = await authorize_message(message, deps, owner_only=True)
        if authorization is None:
            return
        household, _ = authorization
        await prompt_cycle_close(message, deps, household)

    @router.message(F.text.regexp(FIX_RE))
    async def fix_item(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None or not message.text:
            return
        household, user_id = authorization
        match = FIX_RE.match(message.text.strip())
        if match is None:
            return
        category_text = match.group("category").strip()
        category_key = match_category(category_text) or category_text
        item_number = int(match.group("item"))
        async with deps.session_factory() as session, session.begin():
            receipt = await session.scalar(
                select(Receipt)
                .where(
                    Receipt.id == match.group("receipt"),
                    Receipt.household_id == household.id,
                )
                .options(selectinload(Receipt.items))
            )
            if receipt is None or not (1 <= item_number <= len(receipt.items)):
                await message.reply("Чек или номер позиции не найден.")
                return
            try:
                await ensure_receipt_adjustable(session, household.id, receipt.id)
            except ValueError as exc:
                await message.reply(escape(str(exc)))
                return
            category = await get_category(session, household.id, category_key)
            item = sorted(receipt.items, key=lambda value: value.created_at)[item_number - 1]
            before_category_id = item.category_id
            item.category_id = category.id
            item.subcategory_id = None
            await rebuild_receipt_ledger(session, household, receipt, user_id)
            normalized_name = " ".join(item.raw_name.casefold().split())
            alias = await session.scalar(
                select(CategoryAlias).where(
                    CategoryAlias.household_id == household.id,
                    CategoryAlias.normalized_name == normalized_name,
                )
            )
            if alias is None:
                session.add(
                    CategoryAlias(
                        household_id=household.id,
                        normalized_name=normalized_name,
                        category_id=category.id,
                    )
                )
            else:
                alias.category_id = category.id
                alias.subcategory_id = None
                alias.confirmations += 1
            session.add(
                AuditLog(
                    household_id=household.id,
                    actor_user_id=user_id,
                    action="receipt_item_category_changed",
                    entity_type="receipt_item",
                    entity_id=item.id,
                    before_data={"category_id": before_category_id},
                    after_data={"category_id": category.id},
                )
            )
        await message.reply(f"✅ Позиция {item_number} перенесена в «{category.name}».")

    @router.message(F.text.regexp(RATE_RE))
    async def manual_rate(message: Message) -> None:
        authorization = await authorize_message(message, deps, owner_only=True)
        if authorization is None or not message.text:
            return
        _, _ = authorization
        match = RATE_RE.match(message.text.strip())
        if match is None:
            return
        currency = normalize_currency(match.group("currency"))
        rate = Decimal(match.group("rate").replace(",", "."))
        nominal = Decimal((match.group("nominal") or "1").replace(",", "."))
        if rate <= 0 or nominal <= 0:
            await message.reply("Курс и номинал должны быть положительными.")
            return
        today_local = datetime.now(deps.settings.timezone).date()
        async with deps.session_factory() as session, session.begin():
            existing = await session.scalar(
                select(ExchangeRate).where(
                    ExchangeRate.rate_date == today_local,
                    ExchangeRate.currency == currency,
                    ExchangeRate.provider == "MANUAL",
                )
            )
            if existing is None:
                session.add(
                    ExchangeRate(
                        rate_date=today_local,
                        currency=currency,
                        nominal=nominal,
                        rate_kzt=rate,
                        provider="MANUAL",
                        is_manual=True,
                    )
                )
            else:
                existing.nominal = nominal
                existing.rate_kzt = rate
        await message.reply(
            f"✅ Ручной курс на сегодня: {format_money(nominal)} {currency} = "
            f"{format_money(rate)} ₸"
        )

    @router.message(F.text)
    async def free_text(message: Message) -> None:
        authorization = await authorize_message(message, deps)
        if authorization is None or not message.text:
            return
        household, user_id = authorization
        await handle_natural_operation(message, deps, household, user_id, message.text)

    @router.callback_query(F.data.startswith("cycle:"))
    async def cycle_callback(callback: CallbackQuery) -> None:
        if callback.message is None or callback.from_user is None or not callback.data:
            return
        if not await authorize_callback(callback, deps, owner_only=True):
            return
        parts = callback.data.split(":")
        action = parts[1] if len(parts) >= 2 else ""
        if action == "cancel" and len(parts) == 3:
            await callback.answer("Месяц оставлен открытым")
            await callback.message.edit_reply_markup(reply_markup=None)
            await callback.message.reply(
                "↩️ Месяц не закрыт. Все операции и остатки продолжают учитываться."
            )
            return
        if action == "goal" and len(parts) == 4:
            cycle_reference, goal_reference = parts[2], parts[3]
        elif action in {"rollover", "keep"} and len(parts) == 3:
            cycle_reference = parts[2]
            goal_reference = "car" if action == "rollover" else None
        else:
            await callback.answer("Неизвестное действие.", show_alert=True)
            return
        local_now = datetime.now(deps.settings.timezone)
        amount = Decimal("0")
        border_contribution = Decimal("0")
        mandatory_reserved = Decimal("0")
        destination_goal: SavingsGoal | None = None
        try:
            async with deps.session_factory() as session, session.begin():
                household = await get_household_by_chat(session, callback.message.chat.id)
                if household is None:
                    await callback.answer("Семья не найдена.", show_alert=True)
                    return
                cycle = await resolve_open_cycle_reference(
                    session,
                    household.id,
                    cycle_reference,
                )
                if cycle is None:
                    await callback.answer(
                        "Месяц не найден или уже закрыт.",
                        show_alert=True,
                    )
                    return
                if not cycle_can_close(local_now, cycle, deps.settings):
                    await callback.answer("Ещё рано закрывать этот месяц.", show_alert=True)
                    return
                pending = await pending_receipt_count(session, cycle.id)
                if pending:
                    await callback.answer(f"Есть непроведённые чеки: {pending}.", show_alert=True)
                    return
                breakdown = await cycle_close_breakdown(session, cycle)
                amount = breakdown.transferable_kzt
                border_contribution = breakdown.border_contribution_kzt
                mandatory_reserved = breakdown.mandatory_reserved_kzt
                if action in {"goal", "rollover"}:
                    destination_goal = await resolve_active_goal_reference(
                        session,
                        household.id,
                        goal_reference,
                    )
                    if destination_goal is None:
                        await callback.answer("Цель не найдена.", show_alert=True)
                        return
                else:
                    destination_goal = await resolve_active_goal_reference(
                        session,
                        household.id,
                        "reserve",
                    )
                    if destination_goal is None:
                        await callback.answer("Цель резерва не найдена.", show_alert=True)
                        return

                event_key = f"callback:{callback.id}"
                if border_contribution:
                    await post_goal_contribution(
                        session,
                        deps.rate_service,
                        household,
                        cycle,
                        "border_run",
                        border_contribution,
                        "KZT",
                        local_now,
                        callback.from_user.id,
                        source_event_key=event_key,
                        source_item_index=0,
                    )
                if amount:
                    await post_goal_contribution(
                        session,
                        deps.rate_service,
                        household,
                        cycle,
                        destination_goal.key,
                        amount,
                        "KZT",
                        local_now,
                        callback.from_user.id,
                        source_event_key=event_key,
                        source_item_index=1,
                    )
                cycle.status = "closed"
                cycle.closed_at = local_now.astimezone(UTC)
                destination = destination_goal.key
                session.add(
                    AuditLog(
                        household_id=household.id,
                        actor_user_id=callback.from_user.id,
                        action="budget_cycle_closed",
                        entity_type="budget_cycle",
                        entity_id=cycle.id,
                        before_data={"status": "open"},
                        after_data={
                            "status": "closed",
                            "mandatory_reserved_kzt": str(mandatory_reserved),
                            "border_contribution_kzt": str(border_contribution),
                            "remainder_kzt": str(amount),
                            "rollover_kzt": str(amount),
                            "destination": destination,
                        },
                    )
                )
        except RateUnavailableError:
            await callback.answer("Нет курса для расчёта остатка.", show_alert=True)
            return
        await callback.answer("Месяц закрыт")
        await callback.message.edit_reply_markup(reply_markup=None)
        if amount:
            await callback.message.reply(
                f"✅ {format_money(amount)} ₸ перенесено в «{escape(destination_goal.name)}». "
                + (
                    f"На бордерран отложено {format_money(border_contribution)} ₸. "
                    if border_contribution
                    else ""
                )
                + "Месяц закрыт."
            )
        else:
            await callback.message.reply("✅ Месяц закрыт. Свободного остатка нет.")

    @router.callback_query(F.data.startswith("receipt:"))
    async def receipt_callback(callback: CallbackQuery) -> None:
        if callback.message is None or callback.from_user is None or not callback.data:
            return
        if not await authorize_callback(callback, deps):
            return
        _, action, receipt_id = callback.data.split(":", 2)
        if action == "confirm":
            # Compatibility for buttons already sent before confirmation was removed.
            await callback.answer("Чек уже был учтён автоматически")
            await callback.message.edit_reply_markup(reply_markup=None)
            return
        async with deps.session_factory() as session, session.begin():
            household = await get_household_by_chat(session, callback.message.chat.id)
            if household is None:
                await callback.answer("Семья не найдена", show_alert=True)
                return
            receipt = await session.scalar(
                select(Receipt)
                .where(
                    Receipt.id == receipt_id,
                    Receipt.household_id == household.id,
                )
                .options(selectinload(Receipt.items))
            )
            if receipt is None:
                await callback.answer("Чек не найден", show_alert=True)
                return
            if action == "retry":
                if receipt.status == "posted":
                    await callback.answer("Чек уже проведён", show_alert=True)
                    return
                if receipt.status == "reversed":
                    await callback.answer("Этот чек был удалён", show_alert=True)
                    return
                receipt.status = "retrying"
                receipt.retry_count = 0
                receipt.next_attempt_at = datetime.now(UTC)
                receipt.error_message = None
                await callback.answer("Чек снова в очереди")
                await callback.message.edit_reply_markup(reply_markup=None)
                await callback.message.reply("🔄 Повторно обрабатываю чек…")
                return
            if action == "current":
                if receipt.status == "posted":
                    await callback.answer("Чек уже проведён", show_alert=True)
                    return
                receipt.force_current_cycle = True
                receipt.status = "retrying"
                receipt.retry_count = 0
                receipt.next_attempt_at = datetime.now(UTC)
                receipt.error_message = None
                await callback.answer("Учту в текущем месяце")
                await callback.message.edit_reply_markup(reply_markup=None)
                await callback.message.reply("🔄 Повторно обрабатываю чек как текущий…")
                return
            if action == "dismiss":
                if receipt.status == "posted":
                    await callback.answer(
                        "Проведённый чек нужно удалить кнопкой «Удалить».",
                        show_alert=True,
                    )
                    return
                receipt.status = "reversed"
                receipt.error_message = None
                session.add(
                    AuditLog(
                        household_id=receipt.household_id,
                        actor_user_id=callback.from_user.id,
                        action="receipt_dismissed",
                        entity_type="receipt",
                        entity_id=receipt.id,
                    )
                )
                await callback.answer("Чек не будет учитываться")
                await callback.message.edit_reply_markup(reply_markup=None)
                await callback.message.reply("🗑 Чек пропущен и больше не блокирует месяц.")
                return
            if action == "delete":
                try:
                    await ensure_receipt_adjustable(session, household.id, receipt.id)
                except ValueError as exc:
                    await callback.answer(str(exc), show_alert=True)
                    return
                await session.execute(
                    update(LedgerEntry)
                    .where(LedgerEntry.receipt_id == receipt.id, LedgerEntry.status == "posted")
                    .values(status="reversed")
                )
                receipt.status = "reversed"
                session.add(
                    AuditLog(
                        household_id=receipt.household_id,
                        actor_user_id=callback.from_user.id,
                        action="receipt_reversed",
                        entity_type="receipt",
                        entity_id=receipt.id,
                    )
                )
                await callback.answer("Расход удалён")
                await callback.message.edit_reply_markup(reply_markup=None)
                await callback.message.reply("🗑 Чек отменён, остатки восстановлены.")
                return
            if action == "edit":
                lines = ["Позиции чека:"]
                sorted_items = sorted(receipt.items, key=lambda value: value.created_at)
                for index, item in enumerate(sorted_items, 1):
                    lines.append(
                        f"{index}. {escape(item.display_name)} — "
                        f"{format_money(item.display_line_total)}"
                    )
                lines.append(
                    "\nОтветьте текстом или голосом, например:\n"
                    "<i>«нет, позиция 2 — молоко»</i>\n\n"
                    f"Или точно смените категорию:\n"
                    f"<code>/fix {receipt.id} номер мясо</code>"
                )
                await callback.answer()
                await callback.message.reply("\n".join(lines))

    @router.error()
    async def unexpected_update_error(event: ErrorEvent) -> bool:
        logger.exception("Unhandled Telegram update error", exc_info=event.exception)
        message = event.update.message
        if message is not None:
            try:
                await message.reply(
                    "❌ Не смог обработать это сообщение из-за внутренней ошибки. "
                    "Сообщение не потеряно; отправьте его ещё раз."
                )
            except Exception:
                logger.exception("Could not notify Telegram about update failure")
        return True

    return router


def compact_callback_reference(value: str) -> str:
    return value.replace("-", "").casefold()


def cycle_can_close(now: datetime, cycle: BudgetCycle, settings: Settings) -> bool:
    if now.date() > cycle.end_date:
        return True
    if now.date() < cycle.end_date:
        return False
    return (now.hour, now.minute) >= (
        settings.daily_report_hour,
        settings.daily_report_minute,
    )


async def resolve_open_cycle_reference(
    session: AsyncSession,
    household_id: str,
    reference: str,
) -> BudgetCycle | None:
    normalized = compact_callback_reference(reference)
    cycles = (
        await session.scalars(
            select(BudgetCycle)
            .where(
                BudgetCycle.household_id == household_id,
                BudgetCycle.status == "open",
            )
            .with_for_update()
        )
    ).all()
    matches = [
        cycle for cycle in cycles if compact_callback_reference(cycle.id).startswith(normalized)
    ]
    return matches[0] if len(matches) == 1 else None


async def resolve_active_goal_reference(
    session: AsyncSession,
    household_id: str,
    reference: str | None,
) -> SavingsGoal | None:
    if not reference:
        return None
    goals = (
        await session.scalars(
            select(SavingsGoal).where(
                SavingsGoal.household_id == household_id,
                SavingsGoal.active.is_(True),
            )
        )
    ).all()
    normalized = compact_callback_reference(reference)
    matches = [
        goal
        for goal in goals
        if goal.key.casefold() == reference.casefold()
        or compact_callback_reference(goal.id).startswith(normalized)
    ]
    return matches[0] if len(matches) == 1 else None


async def prompt_cycle_close(
    message: Message,
    deps: TelegramDependencies,
    household: Household,
) -> None:
    local_now = datetime.now(deps.settings.timezone)
    async with deps.session_factory() as session, session.begin():
        cycle = await session.scalar(
            select(BudgetCycle)
            .where(
                BudgetCycle.household_id == household.id,
                BudgetCycle.status == "open",
                BudgetCycle.end_date <= local_now.date(),
            )
            .order_by(BudgetCycle.end_date)
        )
        if cycle is None:
            current_cycle = await get_current_cycle(
                session,
                household,
                local_now.date(),
                deps.settings.financial_cycle_start_day,
            )
            if current_cycle.status == "closed":
                await message.reply("Этот финансовый месяц уже закрыт.")
            else:
                await message.reply(
                    f"Закрыть текущий месяц можно {current_cycle.end_date.strftime('%d.%m.%Y')}."
                )
            return
        if not cycle_can_close(local_now, cycle, deps.settings):
            await message.reply(
                f"Закрыть месяц можно сегодня после "
                f"{deps.settings.daily_report_hour:02d}:"
                f"{deps.settings.daily_report_minute:02d}."
            )
            return
        pending = await pending_receipt_count(session, cycle.id)
        if pending:
            await message.reply(f"Сначала разберите {pending} чек(а/ов), которые ещё не проведены.")
            return
        breakdown = await cycle_close_breakdown(session, cycle)
        amount = breakdown.transferable_kzt
        goals = (
            await session.scalars(
                select(SavingsGoal)
                .where(
                    SavingsGoal.household_id == household.id,
                    SavingsGoal.active.is_(True),
                    SavingsGoal.key != "reserve",
                )
                .order_by(SavingsGoal.goal_type, SavingsGoal.name)
            )
        ).all()

    goal_options = [(goal.id, goal.name, goal.icon) for goal in goals]
    if amount:
        text = f"💰 Можно отложить: <b>{format_money(amount)} ₸</b>.\nКуда переложить остаток?"
    else:
        text = "💰 Свободного остатка для переноса нет. Месяц можно закрыть без пополнения целей."
    await message.reply(
        "🔒 <b>Месяц пока открыт.</b> Он закроется только после вашего "
        "подтверждения ниже.\n\n" + text,
        reply_markup=cycle_close_keyboard(
            cycle.id,
            goal_options,
            has_remainder=bool(amount),
        ),
    )


async def handle_natural_operation(
    message: Message,
    deps: TelegramDependencies,
    household: Household,
    user_id: int,
    text: str,
) -> None:
    key = f"message:{message.chat.id}:{message.message_id}"
    try:
        answer = await process_message(deps, household, user_id, text, key, telegram=True)
    except RateUnavailableError:
        answer = "Не нашёл официальный курс. Операция не проведена."
    except (CurrencyError, InvalidOperation, ValueError) as exc:
        answer = f"Не удалось провести операцию. {escape(str(exc))}"
    except IntegrityError:
        answer = "Обновите историю и проверьте, записана ли операция."
    except Exception as exc:
        logger.error("Financial conversation failed (%s)", type(exc).__name__)
        answer = "Помощник недоступен. Проверьте историю и повторите запрос."
    await message.reply(answer, reply_markup=await _message_keyboard(message, deps.settings))


async def authorize_message(
    message: Message,
    deps: TelegramDependencies,
    owner_only: bool = False,
    notify: bool = True,
) -> tuple[Household, int] | None:
    if (
        message.from_user is None
        or getattr(message.from_user, "is_bot", False)
        or getattr(message, "sender_chat", None) is not None
    ):
        return None
    settings = deps.settings
    user_id = message.from_user.id
    chat_id = message.chat.id
    allowed = settings.telegram_allowed_chat_id
    private = message.chat.type == "private"
    if not private and (
        message.chat.type not in {"group", "supergroup"}
        or (allowed is not None and allowed != chat_id)
    ):
        return None

    member = None
    async with deps.session_factory.begin() as session:
        if private:
            query = (
                select(Household, Member)
                .join(Member)
                .where(
                    Household.active.is_(True),
                    Member.active.is_(True),
                    Member.telegram_user_id == user_id,
                )
            )
            if allowed is not None:
                query = query.where(Household.telegram_chat_id == allowed)
            rows = (await session.execute(query.limit(2))).all()
            household, member = rows[0] if len(rows) == 1 else (None, None)
        else:
            # Lock for the short membership lookup only. Inactive families and
            # members must stay disabled, even on /setup or /join.
            household = await session.scalar(
                select(Household).filter_by(telegram_chat_id=chat_id).with_for_update()
            )
            if (
                household is None
                and settings.setup_mode
                and settings.telegram_owner_user_id == user_id
            ):
                household = await seed_household(session, settings, chat_id, user_id)
                await get_current_cycle(
                    session,
                    household,
                    datetime.now(settings.timezone).date(),
                    settings.financial_cycle_start_day,
                )
            if household is not None and household.active:
                member = await session.scalar(
                    select(Member).filter_by(household_id=household.id, telegram_user_id=user_id)
                )
                if member is None:
                    member = Member(
                        household_id=household.id,
                        telegram_user_id=user_id,
                        role="member",
                        active=True,
                    )
                    session.add(member)
                if member.active and (title := getattr(message.chat, "title", None)):
                    household.name = title[:120]
        if member is not None and member.active:
            member.display_name = message.from_user.full_name[:120]

    if household is None:
        if notify:
            if private:
                await message.reply("Для доступа напишите «Бюджет» в своей семейной группе.")
            else:
                await message.reply(
                    "Семейный бюджет в этой группе ещё не настроен. "
                    "Пусть владелец отправит <code>/setup</code>."
                )
        return None
    if member is None or not member.active:
        if notify:
            await message.reply("Вы не подключены к этому семейному бюджету.")
        return None
    if owner_only and member.role != "owner":
        if notify:
            await message.reply("Эта команда доступна только владельцу бюджета.")
        return None
    return household, user_id


async def authorize_callback(
    callback: CallbackQuery,
    deps: TelegramDependencies,
    *,
    owner_only: bool = False,
) -> bool:
    allowed = deps.settings.telegram_allowed_chat_id
    if (
        callback.message is None
        or callback.from_user.is_bot
        or (allowed is not None and callback.message.chat.id != allowed)
    ):
        return False
    async with deps.session_factory() as session:
        household = await get_household_by_chat(session, callback.message.chat.id)
        if household is None:
            return False
        member = await session.scalar(
            select(Member).where(
                Member.household_id == household.id,
                Member.telegram_user_id == callback.from_user.id,
                Member.active.is_(True),
            )
        )
        if member is None:
            return False
        if owner_only and member.role != "owner":
            await callback.answer("Это действие доступно только владельцу.", show_alert=True)
            return False
        return True


async def pending_receipt_count(session: AsyncSession, cycle_id: str) -> int:
    return int(
        await session.scalar(
            select(func.count(Receipt.id)).where(
                Receipt.cycle_id == cycle_id,
                Receipt.status.not_in(
                    (
                        "posted",
                        "reversed",
                        "translated",
                        "mini_failed",
                        "atm_pending",
                        "atm_recorded",
                    )
                ),
            )
        )
        or 0
    )
