from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest

from family_bot import main
from family_bot.config import Settings

SHA = "9abf" * 10


def configured_app(monkeypatch, **kwargs):
    settings = Settings(_env_file=None, **kwargs)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    return main.create_app()


@pytest.mark.parametrize("token", ["", "123456:synthetic-only"])
async def test_staged_serves_assets_without_starting_any_services(monkeypatch, token):
    monkeypatch.setenv("STAGED_BOOT", "true")
    monkeypatch.setenv("SOURCE_COMMIT", SHA.upper())
    for name in ("Database", "Bot", "Dispatcher", "ReceiptWorker", "ReportScheduler"):
        monkeypatch.setattr(main, name, Mock(side_effect=AssertionError(name)))
    app = configured_app(
        monkeypatch,
        telegram_bot_token=token,
        openai_api_key=token,
        telegram_delivery_mode="webhook",
        telegram_webhook_secret="synthetic",
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as client,
    ):
        assert not hasattr(app.state, "runtime")
        assert not hasattr(app.state, "deps")
        response = await client.get("/health/ready")
        assert response.status_code == 200
        assert response.json() == {"status": "staged", "revision": SHA}
        assert (await client.get("/health/live")).json() == {"status": "ok"}
        for path in ("/app/", "/app/app.js", "/app/app.css"):
            assert (await client.get(path)).status_code == 200
        for path in ("/api/mini/state", "/api/mini/history"):
            assert (await client.get(path)).status_code == 404
        for path in ("/api/mini/voice", "/api/mini/action", "/telegram/webhook"):
            assert (await client.post(path, json={})).status_code == 404


@pytest.mark.parametrize("value", ["", "HEAD", "1" * 39, SHA + "\n", "x" * 40, SHA + "0"])
async def test_staged_omits_invalid_revision(monkeypatch, value):
    app = configured_app(monkeypatch, staged_boot=True, source_commit=value)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        assert (await client.get("/health/ready")).json() == {"status": "staged"}


@pytest.mark.parametrize(
    ("token", "missing"),
    [("", "TELEGRAM_BOT_TOKEN"), ("123456:synthetic-only", "OPENAI_API_KEY")],
)
async def test_default_boot_requires_keys(monkeypatch, token, missing):
    monkeypatch.delenv("STAGED_BOOT", raising=False)
    app = configured_app(monkeypatch, telegram_bot_token=token, openai_api_key="")
    with pytest.raises(RuntimeError, match=missing):
        async with app.router.lifespan_context(app):
            pytest.fail("Missing credentials must stop the normal startup")


async def test_active_ready_includes_revision_after_database_probe(monkeypatch):
    app = configured_app(monkeypatch, staged_boot=False, source_commit=SHA)
    task = Mock()
    task.done.return_value = False
    session = AsyncMock()
    database = MagicMock()
    database.session_factory.return_value.__aenter__.return_value = session
    app.state.runtime = SimpleNamespace(
        database=database, worker_task=task, scheduler_task=task, polling_task=task
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        assert (await client.get("/health/ready")).json() == {"status": "ready", "revision": SHA}
        session.execute.assert_awaited_once()
        task.done.return_value = True
        assert (await client.get("/health/ready")).status_code == 503
