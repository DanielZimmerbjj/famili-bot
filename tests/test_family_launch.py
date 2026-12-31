"""Exercise the real Telegram router with local updates and a fake transport."""

from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import ReplyKeyboardMarkup, ReplyKeyboardRemove, Update, User
from sqlalchemy import select

from family_bot.config import Settings
from family_bot.database import Database
from family_bot.models import Base, Household, Member
from family_bot.services.cycles import seed_default_household, seed_household
from family_bot.services.scheduler import ReportScheduler
from family_bot.telegram import handlers
from family_bot.telegram.handlers import TelegramDependencies, build_router
from family_bot.telegram.launch import publish_family_launch

TITLE = "Семейный чат"
BOT_NAME = "family_test_bot"


@pytest.fixture
async def group(monkeypatch):
    settings = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        mini_app_url="https://budget.test/app/",
        telegram_allowed_chat_id=-101,
        telegram_owner_user_id=42,
        setup_mode=True,
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.session_factory.begin() as session:
        family = await seed_household(session, settings, -101, 42, 43)
        session.add(Member(household_id=family.id, telegram_user_id=44, active=False))
        await seed_household(session, settings, -102, 45)

    me = User(id=123456, is_bot=True, first_name="Тест", username=BOT_NAME, has_main_web_app=True)
    get_me = AsyncMock(return_value=me)
    send = AsyncMock(return_value=SimpleNamespace(message_id=99))
    chat = SimpleNamespace(id=-101, title=TITLE, type="supergroup")
    monkeypatch.setattr(Bot, "get_me", get_me)
    monkeypatch.setattr(Bot, "get_chat", AsyncMock(return_value=chat))
    monkeypatch.setattr(Bot, "__call__", send)
    process = AsyncMock(return_value="Записал")
    monkeypatch.setattr(handlers, "process_message", process)
    deps = TelegramDependencies(settings, db.session_factory, Mock(), Mock(), Mock())
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(deps))

    async def feed(text, *, actor=43, chat_id=-101, departed=None):
        message = {
            "message_id": 23,
            "date": int(time()),
            "chat": {"id": chat_id, "type": "supergroup" if chat_id < 0 else "private"},
            "from": {"id": actor, "is_bot": False, "first_name": f"Участник {actor}"},
            "text": text,
        }
        if chat_id < 0:
            message["chat"]["title"] = TITLE
        if departed:
            message.pop("text")
            message["left_chat_member"] = {"id": departed, "is_bot": False, "first_name": "Тест"}
        send.reset_mock()
        await dispatcher.feed_update(
            bot, Update.model_validate({"update_id": 1, "message": message})
        )
        assert send.await_count <= 1
        return send.await_args.args[0] if send.await_count else None

    async with Bot("123456:local-only") as bot:
        try:
            yield SimpleNamespace(
                settings=settings,
                db=db,
                bot=bot,
                me=me,
                get_me=get_me,
                send=send,
                process=process,
                feed=feed,
                family=family,
            )
        finally:
            await db.dispose()


async def test_group_departure_revokes_app_and_private_access(group):
    assert await group.feed("Бюджет", chat_id=43)
    await group.feed(None, actor=42, departed=43, chat_id=-102)
    assert (await group.feed("Бюджет", chat_id=43)).reply_markup
    await group.feed(None, actor=42, departed=43)
    assert (await group.feed("Бюджет", chat_id=43)).reply_markup is None
    assert (await group.feed("Бюджет", actor=42)).reply_markup


async def test_group_button_on_launch_reports_and_free_text(group):
    for text in ("Бюджет", "/app", "/app@family_test_bot", "/start", "Сегодня", "такси 80 бат"):
        answer = await group.feed(text)
        button = answer.reply_markup.inline_keyboard[0][0]
        assert button.url == f"https://t.me/{BOT_NAME}?startapp=family"
        assert button.web_app is None
    group.get_me.assert_awaited_once()
    group.process.assert_awaited_once()
    assert group.process.await_args.args[3] == "такси 80 бат"
    assert answer.text == "Записал"


async def test_button_after_botfather_enable_while_polling(group):
    group.get_me.return_value = group.me.model_copy(update={"has_main_web_app": False})
    await group.bot.me()
    group.get_me.return_value = group.me
    answer = await group.feed("Бюджет")
    assert answer.reply_markup.inline_keyboard[0][0].url.endswith("?startapp=family")
    assert "Запустить" not in answer.text


async def test_fallback_to_private_launch_and_remove_private_keyboard(group):
    group.get_me.return_value = group.me.model_copy(update={"has_main_web_app": False})
    answer = await group.feed("Бюджет", actor=46)
    assert answer.reply_markup.inline_keyboard[0][0].url == f"https://t.me/{BOT_NAME}?start=app"
    assert "Запустить" in answer.text
    private = await group.feed("/start app", actor=46, chat_id=46)
    assert private.reply_markup.inline_keyboard[0][0].web_app.url == group.settings.webapp_url
    answer = await group.feed("Сегодня", actor=46, chat_id=46)
    assert isinstance(answer.reply_markup, ReplyKeyboardRemove)


async def test_group_user_joins_once_and_owner_keeps_role(group):
    for actor in (42, 46, 46):
        assert (await group.feed("Бюджет", actor=actor)).reply_markup
    async with group.db.session_factory() as session:
        family = await session.get(Household, group.family.id)
        assert family.name == TITLE
        for actor, role in [(42, "owner"), (46, "member")]:
            member = (
                await session.scalars(
                    select(Member).filter_by(household_id=family.id, telegram_user_id=actor)
                )
            ).one()
            assert member.role == role
            assert member.display_name == f"Участник {actor}"


async def test_inactive_and_other_households_do_not_gain_access(group):
    for text, actor, chat in (
        ("Бюджет", 44, -101),
        ("/join", 44, -101),
        ("/start app", 44, 44),
        ("Сегодня", 44, -101),
        ("/setup", 42, -102),
        ("Сегодня", 45, -102),
        ("/start app", 45, 45),
    ):
        result = await group.feed(text, actor=actor, chat_id=chat)
        assert result is None or result.reply_markup is None
    async with group.db.session_factory.begin() as session:
        assert not await session.scalar(select(Member.active).filter_by(telegram_user_id=44))
        family = await session.get(Household, group.family.id)
        family.active = False
    async with group.db.session_factory.begin() as session:
        assert await seed_default_household(session, group.settings) is None
    for text in ("/setup", "/join", "Бюджет", "такси 80 бат"):
        result = await group.feed(text, actor=42)
        assert result is None or result.reply_markup is None
    group.process.assert_not_awaited()


async def test_get_me_failure_does_not_lose_confirmations_or_restore_old_menu(group):
    group.get_me.side_effect = TimeoutError()
    answer = await group.feed("такси 80 бат")
    assert answer.text == "Записал"
    assert isinstance(answer.reply_markup, ReplyKeyboardRemove)
    group.settings.mini_app_url = ""
    legacy = await group.feed("Сегодня")
    assert isinstance(legacy.reply_markup, ReplyKeyboardMarkup)


async def test_publish_once_only_to_verified_family(group):
    args = group.bot, group.settings, group.db.session_factory
    with pytest.raises(ValueError, match="Unexpected Telegram group"):
        await publish_family_launch(*args, expected_title="Другой чат")
    group.settings.telegram_owner_user_id = 43
    with pytest.raises(ValueError, match="No active owner"):
        await publish_family_launch(*args, expected_title=TITLE)
    group.send.assert_not_awaited()

    group.settings.telegram_owner_user_id = 42
    message = await publish_family_launch(*args, expected_title=TITLE.upper())
    assert message.message_id == 99
    with pytest.raises(ValueError, match="already published"):
        await publish_family_launch(*args, expected_title=TITLE)
    first, second = (call.args[0] for call in group.send.await_args_list)
    assert first.chat_id == second.chat_id == -101
    assert first.disable_notification and second.disable_notification
    assert isinstance(first.reply_markup, ReplyKeyboardRemove)
    assert first.reply_markup.selective is False
    assert second.reply_markup.inline_keyboard[0][0].url.endswith("?startapp=family")
    async with group.db.session_factory() as session:
        assert (await session.get(Household, group.family.id)).name == TITLE


async def test_daily_report_reuses_button_only_for_configured_family(group, monkeypatch):
    monkeypatch.setattr(
        "family_bot.services.scheduler.build_report", AsyncMock(return_value="Итоги")
    )
    group.settings.daily_report_hour = 0
    scheduler = ReportScheduler(group.settings, group.db.session_factory, group.bot, Mock())
    await scheduler._tick()
    group.send.assert_awaited_once()
    report = group.send.await_args.args[0]
    assert report.chat_id == -101
    assert report.text == "Итоги"
    assert report.reply_markup.inline_keyboard[0][0].url.endswith("?startapp=family")
