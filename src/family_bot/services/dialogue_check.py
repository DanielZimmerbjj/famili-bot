"""Opt-in release check. Only synthetic inputs, with no ledger or Telegram access."""

import asyncio
import logging
from time import monotonic

from family_bot.config import Settings
from family_bot.services import relay
from family_bot.services.expense_ai import ExpenseInterpreter

logger = logging.getLogger(__name__)


def start_dialogue_check(
    settings: Settings, interpreter: ExpenseInterpreter
) -> asyncio.Task[None] | None:
    if not settings.revision or not relay.enabled():
        return None
    marker = settings.receipt_storage_path / f".check-dialogue-{settings.revision}"
    try:
        marker.unlink()
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning("Dialogue check flag unavailable")
        return None
    return asyncio.create_task(_check(interpreter), name="dialogue-check")


async def _check(interpreter: ExpenseInterpreter) -> None:
    try:
        async with asyncio.timeout(90):
            while not relay.get_status()["online"]:
                await asyncio.sleep(1)
        started = monotonic()
        result = await interpreter.interpret(
            "В тенге. Просто вычти из этих расходов, не дели.",
            {"cafe": "Кафе", "mobile": "Связь"},
            previous_context=(
                "Earlier: Нам вернули 2750 за долю в двух кафе. / Уточни валюту и чек.\n"
                "T1 | expense | Обед | 180 THB | category=cafe\n"
                "T2 | expense | Десерт | 100 THB | category=cafe"
            ),
        )
        ok = (
            result.kind == "reimbursement"
            and result.overall_confidence >= 0.55
            and not result.full_refund
            and len(result.items) == 1
            and result.items[0].amount == 2750
            and result.items[0].currency == "KZT"
            and result.items[0].category_key == "cafe"
        )
        logger.info("Dialogue check passed=%s duration=%.2fs", ok, monotonic() - started)
    except Exception as exc:
        logger.warning("Dialogue check failed (%s)", type(exc).__name__)
