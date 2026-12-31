import logging
from unittest.mock import AsyncMock

from family_bot.config import Settings
from family_bot.services import dialogue_check, relay
from family_bot.services.expense_ai import ExpenseInterpretation, ExpenseInterpreter


async def test_release_check_opt_in_and_consumed_once(tmp_path, monkeypatch, caplog):
    settings = Settings(_env_file=None, receipt_storage_path=tmp_path, source_commit="c" * 40)
    interpreter = AsyncMock(spec=ExpenseInterpreter)
    interpreter.interpret.return_value = ExpenseInterpretation(
        kind="reimbursement",
        items=[{"amount": 2750, "currency": "KZT", "category_key": "cafe", "confidence": 1}],
        overall_confidence=1,
    )
    monkeypatch.setattr(relay, "enabled", lambda: True)
    monkeypatch.setattr(relay, "get_status", lambda: {"online": True})
    caplog.set_level(logging.INFO)
    assert dialogue_check.start_dialogue_check(settings, interpreter) is None
    marker = tmp_path / f".check-dialogue-{settings.revision}"
    marker.touch()
    await dialogue_check.start_dialogue_check(settings, interpreter)
    assert "Dialogue check passed=True" in caplog.text and "2750" not in caplog.text
    assert dialogue_check.start_dialogue_check(settings, interpreter) is None
    interpreter.interpret.assert_awaited_once()
    marker.touch()
    interpreter.interpret.side_effect = ValueError("private data")
    await dialogue_check.start_dialogue_check(settings, interpreter)
    assert "Dialogue check failed (ValueError)" in caplog.text and "private data" not in caplog.text
