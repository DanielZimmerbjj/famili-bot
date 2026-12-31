"""The signed Mini App and Telegram share real queue, pricing and ledger code."""

from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from PIL import Image
from sqlalchemy import func, select
from test_mini_telegram import intent, message

from family_bot import main, mini
from family_bot.config import Settings
from family_bot.database import Database
from family_bot.models import BankTransfer, Base, Household, LedgerEntry, Receipt, ReceiptItem
from family_bot.services.cycles import seed_household
from family_bot.services.money import RateQuote
from family_bot.services.receipt_ai import ReceiptExtraction, ReceiptExtractionError
from family_bot.services.receipts import ReceiptWorker
from family_bot.telegram.handlers import pending_receipt_count


def photo(fmt="PNG"):
    stream = BytesIO()
    Image.new("RGB", (65, 80), "white").save(stream, format=fmt)
    return stream.getvalue()


def example():
    return ReceiptExtraction.model_validate(
        dict(
            document_type="receipt",
            merchant="7-Eleven",
            purchased_at=None,
            currency="THB",
            subtotal="50",
            discount="5",
            tax="0",
            total="45",
            warnings=[],
            overall_confidence=0.98,
            items=[
                dict(
                    raw_name=raw,
                    name_ru=ru,
                    quantity="1",
                    unit_price=p,
                    line_total=p,
                    category_key="groceries_household",
                    subcategory_key=None,
                    confidence=0.99,
                )
                for raw, ru, p in [("นม", "Молоко", "35"), ("น้ำ", "Вода", "15")]
            ],
        )
    )


@pytest.fixture
async def env(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None, receipt_storage_path=tmp_path, database_url="sqlite+aiosqlite:///:memory:"
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    db = Database(settings)
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with db.session_factory.begin() as s:
        home = await seed_household(s, settings, -112, 11, 22)
        second = await seed_household(s, settings, -113, 33)
    app = main.create_app()
    bot = AsyncMock()
    extractor = SimpleNamespace(
        schema_version="test", extract=AsyncMock(return_value=(example(), "test"))
    )
    rates = AsyncMock()
    rates.get_quote.return_value = RateQuote("THB", None, Decimal("1"), Decimal("13.32"))
    worker = ReceiptWorker(settings, db.session_factory, bot, extractor, rates)
    app.state.deps = SimpleNamespace(session_factory=db.session_factory, settings=settings)
    t = SimpleNamespace(
        actor=11,
        home=home.id,
        other=second.id,
        bot=bot,
        worker=worker,
        app=app,
        extractor=extractor,
        db=db,
    )

    async def member():
        async with db.session_factory() as s:
            return await s.get(Household, t.home), t.actor, t.actor == 11

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://example.test/api/mini/"
    ) as client:
        t.client = client

        async def send(request_id=None, img=None, translate=False, caption=""):
            return await client.post(
                "receipt",
                files={
                    "photo": (
                        "../../fake.jpg",
                        photo() if img is None else img,
                        "application/octet-stream",
                    )
                },
                data={
                    "request_id": request_id or str(uuid4()),
                    "caption": caption,
                    "translate_only": str(translate).lower(),
                },
            )

        t.send = send
        t.member = member
        app.dependency_overrides[mini.principal] = member
        yield t
    await db.dispose()


async def run_one(t, receipt_id):
    assert await t.worker._claim_next() == receipt_id
    await t.worker._process(receipt_id)
    assert await t.worker._claim_confirmation() is None
    t.bot.send_message.assert_not_awaited()
    t.bot.download.assert_not_awaited()
    return (await t.client.get("receipt/" + receipt_id)).json()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "HEIF", "WEBP", "AVIF", "TIFF", "GIF", "BMP"])
async def test_mini_real_queue_and_replays(env, fmt):
    t = env
    data = photo(fmt)
    key = str(uuid4())

    async def upload():
        return (await t.send(key, data, caption="Еда")).json()

    response = await upload()
    assert response["status"] == "processing"
    assert (await upload()) == response
    rid = response["receipt_id"]
    assert (await t.send(img=data)).json()["receipt_id"] == rid
    assert (await t.send(key, b"invalid")).status_code == 422
    assert (await t.send(key, data, translate=True)).status_code == 409
    final = await run_one(t, rid)
    assert final["status"] == "posted", final
    assert "Молоко — 35 THB" in final["answer"] and "Вода — 15 THB" in final["answer"]
    assert "−5 THB" in final["answer"] and "599.40 ₸" in final["answer"]
    assert (await upload()) == final
    assert (await t.send(img=data)).json()["status"] == "duplicate"
    assert t.extractor.extract.await_args.kwargs["caption"] == "Еда"
    assert await t.worker._claim_next() is None
    state = (await t.client.get("state")).json()
    assert state["messages"][-1]["text"] == final["answer"]
    assert len(state["entries"]) == 1
    assert "Молоко" in state["entries"][0]["receipt_text"]
    assert float(state["spent"]) == 599.4
    async with t.db.session_factory() as session:
        assert await session.scalar(select(func.count(ReceiptItem.id))) == 2
    t.actor = 22
    assert (await t.client.get("receipt/" + rid)).status_code == 404
    assert (await t.send(img=data)).json()["status"] == "duplicate"
    t.home = t.other
    t.actor = 33
    assert (await t.client.get("receipt/" + rid)).status_code == 404
    assert (await t.send(img=data)).json()["status"] == "processing"


async def test_only_translate_then_post(env):
    t = env
    rid = (await t.send(translate=True)).json()["receipt_id"]
    await t.worker._claim_next()
    await t.worker._recover_inflight()
    final = await run_one(t, rid)
    assert final["status"] == "translated" and "без списания" in final["answer"]
    assert "Молоко" in final["answer"]
    assert not (await t.client.get("history")).json()["entries"]
    async with t.db.session_factory() as s:
        assert await pending_receipt_count(s, (await s.get(Receipt, rid)).cycle_id) == 0
    rid = (await t.send()).json()["receipt_id"]
    assert (await run_one(t, rid))["status"] == "posted"


@pytest.mark.parametrize("failure", ["not_receipt", "bad_totals", "api_error"])
async def test_failure_does_not_post_or_block_month(env, failure):
    t = env
    if failure == "api_error":
        t.extractor.extract.side_effect = ReceiptExtractionError("internal test", retryable=True)
    elif failure == "bad_totals":
        t.extractor.extract.return_value[0].total = 12345
    else:
        t.extractor.extract.return_value[0].document_type = "other"
    rid = (await t.send()).json()["receipt_id"]
    result = await run_one(t, rid)
    assert result["status"] == "failed" and "не записан" in result["answer"]
    assert "internal test" not in result["answer"]
    async with t.db.session_factory() as s:
        assert not await s.scalar(select(func.count(LedgerEntry.id)))
        assert not await pending_receipt_count(s, (await s.get(Receipt, rid)).cycle_id)
    assert (await t.send()).json()["status"] == "processing"


async def test_auth_size_malformed(env):
    t = env
    t.app.dependency_overrides.clear()
    assert (await t.send()).status_code == 401
    assert (await t.client.get("receipt/" + str(uuid4()))).status_code == 401
    assert (await t.client.post("transfer/quote", json={})).status_code == 401
    t.app.dependency_overrides[mini.principal] = t.member
    for payload in [b"", b"unreadable"]:
        assert (await t.send(img=payload)).status_code == 422
    assert (await t.send(img=b"0" * (mini.MAX_PHOTO + 1))).status_code == 413
    assert (await t.send(img=b"0" * (mini.MAX_PHOTO + 32769))).status_code == 413
    assert (await t.send(caption="т" * 501)).status_code == 422
    assert (await t.send("wrong-id")).status_code == 422
    assert await t.worker._claim_next() is None


def atm(t, billed=True, included=True, fee="350"):
    slip = dict(
        debited="415000" if billed else None,
        source_currency="KZT" if billed else None,
        fee=fee,
        fee_currency="THB" if fee else None,
        fee_included=included,
    )
    ex = example().model_dump()
    ex.update(
        merchant="ATM",
        document_type="withdrawal",
        withdrawal=slip,
        items=[],
        subtotal=None,
        discount="0",
        total="30000",
    )
    t.extractor.extract.return_value = (ReceiptExtraction.model_validate(ex), "test")
    t.worker.rate_service.get_quote.side_effect = lambda session, currency, day: RateQuote(
        currency, day, Decimal(1), Decimal("13.32") if currency == "THB" else Decimal(1)
    )
    t.app.state.deps.rate_service = t.worker.rate_service
    t.app.state.deps.expense_interpreter = AsyncMock()
    return t.app.state.deps.expense_interpreter


@pytest.mark.parametrize(
    ("included", "loss", "cost"), [(True, 10738, 15400), (False, 15400, 20062)]
)
async def test_atm_real_ledger_fee_in_cash_currency(env, included, loss, cost):
    t = env
    atm(t, included=included)
    rid = (await t.send(translate=True)).json()["receipt_id"]
    translated = await run_one(t, rid)
    assert translated["status"] == "translated"
    assert "30 000 THB" in translated["answer"] and "350 THB" in translated["answer"]
    assert not (await t.client.get("history")).json()["entries"]
    rid = (await t.send(caption="Списали 415 тысяч тенге")).json()["receipt_id"]
    result = await run_one(t, rid)
    assert result["status"] == "posted", result
    assert "350 THB" in result["answer"] and "415 000 KZT" in result["answer"]
    assert (await t.send()).json()["status"] == "duplicate"
    state = (await t.client.get("state")).json()
    (entry,) = state["entries"]
    assert Decimal(str(entry["kzt"])) == Decimal(str(state["spent"])) == cost
    data = entry["transfer"]
    assert data["fee_currency"] == "THB" and data["fee_included"] is included
    assert Decimal(str(data["fee_kzt"])) == 4662 and Decimal(str(data["loss_kzt"])) == loss
    assert round(float(data["actual_rate"]), 7) == round(415000 / (30350 if included else 30000), 7)
    assert data["editable"]
    async with t.db.session_factory() as s:
        assert not await pending_receipt_count(s, (await s.get(Receipt, rid)).cycle_id)


async def test_atm_missing_debit_then_reply_scoped_to_actor(env):
    t = env
    interpreter = atm(t, billed=False)
    rid = (await t.send()).json()["receipt_id"]
    pending = await run_one(t, rid)
    assert pending["status"] == "atm_pending" and "Сколько" in pending["answer"]
    assert not (await t.client.get("history")).json()["entries"]
    interpreter.interpret.return_value = intent(
        "transfer",
        target_entry_ref="ATM",
        item=dict(debited=415000, source_currency="KZT", received=9999, fee=0),
    )
    t.actor = 22
    assert "устарел" in await message(t.client, "415 тысяч тенге")
    assert "PENDING_ATM" not in interpreter.interpret.await_args.kwargs["previous_context"]
    t.actor = 11
    answer = await message(t.client, "415 тысяч тенге")
    assert "PENDING_ATM" in interpreter.interpret.await_args.kwargs["previous_context"]
    assert "Снятие записано" in answer and "15 400 ₸" in answer
    assert "устарел" in await message(t.client, "415 тысяч тенге")
    assert (await t.send()).json()["status"] == "duplicate"
    async with t.db.session_factory() as s:
        (row,) = (await s.scalars(select(BankTransfer))).all()
        assert row.received == 30000 and row.fee == 350 and row.fee_currency == "THB"
        assert (await s.get(Receipt, rid)).status == "atm_recorded"


async def test_telegram_atm_slip_delivers_one_answer(env):
    t = env
    atm(t)
    async with t.db.session_factory.begin() as s:
        home, actor, _ = await t.member()
        cycle = (await s.scalars(select(mini.BudgetCycle).filter_by(household_id=t.home))).first()
        if not cycle:
            from datetime import datetime

            cycle = await mini.open_cycle(
                s, home, t.worker.settings, datetime.now(t.worker.settings.timezone)
            )
        from family_bot.services.receipts import ReceiptService

        created = await ReceiptService(t.worker.settings).enqueue(
            s,
            home,
            cycle.id,
            -112,
            10,
            actor,
            "file",
            "unique",
            "image/png",
            None,
            caption="Списано 415000 KZT",
        )
        rid = created.receipt.id
    t.bot.download.side_effect = lambda file, destination: destination.write(photo())
    assert await t.worker._claim_next() == rid
    await t.worker._process(rid)
    assert t.extractor.extract.await_args.kwargs["caption"] == "Списано 415000 KZT"
    assert await t.worker._claim_confirmation() == rid
    await t.worker._send_confirmation(rid)
    assert "15 400 ₸" in t.bot.send_message.await_args.args[1]
    assert await t.worker._claim_confirmation() is None
    assert len((await t.client.get("history")).json()["entries"]) == 1
