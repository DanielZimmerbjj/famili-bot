"""Voice withdrawal with a fee in the cash currency, without any external calls."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from test_mini_telegram import intent

from family_bot.models import BankTransfer, LedgerEntry
from family_bot.services import conversation

pytest_plugins = ("test_mini_telegram",)


@pytest.mark.parametrize("included", [True, False])
async def test_voice_atm_retains_fee_units_and_replays_once(telegram, monkeypatch, included):
    client, interpreter, db, family = telegram
    spoken = "Перевёл 415 тысяч тенге, снял 30 тысяч бат, комиссия 350 бат"
    if not included:
        spoken += " сверху"
    interpreter.transcribe.return_value = spoken
    interpreter.interpret.return_value = intent(
        "transfer",
        item={
            "source": "Карта",
            "destination": "Наличные",
            "debited": 415000,
            "source_currency": "KZT",
            "received": 30000,
            "destination_currency": "THB",
            "fee": 350,
            "fee_currency": "THB",
            "fee_included": included,
        },
    )
    save = AsyncMock(wraps=conversation.save_transfer)
    monkeypatch.setattr(conversation, "save_transfer", save)
    audio = {"audio": ("voice.m4a", b"synthetic voice", "audio/mp4")}
    form = {"request_id": str(uuid4())}
    response = await client.post("voice", data=form, files=audio)
    assert response.status_code == 200, response.text
    replay = await client.post("voice", data=form, files=audio)
    assert replay.status_code == 200 and replay.json() == response.json()
    interpreter.transcribe.assert_awaited_once()
    interpreter.interpret.assert_awaited_once()
    assert interpreter.interpret.await_args.args[0] == spoken
    save.assert_awaited_once()
    data = save.await_args.args[5]
    assert (data.debited, data.source_currency) == (415000, "KZT")
    assert (data.received, data.destination_currency) == (30000, "THB")
    assert (data.fee, data.fee_currency) == (350, "THB")
    assert data.fee_included is included
    async with db.session_factory() as session:
        (transfer,) = (await session.scalars(select(BankTransfer))).all()
        (entry,) = (await session.scalars(select(LedgerEntry))).all()
        assert transfer.entry_id == entry.id and transfer.household_id == family.id
        assert entry.entry_type == "expense" and entry.status == "posted"
