"""The admin's live HTTP event stream."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Literal

import anyio
from fastapi import APIRouter, HTTPException, Request
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from ..request_observation import canonical_uuid
from ..request_trace import TraceFilter, TraceHub


router = APIRouter()
_STREAM_DURATION = 30
_RENEW_BEFORE = 5
_HEARTBEAT = 10
_WRITE_GRACE = 1


async def _events(hub: TraceHub, filters: TraceFilter, expires: int) -> AsyncIterator[bytes]:
    deadline = time.monotonic() + _STREAM_DURATION
    renew_at = deadline - _RENEW_BEFORE
    renewed = False
    subscriber = hub.subscribe(filters)
    try:
        yield b"retry: 1000\nevent: ready\ndata: {}\n\n"
        while True:
            remaining_auth = expires - time.time()
            if remaining_auth <= 0:
                yield b"event: expired\ndata: {}\n\n"
                return
            now = time.monotonic()
            if now >= deadline:
                return
            if not renewed and now >= renew_at and remaining_auth > deadline - now:
                yield b"event: renew\ndata: {}\n\n"
                renewed = True

            before_renew = renew_at - now if not renewed and now < renew_at else _HEARTBEAT
            wait = min(_HEARTBEAT, remaining_auth, before_renew, deadline - now)
            try:
                event = await asyncio.wait_for(subscriber.queue.get(), wait)
            except asyncio.TimeoutError:
                if wait == _HEARTBEAT:
                    yield b": keep-alive\n\n"
                continue
            if time.time() >= expires:
                continue
            if subscriber.dropped:
                dropped = subscriber.dropped
                subscriber.dropped = 0
                yield b"event: dropped\ndata: " + json.dumps({"count": dropped}).encode() + b"\n\n"
            yield event
    finally:
        hub.unsubscribe(subscriber)


class _TraceResponse(StreamingResponse):
    def __init__(self, events: AsyncIterator[bytes], expires: int):
        super().__init__(events, media_type="text/event-stream", headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        })
        self.expires = expires

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Cover the socket write as well as the queue read. Only this diagnostic
        # response has to release any blocked connection during server shutdown.
        async with aclosing(self.body_iterator):
            with anyio.move_on_after(min(_STREAM_DURATION + _WRITE_GRACE, max(0, self.expires - time.time()))):
                await super().__call__(scope, receive, send)


@router.get("/api/trace")
async def trace(
    request: Request,
    channel: Literal["chat", "api", "mcp"] | None = None,
    protocol: Literal["openai", "anthropic", "responses"] | None = None,
    conversation_id: str | None = None,
    details: bool = False,
):
    expires = getattr(request.state, "admin_session_expires", None)
    if expires is None or expires <= time.time():
        raise HTTPException(401, "Откройте админку по ссылке с токеном доступа.")
    conversation_id = (conversation_id or "").strip()
    identifier = canonical_uuid(conversation_id)
    if conversation_id and identifier is None:
        raise HTTPException(400, "Укажите корректный UUID беседы.")
    hub = getattr(request.app.state, "request_trace", None)
    if hub is None:
        raise HTTPException(503, "Трассировка недоступна.")
    return _TraceResponse(_events(hub, TraceFilter(channel, protocol, identifier, details), expires), expires)
