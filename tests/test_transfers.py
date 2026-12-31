"""Synthetic account movements through the ledger and Telegram Mini App."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from test_mini_telegram import intent, message

from family_bot.models import AuditLog, BankTransfer, BudgetCycle, LedgerEntry
from family_bot.services.ledger import LedgerError
from family_bot.services.money import RateQuote
from family_bot.services.plan import totals
from family_bot.services.transfers import TransferInput, quote_transfer, save_transfer

pytest_plugins = ("test_mini_telegram",)

MOVEMENT = dict(
    source="Kaspi",
    destination="Наличные",
    debited=156000,
    source_currency="KZT",
    received=10000,
    destination_currency="THB",
    fee=1000,
    fee_currency="KZT",
)


class Rates:
    async def get_quote(self, session, currency, day):
        nominal, value = {"KZT": (1, 1), "THB": (10, 150), "USD": (1, 500)}[currency]
        return RateQuote(currency, day, Decimal(nominal), Decimal(value))


def transfer(**changes):
    if "source_currency" in changes:
        changes.setdefault("fee_currency", changes["source_currency"])
    return TransferInput.model_validate({**MOVEMENT, **changes})


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, (1000, 1000, 5000, "15.5", "15")),
        (dict(debited=150000), (1000, 1000, 0, "14.9", "15")),
        (dict(debited=312, fee=2, source_currency="USD"), (2, 1000, 5000, "0.031", "0.03")),
        (dict(debited=10100, fee=0, source_currency="бат"), (100, 1500, 0, "1", "1")),
        (dict(debited=10000, fee=0, source_currency="THB"), (0, 0, 0, "1", "1")),
    ],
)
async def test_preview_in_source_units_excludes_the_fee_from_exchange_loss(fields, expected):
    quote = await quote_transfer(None, Rates(), transfer(**fields), date(2030, 3, 1))
    keys = ("fee", "fee_kzt", "loss_kzt", "actual_rate", "reference_rate")
    assert quote == {k: Decimal(v) for k, v in zip(keys, expected, strict=True)}


@pytest.mark.parametrize(
    "fields", [dict(debited=1000), dict(debited=12000), dict(debited=9000, fee=0)]
)
async def test_inconsistent_movements_rejected(fields):
    with pytest.raises(LedgerError):
        await quote_transfer(
            None, Rates(), transfer(source_currency="THB", **fields), date(2030, 3, 1)
        )


def test_only_raw_movement_fields_allowed():
    with pytest.raises(ValidationError):
        transfer(loss_kzt=0)


async def test_edit_reverses_previous_cost_and_keeps_zero_transfer_editable(telegram):
    _, _, db, family = telegram
    factory = db.session_factory
    async with factory.begin() as session:
        cycle = await session.scalar(select(BudgetCycle).filter_by(household_id=family.id))
        summary = await save_transfer(session, Rates(), family, cycle, 42, transfer())
        row = await session.scalar(select(BankTransfer))
        assert row.loss_kzt == 5000 and row.fee_kzt == 1000 and row.reference_rate == 15
        assert "15,5 KZT" in summary and "6 000 ₸" in summary
        first_id = row.entry_id
        first = await session.get_one(LedgerEntry, first_id)
        assert first.amount_kzt == first.original_amount == first.envelope_amount == 6000
        assert "комиссия 1 000" in first.description and "курсе 5 000" in first.description
    async with factory.begin() as session:
        data = transfer(debited=150000, fee=0)
        await save_transfer(session, Rates(), family, cycle, 43, data, row.id)
        changed = await session.get_one(BankTransfer, row.id)
        zero = await session.get_one(LedgerEntry, changed.entry_id)
        assert zero.status == "posted" and zero.reversal_of_id == first_id
        assert zero.amount_kzt == zero.original_amount == zero.envelope_amount == 0
        assert (await session.get_one(LedgerEntry, first_id)).status == "reversed"
        assert await totals(session, family.id) == {"expense": 0}
    async with factory.begin() as session:
        await save_transfer(session, Rates(), family, cycle, 42, transfer(debited=151000), row.id)
        (posted,) = (await session.scalars(select(LedgerEntry).filter_by(status="posted"))).all()
        assert posted.reversal_of_id == zero.id and posted.amount_kzt == 1000
        assert await totals(session, family.id) == {"expense": 1000}
        audits = list(await session.scalars(select(AuditLog).filter_by(entity_id=row.id)))
        assert len(audits) == 3
        assert {log.after_data["entry_id"] for log in audits} == {first_id, zero.id, posted.id}


async def test_forbidden_edit_does_not_remove_existing_fee(telegram):
    _, _, db, family = telegram
    factory = db.session_factory
    async with factory.begin() as session:
        cycle = await session.scalar(select(BudgetCycle).filter_by(household_id=family.id))
        await save_transfer(session, Rates(), family, cycle, 42, transfer())
        row = await session.scalar(select(BankTransfer))
        session.add(
            LedgerEntry(
                household_id=family.id,
                cycle_id=cycle.id,
                entry_type="expense",
                description="Возврат комиссии",
                original_amount=-100,
                original_currency="KZT",
                amount_kzt=-100,
                reversal_of_id=row.entry_id,
            )
        )
    async with factory.begin() as session:
        with pytest.raises(LedgerError, match="возвратом"):
            await save_transfer(session, Rates(), family, cycle, 42, transfer(), row.id)
        with pytest.raises(LedgerError, match="не найден"):
            await save_transfer(session, Rates(), family, cycle, 42, transfer(), str(uuid4()))
        assert (await session.get_one(LedgerEntry, row.entry_id)).status == "posted"
        (await session.get_one(BudgetCycle, cycle.id)).status = "closed"
    async with factory.begin() as session:
        with pytest.raises(LedgerError, match="закрыт"):
            await save_transfer(session, Rates(), family, cycle, 42, transfer(), row.id)
        assert await totals(session, family.id) == {"expense": 5900}


async def test_voice_withdrawal_replay_clarification_and_correction(telegram):
    client, interpreter, db, family = telegram
    interpreter.transcribe.return_value = (
        "С Kaspi списали 156000 тенге, включая 1000 комиссии, снял 10000 бат."
    )
    interpreter.interpret.side_effect = [
        intent("transfer", item=MOVEMENT),
        intent("transfer", item={"received": 5000, "destination_currency": "THB"}),
        intent("correction", item={"amount": 500}, target_entry_ref="T1"),
        intent("transfer", item=MOVEMENT, target_entry_ref="T1"),
    ]
    audio = {"audio": ("voice.m4a", b"synthetic voice", "audio/mp4")}
    form = {"request_id": str(uuid4())}
    response = await client.post("voice", data=form, files=audio)
    assert response.status_code == 200, response.text
    assert "6 000 ₸" in response.json()["answer"]
    assert (await client.post("voice", data=form, files=audio)).json() == response.json()
    interpreter.transcribe.assert_awaited_once()
    assert "Уточните" in await message(client, "Снял 5000 бат")
    assert "истории" in await message(client, "Исправь комиссию предыдущего перевода")
    assert "истории" in await message(client, "Исправь снятие")
    async with db.session_factory() as session:
        (row,) = (await session.scalars(select(BankTransfer))).all()
        assert row.debited == 156000 and row.fee == 1000 and row.received == 10000
        assert await totals(session, family.id) == {"expense": 6000}


async def test_mini_transfer_form_and_history_keep_both_sides_and_one_expense(telegram):
    client, interpreter, _, _ = telegram
    preview = await client.post("transfer/quote", json=MOVEMENT)
    assert preview.status_code == 200, preview.text
    assert Decimal(str(preview.json()["loss_kzt"])) == 5000
    assert not (await client.get("history")).json()["entries"]
    form = {"action": "transfer", "request_id": str(uuid4()), "transfer": MOVEMENT}
    created = await client.post("action", json=form)
    assert created.status_code == 200, created.text
    assert (await client.post("action", json=form)).json() == created.json()
    (entry,) = (await client.get("history")).json()["entries"]
    details = entry["transfer"]
    assert details["editable"] and not entry["editable"] and not entry["refundable"]
    assert Decimal(str(details["actual_rate"])) == Decimal("15.5")
    assert Decimal(str(details["reference_rate"])) == 15
    assert Decimal(str(details["fee_kzt"])) + Decimal(str(details["loss_kzt"])) == 6000
    for action in ("refund", "edit"):
        blocked = await client.post(
            "action",
            json={"action": action, "request_id": str(uuid4()), "id": entry["id"], "amount": "1"},
        )
        assert blocked.status_code == 422
    form.update(
        id=details["id"],
        version_id=details["entry_id"],
        request_id=str(uuid4()),
        transfer=dict(MOVEMENT, fee=0, debited=150000),
    )
    preview = await client.post(
        "transfer/quote", params={"id": details["id"]}, json=form["transfer"]
    )
    assert preview.status_code == 200 and Decimal(str(preview.json()["loss_kzt"])) == 0
    assert Decimal(str((await client.get("state")).json()["spent"])) == 6000
    changed = await client.post("action", json=form)
    assert changed.status_code == 200, changed.text
    stale = await client.post("action", json={**form, "request_id": str(uuid4())})
    assert stale.status_code == 422 and "уже изменён" in stale.text
    state = (await client.get("state")).json()
    (edited,) = state["entries"]
    assert edited["transfer"]["id"] == details["id"] and edited["transfer"]["editable"]
    assert Decimal(str(edited["kzt"])) == Decimal(str(state["spent"])) == 0
    interpreter.interpret.return_value = intent(
        "correction", item={"amount": 100}, target_entry_ref="T1"
    )
    assert "истории" in await message(client, "Исправь перевод")
    assert "T1 | transfer" in interpreter.interpret.await_args.kwargs["previous_context"]
