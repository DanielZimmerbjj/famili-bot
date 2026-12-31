"""Local-only checks for the standalone worker and its actual application contract."""

import hashlib
import importlib.util
import json
import stat
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from family_bot.services import hermes
from family_bot.services.expense_ai import ExpenseInterpretation

spec = importlib.util.spec_from_file_location(
    "hermes_worker", Path(__file__).parents[1] / "deploy" / "hermes_worker.py"
)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


@pytest.fixture
def env(monkeypatch, tmp_path):
    token = tmp_path / "worker"
    gateway = tmp_path / "gateway"
    gateway.write_text("local-token")
    monkeypatch.delenv("FAMILY_RELAY_TOKEN", raising=False)
    monkeypatch.delenv("HERMES_MODEL", raising=False)
    monkeypatch.setenv("FAMILY_RELAY_TOKEN_FILE", str(token))
    monkeypatch.setenv("FAMILY_RELAY_URL", "https://relay.example/")
    monkeypatch.setenv("HERMES_BASE_URL", "http://hermes:8643/v1")
    monkeypatch.setenv("HERMES_TOKEN_FILE", str(gateway))
    return token


def test_pairing_survives_restart_without_echoing_tokens(env, capsys):
    first = worker.Config.load()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert env.read_text() == first.token and len(first.token) == 64
    assert first.token not in repr(first)
    digest = hashlib.sha256(first.token.encode()).hexdigest()
    assert capsys.readouterr().out == f"Family Budget worker fingerprint: {digest}\n"
    assert worker.Config.load().token == first.token
    env.write_text("invalid")
    with pytest.raises(worker.InvalidRequest):
        worker.Config.load()
    assert env.read_text() == "invalid"


def test_token_env_takes_precedence(env, monkeypatch):
    monkeypatch.setenv("FAMILY_RELAY_TOKEN", "a4" * 32)
    assert worker.Config.load().token == "a4" * 32
    assert not env.exists()


@pytest.mark.parametrize("url", ["http://unsafe", "https://login:pass@test", "https://x/path"])
def test_invalid_relay_origin(env, monkeypatch, url):
    monkeypatch.setenv("FAMILY_RELAY_URL", url)
    with pytest.raises(worker.InvalidRequest):
        worker.Config.load()


@pytest.fixture
async def job(monkeypatch):
    content = json.dumps({"result": {"kind": "report", "items": [], "overall_confidence": 0.9}})
    reply = {
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}]
    }
    submit = AsyncMock(return_value=reply)
    monkeypatch.setattr(hermes.relay, "enabled", lambda: True)
    monkeypatch.setattr(hermes.relay, "submit", submit)
    await hermes.generate_structured(
        instructions="test", context={"message": "private message"}, schema=ExpenseInterpretation
    )
    return {"id": "f" * 32, "payload": submit.await_args.args[0]}, reply


def test_real_payload_and_separate_credentials(env, job, monkeypatch):
    config = worker.Config.load()
    task, reply = job
    seen = []

    def request(server, path, *, token=None, body=None, **kw):
        seen.append(path)
        if server == ("https", "relay.example", None):
            assert token == config.token
            if path == "/api/relay/take":
                assert body == {} and kw["timeout"] > 20
                config.token_file.write_text("rotated")
                return 200, task
            assert path == "/api/relay/result" and body == {"id": task["id"], "response": reply}
            if seen.count(path) == 1:
                raise TimeoutError
            return 410, None
        assert server == ("http", "hermes", 8643)
        if path == "/healthz":
            assert token is None and body is None
            return 200, {"ok": True, "transport": "provider"}
        assert path == "/v1/chat/completions" and token == "rotated" and body == task["payload"]
        return 200, {**reply, "private_metadata": "do not forward"}

    monkeypatch.setattr(worker, "request", request)
    monkeypatch.setattr(worker.time, "sleep", Mock())
    worker.run_once(config)
    assert seen.count("/v1/chat/completions") == 1 and seen.count("/api/relay/result") == 2


@pytest.mark.parametrize("field", ["model", "tools", "stream", "system", "schema"])
def test_reject_unexpected_requests(env, job, monkeypatch, capsys, field):
    config = worker.Config.load()
    task, _ = job
    payload = task["payload"]
    if field == "system":
        payload["messages"][0]["content"] = "unrelated"
    elif field == "schema":
        payload["response_format"]["json_schema"]["name"] = "other"
    else:
        payload[field] = True
    request = Mock(
        side_effect=[(200, {"ok": True, "transport": "provider"}), (200, task), (204, None)]
    )
    monkeypatch.setattr(worker, "request", request)
    worker.run_once(config)
    assert [call.args[1] for call in request.call_args_list] == [
        "/healthz",
        "/api/relay/take",
        "/api/relay/result",
    ]
    assert request.call_args.kwargs["body"] == {"id": task["id"], "error": "provider"}
    out = capsys.readouterr().out
    assert config.token not in out and "private message" not in out and "local-token" not in out


def test_idle_and_non_provider(env, monkeypatch):
    config = worker.Config.load()
    request = Mock(
        side_effect=[
            (200, {"ok": True, "transport": "provider"}),
            (204, None),
            (200, {"ok": True, "transport": "agent"}),
        ]
    )
    monkeypatch.setattr(worker, "request", request)
    worker.run_once(config)
    with pytest.raises(worker.InvalidRequest):
        worker.run_once(config)
    assert request.call_count == 3


@pytest.mark.parametrize("status", [302, 200])
def test_no_redirects_or_unbounded_reads(monkeypatch, status):
    transport = Mock()
    response = transport.return_value.getresponse.return_value
    response.status = status
    response.read.return_value = b"x" * 22
    monkeypatch.setattr(worker.http.client, "HTTPSConnection", transport)
    with pytest.raises(worker.InvalidRequest):
        worker.request(("https", "example.test", None), "/test", limit=20)
    transport.assert_called_once()
    transport.return_value.close.assert_called_once()
    if status == 200:
        response.read.assert_called_once_with(21)
    else:
        response.read.assert_not_called()
