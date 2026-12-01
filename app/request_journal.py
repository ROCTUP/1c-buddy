"""HTTP request journal. SQLite work stays off the request event loop."""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from ipaddress import ip_address
from pathlib import Path

from starlette._utils import get_route_path
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .agent_api import request_id
from .config import get_settings
from .request_observation import RequestObservation, canonical_uuid, current_observation
from .request_trace import RequestTrace, current_trace


logger = logging.getLogger(__name__)
REQUEST_LOG_PATH = Path("data/request-log.sqlite3")
LOG_CHAT_CONFIG_REQUESTS = False

_ROUTES = {
    ("GET", "/chat/api/config"): ("chat", None, "config"),
    ("POST", "/chat/api/send"): ("chat", None, "send"),
    ("POST", "/chat/api/stream"): ("chat", None, "stream"),
    ("POST", "/chat/api/conversations/delete"): ("chat", None, "conversations/delete"),
    ("POST", "/chat/api/mcp/list-tools"): ("chat", None, "mcp/list-tools"),
    ("GET", "/v1/models"): ("api", None, "models"),
    ("POST", "/v1/chat/completions"): ("api", "openai", "chat/completions"),
    ("POST", "/v1/messages"): ("api", "anthropic", "messages"),
    ("POST", "/v1/responses"): ("api", "responses", "responses"),
    ("GET", "/mcp"): ("mcp", None, "discovery"),
    ("POST", "/mcp"): ("mcp", None, "json-rpc"),
}
_COLUMNS = (
    "request_id", "started_at", "duration_ms", "client_ip", "channel", "upstream_mode",
    "protocol", "operation", "tool", "conversation_id", "http_status", "outcome",
    "input_tokens", "output_tokens", "reasoning_tokens", "context_tokens", "max_context_length",
)
_INSERT = (
    f"INSERT INTO requests ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(':' + column for column in _COLUMNS)})"
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,
    duration_ms INTEGER NOT NULL,
    client_ip TEXT,
    channel TEXT NOT NULL,
    upstream_mode TEXT NOT NULL,
    protocol TEXT,
    operation TEXT NOT NULL,
    tool TEXT,
    conversation_id TEXT,
    http_status INTEGER,
    outcome TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    context_tokens INTEGER,
    max_context_length INTEGER
);
CREATE INDEX IF NOT EXISTS requests_by_time ON requests(started_at, request_id);
CREATE INDEX IF NOT EXISTS requests_by_channel ON requests(channel, started_at);
CREATE INDEX IF NOT EXISTS requests_by_conversation ON requests(conversation_id, started_at);
CREATE TABLE IF NOT EXISTS conversation_deletions (
    upstream_mode TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    upstream_owner TEXT NOT NULL,
    deleted_at REAL,
    PRIMARY KEY (upstream_mode, conversation_id, upstream_owner)
);
"""
_FILTERS = frozenset({
    "client_ip", "channel", "upstream_mode", "protocol", "operation", "tool",
    "conversation_id", "http_status", "outcome",
})
_BREAKDOWN = """
    count(*) AS requests,
    count(CASE WHEN channel = 'chat' THEN 1 END) AS chat,
    count(CASE WHEN channel = 'api' THEN 1 END) AS api,
    count(CASE WHEN channel = 'mcp' THEN 1 END) AS mcp,
    count(input_tokens) AS measured_input,
    count(output_tokens) AS measured_output,
    count(reasoning_tokens) AS measured_reasoning,
    count(CASE WHEN input_tokens IS NOT NULL OR output_tokens IS NOT NULL
                    OR reasoning_tokens IS NOT NULL OR context_tokens IS NOT NULL
                    OR max_context_length IS NOT NULL THEN 1 END) AS measured_requests,
    sum(input_tokens) AS input_tokens,
    sum(output_tokens) AS output_tokens,
    sum(reasoning_tokens) AS reasoning_tokens
"""


class RequestJournal:
    def __init__(self, path: Path, retention_days: int):
        self.path = path
        self.retention_days = retention_days
        self.dropped = 0
        self._reported_dropped = 0
        self._ready = False
        self._queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=8192)

    def submit(self, row: dict) -> None:
        try:
            self._queue.put_nowait(row)
        except asyncio.QueueFull:
            self.dropped += 1

    def _write(self, batch: list[dict], *, cleanup: bool) -> None:
        if not self._ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
            if not self._ready:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.executescript(_SCHEMA)
                cleanup = True
            if cleanup:
                connection.execute(
                    "DELETE FROM requests WHERE started_at < ?",
                    (time.time() - self.retention_days * 86400,),
                )
            if batch:
                connection.executemany(_INSERT, batch)

    async def _persist(self, batch: list[dict], *, cleanup: bool = False) -> None:
        try:
            await asyncio.to_thread(self._write, batch, cleanup=cleanup)
            self._ready = True
        except (OSError, sqlite3.Error) as error:
            self._ready = False
            self.dropped += len(batch)
            logger.warning("Request journal write failed (%s)", type(error).__name__)
        if self._reported_dropped != self.dropped:
            logger.warning("Request journal dropped records: %d", self.dropped)
            self._reported_dropped = self.dropped

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_cleanup = loop.time() + 3600
        while True:
            try:
                row = await asyncio.wait_for(self._queue.get(), max(0.01, next_cleanup - loop.time()))
            except asyncio.TimeoutError:
                await self._persist([], cleanup=True)
                next_cleanup = loop.time() + 3600
                continue
            batch = []
            while row is not None:
                batch.append(row)
                if len(batch) == 128 or self._queue.empty():
                    break
                row = self._queue.get_nowait()
            cleanup = loop.time() >= next_cleanup
            if batch or cleanup:
                await self._persist(batch, cleanup=cleanup)
            if cleanup:
                next_cleanup = loop.time() + 3600
            if row is None:
                return

    @asynccontextmanager
    async def opened(self):
        await self._persist([], cleanup=True)
        worker = asyncio.create_task(self.run())
        try:
            yield self
        finally:
            await self._queue.put(None)
            await worker

    def _read_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    async def conversation_deletions(
        self, mode: str, owner: str, identifier: str | None = None,
    ) -> dict[str, float | None]:
        def read() -> dict[str, float | None]:
            with closing(self._read_connection()) as connection:
                return dict(connection.execute(
                    "SELECT conversation_id, deleted_at FROM conversation_deletions "
                    "WHERE upstream_mode = :mode AND upstream_owner = :owner"
                    + (" AND conversation_id = :identifier" if identifier is not None else ""),
                    {"mode": mode, "owner": owner, "identifier": identifier},
                ).fetchall())

        return await asyncio.to_thread(read)

    async def conversation_deleted(self, mode: str, identifier: str) -> bool:
        def read() -> bool:
            with closing(self._read_connection()) as connection:
                return connection.execute(
                    "SELECT 1 FROM conversation_deletions WHERE upstream_mode = ? AND conversation_id = ? "
                    "AND deleted_at IS NOT NULL LIMIT 1", (mode, identifier),
                ).fetchone() is not None

        return await asyncio.to_thread(read)

    async def record_deletion(self, mode: str, owner: str, identifier: str, *, confirmed: bool) -> None:
        def write() -> None:
            with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
                connection.execute(
                    "INSERT INTO conversation_deletions VALUES (?, ?, ?, ?) "
                    "ON CONFLICT DO UPDATE SET deleted_at = coalesce(conversation_deletions.deleted_at, excluded.deleted_at)",
                    (mode, identifier, owner, time.time() if confirmed else None),
                )

        await asyncio.to_thread(write)

    async def clear_pending_deletion(self, mode: str, owner: str, identifier: str) -> None:
        def write() -> None:
            with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
                connection.execute(
                    "DELETE FROM conversation_deletions WHERE upstream_mode = ? AND upstream_owner = ? "
                    "AND conversation_id = ? AND deleted_at IS NULL", (mode, owner, identifier),
                )

        await asyncio.to_thread(write)

    async def requests(self, since: float, until: float, filters: dict, limit: int, offset: int) -> dict:
        def read() -> dict:
            clauses = ["started_at >= :since", "started_at < :until"]
            values = {"since": since, "until": until, "limit": limit, "offset": offset}
            for name in sorted(_FILTERS & filters.keys()):
                if filters[name] is not None:
                    clauses.append(f"{name} = :{name}")
                    values[name] = filters[name]
            where = " AND ".join(clauses)
            with closing(self._read_connection()) as connection:
                connection.execute("BEGIN")
                total = connection.execute(f"SELECT count(*) FROM requests WHERE {where}", values).fetchone()[0]
                rows = connection.execute(
                    f"SELECT requests.*, EXISTS (SELECT 1 FROM conversation_deletions AS d "
                    "WHERE d.upstream_mode = requests.upstream_mode AND d.conversation_id = requests.conversation_id "
                    f"AND d.deleted_at IS NOT NULL) AS conversation_deleted FROM requests WHERE {where} "
                    "ORDER BY started_at DESC, request_id DESC LIMIT :limit OFFSET :offset",
                    values,
                ).fetchall()
            return {"items": [dict(row) for row in rows], "total": total, "has_more": offset + limit < total}

        return await asyncio.to_thread(read)

    async def stats(self, since: float, until: float) -> dict:
        def read() -> dict:
            step = max(60, math.ceil((until - since) / 3600) * 60)
            values = {"since": since, "until": until, "step": step}
            where = "started_at >= :since AND started_at < :until"
            with closing(self._read_connection()) as connection:
                connection.execute("BEGIN")
                totals = dict(connection.execute(f"SELECT {_BREAKDOWN} FROM requests WHERE {where}", values).fetchone())
                buckets = connection.execute(
                    f"SELECT CAST((started_at - :since) / :step AS INTEGER) AS bucket, {_BREAKDOWN} "
                    f"FROM requests WHERE {where} GROUP BY bucket ORDER BY bucket",
                    values,
                ).fetchall()
            return {
                "totals": totals, "series": [dict(row) for row in buckets], "step_seconds": step,
                "since": since, "until": until, "dropped": self.dropped,
                "retention_days": self.retention_days,
            }

        return await asyncio.to_thread(read)


def _client_ip(scope: Scope) -> str | None:
    client = scope.get("client")
    if client:
        try:
            return str(ip_address(client[0]))
        except ValueError:
            pass
    return None


class RequestJournalMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = get_route_path(scope) if scope["type"] == "http" else ""
        route = _ROUTES.get((scope.get("method"), path))
        if route == ("chat", None, "config") and not LOG_CHAT_CONFIG_REQUESTS:
            route = None
        if route is None and scope.get("method") == "POST" and path.endswith("/compact"):
            identifier = path.removeprefix("/v1/conversations/").removesuffix("/compact")
            if canonical_uuid(identifier):
                route = ("api", None, "conversations/compact")
        if route is None:
            await self.app(scope, receive, send)
            return

        channel, protocol, operation = route
        state = getattr(scope.get("app"), "state", None)
        journal = getattr(state, "request_journal", None)
        hub = getattr(state, "request_trace", None)
        tracing = hub is not None and any(hub.listeners(channel, protocol))
        if journal is None and not tracing:
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        mode = settings.ONEC_AI_API_MODE
        identifier = request_id(Request(scope))
        started_at = time.time()
        started = time.monotonic()
        ended: float | None = None
        status: int | None = None
        cancelled = False
        completed = False
        observed = RequestObservation()
        content_type = ""
        trace = RequestTrace(
            hub, method=scope["method"], path=path, started=started, request_id=identifier,
            channel=channel, protocol=protocol, operation=operation, upstream_mode=mode, client_ip=_client_ip(scope),
        ) if tracing else None

        if journal is not None and channel == "api" and protocol:
            logger.info("Incoming POST %s request_id=%s", path, identifier)

        def disconnect() -> None:
            nonlocal cancelled, ended
            if ended is None:
                cancelled = True
                ended = time.monotonic()

        async def watch_receive() -> Message:
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnect()
            return message

        async def watch_send(message: Message) -> None:
            nonlocal status, completed, ended, content_type
            try:
                await send(message)
            except OSError:
                disconnect()
                raise
            if message["type"] == "http.response.start":
                status = message["status"]
                if mode == "public" and protocol or trace is not None:
                    headers = Headers(raw=message.get("headers", []))
                if mode == "public" and protocol:
                    value = headers.get("x-1c-conversation-id", "")
                    if value.startswith("public:"):
                        if uuid := canonical_uuid(value.removeprefix("public:")):
                            observed.conversation_id = uuid
                if trace is not None:
                    content_type = headers.get("content-type", "").partition(";")[0].strip().lower()
                    trace.emit("client_status", conversation=trace.unique_conversation(), http_status=status)
            if message["type"] == "http.response.body" and not message.get("more_body", False) and ended is None:
                completed = True
                ended = time.monotonic()
            if trace is not None and message["type"] == "http.response.body" and status not in (401, 403):
                trace.client_packet(message.get("body", b""), content_type, more_body=message.get("more_body", False))

        context = current_observation.set(observed)
        trace_context = current_trace.set(trace) if trace is not None else None
        try:
            if trace is not None:
                trace.emit("client_request")
            await self.app(scope, watch_receive, watch_send)
        except (asyncio.CancelledError, ClientDisconnect):
            disconnect()
            raise
        except Exception:
            if status is None:
                status = 500
            if not completed:
                observed.failed = True
            raise
        finally:
            current_observation.reset(context)
            if cancelled:
                outcome = "cancelled"
            elif status is not None and status >= 400:
                outcome = "http_error"
            elif observed.failed:
                outcome = "operation_error"
            elif not completed or observed.incomplete:
                outcome = "incomplete"
            else:
                outcome = "ok"
            duration_ms = round(((ended if ended is not None else time.monotonic()) - started) * 1000)
            usage = observed.usage()
            if trace is not None:
                current_trace.reset(trace_context)
                trace.finish_input(status)
                trace.emit(
                    "request_end", conversation=trace.unique_conversation(), http_status=status, outcome=outcome,
                    duration_ms=duration_ms, operation=observed.operation or operation,
                    tool=trace.redact(observed.tool) if observed.tool else None, usage=usage,
                )
                trace.close()
            if journal is not None:
                if settings.REQUEST_LOG_ENABLED:
                    journal.submit({
                        "request_id": identifier, "started_at": started_at, "duration_ms": duration_ms,
                        "client_ip": _client_ip(scope), "channel": channel, "upstream_mode": mode,
                        "protocol": protocol, "operation": observed.operation or operation, "tool": observed.tool,
                        "conversation_id": observed.conversation_id, "http_status": status, "outcome": outcome,
                        **usage,
                    })
                if channel == "api" and protocol:
                    logger.info("Response for POST %s request_id=%s status=%s outcome=%s duration_ms=%s",
                                path, identifier, status, outcome, duration_ms)
