"""Exercise the Mini App and Hermes parser with synthetic audio and provider replies."""

import json
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from family_bot.services import relay
from family_bot.services.expense_ai import ExpenseInterpreter

pytest_plugins = ("test_mini_telegram",)


@pytest.fixture
async def voice(telegram, monkeypatch):
    client, interpreter, _, _ = telegram
    parser = ExpenseInterpreter("test", "test", "test", "test", "THB")
    interpreter.interpret.side_effect = parser.interpret
    submit = AsyncMock()
    monkeypatch.setattr(relay, "enabled", lambda: True)
    monkeypatch.setattr(relay, "submit", submit)
    try:
        yield client, interpreter, submit
    finally:
        await parser.client.close()


def reply(kind, **item):
    result = {"kind": kind, "overall_confidence": 0.99, "items": [{"confidence": 0.99, **item}]}
    message = {"role": "assistant", "content": json.dumps({"result": result})}
    return {"choices": [{"finish_reason": "stop", "message": message}]}


async def dictate(client, request_id=None):
    return await client.post(
        "voice",
        data={"request_id": request_id or str(uuid4())},
        files={"audio": ("voice.webm", b"synthetic audio", "audio/webm;codecs=opus")},
    )


@pytest.mark.parametrize("deposit", [0, 10000])
async def test_voice_creates_editable_goal_and_posts_only_explicit_deposit(voice, deposit):
    client, interpreter, submit = voice
    before = (await client.get("state")).json()
    today = date.fromisoformat(before["today"])
    due = date(today.year + (today.month >= 6), 6, 1)
    spoken = "Хочу накопить на велосипед 150 тысяч тенге к июню"
    item = dict(
        goal_name="Велосипед", target_amount=150000, target_currency="KZT", goal_due_date=str(due)
    )
    if deposit:
        spoken += ", уже отложил 10 тысяч тенге"
        item.update(amount=deposit, currency="KZT")
    interpreter.transcribe.return_value = spoken
    submit.return_value = reply("goal_contribution" if deposit else "goal_target", **item)
    request_id = str(uuid4())
    response = await dictate(client, request_id)
    assert response.status_code == 200, response.text
    answer = response.json()["answer"]
    assert "Велосипед" in answer and "150 000" in answer and f"{due:%d.%m.%Y}" in answer
    assert (await dictate(client, request_id)).json() == response.json()
    interpreter.transcribe.assert_awaited_once()
    submit.assert_awaited_once()
    system, user = submit.await_args.args[0]["messages"]
    assert "goal_due_date" in system["content"] and "хочу накопить" in system["content"]
    context = json.loads(user["content"])
    assert context["message"] == spoken and f"Today {today}" in context["context"]

    state = (await client.get("state")).json()
    (goal,) = [g for g in state["goals"] if g["name"] == "Велосипед"]
    assert Decimal(str(goal["target"])) == 150000 and goal["due"] == str(due)
    assert Decimal(str(goal["saved"])) == Decimal(str(state["saved"])) == deposit
    assert state["spent"] == before["spent"] and state["income"] == before["income"]
    assert [entry["kind"] for entry in state["entries"]] == (["saving"] if deposit else [])
    assert [msg["text"] for msg in state["messages"]] == [spoken, answer]

    updated = await client.post(
        "action",
        json={
            "action": "goal",
            "request_id": str(uuid4()),
            "id": goal["id"],
            "text": "Горный велосипед",
            "amount": "160000",
            "due": str(due.replace(month=8)),
        },
    )
    assert updated.status_code == 200, updated.text
    after = (await client.get("state")).json()
    assert len(after["goals"]) == len(before["goals"]) + 1
    (edited,) = [g for g in after["goals"] if g["id"] == goal["id"]]
    assert edited["name"] == "Горный велосипед" and edited["due"] == str(due.replace(month=8))
    assert Decimal(str(edited["target"])) == 160000 and Decimal(str(edited["saved"])) == deposit
    assert after["entries"] == state["entries"]


async def test_voice_can_reschedule_without_changing_target_and_reprice_without_losing_due(voice):
    client, interpreter, submit = voice
    interpreter.transcribe.side_effect = [
        "Создай цель на поездку 200 тысяч тенге",
        "Запланируй поездку на 10 июля 2032 года",
        "Измени сумму цели на поездку на 225 тысяч тенге",
    ]
    submit.side_effect = [
        reply("goal_target", goal_name="Поездка", target_amount=200000),
        reply("goal_update", goal_name="Поездка", goal_due_date="2032-07-10"),
        reply("goal_update", goal_name="Поездка", target_amount=225000),
    ]
    goals = []
    for _ in range(3):
        response = await dictate(client)
        assert response.status_code == 200, response.text
        state = (await client.get("state")).json()
        assert not state["entries"]
        (goal,) = [g for g in state["goals"] if g["name"] == "Поездка"]
        goals.append(goal)
    assert len({g["id"] for g in goals}) == 1
    assert [g["due"] for g in goals] == [None, "2032-07-10", "2032-07-10"]
    assert [Decimal(str(g["target"])) for g in goals] == [200000, 200000, 225000]


async def test_incomplete_goal_waits_for_clarification_and_keeps_voice_context(voice):
    client, interpreter, submit = voice
    spoken = "Создай цель на скутер"
    interpreter.transcribe.side_effect = [spoken, "Сто тысяч тенге"]
    submit.side_effect = [
        reply("goal_target", goal_name="Скутер"),
        reply("goal_target", goal_name="Скутер", target_amount=100000),
    ]
    question = (await dictate(client)).json()["answer"]
    assert "сумму" in question
    state = (await client.get("state")).json()
    assert not state["entries"] and not any(g["name"] == "Скутер" for g in state["goals"])
    assert (await dictate(client)).status_code == 200
    context = json.loads(submit.await_args.args[0]["messages"][1]["content"])["context"]
    assert spoken in context and question in context
    state = (await client.get("state")).json()
    (goal,) = [g for g in state["goals"] if g["name"] == "Скутер"]
    assert Decimal(str(goal["target"])) == 100000 and not state["entries"]


async def test_invalid_goal_deadline_leaves_no_goal_or_deposit(voice):
    client, interpreter, submit = voice
    interpreter.transcribe.return_value = "На камеру внеси 1000 тенге к 31 февраля"
    submit.return_value = reply(
        "goal_contribution",
        goal_name="Камера",
        amount=1000,
        currency="KZT",
        goal_due_date="2032-02-31",
    )
    before = (await client.get("state")).json()
    response = await dictate(client)
    assert response.is_error
    after = (await client.get("state")).json()
    assert before["goals"] == after["goals"] and not after["entries"]
