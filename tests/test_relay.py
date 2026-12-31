import asyncio
import hashlib
import secrets

import httpx
import pytest
from fastapi import FastAPI

from family_bot.services import relay


@pytest.fixture
async def worker(monkeypatch):
    token = secrets.token_hex(32)
    monkeypatch.setenv("HERMES_WORKER_SHA256", hashlib.sha256(token.encode()).hexdigest())
    monkeypatch.setattr(relay, "_queue", relay._Queue())
    monkeypatch.setattr(relay, "_POLL_SECONDS", 0.1)
    monkeypatch.setattr(relay, "_DEADLINE_SECONDS", 1)
    app = FastAPI()
    app.include_router(relay.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="https://local.test/api/relay/",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


async def test_disabled_until_configured(worker, monkeypatch):
    monkeypatch.delenv("HERMES_WORKER_SHA256")
    for value in (None, "malformed", "F" * 64, "a" * 63):
        if value:
            monkeypatch.setenv("HERMES_WORKER_SHA256", value)
        assert relay.get_status() == {"configured": False, "online": False}
        assert (await worker.post("take")).status_code == 404
        assert (await worker.post("result")).status_code == 404
        with pytest.raises(relay.RelayError):
            await relay.submit({})


async def test_authorization_before_request_body_and_no_echo(worker, caplog):
    correct = worker.headers.pop("authorization")
    payload = "private-payload"
    for value in (None, "Bearer " + secrets.token_hex(32), "Basic " + correct[7:]):
        headers = {"Authorization": value} if value else {}
        for endpoint in ("take", "result"):
            response = await worker.post(endpoint, content=payload, headers=headers)
            assert response.status_code == 401
            assert payload not in response.text and correct not in response.text
    assert not relay.get_status()["online"]
    response = await worker.post("result", headers={"Authorization": correct}, content=payload)
    assert response.status_code == 400
    assert payload not in response.text and correct not in response.text
    assert payload not in caplog.text and correct not in caplog.text


async def test_poll_then_submit_delivers_exactly_once(worker):
    assert relay.get_status() == {"configured": True, "online": False}
    waiting = asyncio.create_task(worker.post("take"))
    await asyncio.sleep(0)
    assert relay.get_status()["online"]
    payload = {"messages": [{"role": "user", "content": "покупка"}]}
    future = asyncio.create_task(relay.submit(payload))
    first = await waiting
    assert first.headers["cache-control"] == "no-store"
    assert first.status_code == 200
    job = first.json()
    assert job["payload"] == payload and len(job["id"]) == 32
    assert (await worker.post("take")).status_code == 204
    answer = {"choices": [{"message": {"content": "ok"}}]}
    reply = {"id": job["id"], "response": answer}
    response = await worker.post("result", json=reply)
    assert response.status_code == 204 and response.content == b""
    assert (await worker.post("result", json=reply)).status_code == 410
    assert await future == answer
    assert not relay._queue.jobs


async def test_distinct_replies_and_private_provider_failure(worker):
    jobs = [asyncio.create_task(relay.submit({"number": i})) for i in range(2)]
    await asyncio.sleep(0)
    claimed = [(await worker.post("take")).json() for _ in jobs]
    assert [job["payload"]["number"] for job in claimed] == [0, 1]
    failed = {"id": claimed[1]["id"], "error": "provider"}
    malformed = dict(failed, response={"private": "wrong"})
    assert (await worker.post("result", json=malformed)).status_code == 400
    assert (await worker.post("result", json=failed)).status_code == 204
    with pytest.raises(relay.RelayError):
        await jobs[1]
    reply = {"id": claimed[0]["id"], "response": {"ok": True}}
    assert (await worker.post("result", json=reply)).status_code == 204
    assert await jobs[0] == {"ok": True}
    assert not relay._queue.jobs


async def test_timeout_cancellation_stale_results_and_capacity(worker, monkeypatch):
    monkeypatch.setattr(relay, "_CAPACITY", 1)
    future = asyncio.create_task(relay.submit({"test": 1}))
    await asyncio.sleep(0)
    with pytest.raises(relay.RelayError):
        await relay.submit({})
    key = next(iter(relay._queue.jobs))
    assert (await worker.post("result", json={"id": key, "response": {}})).status_code == 410
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    assert not relay._queue.jobs
    monkeypatch.setattr(relay, "_DEADLINE_SECONDS", 0.025)
    future = asyncio.create_task(relay.submit({"test": 2}))
    job = (await worker.post("take")).json()
    assert job["payload"] == {"test": 2}
    with pytest.raises(relay.RelayError):
        await future
    reply = {"id": job["id"], "response": {}}
    assert (await worker.post("result", json=reply)).status_code == 410
    with pytest.raises(relay.RelayError):
        await relay.submit({})
    assert (await worker.post("take")).status_code == 204
    assert not relay._queue.jobs


async def test_limits_and_expired_worker_status(worker, monkeypatch):
    with pytest.raises(relay.RelayError):
        await relay.submit({"text": "я" * relay._MAX_JOB})
    response = await worker.post("result", content=b"x" * (relay._MAX_REPLY + 1))
    assert response.status_code == 413
    assert (await worker.post("take")).status_code == 204
    assert relay.get_status()["online"]
    monkeypatch.setattr(relay, "_ONLINE_SECONDS", 0)
    assert relay.get_status() == {"configured": True, "online": False}
    with pytest.raises(relay.RelayError):
        await relay.submit({})
