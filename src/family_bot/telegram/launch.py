"""Telegram entry points to the shared family Mini App."""

import logging

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from family_bot.config import Settings
from family_bot.models import AuditLog, Household, Member
from family_bot.telegram.keyboards import main_menu_keyboard

logger = logging.getLogger(__name__)


async def launch_keyboard(
    bot: Bot, settings: Settings, *, private: bool = False
) -> InlineKeyboardMarkup:
    """Telegram accepts web_app buttons only in a private chat with the bot."""
    if not settings.webapp_url:
        raise ValueError("Mini App URL is not configured")
    if private:
        button = InlineKeyboardButton(
            text="Открыть бюджет", web_app=WebAppInfo(url=settings.webapp_url)
        )
    else:
        # Bot.me caches getMe for this process. Never expose the raw app URL
        # in a group: it would open outside Telegram without signed initData.
        me = await bot.me()
        if not me.has_main_web_app:
            # Polling may have cached the profile before BotFather enabled the app.
            # A stale negative must not keep sending the family to a private chat.
            try:
                me = await bot.get_me(request_timeout=3)
            except Exception as exc:
                logger.warning("Could not refresh app availability (%s)", type(exc).__name__)
        if not me.username:
            raise ValueError("Telegram bot username is missing")
        query = "startapp=family" if me.has_main_web_app else "start=app"
        button = InlineKeyboardButton(
            text="Открыть бюджет", url=f"https://t.me/{me.username}?{query}"
        )
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


async def response_keyboard(
    bot: Bot, settings: Settings, *, private: bool = False
) -> ReplyKeyboardMarkup | InlineKeyboardMarkup | ReplyKeyboardRemove:
    if not settings.webapp_url:
        return main_menu_keyboard()
    if private:
        # The private chat already has a persistent Mini App menu button.
        return ReplyKeyboardRemove()
    try:
        return await launch_keyboard(bot, settings)
    except Exception as exc:
        # A failed getMe must not swallow an operation confirmation or report.
        logger.warning("Family app link unavailable (%s)", type(exc).__name__)
        return ReplyKeyboardRemove()


def launch_text(keyboard: InlineKeyboardMarkup) -> str:
    text = (
        "У семьи общий бюджет. Расходы, накопления и цели видны всем участникам. "
        "Записывайте покупки голосом, текстом или фотографируйте чеки."
    )
    if (keyboard.inline_keyboard[0][0].url or "").endswith("?start=app"):
        text += "\n\nВ чате с ботом нажмите «Запустить», затем «Открыть бюджет»."
    return text


async def publish_family_launch(
    bot: Bot,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    expected_title: str,
) -> Message:
    """Run manually once. Never called on startup or by the scheduler."""
    chat_id = settings.telegram_allowed_chat_id
    owner = settings.telegram_owner_user_id
    if not chat_id or chat_id >= 0 or not owner or not expected_title.strip():
        raise ValueError("Missing group or owner configuration")
    chat = await bot.get_chat(chat_id)
    title = (chat.title or "").strip()
    if (
        chat.id != chat_id
        or chat.type not in {"group", "supergroup"}
        or title.casefold() != expected_title.strip().casefold()
    ):
        raise ValueError("Unexpected Telegram group")
    keyboard = await launch_keyboard(bot, settings)
    async with session_factory.begin() as session:
        family = await session.scalar(
            select(Household)
            .join(Member)
            .where(
                Household.telegram_chat_id == chat_id,
                Household.active.is_(True),
                Member.telegram_user_id == owner,
                Member.role == "owner",
                Member.active.is_(True),
            )
            .with_for_update()
        )
        if family is None:
            raise ValueError("No active owner for the configured family")
        action = "telegram.family_launch"
        if await session.scalar(
            select(AuditLog.id).where(AuditLog.household_id == family.id, AuditLog.action == action)
        ):
            raise ValueError("Family launch was already published")
        family.name = title[:120]
        # Telegram supports a single reply_markup per message. Remove the
        # persistent keyboard for everyone before posting the inline button.
        await bot.send_message(
            chat_id,
            "Вместо старой клавиатуры теперь одна кнопка. "
            "Чтобы снова её вызвать, напишите в группе «Бюджет».",
            reply_markup=ReplyKeyboardRemove(selective=False),
            disable_notification=True,
        )
        message = await bot.send_message(
            chat_id,
            launch_text(keyboard),
            reply_markup=keyboard,
            disable_notification=True,
        )
        session.add(
            AuditLog(
                household_id=family.id,
                action=action,
                entity_type="household",
                entity_id=family.id,
                after_data={"message_id": message.message_id},
            )
        )
    return message
