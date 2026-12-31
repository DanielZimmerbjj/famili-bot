"""Local Mini App tests with synthetic Telegram data and no external services."""

import hmac
import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update, User
from PIL import Image
from sqlalchemy import select

from family_bot import main, mini
from family_bot.config import Settings
from family_bot.database import Database
from family_bot.models import Base, BudgetCycle, LedgerEntry, Member, MiniSession
from family_bot.services.cycles import get_current_cycle, seed_household
from family_bot.services.expense_ai import ExpenseInterpretation, ExpenseInterpreter
from family_bot.services.money import RateQuote
from family_bot.services.rates import RateService
from family_bot.services.receipts import ReceiptService
from family_bot.telegram.handlers import TelegramDependencies, build_router

TEST_TOKEN = "123456:synthetic-only"
HEADER = "X-Telegram-Init-Data"


def telegram_data(actor=42, *, age=0):
    # Telegram WebAppData test fixture. Only the synthetic local bot is used.
    fields = {
        "query_id": "fixture",
        "user": json.dumps({"id": actor, "first_name": "Тест"}, ensure_ascii=False),
        "auth_date": str(int(time()) - age),
    }
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    key = hmac.digest(b"WebAppData", TEST_TOKEN.encode(), "sha256")
    fields["hash"] = hmac.digest(key, check.encode(), "sha256").hex()
    return urlencode(fields)


@pytest.fixture
async def telegram(monkeypatch):
    settings = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        telegram_bot_token=TEST_TOKEN,
        telegram_allowed_chat_id=-101,
        telegram_owner_user_id=42,
        telegram_member_user_id=43,
    )
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with database.session_factory.begin() as session:
        family = await seed_household(session, settings, -101, 42, 43)
        session.add(Member(household_id=family.id, telegram_user_id=44, active=False))
        await seed_household(session, settings, -102, 45)
        await get_current_cycle(session, family, datetime.now(settings.timezone).date(), 5)

    rates = Mock(spec=RateService)
    rates.get_quote.side_effect = lambda session, currency, on_date: RateQuote(
        currency, on_date, Decimal(1), Decimal({"THB": 15, "KZT": 1}[currency])
    )
    interpreter = Mock(spec=ExpenseInterpreter)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()
    # ASGITransport does not start the bot's polling, receipt worker, or scheduler.
    app.state.deps = TelegramDependencies(
        settings, database.session_factory, rates, Mock(spec=ReceiptService), interpreter
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local.test/api/mini/",
            headers={HEADER: telegram_data()},
        ) as client:
            yield client, interpreter, database, family
    finally:
        await database.dispose()


async def message(client, text, request_id=None):
    response = await client.post(
        "action",
        json={"action": "message", "request_id": request_id or str(uuid4()), "text": text},
    )
    assert response.status_code == 200, response.text
    answer = response.json()["answer"]
    assert "<b>" not in answer and "<i>" not in answer
    return answer


def intent(kind, *, item=None, confidence=0.99, **fields):
    return ExpenseInterpretation(
        kind=kind,
        items=[{"confidence": confidence, **item}] if item else [],
        overall_confidence=confidence,
        **fields,
    )


def purchase():
    return intent(
        "expense",
        merchant="7-Eleven",
        item={"amount": 30, "currency": "THB", "category_key": "seven_eleven"},
    )


async def test_telegram_session_role_and_membership(telegram):
    client, interpreter, _, _ = telegram
    for actor, owner in [(42, True), (43, False)]:
        response = await client.get("state", headers={HEADER: telegram_data(actor)})
        assert response.status_code == 200
        assert response.json()["owner"] is owner
        assert response.headers["cache-control"] == "no-store"
    for data, status in [
        ("", 401),
        (telegram_data(age=3700), 401),
        (telegram_data(44), 403),  # inactive
        (telegram_data(45), 403),  # owner in a different family
        (telegram_data(46), 403),  # not a member
    ]:
        response = await client.get("state", headers={HEADER: data})
        assert response.status_code == status
    interpreter.interpret.assert_not_called()


async def test_resume_with_same_launch_voice_and_photo(telegram, monkeypatch, tmp_path):
    client, interpreter, database, _ = telegram
    app = client._transport.app
    app.state.deps.settings.receipt_storage_path = tmp_path
    initial = await client.get("state")
    key = initial.headers[mini.SESSION_HEADER]
    client.headers[mini.SESSION_HEADER] = key
    async with database.session_factory() as session:
        stored = (await session.scalars(select(MiniSession))).one()
        assert stored.token_digest != key
    start = datetime.now(UTC)

    class Clock(datetime):
        hours = 2

        @classmethod
        def now(cls, tz=None):
            return (start + timedelta(hours=cls.hours)).astimezone(tz)

    monkeypatch.setattr(mini, "datetime", Clock)
    for invalid in [
        {mini.SESSION_HEADER: ""},
        {mini.SESSION_HEADER: "old"},
        {HEADER: telegram_data(43)},
        {HEADER: telegram_data(42, age=10)},
    ]:
        assert (await client.get("state", headers=invalid)).status_code == 401
    assert (await client.get("state")).status_code == 200
    interpreter.transcribe.return_value = "30 бат в 7-Eleven"
    interpreter.interpret.return_value = purchase()
    files = {"audio": ("audio.ogg", b"test", "audio/ogg")}
    form = {"request_id": str(uuid4())}
    for _ in range(2):
        assert (await client.post("voice", data=form, files=files)).status_code == 200
    interpreter.transcribe.assert_awaited_once()
    assert len((await client.get("history")).json()["entries"]) == 1
    image = io.BytesIO()
    Image.new("RGB", (512, 512)).save(image, "JPEG")
    result = await client.post(
        "receipt",
        data={"request_id": str(uuid4())},
        files={"photo": ("test.jpg", image.getvalue(), "image/jpeg")},
    )
    assert result.status_code == 200, result.text
    rid = result.json()["receipt_id"]
    assert (await client.get(f"receipt/{rid}")).status_code == 200
    Clock.hours = 25
    assert (await client.get("history")).status_code == 401
    assert (await client.post("voice", data=form, files=files)).status_code == 401


async def test_family_launch_verified_member_and_private_turns(telegram):
    client, interpreter, database, family = telegram
    bot = AsyncMock()
    client._transport.app.state.runtime = SimpleNamespace(bot=bot)
    owner = await client.get("state")
    assert owner.json()["member_count"] == 2
    new_user = telegram_data(47)
    for actor, status in [(47, "left"), (48, "member"), (47, "kicked"), (44, "member")]:
        bot.get_chat_member.return_value = SimpleNamespace(
            user=SimpleNamespace(id=actor), status=status
        )
        data = telegram_data(44) if actor == 44 else new_user
        assert (await client.get("state", headers={HEADER: data})).status_code == 403
    bot.get_chat_member.return_value = SimpleNamespace(user=SimpleNamespace(id=47), status="member")
    initial = await client.get("state", headers={HEADER: new_user})
    assert initial.json()["member_count"] == 3 and not initial.json()["owner"]
    bot.get_chat_member.assert_awaited_with(-101, 47)
    newcomer = {HEADER: new_user, mini.SESSION_HEADER: initial.headers[mini.SESSION_HEADER]}
    interpreter.interpret.return_value = purchase()
    await message(client, "30 бат в 7-Eleven")
    mine = (await client.get("state")).json()
    other = (await client.get("state", headers=newcomer)).json()
    assert other["messages"] == [] and mine["messages"]
    assert other["spent"] == mine["spent"]
    assert other["entries"][0]["id"] == mine["entries"][0]["id"]
    assert mine["entries"][0]["author"] == "Вы"
    assert other["entries"][0]["author"] == "Тест"
    assert (await client.get("history", headers=newcomer)).json()["entries"] == other["entries"]
    async with database.session_factory.begin() as session:
        member = await session.scalar(
            select(Member).filter_by(household_id=family.id, telegram_user_id=47)
        )
        member.active = False
    assert (await client.get("history", headers=newcomer)).status_code == 403
    assert (await client.get("state", headers=newcomer)).status_code == 403


async def test_voice_correction_and_refund_share_context_and_replay_once(telegram):
    client, interpreter, _, _ = telegram
    client.headers[HEADER] = telegram_data(43)
    spoken = "Купил молоко за 30 бат в 7-Eleven"
    correction = "Нет, молоко стоило 40 бат"
    refund = "За молоко вернули 10 бат"
    interpreter.transcribe.return_value = spoken
    interpreter.interpret.side_effect = [
        purchase(),
        intent(
            "correction",
            target_entry_ref="T1",
            correction_scope="operation",
            item={"description": "Молоко", "amount": 40},
        ),
        intent("refund", target_entry_ref="T1", item={"amount": 10, "currency": "THB"}),
    ]
    payload = b"synthetic-audio"
    files = {"audio": ("audio.webm", payload, "audio/webm;codecs=opus")}
    form = {"request_id": str(uuid4())}
    first = await client.post("voice", data=form, files=files)
    assert first.status_code == 200, first.text
    assert "7-Eleven" in first.json()["answer"] and "450 ₸" in first.json()["answer"]
    assert (await client.post("voice", data=form, files=files)).json() == first.json()
    interpreter.transcribe.assert_awaited_once_with(
        payload, filename="voice.webm", mime_type="audio/webm"
    )
    fixed = await message(client, correction)
    assert "Молоко" in fixed and "40 THB" in fixed and "600 ₸" in fixed
    request_id = str(uuid4())
    returned = await message(client, refund, request_id)
    assert "Возврат" in returned and "10 THB" in returned and "150 ₸" in returned
    assert await message(client, refund, request_id) == returned
    calls = interpreter.interpret.await_args_list
    assert [call.args[0] for call in calls] == [spoken, correction, refund]
    assert "T1 | expense | Молоко" in calls[2].kwargs["previous_context"]

    state = (await client.get("state")).json()
    assert Decimal(str(state["spent"])) == 450
    assert [m["text"] for m in state["messages"] if m["role"] == "user"] == [
        spoken,
        correction,
        refund,
    ]
    assert [m["text"] for m in state["messages"] if m["role"] == "assistant"] == [
        first.json()["answer"],
        fixed,
        returned,
    ]
    history = (await client.get("history")).json()["entries"]
    assert len(history) == 2
    rows = {e["kind"]: e for e in history}
    assert rows["expense"]["title"] == "Молоко" and rows["expense"]["category"] == "7-Eleven"
    assert Decimal(str(rows["expense"]["refundable"])) == 30
    assert Decimal(str(rows["refund"]["kzt"])) == 150
    # Both members see the same balance, but have separate conversation histories.
    owner_state = (await client.get("state", headers={HEADER: telegram_data(42)})).json()
    assert owner_state["messages"] == [] and owner_state["spent"] == state["spent"]


async def test_voice_reimbursement_offsets_a_category_across_purchases_only_once(telegram):
    client, interpreter, database, family = telegram
    interpreter.interpret.return_value = intent("budget", item={"amount": 3000, "currency": "KZT"})
    await message(client, "Бюджет 3000 тенге")
    for amount in (40, 60):
        interpreter.interpret.return_value = intent(
            "expense", item={"amount": amount, "currency": "THB", "category_key": "cafe"}
        )
        await message(client, f"Кафе {amount} бат")
    purchases = (await client.get("history?kind=expense")).json()["entries"]
    assert len(purchases) == 2

    # The reimbursement exceeds either individual purchase and uses a different currency.
    item = {"amount": 975, "currency": "KZT", "category_key": "cafe", "description": "Доля за обед"}
    interpreter.interpret.return_value = intent("reimbursement", item=item)
    interpreter.transcribe.return_value = "Друг вернул за оба кафе 975 тенге"
    files = {"audio": ("test.ogg", b"synthetic", "audio/ogg")}
    data = {"request_id": str(uuid4())}
    first = await client.post("voice", data=data, files=files)
    assert first.status_code == 200 and "975" in first.json()["answer"]
    assert (await client.post("voice", data=data, files=files)).json() == first.json()
    interpreter.transcribe.assert_awaited_once()
    await message(client, "Убери эти 975 тенге из расходов на кафе")

    state = (await client.get("state")).json()
    assert Decimal(str(state["spent"])) == Decimal(str(state["all_spent"])) == 525
    assert Decimal(str(state["remaining"])) == 2475 and Decimal(str(state["income"])) == 0
    assert (await client.get("history?kind=expense")).json()["entries"] == purchases
    (credit,) = (await client.get("history?kind=refund")).json()["entries"]
    assert credit["category"] == "Кафе" and credit["author"] == "Вы"
    peer = (await client.get("state", headers={HEADER: telegram_data(43)})).json()
    assert peer["spent"] == state["spent"] and not peer["messages"]
    shared = next(row for row in peer["entries"] if row["id"] == credit["id"])
    assert shared["author"] == "Тест"
    async with database.session_factory() as session:
        row = await session.get(LedgerEntry, credit["id"])
        assert row.household_id == family.id and row.entry_type == "expense"
        assert row.amount_kzt == row.original_amount == -975 and row.original_currency == "KZT"
        assert row.reversal_of_id is None and row.receipt_id is None
        assert not await session.scalar(
            select(LedgerEntry.id).where(LedgerEntry.household_id != family.id)
        )
    interpreter.interpret.return_value = intent(
        "report", report_focus="category_status", report_category_key="cafe"
    )
    report = await message(client, "Сколько потратили на кафе за месяц?")
    assert "525 ₸" in report and "35 THB" in report
    context = interpreter.interpret.await_args.kwargs["previous_context"]
    assert "Already credited" in context and "category=cafe" in context


async def test_uncategorized_foreign_reimbursement_and_an_explicit_second_payment(telegram):
    client, interpreter, _, _ = telegram
    item = {"amount": 12, "currency": "THB"}
    interpreter.interpret.side_effect = [
        intent("reimbursement", item=item),
        intent("reimbursement", item=item, distinct_reimbursement=True),
        intent("report", report_focus="summary", report_period="today"),
    ]
    await message(client, "Из общих расходов вычти 12 бат, мне их вернули")
    await message(client, "Другой человек тоже возместил 12 бат, это ещё один перевод")
    report = await message(client, "Сколько потрачено сегодня?")
    assert "-360 ₸" in report
    rows = (await client.get("history?kind=refund")).json()["entries"]
    assert len(rows) == 2
    assert all(r["category"] is None and Decimal(str(r["kzt"])) == 180 for r in rows)


@pytest.mark.parametrize("item", [{"amount": 120}, {"currency": "THB"}])
async def test_incomplete_reimbursement_never_posts(telegram, item):
    client, interpreter, _, _ = telegram
    interpreter.interpret.return_value = intent("reimbursement", item=item)
    assert await message(client, "Мне компенсировали часть расходов")
    assert not (await client.get("history")).json()["entries"]


async def test_mixed_currency_share_does_not_rewrite_the_referenced_receipt(telegram):
    client, interpreter, _, _ = telegram
    interpreter.interpret.side_effect = [
        purchase(),
        intent("refund", target_entry_ref="T1", item={"amount": 140, "currency": "KZT"}),
    ]
    await message(client, "7/11 30 бат")
    before = (await client.get("history?kind=expense")).json()
    answer = await message(client, "За покупку друг скинул свою долю, 140 тенге")
    assert "140 ₸" in answer and "7-Eleven" in answer
    assert (await client.get("history?kind=expense")).json() == before
    assert Decimal(str((await client.get("state")).json()["spent"])) == 310


async def test_explicit_split_is_atomic_and_supports_equal_shares(telegram):
    client, interpreter, _, _ = telegram
    first = {"amount": 130, "currency": "KZT", "category_key": "cafe", "confidence": 1}
    second = {**first, "category_key": "mobile"}
    interpreter.interpret.side_effect = [
        ExpenseInterpretation(
            kind="reimbursement", items=[first, {**second, "amount": None}], overall_confidence=1
        ),
        ExpenseInterpretation(kind="reimbursement", items=[first, second], overall_confidence=1),
    ]
    await message(client, "За кафе дали 130 тенге и ещё кое-что за связь")
    assert not (await client.get("history")).json()["entries"]
    await message(client, "За связь тоже 130 тенге")
    assert Decimal(str((await client.get("state")).json()["spent"])) == -260
    assert len((await client.get("history?kind=refund")).json()["entries"]) == 2


async def test_chat_budget_and_all_time_question_include_the_correct_period(telegram):
    client, interpreter, database, family = telegram
    past = datetime.now(UTC) - timedelta(days=60)
    async with database.session_factory.begin() as session:
        closed = BudgetCycle(
            household_id=family.id,
            start_date=past.date(),
            end_date=past.date() + timedelta(days=29),
            status="closed",
        )
        session.add(closed)
        await session.flush()
        session.add(
            LedgerEntry(
                household_id=family.id,
                cycle_id=closed.id,
                entry_type="expense",
                original_amount=Decimal(100),
                original_currency="KZT",
                amount_kzt=Decimal(100),
                description="Архив",
                occurred_at=past,
            )
        )
    interpreter.interpret.side_effect = [
        intent("budget", item={"amount": 900, "currency": "KZT"}),
        purchase(),
        intent("report", report_focus="full", report_period="current_cycle"),
        intent("report", report_focus="summary", report_period="all_time"),
    ]
    assert "900 ₸" in await message(client, "Установи бюджет 900 тенге")
    answer = await message(client, "30 бат в 7-Eleven")
    assert "7-Eleven" in answer and "Осталось 450 ₸" in answer
    current = await message(client, "Сколько осталось от бюджета?")
    assert "450 из 900 ₸" in current and "Осталось 450 ₸" in current
    all_time = await message(client, "Сколько потратили за всё время?")
    assert "За всё время" in all_time and "550 ₸" in all_time
    state = (await client.get("state")).json()
    assert Decimal(str(state["remaining"])) == Decimal(str(state["spent"])) == 450
    assert Decimal(str(state["all_spent"])) == 550
    assert len((await client.get("history")).json()["entries"]) == 2


async def test_low_confidence_requests_clarification_without_posting(telegram):
    client, interpreter, _, _ = telegram
    clarification = "Уточните, сколько стоил кофе?"
    interpreter.interpret.return_value = intent(
        "expense",
        confidence=0.3,
        assistant_reply=clarification,
        item={"amount": 75, "currency": "THB", "category_key": "cafe"},
    )
    assert await message(client, "Кофе вроде 75 или 57 бат") == clarification
    state = (await client.get("state")).json()
    assert state["messages"][-1] == {"role": "assistant", "text": clarification}
    assert not state["entries"] and Decimal(str(state["spent"])) == 0


async def test_empty_audio_does_not_reach_transcription(telegram):
    client, interpreter, _, _ = telegram
    response = await client.post(
        "voice",
        data={"request_id": str(uuid4())},
        files={"audio": ("empty.ogg", b"", "audio/ogg")},
    )
    assert response.status_code == 422
    interpreter.transcribe.assert_not_awaited()


async def test_followups_are_read_only_and_do_not_resend_full_report(telegram):
    client, interpreter, _, _ = telegram
    answer = "На две покупки по 100 ₸ хватит. Останется 250 ₸."
    interpreter.interpret.side_effect = [
        intent("budget", item={"amount": 900, "currency": "KZT"}),
        purchase(),
        intent("report", report_focus="remaining"),
        intent("report", report_focus="dialogue", assistant_reply=answer),
    ]
    await message(client, "На месяц 900 тенге")
    await message(client, "30 бат в 7-Eleven")
    left = await message(client, "А сколько ещё можно потратить?")
    assert "Осталось 450 ₸" in left and len(left.splitlines()) == 1
    assert await message(client, "А если ещё два раза по сто тенге?") == answer
    assert left in interpreter.interpret.await_args.kwargs["previous_context"]
    assert len((await client.get("history")).json()["entries"]) == 1


async def test_telegram_launch_flow_and_webhook_disabled_for_polling(telegram, monkeypatch):
    client, interpreter, db, _ = telegram
    assert (await client.post("/telegram/webhook", json={})).status_code == 404
    settings = Settings(_env_file=None, coolify_url="https://budget.test")
    assert settings.webapp_url == "https://budget.test/app/"
    dispatcher = Dispatcher()
    dispatcher.include_router(
        build_router(
            TelegramDependencies(settings, db.session_factory, Mock(), Mock(), interpreter)
        )
    )
    send = AsyncMock()
    me = User(id=123456, is_bot=True, first_name="Тест", username="family_test_bot")
    monkeypatch.setattr(Bot, "get_me", AsyncMock(return_value=me))
    monkeypatch.setattr(Bot, "__call__", send)
    async with Bot(TEST_TOKEN) as bot:
        for chat, text in [(-101, "/start"), (43, "/start app")]:
            update = Update.model_validate(
                {
                    "update_id": abs(chat),
                    "message": {
                        "message_id": 10,
                        "date": int(time()),
                        "chat": {"id": chat, "type": "group" if chat < 0 else "private"},
                        "from": {"id": 43, "is_bot": False, "first_name": "Тест"},
                        "text": text,
                    },
                }
            )
            await dispatcher.feed_update(bot, update)
            button = send.await_args.args[0].reply_markup.inline_keyboard[0][0]
            if chat < 0:
                assert button.url == "https://t.me/family_test_bot?start=app"
            else:
                assert button.web_app.url == settings.webapp_url
    assert send.await_count == 2
    interpreter.interpret.assert_not_called()
    interpreter.interpret.assert_not_awaited()
