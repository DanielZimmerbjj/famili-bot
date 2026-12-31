"""Single-process, in-memory handoff to the family's outbound Hermes worker."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.requests import ClientDisconnect

router = APIRouter(prefix="/api/relay", include_in_schema=False)
_POLL_SECONDS = 12
_DEADLINE_SECONDS = 50
_ONLINE_SECONDS = 65
_CAPACITY = 8
_MAX_JOB = 256 * 1024
_MAX_REPLY = 512 * 1024


class RelayError(RuntimeError):
    """Safe for the caller to report without including upstream details."""


@dataclass(slots=True)
class _Job:
    body: bytes = field(repr=False)
    deadline: float
    reply: asyncio.Future[dict | None] = field(repr=False)
    taken: bool = False

    def live(self) -> bool:
        return not self.reply.done() and monotonic() < self.deadline


@dataclass(slots=True)
class _Queue:
    # Only one event loop accesses these objects. Never await between selecting
    # and claiming a job. Removing a submitter also removes its queued payload.
    jobs: dict[str, _Job] = field(default_factory=dict)
    available: asyncio.Event = field(default_factory=asyncio.Event)
    polled: float | None = None


_queue = _Queue()


def _digest() -> str:
    value = os.getenv("HERMES_WORKER_SHA256", "")
    return value if re.fullmatch("[a-f0-9]{64}", value) else ""


def enabled() -> bool:
    return bool(_digest())


def get_status() -> dict[str, bool]:
    configured = enabled()
    last = _queue.polled
    online = configured and last is not None and monotonic() - last < _ONLINE_SECONDS
    return {"configured": configured, "online": online}


def _authorize(request: Request) -> None:
    expected = _digest()
    if not expected:
        raise HTTPException(404)
    values = request.headers.getlist("authorization")
    match = re.fullmatch(r"(?i:Bearer) ([0-9a-fA-F]{64})", values[0]) if len(values) == 1 else None
    if not match or not hmac.compare_digest(
        hashlib.sha256(match[1].encode("ascii")).hexdigest(), expected
    ):
        raise HTTPException(401)


async def submit(payload: dict) -> dict:
    if not enabled() or (_queue.polled is not None and not get_status()["online"]):
        raise RelayError("Нет связи с Hermes.")
    if len(_queue.jobs) >= _CAPACITY:
        raise RelayError("Помощник занят. Повторите через минуту.")
    key = uuid4().hex
    try:
        body = json.dumps(
            {"id": key, "payload": payload},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
    except (ValueError, TypeError, RecursionError):
        raise RelayError("Неверный формат запроса к Hermes.") from None
    if len(body) > _MAX_JOB:
        raise RelayError("Слишком большой запрос к Hermes.")
    job = _Job(body, monotonic() + _DEADLINE_SECONDS, asyncio.get_running_loop().create_future())
    _queue.jobs[key] = job
    _queue.available.set()
    try:
        async with asyncio.timeout(_DEADLINE_SECONDS):
            response = await job.reply
        if response is None:
            raise RelayError("Hermes не смог обработать запрос.")
        return response
    except TimeoutError:
        raise RelayError("Превышено время ожидания Hermes.") from None
    finally:
        _queue.jobs.pop(key, None)


@router.post("/take")
async def take(request: Request) -> Response:
    _authorize(request)
    _queue.polled = monotonic()
    try:
        async with asyncio.timeout(_POLL_SECONDS):
            while not await request.is_disconnected():
                for job in _queue.jobs.values():
                    if not job.taken and job.live():
                        job.taken = True
                        return Response(
                            job.body,
                            media_type="application/json",
                            headers={"Cache-Control": "no-store"},
                        )
                _queue.available.clear()
                await _queue.available.wait()
    except TimeoutError:
        pass
    return Response(status_code=204)


@router.post("/result")
async def result(request: Request) -> Response:
    _authorize(request)
    # Validate after authorizing. Never reflect a validation error containing
    # provider output, job IDs or raw request bodies back to the worker.
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_REPLY:
                raise HTTPException(413)
            body.extend(chunk)
        data = json.loads(body)
    except (ValueError, RecursionError, ClientDisconnect):
        raise HTTPException(400) from None
    if not isinstance(data, dict) or not isinstance(data.get("id"), str):
        raise HTTPException(400)
    if set(data) == {"id", "response"} and isinstance(data["response"], dict):
        reply = data["response"]
    elif set(data) == {"id", "error"} and data["error"] == "provider":
        reply = None
    else:
        raise HTTPException(400)
    job = _queue.jobs.get(data["id"])
    if not job or not job.taken or not job.live():
        raise HTTPException(410)
    job.reply.set_result(reply)
    return Response(status_code=204)
