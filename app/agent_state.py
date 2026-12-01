"""SQLite storage for agent conversations and tool continuations."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from time import time
from typing import Any, Literal, TypeVar

import anyio
import httpx
from pydantic import BaseModel, model_validator
from starlette.datastructures import Headers

from .agent_sessions import (
    CLAUDE_AGENT, CLAUDE_SESSION, HARNESS_SESSION, ClientSession, header_value, session_header_agrees,
)
from .agent_tool_names import PUBLIC_AGENT_TOOL_ALIASES, assign_tool_names
from .onec_models import ApiError
from .onec_protocol import PUBLIC_RESERVED_TOOL_NAMES, OneCProtocol
from .onec_public import PublicToolAttempt, PublicToolCheckpoint
from .response_state import (
    RESPONSE_SCHEMA, ResponseTransfer, ResponseWrite, SavedResponse, history_operation, legacy_response_tool_names, mark_tool_outcome,
    prune_response_replies, purge_conversation_history,
    read_group_response, read_history, read_operation, read_response, read_transfer,
    write_response, write_transfer,
)
from .zcode_sessions import ZCodeOrigin, competing_origin, zcode_origin, zcode_result_agrees


AGENT_STATE_PATH = Path("data/agent-state.sqlite3")
_SCHEMA_VERSION = 11
_TURN_REPLAY_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_turn_replays (
    gateway_key TEXT NOT NULL,
    upstream_url TEXT NOT NULL,
    upstream_key TEXT NOT NULL,
    protocol TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    proof TEXT NOT NULL,
    reply TEXT,
    PRIMARY KEY (gateway_key, upstream_url, upstream_key, protocol, fingerprint, conversation_id)
)
"""
_PUBLIC_TOOL_NAMES_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_public_tool_names (
    gateway_key TEXT NOT NULL,
    upstream_url TEXT NOT NULL,
    upstream_key TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    owners TEXT NOT NULL,
    PRIMARY KEY (gateway_key, upstream_url, upstream_key, conversation_id)
)
"""
_SCHEMA = (
    """
    CREATE TABLE tool_groups (
        id TEXT PRIMARY KEY NOT NULL,
        protocol TEXT NOT NULL CHECK (protocol IN ('openai', 'anthropic')),
        gateway_key TEXT NOT NULL,
        upstream_url TEXT NOT NULL,
        upstream_key TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('waiting', 'sending', 'settled')),
        expires_at REAL NOT NULL,
        checkpoint TEXT,
        attempt TEXT,
        external_confirmed INTEGER NOT NULL CHECK (external_confirmed >= 0),
        outcome TEXT CHECK (outcome IN ('completed', 'received', 'partial', 'unknown')),
        settled_at REAL,
        CHECK (
            (state = 'waiting' AND checkpoint IS NOT NULL AND attempt IS NULL AND external_confirmed = 0)
            OR (state = 'sending' AND checkpoint IS NOT NULL AND attempt IS NOT NULL)
            OR (state = 'settled' AND checkpoint IS NULL AND attempt IS NULL)
        ),
        CHECK ((state = 'settled') = (outcome IS NOT NULL AND settled_at IS NOT NULL))
    )
    """,
    """
    CREATE TABLE tool_call_ids (
        external_id TEXT PRIMARY KEY NOT NULL,
        group_id TEXT NOT NULL REFERENCES tool_groups(id) ON DELETE CASCADE,
        upstream_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        UNIQUE (group_id, position)
    )
    """,
    """
    CREATE UNIQUE INDEX one_pending_group_per_dialog
    ON tool_groups(upstream_url, conversation_id) WHERE state <> 'settled'
    """,
    "CREATE INDEX tool_group_expiry ON tool_groups(expires_at)",
)

_ANTHROPIC_SCHEMA = (
    """
    CREATE TABLE anthropic_dialogs (
        gateway_key TEXT NOT NULL,
        upstream_url TEXT NOT NULL,
        upstream_key TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        session_id TEXT,
        generation INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('empty', 'ready', 'sending', 'waiting', 'needs_context', 'retired')),
        parent_uuid TEXT,
        history_digest TEXT,
        system_digest TEXT,
        request_digest TEXT,
        compacted_digest TEXT,
        compact_pending INTEGER NOT NULL,
        group_id TEXT,
        client_tool_names TEXT NOT NULL,
        expires_at REAL NOT NULL,
        PRIMARY KEY (gateway_key, upstream_url, upstream_key, conversation_id),
        CHECK ((state = 'waiting') = (group_id IS NOT NULL)),
        CHECK (state <> 'ready' OR (parent_uuid IS NOT NULL AND history_digest IS NOT NULL AND system_digest IS NOT NULL))
    )
    """,
    """
    CREATE UNIQUE INDEX anthropic_current_session
    ON anthropic_dialogs(gateway_key, upstream_url, upstream_key, session_id) WHERE session_id IS NOT NULL
    """,
    "CREATE INDEX anthropic_dialog_expiry ON anthropic_dialogs(expires_at)",
)

_ANTHROPIC_SESSIONS_SCHEMA = (
    "ALTER TABLE anthropic_dialogs ADD COLUMN client_session_digest TEXT",
    "ALTER TABLE anthropic_dialogs ADD COLUMN provisional INTEGER NOT NULL DEFAULT 0 CHECK (provisional IN (0, 1))",
    "UPDATE anthropic_dialogs SET client_session_digest = session_id WHERE session_id IS NOT NULL",
    """
    CREATE INDEX anthropic_dialog_client_session
    ON anthropic_dialogs(gateway_key, upstream_url, upstream_key, client_session_digest)
    WHERE client_session_digest IS NOT NULL
    """,
)

_AGENT_HISTORY_SCHEMA = (
    "ALTER TABLE anthropic_dialogs RENAME TO agent_dialogs",
    "ALTER TABLE agent_dialogs ADD COLUMN protocol TEXT NOT NULL DEFAULT 'anthropic'",
    "ALTER TABLE agent_dialogs ADD COLUMN routing TEXT NOT NULL DEFAULT 'legacy'",
    "ALTER TABLE agent_dialogs ADD COLUMN creation_digest TEXT",
    "ALTER TABLE agent_dialogs ADD COLUMN initial_digest TEXT",
    "ALTER TABLE agent_dialogs ADD COLUMN initial_accepted INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE agent_dialogs ADD COLUMN replay_history_digest TEXT",
    "DROP INDEX anthropic_dialog_client_session",
    """
    CREATE INDEX agent_dialog_client_session
    ON agent_dialogs(gateway_key, upstream_url, upstream_key, protocol, routing, client_session_digest, initial_digest)
    WHERE client_session_digest IS NOT NULL
    """,
    """
    CREATE TABLE agent_history_parents (
        gateway_key TEXT NOT NULL,
        upstream_url TEXT NOT NULL,
        upstream_key TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        parent_uuid TEXT NOT NULL,
        prefix_key TEXT NOT NULL,
        ambiguous INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (gateway_key, upstream_url, upstream_key, conversation_id, parent_uuid, prefix_key),
        FOREIGN KEY (gateway_key, upstream_url, upstream_key, conversation_id)
            REFERENCES agent_dialogs(gateway_key, upstream_url, upstream_key, conversation_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX agent_history_prefix
    ON agent_history_parents(gateway_key, upstream_url, upstream_key, prefix_key)
    """,
    """
    CREATE TABLE agent_history_operations (
        gateway_key TEXT NOT NULL,
        upstream_url TEXT NOT NULL,
        upstream_key TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        parent_uuid TEXT NOT NULL,
        operation_digest TEXT NOT NULL,
        generation INTEGER NOT NULL,
        accepted INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (gateway_key, upstream_url, upstream_key, conversation_id, parent_uuid, operation_digest),
        FOREIGN KEY (gateway_key, upstream_url, upstream_key, conversation_id)
            REFERENCES agent_dialogs(gateway_key, upstream_url, upstream_key, conversation_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX agent_history_operation_generation
    ON agent_history_operations(gateway_key, upstream_url, upstream_key, conversation_id, generation)
    """,
)


def _migrate_responses(db: sqlite3.Connection) -> None:
    # Rebuild both tables with foreign keys enabled. Drop the old child before the old parent.
    db.execute(_SCHEMA[0].replace(
        "CREATE TABLE tool_groups", "CREATE TABLE tool_groups_v8",
    ).replace("('openai', 'anthropic')", "('openai', 'anthropic', 'responses')"))
    db.execute("ALTER TABLE tool_groups_v8 ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
    db.execute(_SCHEMA[1].replace("CREATE TABLE tool_call_ids", "CREATE TABLE tool_call_ids_v8").replace(
        "REFERENCES tool_groups(id)", "REFERENCES tool_groups_v8(id)",
    ))
    columns = (
        "id, protocol, gateway_key, upstream_url, upstream_key, conversation_id, state, expires_at, checkpoint, "
        "attempt, external_confirmed, outcome, settled_at, revision"
    )
    db.execute(f"INSERT INTO tool_groups_v8 ({columns}) SELECT {columns} FROM tool_groups")
    columns = "external_id, group_id, upstream_id, position"
    db.execute(f"INSERT INTO tool_call_ids_v8 ({columns}) SELECT {columns} FROM tool_call_ids")
    db.execute("DROP TABLE tool_call_ids")
    db.execute("DROP TABLE tool_groups")
    db.execute("ALTER TABLE tool_groups_v8 RENAME TO tool_groups")
    db.execute("ALTER TABLE tool_call_ids_v8 RENAME TO tool_call_ids")
    for statement in (*_SCHEMA[2:], *RESPONSE_SCHEMA):
        db.execute(statement)
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise AgentStorageError("нарушены связи при обновлении базы")

_DIALOG_COLUMNS = """
    conversation_id, session_id, generation, state, parent_uuid, history_digest, system_digest,
    request_digest, compacted_digest, compact_pending, group_id, client_tool_names, last_used_at,
    client_session_digest, provisional, context_tokens, protocol, routing, creation_digest,
    initial_digest, initial_accepted, replay_history_digest
"""


class AnthropicOrigin(BaseModel):
    request_class: Literal["main", "subagent", "workflow", "compaction", "auxiliary"] | None = None
    session_id: str | None = None
    agent_id: str | None = None
    provider: Literal["claude", "deepseek"] | None = None


class ToolOrigin(BaseModel):
    session: ClientSession | None = None
    zcode: ZCodeOrigin | None = None
    anthropic: AnthropicOrigin | None = None

    @classmethod
    def capture(
        cls, session: ClientSession | None, zcode: ZCodeOrigin | None, anthropic: AnthropicOrigin | None,
    ) -> ToolOrigin | None:
        if zcode is not None:
            return cls(zcode=zcode)
        if session is not None:
            return cls(session=session)
        if anthropic is not None and (anthropic.provider or anthropic.session_id or anthropic.agent_id):
            return cls(anthropic=anthropic)
        return None

    def agrees(self, headers: Headers) -> bool:
        if self.zcode is not None:
            return not competing_origin(headers) and zcode_result_agrees(headers, self.zcode)
        if zcode_origin(headers) is not None:
            return False
        if self.session is not None:
            return self.session.agrees(headers)
        saved = self.anthropic
        if saved is None:
            return True
        if saved.provider == "deepseek":
            return (
                not header_value(headers, CLAUDE_SESSION) and not header_value(headers, CLAUDE_AGENT)
                and (saved.session_id is None or session_header_agrees(headers, HARNESS_SESSION, saved.session_id))
            )
        return (
            not header_value(headers, HARNESS_SESSION)
            and (saved.session_id is None or session_header_agrees(headers, CLAUDE_SESSION, saved.session_id))
            and (saved.agent_id is None or session_header_agrees(headers, CLAUDE_AGENT, saved.agent_id))
        )


class AgentToolHistory(BaseModel):
    generation: int
    history_digest: str | None
    suffix_digest: str | None
    system_digest: str
    assistant_text_digest: str
    assistant_message_digest: str | None = None
    assistant_replay_digest: str | None = None
    replay_history_digest: str | None = None
    replay_after_call_digest: str | None = None


class AnthropicResultContext(BaseModel):
    origin: AnthropicOrigin
    generation: int | None
    history_digest: str | None
    suffix_digest: str | None
    system_digest: str
    compact_session: str | None
    replay_history_digest: str | None = None


@dataclass(frozen=True)
class AgentReply:
    parent_uuid: str
    history_digest: str
    system_digest: str
    context_tokens: int | None
    replay_history_digest: str | None = None
    zcode: ZCodeOrigin | None = None


@dataclass(frozen=True)
class TurnReplayWrite:
    protocol: str
    fingerprint: str
    conversation: str
    proof: dict[str, Any]
    reply: dict[str, Any] | None = None


@dataclass(frozen=True)
class AgentDialog:
    conversation_id: str
    session_id: str | None = None
    generation: int = 0
    state: Literal["empty", "ready", "sending", "waiting", "needs_context", "retired"] = "empty"
    parent_uuid: str | None = None
    history_digest: str | None = None
    system_digest: str | None = None
    request_digest: str | None = None
    compacted_digest: str | None = None
    compact_pending: bool = False
    group_id: str | None = None
    client_tool_names: tuple[str, ...] = ()
    last_used_at: float = 0
    client_session_digest: str | None = None
    provisional: bool = False
    context_tokens: int | None = None
    protocol: Literal["anthropic", "openai", "responses"] = "anthropic"
    routing: Literal["legacy", "history", "deepseek", "zcode", "shared", "claude"] = "legacy"
    creation_digest: str | None = None
    initial_digest: str | None = None
    initial_accepted: bool = False
    replay_history_digest: str | None = None


def history_prefix_key(
    protocol: str, routing: str, session: str | None, creation: str, system: str, history: str,
) -> str:
    if protocol == "responses":
        # Responses instructions apply to the request, outside the client-visible transcript.
        system = ""
    return text_digest(json.dumps(["v1", protocol, routing, session, creation, system, history], separators=(",", ":")))


@dataclass(frozen=True)
class HistoryParent:
    dialog: AgentDialog
    parent_uuid: str
    has_operations: bool
    interrupted: bool

    @property
    def can_continue(self) -> bool:
        return self.dialog.parent_uuid == self.parent_uuid and (
            self.interrupted or (self.dialog.state == "ready" and not self.has_operations)
        )


_OWNER = "gateway_key = :gateway_key AND upstream_url = :upstream_url AND upstream_key = :upstream_key"


class AgentCheckpoint(BaseModel):
    version: Literal[1] = 1
    public: PublicToolCheckpoint
    model: str
    context_digest: str | None
    text_digest: str | None
    tools: list[dict[str, Any]]
    choice: Literal["auto", "none"]
    origin: AnthropicOrigin | None = None
    anthropic: AgentToolHistory | None = None
    history: AgentToolHistory | None = None
    context_tokens: int | None = None
    zcode: ZCodeOrigin | None = None
    response_history: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def check_tool_name_owners(self) -> AgentCheckpoint:
        owners = self.public.name_owners
        if owners is not None:
            public_names = {client: name for name, client in owners.items()}
            declared = {tool["name"] for tool in self.tools} if self.choice == "auto" else set()
            names = set(self.public.names)
            expected = {public_names.get(name, name) for name in declared}
            returned = {owners.get(name, name) for name in names}
            if (
                names != expected or returned != declared or len(names) != len(self.public.names)
                or len(names) != len(declared) or len(public_names) != len(owners) or names & PUBLIC_RESERVED_TOOL_NAMES
            ):
                raise ValueError("Public tool names do not match the saved client catalog")
        return self

    @property
    def dialog_context(self) -> AgentToolHistory | None:
        return self.history or self.anthropic


class SavedFollowup(BaseModel):
    phase: Literal["saving_results", "results_saved", "sending_response", "response_accepted"] = "saving_results"
    request_digest: str
    content_digest: str
    context: AnthropicResultContext | None = None
    result_parent: str | None = None
    accepted_uuid: str | None = None
    previous_client_tool_names: list[str] | None = None
    client_tool_names: list[str] | None = None
    automatic_batch: PublicToolAttempt | None = None
    results_digest: str | None = None
    revisable: bool = False


class SavedAttempt(BaseModel):
    version: Literal[1, 2, 3] = 1
    external: bool
    batch: PublicToolAttempt
    followup: SavedFollowup | None = None

    def confirmed_client_count(self, call_ids: dict[str, str]) -> int:
        return len(set(self.batch.confirmed).intersection(call_ids.values()))


class ToolReconciliation(BaseModel):
    checkpoint: AgentCheckpoint
    attempt: SavedAttempt


@dataclass(frozen=True)
class StoredGroup:
    id: str
    protocol: str
    conversation_id: str
    call_ids: dict[str, str]
    state: Literal["waiting", "sending", "settled"]
    checkpoint: AgentCheckpoint | None
    expires_at: float = 0.0
    attempt: SavedAttempt | None = None
    external_confirmed: int = 0
    outcome: Literal["completed", "received", "partial", "unknown"] | None = None
    settled_at: float | None = None
    revision: int = 0
    client_session: ToolOrigin | None = None
    reconciliation: ToolReconciliation | None = None

    @property
    def tool_origin(self) -> ToolOrigin | None:
        if self.client_session is not None or self.checkpoint is None:
            return self.client_session
        return ToolOrigin.capture(None, self.checkpoint.zcode, self.checkpoint.origin)


class AgentStorageError(ApiError):
    def __init__(self, reason: str):
        super().__init__(
            "Хранилище состояния вызовов инструментов недоступно.",
            503, {"upstream_error_type": "agent_state_unavailable"},
        )
        self.reason = reason


class AnthropicCapacityError(ApiError):
    def __init__(self):
        super().__init__("Слишком много действующих диалогов Anthropic.", 429, {
            "upstream_error_type": "rate_limit_error",
        })


def text_digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def creation_operation(dialog: AgentDialog) -> str | None:
    initial = dialog.initial_digest
    journaled = (
        dialog.protocol == "responses" or dialog.routing in ("zcode", "shared", "claude")
        or (dialog.protocol == "openai" and dialog.routing == "deepseek")
    )
    if initial is None or initial.startswith("transfer:") or not journaled:
        return None
    return text_digest(json.dumps([dialog.protocol, dialog.routing, dialog.client_session_digest, initial]))


def unknown_creation() -> ApiError:
    return ApiError("Исход создания диалога неизвестен. Продолжите с полной историей.", 409, {
        "upstream_error_type": "conversation_creation_unknown", "terminal_conflict": True,
    })


_Result = TypeVar("_Result")


async def complete_state_change(operation: Coroutine[Any, Any, _Result]) -> _Result:
    """Wait for the commit and its in-memory projection even on client disconnect."""
    with anyio.CancelScope(shield=True):
        task = asyncio.create_task(operation)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise


def _encode(model: BaseModel | None) -> str | None:
    if model is None:
        return None
    return json.dumps(model.model_dump(), separators=(",", ":"), allow_nan=False)


class AgentStateStore:
    def __init__(self, path: Path, protocol: OneCProtocol):
        self.path = path
        self._upstream_url = text_digest(str(httpx.URL(protocol.api_url)))
        self._upstream_key = text_digest(protocol.headers()["Authorization"])
        self._gateway_key = text_digest(protocol.settings.OPENAI_COMPAT_API_KEY or "")
        self._owner = {
            "gateway_key": self._gateway_key, "upstream_url": self._upstream_url, "upstream_key": self._upstream_key,
        }
        self._ttl = protocol.settings.SESSION_TTL
        self._limit = max(1, protocol.settings.MAX_ACTIVE_SESSIONS)
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-sqlite")
        self._connection: sqlite3.Connection | None = None
        self.deleted_dialogs: set[str] = set()
        self.verify_pending_deletion: Callable[[str], Awaitable[None]] | None = None

    async def _run(self, operation: Callable[..., _Result], *args: Any) -> _Result:
        try:
            return await asyncio.get_running_loop().run_in_executor(self._worker, operation, *args)
        except (sqlite3.Error, OSError, ValueError, KeyError, OverflowError) as error:
            raise AgentStorageError(getattr(error, "sqlite_errorname", type(error).__name__)) from None

    @property
    def _db(self) -> sqlite3.Connection:
        assert self._connection is not None
        return self._connection

    def _ready(self) -> sqlite3.Connection:
        db = self._db
        if db.in_transaction:
            db.execute("ROLLBACK")
        return db

    @contextmanager
    def _transaction(self, *, exclusive: bool = False) -> Iterator[sqlite3.Connection]:
        db = self._ready()
        db.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
        try:
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    async def open(self) -> dict[str, float]:
        return await self._run(self._open)

    def _open(self) -> dict[str, float]:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path, isolation_level=None, timeout=1)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA journal_mode=DELETE")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA locking_mode=EXCLUSIVE")
        with self._transaction(exclusive=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= _SCHEMA_VERSION:
                raise AgentStorageError("неподдерживаемая версия схемы SQLite")
            if version == 0:
                for statement in _SCHEMA:
                    db.execute(statement)
            if version in (0, 1):
                for statement in _ANTHROPIC_SCHEMA:
                    db.execute(statement)
            if version < 3:
                for statement in _ANTHROPIC_SESSIONS_SCHEMA:
                    db.execute(statement)
            if version < 4:
                db.execute("ALTER TABLE tool_groups ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
            if version < 5:
                db.execute("DROP INDEX anthropic_dialog_expiry")
                db.execute("ALTER TABLE anthropic_dialogs RENAME COLUMN expires_at TO last_used_at")
                newest = db.execute("SELECT MAX(last_used_at) FROM anthropic_dialogs").fetchone()[0]
                if newest is not None:
                    # Preserve the order of existing rows even if SESSION_TTL changed since they were written.
                    offset = max(self._ttl, newest - time())
                    db.execute("UPDATE anthropic_dialogs SET last_used_at = last_used_at - ?", (offset,))
            if version < 6:
                db.execute("ALTER TABLE anthropic_dialogs ADD COLUMN context_tokens INTEGER")
            if version < 7:
                for statement in _AGENT_HISTORY_SCHEMA:
                    db.execute(statement)
            if version < 8:
                _migrate_responses(db)
            if version < 9:
                db.execute(_PUBLIC_TOOL_NAMES_SCHEMA)
                response_columns = {column["name"] for column in db.execute("PRAGMA table_info(agent_responses)")}
                if "public_tool_names" not in response_columns:
                    db.execute("ALTER TABLE agent_responses ADD COLUMN public_tool_names TEXT")
                self._seed_tool_name_owners(db)
            if version < 10:
                for table in ("tool_groups", "agent_responses"):
                    columns = {column["name"] for column in db.execute(f"PRAGMA table_info({table})")}
                    if "client_session" not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN client_session TEXT")
            if version < 11:
                db.execute(_TURN_REPLAY_SCHEMA)
                columns = {column["name"] for column in db.execute("PRAGMA table_info(tool_groups)")}
                if "reconciliation" not in columns:
                    db.execute("ALTER TABLE tool_groups ADD COLUMN reconciliation TEXT")
            if version != _SCHEMA_VERSION:
                db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            self._prune(db, time(), set())
            reservations = {}
            for row in db.execute(
                "SELECT * FROM tool_groups WHERE upstream_url = ? AND state <> 'settled'", (self._upstream_url,),
            ):
                reservations[row["conversation_id"]] = row["expires_at"]
                if row["gateway_key"] == self._gateway_key and row["upstream_key"] == self._upstream_key:
                    record = self._decode(db, row)
                    assert record.checkpoint is not None
                    record.checkpoint.public.restore(record.conversation_id)
        return reservations

    async def close(self) -> None:
        try:
            await self._run(self._close)
        finally:
            self._worker.shutdown(wait=False)

    def _close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    async def prune(self, protected: set[str], active_transfers: set[str] | None = None) -> None:
        await self._run(self._prune_expired, time(), protected, active_transfers)

    def _prune_expired(self, now: float, protected: set[str], active_transfers: set[str] | None = None) -> None:
        due = self._ready().execute(
            "SELECT 1 FROM tool_groups WHERE expires_at <= ? LIMIT 1", (now,),
        ).fetchone()
        if due:
            with self._transaction() as db:
                self._prune(db, now, protected, active_transfers)

    def _prune(
        self, db: sqlite3.Connection, now: float, protected: set[str], active_transfers: set[str] | None = None,
    ) -> None:
        expired = db.execute(
            """
            SELECT g.id, g.upstream_url, g.conversation_id, g.state, g.protocol, g.gateway_key, g.upstream_key,
                   t.group_id AS moving, t.target_uuid
            FROM tool_groups g LEFT JOIN agent_response_transfers t ON t.group_id = g.id WHERE g.expires_at <= ?
            """, (now,),
        ).fetchall()
        removed = [
            row for row in expired if row["upstream_url"] != self._upstream_url or (
                (active_transfers is None or row["id"] not in active_transfers) and (
                (row["state"] == "settled" and row["moving"] is None)
                or (row["conversation_id"] not in protected and row["target_uuid"] not in protected)
                )
            )
        ]
        for row in removed:
            if row["protocol"] == "responses" and row["state"] == "sending":
                owner = {column: row[column] for column in self._owner}
                mark_tool_outcome(db, owner, row["id"], "unknown")
        db.executemany("DELETE FROM tool_groups WHERE id = ?", [(row["id"],) for row in removed])
        self._trim_settled(db)
        prune_response_replies(db)
        db.execute(
            """
            UPDATE agent_dialogs SET state = 'needs_context', group_id = NULL
            WHERE state = 'waiting' AND NOT EXISTS (
                SELECT 1 FROM tool_groups WHERE id = agent_dialogs.group_id AND state <> 'settled'
            )
            """,
        )

    async def anthropic_dialog(
        self, *, conversation_id: str | None = None, session_id: str | None = None,
    ) -> AgentDialog | None:
        return await self._run(self._anthropic_dialog, conversation_id, session_id)

    def _anthropic_dialog(self, conversation_id: str | None, session_id: str | None) -> AgentDialog | None:
        row = self._ready().execute(
            f"""
            SELECT {_DIALOG_COLUMNS} FROM agent_dialogs WHERE {_OWNER} AND protocol = 'anthropic' AND (
                conversation_id = :conversation OR session_id = :session
            )
            """, {**self._owner, "conversation": conversation_id, "session": session_id},
        ).fetchone()
        return self._decode_dialog(row) if row is not None else None

    async def anthropic_candidates(self, session_digest: str) -> list[AgentDialog]:
        return await self._run(self._anthropic_candidates, session_digest)

    def _anthropic_candidates(self, session_digest: str) -> list[AgentDialog]:
        rows = self._ready().execute(
            f"""
            SELECT {_DIALOG_COLUMNS} FROM agent_dialogs WHERE {_OWNER}
            AND protocol = 'anthropic' AND routing = 'legacy' AND client_session_digest = :session
            """,
            {**self._owner, "session": session_digest},
        )
        return [self._decode_dialog(row) for row in rows]

    async def dialog(self, uuid: str) -> AgentDialog | None:
        return await self._run(lambda: self._dialog(self._ready(), uuid))

    def _dialog(self, db: sqlite3.Connection, uuid: str) -> AgentDialog | None:
        row = db.execute(
            f"SELECT {_DIALOG_COLUMNS} FROM agent_dialogs WHERE {_OWNER} AND conversation_id = :uuid",
            {**self._owner, "uuid": uuid},
        ).fetchone()
        return self._decode_dialog(row) if row is not None else None

    async def history_parent(
        self, prefix_key: str, *, anchor: tuple[str, str] | None = None,
    ) -> tuple[HistoryParent | None, bool]:
        return await self._run(lambda: self._history_parent(self._ready(), prefix_key, anchor))

    def _history_parent(
        self, db: sqlite3.Connection, prefix_key: str, anchor: tuple[str, str] | None = None,
    ) -> tuple[HistoryParent | None, bool]:
        uuid, parent = anchor or (None, None)
        rows = db.execute(
            f"""
            SELECT conversation_id, parent_uuid, ambiguous
            FROM agent_history_parents WHERE {_OWNER} AND prefix_key = :prefix
            AND (:uuid IS NULL OR (conversation_id = :uuid AND parent_uuid = :parent)) LIMIT 2
            """,
            {**self._owner, "prefix": prefix_key, "uuid": uuid, "parent": parent},
        ).fetchall()
        if not rows:
            return None, False
        row = rows[0]
        if len(rows) != 1 or (row["ambiguous"] and anchor is None):
            return None, True
        dialog = self._dialog(db, row["conversation_id"])
        assert dialog is not None
        parent_uuid = row["parent_uuid"]
        if anchor is None and dialog.protocol == "responses":
            if self._response_anchors(db, prefix_key) - {(dialog.conversation_id, parent_uuid)}:
                return None, True
        has_operations = db.execute(
            f"""
            SELECT 1 FROM agent_history_operations WHERE {_OWNER}
            AND conversation_id = :uuid AND parent_uuid = :parent LIMIT 1
            """, {**self._owner, "uuid": dialog.conversation_id, "parent": parent_uuid},
        ).fetchone() is not None
        # A rejected continuation restores the previous digest while keeping the newer generation.
        interrupted = (
            has_operations and dialog.state == "sending" and dialog.group_id is None
            and dialog.parent_uuid == parent_uuid and dialog.request_digest is not None
            and self._history_attempt(db, dialog.conversation_id, parent_uuid, dialog.request_digest) is False
        )
        return HistoryParent(dialog, parent_uuid, has_operations, interrupted), False

    async def observed_history_parent(self, uuid: str, parent: str, prefix_key: str) -> bool:
        return await self._run(self._observed_history_parent, uuid, parent, prefix_key)

    def _observed_history_parent(self, uuid: str, parent: str, prefix_key: str) -> bool:
        return self._ready().execute(
            f"""
            SELECT 1 FROM agent_history_parents WHERE {_OWNER}
            AND conversation_id = :uuid AND parent_uuid = :parent AND prefix_key = :prefix
            """, {**self._owner, "uuid": uuid, "parent": parent, "prefix": prefix_key},
        ).fetchone() is not None

    async def history_attempt(self, uuid: str, parent: str, operation: str) -> bool | None:
        return await self._run(lambda: self._history_attempt(self._ready(), uuid, parent, operation))

    def _history_attempt(self, db: sqlite3.Connection, uuid: str, parent: str, operation: str) -> bool | None:
        row = db.execute(
            f"""
            SELECT accepted FROM agent_history_operations WHERE {_OWNER}
            AND conversation_id = :uuid AND parent_uuid = :parent AND operation_digest = :operation
            """, {**self._owner, "uuid": uuid, "parent": parent, "operation": operation},
        ).fetchone()
        return bool(row["accepted"]) if row is not None else None

    async def tracked_start(
        self, protocol: str, routing: str, session_digest: str | None, operation: str,
    ) -> AgentDialog | None:
        return await self._run(self._tracked_start, protocol, routing, session_digest, operation)

    def _tracked_start(self, protocol: str, routing: str, session_digest: str | None, operation: str) -> AgentDialog | None:
        rows = self._ready().execute(
            f"""
            SELECT {_DIALOG_COLUMNS} FROM agent_dialogs WHERE {_OWNER}
            AND protocol = :protocol AND routing = :routing AND client_session_digest IS :session
            AND initial_digest = :operation AND state <> 'retired' LIMIT 2
            """, {**self._owner, "protocol": protocol, "routing": routing, "session": session_digest, "operation": operation},
        ).fetchall()
        return self._decode_dialog(rows[0]) if len(rows) == 1 else None

    async def response(self, identifier: str) -> SavedResponse | None:
        return await self._visible_response(await self._run(lambda: read_response(self._ready(), self._owner, identifier)))

    async def response_for_operation(self, operation: str) -> SavedResponse | None:
        return await self._visible_response(await self._run(lambda: read_operation(self._ready(), self._owner, operation)))

    async def response_for_history(self, prefix_key: str, request: str) -> SavedResponse | None:
        return await self._visible_response(await self._run(self._response_for_history, prefix_key, request))

    def _response_for_history(self, prefix_key: str, request: str) -> SavedResponse | None:
        db = self._ready()
        parent, ambiguous = self._history_parent(db, prefix_key)
        if ambiguous:
            return None
        candidates = (
            {(parent.dialog.conversation_id, parent.parent_uuid)}
            if parent is not None else self._response_anchors(db, prefix_key)
        )
        if len(candidates) != 1:
            return None
        uuid, parent_uuid = candidates.pop()
        operation = history_operation(uuid, parent_uuid, request)
        return read_operation(db, self._owner, operation)

    def _response_anchors(self, db: sqlite3.Connection, prefix_key: str) -> set[tuple[str, str]]:
        return {tuple(row) for row in db.execute(
            f"""
            SELECT DISTINCT conversation_id, parent_uuid FROM agent_responses
            WHERE {_OWNER} AND output_prefix = :prefix LIMIT 2
            """, {**self._owner, "prefix": prefix_key},
        )}

    async def response_for_group(self, group: str) -> SavedResponse | None:
        return await self._visible_response(await self._run(lambda: read_group_response(self._ready(), self._owner, group)))

    async def save_turn_replay(self, record: TurnReplayWrite) -> None:
        await self._run(lambda: self._write_turn_replay(self._ready(), record))

    def _write_turn_replay(self, db: sqlite3.Connection, record: TurnReplayWrite) -> None:
        db.execute(
            """
            INSERT INTO agent_turn_replays
                (gateway_key, upstream_url, upstream_key, protocol, fingerprint, conversation_id, proof, reply)
            VALUES (
                :gateway_key, :upstream_url, :upstream_key, :protocol, :fingerprint, :conversation, :proof, :reply
            ) ON CONFLICT DO UPDATE SET proof = excluded.proof, reply = excluded.reply
            """,
            {**self._owner, "protocol": record.protocol, "fingerprint": record.fingerprint,
             "conversation": record.conversation, "proof": json.dumps(record.proof),
             "reply": json.dumps(record.reply) if record.reply is not None else None},
        )

    async def turn_replay(
        self, protocol: str, fingerprint: str, conversation: str, *, current: bool,
    ) -> tuple[dict, dict | None] | None:
        if not await self.conversation_available(conversation):
            return None
        reply = await self._run(self._turn_replay, protocol, fingerprint, conversation, current)
        return reply if await self.conversation_available(conversation) else None

    async def has_turn_intent(self, protocol: str, fingerprint: str, group: StoredGroup) -> bool:
        return await self._run(lambda: self._ready().execute(
            f"""
            SELECT 1 FROM agent_turn_replays WHERE {_OWNER} AND protocol = :protocol
            AND fingerprint = :fingerprint AND conversation_id = :conversation
            AND json_extract(proof, '$.source_group') = :group
            """,
            {**self._owner, "protocol": protocol, "fingerprint": fingerprint,
             "conversation": group.conversation_id, "group": group.id},
        ).fetchone() is not None)

    def _turn_replay(
        self, protocol: str, fingerprint: str, conversation: str, current: bool,
    ) -> tuple[dict, dict | None] | None:
        db = self._ready()
        row = db.execute(
            f"""
            SELECT proof, reply FROM agent_turn_replays WHERE {_OWNER}
            AND protocol = :protocol AND fingerprint = :fingerprint AND conversation_id = :conversation
            """,
            {**self._owner, "protocol": protocol, "fingerprint": fingerprint, "conversation": conversation},
        ).fetchone()
        if row is None or (row["reply"] is None and not current):
            return None
        proof = json.loads(row["proof"])
        group = proof.get("group")
        if group is not None and db.execute(
            "SELECT 1 FROM tool_groups WHERE id = ? AND state = 'waiting' AND expires_at > ?",
            (group, time()),
        ).fetchone() is None:
            return None
        if current and proof.get("generation") is not None:
            dialog = self._dialog(db, conversation)
            if dialog is None or dialog.generation != proof["generation"]:
                return None
            if row["reply"] is None:
                return (proof, None) if dialog.request_digest == proof.get("operation") else None
            if group is not None and (dialog.state != "waiting" or dialog.group_id != group):
                return None
            if group is None:
                if dialog.request_digest != proof.get("operation") or dialog.state not in ("ready", "needs_context"):
                    return None
                if dialog.state == "ready" and dialog.parent_uuid != proof.get("end"):
                    return None
        return proof, json.loads(row["reply"]) if row["reply"] is not None else None

    async def discard_turn_intent(self, record: TurnReplayWrite) -> None:
        await self._run(lambda: self._ready().execute(
            f"""
            DELETE FROM agent_turn_replays WHERE {_OWNER}
            AND protocol = :protocol AND fingerprint = :fingerprint AND conversation_id = :conversation
            AND proof = :proof AND reply IS NULL
            """,
            {**self._owner, "protocol": record.protocol, "fingerprint": record.fingerprint,
             "conversation": record.conversation, "proof": json.dumps(record.proof)},
        ))

    async def turn_delivered(self, protocol: str, fingerprint: str, conversation: str, identifier: str) -> None:
        await self._run(self._turn_delivered, protocol, fingerprint, conversation, identifier)

    def _turn_delivered(self, protocol: str, fingerprint: str, conversation: str, identifier: str) -> None:
        self._ready().execute(
            f"""
            DELETE FROM agent_turn_replays WHERE {_OWNER}
            AND protocol = :protocol AND fingerprint = :fingerprint AND conversation_id = :conversation
            AND json_extract(reply, '$.id') = :identifier
            """,
            {**self._owner, "protocol": protocol, "fingerprint": fingerprint, "conversation": conversation,
             "identifier": identifier},
        )

    async def conversation_available(self, identifier: str) -> bool:
        if self.verify_pending_deletion is not None:
            await self.verify_pending_deletion(identifier)
        return identifier not in self.deleted_dialogs

    async def _visible_response(self, response: SavedResponse | None) -> SavedResponse | None:
        return response if response is not None and await self.conversation_available(response.conversation_id) else None

    async def title_conversation(self, family: str, session: str) -> str | None:
        identifiers = await self._run(self._title_conversations, family, session)
        candidates = set(identifiers) - self.deleted_dialogs
        return next(iter(candidates)) if len(candidates) == 1 else None

    def _title_conversations(self, family: str, session: str) -> list[str]:
        routes = (family, "legacy" if family == "claude" else family)
        return [row[0] for row in self._ready().execute(
            f"""
            SELECT conversation_id FROM agent_dialogs WHERE {_OWNER}
            AND client_session_digest = :session AND routing IN (:routing, :legacy)
            AND state = 'ready' AND parent_uuid IS NOT NULL
            """,
            {**self._owner, "session": session, "routing": routes[0], "legacy": routes[1]},
        )]

    async def response_history(self, response: SavedResponse) -> list[dict[str, Any]]:
        return await self._run(lambda: read_history(self._ready(), self._owner, response.history_digest))

    async def response_transfer(self, group_id: str) -> ResponseTransfer | None:
        return await self._run(lambda: read_transfer(self._ready(), self._owner, group_id))

    async def transfer_reservations(self) -> list[tuple[str, float, str | None]]:
        return await self._run(lambda: [tuple(row) for row in self._ready().execute(
            """
            SELECT t.group_id, g.expires_at, t.target_uuid
            FROM agent_response_transfers t JOIN tool_groups g ON g.id = t.group_id
            WHERE g.upstream_url = ?
            """, (self._upstream_url,),
        )])

    async def reserve_tool_names(
        self, conversation: str, declared: set[str], observed: set[str],
    ) -> tuple[dict[str, str], set[str]]:
        return await self._run(self._reserve_tool_names, conversation, declared, observed)

    def _seed_tool_name_owners(self, db: sqlite3.Connection) -> None:
        # A migrated dialog may be evicted before its next request can claim its former names.
        columns = "gateway_key, upstream_url, upstream_key, conversation_id"
        bases = tuple(PUBLIC_AGENT_TOOL_ALIASES.values())

        def relevant(*data: str | None) -> bool:
            return any(base in value for value in data if value is not None for base in bases)

        def remember(row: sqlite3.Row, names: set[str]) -> None:
            values = {key: row[key] for key in self._owner}
            values["conversation"] = row["conversation_id"]
            current = self._read_tool_name_owners(db, values)
            owners, _ = assign_tool_names(current, set(), names)
            if owners != current:
                self._write_tool_name_owners(db, values, owners)

        for row in db.execute(f"SELECT {columns}, client_tool_names FROM agent_dialogs"):
            if relevant(row["client_tool_names"]):
                remember(row, set(json.loads(row["client_tool_names"])))
        for row in db.execute(f"SELECT {columns}, checkpoint, attempt FROM tool_groups WHERE checkpoint IS NOT NULL"):
            if relevant(row["checkpoint"], row["attempt"]):
                public = json.loads(row["checkpoint"])["public"]
                names = set(public["names"]) | set(public["client_tool_names"])
                followup = (json.loads(row["attempt"]).get("followup") or {}) if row["attempt"] else {}
                names.update(followup.get("client_tool_names") or ())
                remember(row, names)
        for row in db.execute(f"SELECT {columns}, body, public_tool_names FROM agent_responses"):
            if not relevant(row["body"], row["public_tool_names"]):
                continue
            if row["public_tool_names"] is not None:
                names = set(json.loads(row["public_tool_names"]))
            else:
                names = legacy_response_tool_names(json.loads(row["body"]))
            remember(row, names)

    def _reserve_tool_names(
        self, conversation: str, declared: set[str], observed: set[str],
    ) -> tuple[dict[str, str], set[str]]:
        values = {**self._owner, "conversation": conversation}
        with self._transaction() as db:
            current = self._read_tool_name_owners(db, values)
            row = db.execute(
                f"SELECT client_tool_names FROM agent_dialogs WHERE {_OWNER} AND conversation_id = :conversation", values,
            ).fetchone()
            known = observed | set(json.loads(row["client_tool_names"])) if row is not None else observed
            owners, added = assign_tool_names(current, declared, known)
            if owners != current:
                self._write_tool_name_owners(db, values, owners)
        return owners, added

    async def rollback_tool_names(self, conversation: str, added: dict[str, str]) -> None:
        await self._run(self._rollback_tool_names, conversation, added)

    def _rollback_tool_names(self, conversation: str, added: dict[str, str]) -> None:
        values = {**self._owner, "conversation": conversation}
        with self._transaction() as db:
            owners = self._read_tool_name_owners(db, values)
            if any(owners.get(name) != client for name, client in added.items()):
                raise AgentStorageError("назначение имени инструмента изменилось")
            self._write_tool_name_owners(db, values, {name: client for name, client in owners.items() if name not in added})

    @staticmethod
    def _read_tool_name_owners(db: sqlite3.Connection, values: dict[str, str]) -> dict[str, str]:
        row = db.execute(
            f"SELECT owners FROM agent_public_tool_names WHERE {_OWNER} AND conversation_id = :conversation", values,
        ).fetchone()
        return json.loads(row["owners"]) if row is not None else {}

    @staticmethod
    def _write_tool_name_owners(db: sqlite3.Connection, values: dict[str, str], owners: dict[str, str]) -> None:
        if owners:
            db.execute(
                """
                INSERT INTO agent_public_tool_names (gateway_key, upstream_url, upstream_key, conversation_id, owners)
                VALUES (:gateway_key, :upstream_url, :upstream_key, :conversation, :owners)
                ON CONFLICT (gateway_key, upstream_url, upstream_key, conversation_id)
                DO UPDATE SET owners = excluded.owners
                """, {**values, "owners": json.dumps(owners)},
            )
        else:
            db.execute(f"DELETE FROM agent_public_tool_names WHERE {_OWNER} AND conversation_id = :conversation", values)

    async def begin_creation(self, operation: str) -> str | None:
        return await self._run(self._begin_creation, operation)

    async def creation_target(self, operation: str) -> str | None:
        return await self._run(lambda: self._creation_target(self._ready(), operation))

    def _creation_target(self, db: sqlite3.Connection, operation: str) -> str | None:
        row = db.execute(
            f"SELECT target_uuid FROM agent_dialog_creations WHERE {_OWNER} AND operation = :operation",
            {**self._owner, "operation": operation},
        ).fetchone()
        if row is None:
            return None
        if row["target_uuid"] is None:
            raise unknown_creation()
        return row["target_uuid"]

    def _begin_creation(self, operation: str) -> str | None:
        values = {**self._owner, "operation": operation}
        with self._transaction() as db:
            target = self._creation_target(db, operation)
            if target is not None:
                return target
            db.execute(
                """
                INSERT INTO agent_dialog_creations (gateway_key, upstream_url, upstream_key, operation)
                VALUES (:gateway_key, :upstream_url, :upstream_key, :operation)
                """, values,
            )
        return None

    async def finish_creation(self, operation: str, uuid: str | None) -> None:
        await self._run(self._finish_creation, operation, uuid)

    def _finish_creation(self, operation: str, uuid: str | None) -> None:
        with self._transaction() as db:
            values = {**self._owner, "operation": operation, "uuid": uuid}
            action = "DELETE FROM agent_dialog_creations" if uuid is None else "UPDATE agent_dialog_creations SET target_uuid = :uuid"
            changed = db.execute(f"{action} WHERE {_OWNER} AND operation = :operation AND target_uuid IS NULL", values)
            if changed.rowcount != 1:
                raise AgentStorageError("состояние создания диалога изменилось")

    async def begin_transfer_target(self, group_id: str) -> str | None:
        return await self._run(self._begin_transfer_target, group_id)

    def _begin_transfer_target(self, group_id: str) -> str | None:
        with self._transaction() as db:
            row = db.execute(
                f"""
                SELECT t.target_uuid, t.creating
                FROM agent_response_transfers t JOIN tool_groups g ON g.id = t.group_id
                WHERE {_OWNER} AND t.group_id = :group_id
                """, {**self._owner, "group_id": group_id},
            ).fetchone()
            if row is None:
                raise AgentStorageError("состояние переноса результатов изменилось")
            if row["target_uuid"] is not None:
                return row["target_uuid"]
            if row["creating"]:
                raise unknown_creation()
            db.execute("UPDATE agent_response_transfers SET creating = 1 WHERE group_id = ?", (group_id,))
        return None

    async def finish_transfer_target(self, group_id: str, uuid: str | None) -> None:
        await self._run(self._finish_transfer_target, group_id, uuid)

    def _finish_transfer_target(self, group_id: str, uuid: str | None) -> None:
        with self._transaction() as db:
            if db.execute(
                "UPDATE agent_response_transfers SET target_uuid = ?, creating = 0 WHERE group_id = ? AND creating = 1",
                (uuid, group_id),
            ).rowcount != 1:
                raise AgentStorageError("состояние создания диалога изменилось")

    @staticmethod
    def _decode_dialog(row: sqlite3.Row) -> AgentDialog:
        values = dict(row)
        values["client_tool_names"] = tuple(json.loads(values["client_tool_names"]))
        values["compact_pending"] = bool(values["compact_pending"])
        values["provisional"] = bool(values["provisional"])
        values["initial_accepted"] = bool(values["initial_accepted"])
        return AgentDialog(**values)

    async def anthropic_slot(
        self, starting: int, protected: set[str], *, provisional: bool, compaction_id: str | None, routing: str,
    ) -> str | None:
        return await self._run(self._anthropic_slot, starting, protected, provisional, compaction_id, routing)

    def _anthropic_slot(
        self, starting: int, protected: set[str], provisional: bool, compaction_id: str | None, routing: str,
    ) -> str | None:
        db = self._ready()
        count = db.execute(
            f"""
            SELECT COUNT(*) FROM agent_dialogs WHERE {_OWNER} AND NOT EXISTS (
                SELECT 1 FROM agent_zcode_replacements r
                WHERE r.gateway_key = agent_dialogs.gateway_key AND r.upstream_url = agent_dialogs.upstream_url
                AND r.upstream_key = agent_dialogs.upstream_key AND r.target_uuid = agent_dialogs.conversation_id
            )
            """, self._owner,
        ).fetchone()[0]
        if count + starting < self._limit:
            return None
        candidates = db.execute(
            """
            SELECT d.conversation_id FROM agent_dialogs AS d
            WHERE d.gateway_key = :gateway_key AND d.upstream_url = :upstream_url
              AND d.upstream_key = :upstream_key AND d.state <> 'sending'
              AND (
                d.state = 'retired' OR d.routing IN ('history', 'shared', 'claude')
                OR (d.routing = 'deepseek' AND d.protocol <> 'anthropic')
                OR (d.routing = 'deepseek' AND :routing IN ('legacy', 'deepseek'))
                OR (d.routing = 'zcode' AND :routing IN ('legacy', 'zcode'))
                OR (:routing = 'legacy' AND (:provisional = 0 OR d.conversation_id = :compaction))
              )
              AND NOT EXISTS (
                SELECT 1 FROM tool_groups AS g WHERE g.upstream_url = d.upstream_url
                AND g.conversation_id = d.conversation_id AND g.state <> 'settled'
            )
              AND NOT EXISTS (
                SELECT 1 FROM agent_zcode_replacements r
                WHERE r.gateway_key = d.gateway_key AND r.upstream_url = d.upstream_url
                AND r.upstream_key = d.upstream_key AND r.target_uuid = d.conversation_id
              )
              AND NOT EXISTS (
                SELECT 1 FROM agent_zcode_replacements r JOIN agent_dialogs next
                ON next.gateway_key = r.gateway_key AND next.upstream_url = r.upstream_url
                AND next.upstream_key = r.upstream_key AND next.conversation_id = r.target_uuid
                WHERE r.gateway_key = d.gateway_key AND r.upstream_url = d.upstream_url
                AND r.upstream_key = d.upstream_key AND r.victim_uuid = d.conversation_id
                AND next.state NOT IN ('empty', 'retired')
              )
            ORDER BY CASE WHEN d.state = 'retired' THEN 0 WHEN d.routing IN ('history', 'shared', 'claude') THEN 1
                     WHEN d.routing = 'deepseek' AND d.protocol <> 'anthropic' THEN 1
                     WHEN d.routing = 'deepseek' THEN 2 WHEN d.conversation_id = :compaction THEN 4 ELSE 3 END,
                d.provisional DESC, d.last_used_at, d.rowid
            """, {**self._owner, "provisional": provisional, "compaction": compaction_id, "routing": routing},
        )
        for row in candidates:
            if row["conversation_id"] == compaction_id or row["conversation_id"] not in protected:
                return row["conversation_id"]
        raise AnthropicCapacityError()

    async def register_anthropic(
        self, dialog: AgentDialog, victim: str | None, compaction: AgentDialog | None,
    ) -> AgentDialog:
        return await self._run(self._register_anthropic, dialog, victim, compaction)

    def _register_anthropic(
        self, dialog: AgentDialog, victim: str | None, compaction: AgentDialog | None,
    ) -> AgentDialog:
        dialog = replace(dialog, last_used_at=time())
        values = {**self._owner, **asdict(dialog), "victim": victim}
        values["client_tool_names"] = json.dumps(dialog.client_tool_names)
        with self._transaction() as db:
            replacement = None
            if compaction is not None:
                changed = db.execute(
                    f"""
                    UPDATE agent_dialogs SET session_id = NULL, client_session_digest = NULL, compact_pending = 0
                    WHERE {_OWNER} AND conversation_id = :source AND state = 'ready' AND generation = :generation
                      AND parent_uuid IS :parent AND client_session_digest IS :client_session
                      AND compact_pending = :pending
                    """, {
                        **self._owner, "source": compaction.conversation_id, "generation": compaction.generation,
                        "parent": compaction.parent_uuid, "client_session": compaction.client_session_digest,
                        "pending": compaction.compact_pending,
                    },
                )
                if changed.rowcount != 1:
                    raise ApiError("Контекст диалога уже изменился.", 409, {"upstream_error_type": "conversation_busy"})
            if victim is not None:
                current = self._dialog(db, victim)
                if (
                    current is not None and dialog.routing == current.routing == "zcode"
                    and dialog.protocol == current.protocol and current.state == "ready"
                    and dialog.client_session_digest == current.client_session_digest
                ):
                    replacement = current
                    self._clear_empty_replacement(db, current.conversation_id)
                else:
                    self._delete_dialog(db, victim)
            if dialog.session_id is not None:
                db.execute(
                    f"UPDATE agent_dialogs SET session_id = NULL "
                    f"WHERE {_OWNER} AND session_id = :session_id", values,
                )
            db.execute(
                """
                INSERT INTO agent_dialogs (
                    gateway_key, upstream_url, upstream_key, conversation_id, session_id, generation, state,
                    parent_uuid, history_digest, system_digest, request_digest, compacted_digest,
                    compact_pending, group_id, client_tool_names, last_used_at, client_session_digest, provisional,
                    context_tokens, protocol, routing, creation_digest, initial_digest
                ) VALUES (
                    :gateway_key, :upstream_url, :upstream_key, :conversation_id, :session_id, :generation, :state,
                    :parent_uuid, :history_digest, :system_digest, :request_digest, :compacted_digest,
                    :compact_pending, :group_id, :client_tool_names, :last_used_at, :client_session_digest, :provisional,
                    :context_tokens, :protocol, :routing, :creation_digest, :initial_digest
                )
                """, values,
            )
            if dialog.protocol == "responses" and dialog.initial_digest and dialog.initial_digest.startswith("transfer:"):
                transfer_id = dialog.initial_digest.removeprefix("transfer:")
                changed = db.execute(
                    "SELECT 1 FROM agent_response_transfers WHERE target_uuid = ? AND group_id = ?",
                    (dialog.conversation_id, transfer_id),
                )
                if changed.fetchone() is None:
                    raise AgentStorageError("состояние переноса результатов изменилось")
            if dialog.state == "ready" and dialog.creation_digest is not None:
                assert dialog.parent_uuid and dialog.history_digest and dialog.system_digest
                self._remember_history_parent(db, dialog, AgentReply(
                    dialog.parent_uuid, dialog.history_digest, dialog.system_digest, dialog.context_tokens,
                    dialog.replay_history_digest,
                ))
            if replacement is not None:
                db.execute(
                    """
                    INSERT INTO agent_zcode_replacements
                        (gateway_key, upstream_url, upstream_key, target_uuid, victim_uuid, victim_generation)
                    VALUES (:gateway_key, :upstream_url, :upstream_key, :target, :victim, :generation)
                    """, {
                        **self._owner, "target": dialog.conversation_id, "victim": replacement.conversation_id,
                        "generation": replacement.generation,
                    },
                )
            operation = creation_operation(dialog)
            if operation is not None:
                db.execute(
                    f"""
                    DELETE FROM agent_dialog_creations
                    WHERE {_OWNER} AND operation = :operation AND target_uuid = :uuid
                    """, {**self._owner, "operation": operation, "uuid": dialog.conversation_id},
                )
        return dialog

    def _delete_dialog(self, db: sqlite3.Connection, uuid: str) -> None:
        values = {**self._owner, "uuid": uuid}
        db.execute(f"DELETE FROM agent_dialogs WHERE {_OWNER} AND conversation_id = :uuid", values)
        db.execute(f"DELETE FROM agent_turn_replays WHERE {_OWNER} AND conversation_id = :uuid", values)
        db.execute(
            f"DELETE FROM agent_zcode_replacements WHERE {_OWNER} AND (target_uuid = :uuid OR victim_uuid = :uuid)",
            values,
        )

    async def purge_deleted_conversation(self, uuid: str) -> set[str]:
        self.deleted_dialogs.add(uuid)
        return await self._run(self._purge_deleted_conversation, uuid)

    def _purge_deleted_conversation(self, uuid: str) -> set[str]:
        values = {**self._owner, "uuid": uuid}
        upstream = "upstream_url = :upstream_url AND upstream_key = :upstream_key"
        with self._transaction() as db:
            groups = {
                row[0] for row in db.execute(
                    f"SELECT id FROM tool_groups WHERE {upstream} AND conversation_id = :uuid", values,
                )
            }
            purge_conversation_history(db, values)
            for table in ("agent_dialogs", "tool_groups", "agent_responses", "agent_public_tool_names", "agent_turn_replays"):
                db.execute(f"DELETE FROM {table} WHERE {upstream} AND conversation_id = :uuid", values)
            db.execute(f"DELETE FROM agent_dialog_creations WHERE {upstream} AND target_uuid = :uuid", values)
            db.execute(
                f"DELETE FROM agent_zcode_replacements WHERE {upstream} AND (target_uuid = :uuid OR victim_uuid = :uuid)",
                values,
            )
            targets = db.execute(
                f"SELECT group_id FROM agent_response_transfers WHERE target_uuid = :uuid AND group_id IN "
                f"(SELECT id FROM tool_groups WHERE {upstream})", values,
            ).fetchall()
            for target in targets:
                groups.add(target[0])
                db.execute("DELETE FROM agent_response_transfers WHERE group_id = ?", (target[0],))
        return groups

    def _clear_empty_replacement(self, db: sqlite3.Connection, uuid: str) -> None:
        row = db.execute(
            f"SELECT target_uuid FROM agent_zcode_replacements WHERE {_OWNER} AND victim_uuid = :uuid",
            {**self._owner, "uuid": uuid},
        ).fetchone()
        if row is None:
            return
        target = self._dialog(db, row["target_uuid"])
        if target is not None and target.state not in ("empty", "retired"):
            raise AnthropicCapacityError()
        self._delete_dialog(db, row["target_uuid"])

    def _confirm_replacement(self, db: sqlite3.Connection, uuid: str) -> None:
        values = {**self._owner, "uuid": uuid}
        row = db.execute(
            f"SELECT victim_uuid, victim_generation FROM agent_zcode_replacements WHERE {_OWNER} AND target_uuid = :uuid",
            values,
        ).fetchone()
        if row is None:
            return
        victim = self._dialog(db, row["victim_uuid"])
        if victim is not None and victim.state == "ready" and victim.generation == row["victim_generation"]:
            self._delete_dialog(db, victim.conversation_id)
        else:
            db.execute(f"DELETE FROM agent_zcode_replacements WHERE {_OWNER} AND target_uuid = :uuid", values)

    def _adopt_zcode(
        self, db: sqlite3.Connection, uuid: str, group: str, generation: int, origin: ZCodeOrigin | None,
    ) -> None:
        if origin is None or not origin.tracked:
            return
        values = {**self._owner, "uuid": uuid, "group": group, "generation": generation, "scope": origin.scope}
        updated = db.execute(
            f"""
            UPDATE agent_dialogs SET routing = 'zcode', client_session_digest = :scope
            WHERE {_OWNER} AND conversation_id = :uuid AND generation = :generation AND state = 'waiting'
            AND group_id = :group AND routing = 'history'
            """, values,
        )
        if updated.rowcount == 1:
            db.execute(f"DELETE FROM agent_history_parents WHERE {_OWNER} AND conversation_id = :uuid", values)

    async def update_dialog(
        self, expected: AgentDialog, updated: AgentDialog, *, session_id: str | None = None,
        previous_main: AgentDialog | None = None, claim_prefix: str | None = None,
        parent_operation: tuple[str, str] | None = None, rollback: bool = False,
        claim_anchor: tuple[str, str] | None = None,
    ) -> AgentDialog | None:
        return await self._run(
            self._update_dialog, expected, updated, session_id, previous_main, claim_prefix, parent_operation, rollback,
            claim_anchor,
        )

    def _update_dialog(
        self, expected: AgentDialog, updated: AgentDialog, session_id: str | None,
        previous_main: AgentDialog | None, claim_prefix: str | None, parent_operation: tuple[str, str] | None, rollback: bool,
        claim_anchor: tuple[str, str] | None,
    ) -> AgentDialog | None:
        updated = replace(updated, last_used_at=time())
        pointer_changed = expected.session_id != updated.session_id
        values = {
            **self._owner, **asdict(updated),
            "client_tool_names": json.dumps(updated.client_tool_names),
            "expected_state": expected.state, "expected_generation": expected.generation,
            "expected_parent": expected.parent_uuid, "expected_session": session_id,
            "expected_client_session": expected.client_session_digest, "expected_pending": expected.compact_pending,
            "pointer_changed": pointer_changed, "expected_pointer": expected.session_id,
        }
        with self._transaction() as db:
            if claim_prefix is not None:
                parent, _ = self._history_parent(db, claim_prefix, claim_anchor)
                if parent is None or parent.dialog != expected or not parent.can_continue:
                    return None
            if parent_operation is not None:
                operation_parent, digest = parent_operation
                if self._history_attempt(db, expected.conversation_id, operation_parent, digest) is not None:
                    return None
            if pointer_changed and not self._main_pointer_matches(db, updated.session_id, previous_main):
                return None
            row = db.execute(
                f"""
                UPDATE agent_dialogs SET generation = :generation, state = :state, parent_uuid = :parent_uuid,
                    history_digest = :history_digest, replay_history_digest = :replay_history_digest,
                    system_digest = :system_digest, request_digest = :request_digest,
                    compact_pending = :compact_pending, client_tool_names = :client_tool_names, last_used_at = :last_used_at,
                    provisional = :provisional, context_tokens = :context_tokens
                WHERE {_OWNER} AND conversation_id = :conversation_id AND generation = :expected_generation
                  AND state = :expected_state AND parent_uuid IS :expected_parent
                  AND client_session_digest IS :expected_client_session AND compact_pending = :expected_pending
                  AND (:expected_session IS NULL OR session_id = :expected_session)
                  AND (:pointer_changed = 0 OR session_id IS :expected_pointer)
                """, values,
            )
            if row.rowcount != 1:
                return None
            if parent_operation is not None:
                operation_parent, digest = parent_operation
                db.execute(
                    """
                    INSERT INTO agent_history_operations (
                        gateway_key, upstream_url, upstream_key, conversation_id, parent_uuid, operation_digest, generation
                    ) VALUES (
                        :gateway_key, :upstream_url, :upstream_key, :conversation_id, :operation_parent, :digest, :generation
                    )
                    """, {**values, "operation_parent": operation_parent, "digest": digest},
                )
            elif rollback and expected.state == "sending":
                db.execute(
                    f"""
                    DELETE FROM agent_history_operations
                    WHERE {_OWNER} AND conversation_id = :conversation_id
                    AND generation = :expected_generation AND accepted = 0
                    """, values,
                )
            if pointer_changed:
                attaching = updated.session_id is not None
                source = previous_main if attaching else expected
                destination = updated if attaching else previous_main
                for dialog, pointer in ((source, None), (destination, updated.session_id or expected.session_id)):
                    if dialog is not None:
                        db.execute(
                            f"UPDATE agent_dialogs SET session_id = :pointer WHERE {_OWNER} AND conversation_id = :uuid",
                            {**self._owner, "pointer": pointer, "uuid": dialog.conversation_id},
                        )
            return updated

    def _main_pointer_matches(
        self, db: sqlite3.Connection, new_session_id: str | None, previous_main: AgentDialog | None,
    ) -> bool:
        if new_session_id is not None:
            row = db.execute(
                f"SELECT {_DIALOG_COLUMNS} FROM agent_dialogs WHERE {_OWNER} AND session_id = :session",
                {**self._owner, "session": new_session_id},
            ).fetchone()
            return (self._decode_dialog(row) if row is not None else None) == previous_main
        if previous_main is None:
            return True
        # The old dialog can advance without class hints while the pointer is temporarily detached.
        return db.execute(
            f"""
            SELECT 1 FROM agent_dialogs WHERE {_OWNER} AND conversation_id = :uuid
              AND client_session_digest = :session AND session_id IS NULL
            """, {**self._owner, "uuid": previous_main.conversation_id, "session": previous_main.client_session_digest},
        ).fetchone() is not None

    async def mark_anthropic_compacted(self, group: StoredGroup, session_id: str) -> None:
        await self._run(self._mark_anthropic_compacted, group, session_id)

    def _mark_anthropic_compacted(self, group: StoredGroup, session_id: str) -> None:
        with self._transaction() as db:
            self._mark_compacted(db, group, session_id)

    def _mark_compacted(self, db: sqlite3.Connection, group: StoredGroup, session_id: str) -> None:
        assert group.checkpoint is not None and group.checkpoint.anthropic is not None
        db.execute(
            f"""
            UPDATE agent_dialogs SET compact_pending = 1 WHERE {_OWNER}
            AND conversation_id = :conversation AND state = 'waiting' AND group_id = :group_id
            AND routing = 'legacy' AND generation = :generation AND client_session_digest = :session_id
            """, {
                **self._owner, "session_id": session_id, "group_id": group.id,
                "conversation": group.conversation_id, "generation": group.checkpoint.anthropic.generation,
            },
        )

    async def finish_dialog(
        self, dialog: AgentDialog, reply: AgentReply | None, *, accepted: bool = False, response: ResponseWrite | None = None,
        replay: TurnReplayWrite | None = None,
    ) -> None:
        await self._run(self._finish_dialog, dialog, reply, accepted, response, replay)

    def _finish_dialog(
        self, dialog: AgentDialog, reply: AgentReply | None, accepted: bool, response: ResponseWrite | None,
        replay: TurnReplayWrite | None = None,
    ) -> None:
        with self._transaction() as db:
            updated = self._complete_dialog(
                db, dialog.conversation_id, dialog.generation, group_id=None, reply=reply, accepted=accepted,
            )
            if not updated:
                raise AgentStorageError("состояние диалога агента изменилось")
            if response is not None:
                write_response(db, self._owner, response)
            if replay is not None:
                self._write_turn_replay(db, replay)

    async def save_response(self, response: ResponseWrite, *, replay: TurnReplayWrite | None = None) -> None:
        await self._run(self._save_response, response, replay)

    def _save_response(self, response: ResponseWrite, replay: TurnReplayWrite | None = None) -> None:
        with self._transaction() as db:
            write_response(db, self._owner, response)
            if replay is not None:
                self._write_turn_replay(db, replay)

    def _complete_dialog(
        self, db: sqlite3.Connection, conversation: str, generation: int | None, *,
        group_id: str | None, reply: AgentReply | None, accepted: bool = False,
    ) -> bool:
        values = {
            **self._owner, "conversation": conversation, "generation": generation, "group_id": group_id,
            "previous_state": "waiting" if group_id else "sending", "last_used_at": time(),
            "state": "ready" if reply else "needs_context",
            "parent_uuid": reply.parent_uuid if reply else None,
            "history_digest": reply.history_digest if reply else None,
            "replay_history_digest": reply.replay_history_digest if reply else None,
            "system_digest": reply.system_digest if reply else None,
            "context_tokens": reply.context_tokens if reply else None,
        }
        changed = db.execute(
            f"""
            UPDATE agent_dialogs SET state = :state, parent_uuid = :parent_uuid, history_digest = :history_digest,
                replay_history_digest = :replay_history_digest,
                system_digest = :system_digest, group_id = NULL, last_used_at = :last_used_at,
                context_tokens = :context_tokens
            WHERE {_OWNER} AND conversation_id = :conversation AND state = :previous_state AND group_id IS :group_id
                AND (:generation IS NULL OR generation = :generation)
            """, values,
        )
        if changed.rowcount != 1:
            return False
        if reply is not None:
            dialog = self._dialog(db, conversation)
            assert dialog is not None
            if dialog.creation_digest is not None:
                self._remember_history_parent(db, dialog, reply)
        if generation is not None and (reply is not None or accepted):
            self._confirm_dialog_operation(db, conversation, generation)
        return True

    def _remember_history_parent(self, db: sqlite3.Connection, dialog: AgentDialog, reply: AgentReply) -> None:
        assert dialog.creation_digest is not None
        for digest in (reply.history_digest, reply.replay_history_digest):
            if digest is None:
                continue
            prefix = history_prefix_key(
                dialog.protocol, dialog.routing, dialog.client_session_digest, dialog.creation_digest,
                reply.system_digest, digest,
            )
            values = {**self._owner, "uuid": dialog.conversation_id, "parent": reply.parent_uuid, "prefix": prefix}
            db.execute(
                """
                INSERT INTO agent_history_parents
                    (gateway_key, upstream_url, upstream_key, conversation_id, parent_uuid, prefix_key)
                VALUES (:gateway_key, :upstream_url, :upstream_key, :uuid, :parent, :prefix)
                ON CONFLICT (gateway_key, upstream_url, upstream_key, conversation_id, parent_uuid, prefix_key) DO NOTHING
                """, values,
            )
            db.execute(
                f"""
                UPDATE agent_history_parents SET ambiguous = 1 WHERE {_OWNER} AND prefix_key = :prefix
                AND (SELECT COUNT(*) FROM agent_history_parents WHERE {_OWNER} AND prefix_key = :prefix) > 1
                """, values,
            )

    def _confirm_dialog_operation(self, db: sqlite3.Connection, conversation: str, generation: int) -> None:
        self._confirm_replacement(db, conversation)
        values = {**self._owner, "uuid": conversation, "generation": generation}
        db.execute(
            f"""
            UPDATE agent_history_operations SET accepted = 1
            WHERE {_OWNER} AND conversation_id = :uuid AND generation = :generation
            """, values,
        )
        db.execute(
            f"""
            UPDATE agent_dialogs SET initial_accepted = 1 WHERE {_OWNER} AND conversation_id = :uuid
            AND generation = :generation AND initial_digest IS NOT NULL AND initial_accepted = 0
            AND (initial_digest = request_digest OR protocol = 'responses')
            """, values,
        )

    def _trim_settled(self, db: sqlite3.Connection) -> None:
        db.execute(
            """
            DELETE FROM tool_groups WHERE id IN (
                SELECT id FROM tool_groups g WHERE state = 'settled'
                AND NOT EXISTS (SELECT 1 FROM agent_response_transfers t WHERE t.group_id = g.id)
                ORDER BY settled_at DESC, rowid DESC LIMIT -1 OFFSET ?
            )
            """, (self._limit,),
        )
        db.execute(
            """
            DELETE FROM agent_turn_replays WHERE coalesce(
                json_extract(proof, '$.source_group'), json_extract(proof, '$.group')
            ) IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM tool_groups WHERE id = coalesce(
                    json_extract(proof, '$.source_group'), json_extract(proof, '$.group')
                )
            )
            """,
        )

    def _decode(self, db: sqlite3.Connection, row: sqlite3.Row) -> StoredGroup:
        identifiers = dict(db.execute(
            "SELECT external_id, upstream_id FROM tool_call_ids WHERE group_id = ? ORDER BY position", (row["id"],),
        ).fetchall())
        checkpoint = (
            AgentCheckpoint.model_validate(json.loads(row["checkpoint"]), strict=True) if row["checkpoint"] else None
        )
        attempt = SavedAttempt.model_validate(json.loads(row["attempt"]), strict=True) if row["attempt"] else None
        if not identifiers or (checkpoint is not None and (
            len(identifiers) != len(checkpoint.public.client_arguments)
            or set(identifiers.values()) != checkpoint.public.client_arguments.keys()
        )):
            raise ValueError("Invalid identifiers for the stored tool group")
        external_confirmed = row["external_confirmed"]
        if attempt is not None:
            assert checkpoint is not None
            batch = attempt.batch
            client_count = attempt.confirmed_client_count(identifiers) if attempt.external else len(identifiers)
            # Schema v1 files from the original implementation counted the whole Public batch.
            legacy_count = len(batch.confirmed) if attempt.external else len(checkpoint.public.pending_ids)
            if (
                not batch.parent or not batch.expected or len(set(batch.confirmed)) != len(batch.confirmed)
                or not set(batch.confirmed) <= batch.expected.keys()
                or external_confirmed not in (client_count, legacy_count)
                or (attempt.external and (
                    batch.parent != checkpoint.public.parent
                    or batch.expected.keys() != set(checkpoint.public.pending_ids)
                ))
            ):
                raise ValueError("Invalid attempt for the stored tool group")
            external_confirmed = client_count
            followup = attempt.followup
            if (attempt.version in (2, 3)) != (followup is not None):
                raise ValueError("Invalid version for the stored tool attempt")
            if followup is not None:
                phase = followup.phase
                generating = phase in ("sending_response", "response_accepted")
                context = checkpoint.dialog_context
                generation = context.generation if context is not None else None
                saved_context = followup.context
                if (
                    not attempt.external
                    or (attempt.version == 2 and (row["protocol"] == "anthropic") != (saved_context is not None))
                    or (attempt.version == 3) != (followup.results_digest is not None)
                    or (saved_context is not None and saved_context.generation != generation)
                    or (phase != "saving_results" and (
                        not followup.result_parent or batch.result_branch()[0] != followup.result_parent
                    ))
                    or (phase == "response_accepted") != bool(followup.accepted_uuid)
                    or (not generating and (followup.previous_client_tool_names is not None
                                           or followup.client_tool_names is not None))
                    or (generating and (followup.previous_client_tool_names is None
                                        or followup.client_tool_names is None))
                    or (followup.automatic_batch is not None and phase != "response_accepted")
                ):
                    raise ValueError("Invalid continuation for the stored tool group")
        return StoredGroup(
            id=row["id"], protocol=row["protocol"], conversation_id=row["conversation_id"], call_ids=identifiers,
            state=row["state"], checkpoint=checkpoint, expires_at=row["expires_at"], attempt=attempt,
            external_confirmed=external_confirmed, outcome=row["outcome"], settled_at=row["settled_at"],
            revision=row["revision"],
            client_session=ToolOrigin.model_validate_json(row["client_session"]) if row["client_session"] else None,
            reconciliation=ToolReconciliation.model_validate_json(row["reconciliation"], strict=True)
            if row["reconciliation"] is not None else None,
        )

    async def find(self, identifier: str, protocol: str) -> StoredGroup | None:
        group = await self._run(self._find, identifier, protocol)
        return group if group is not None and await self.conversation_available(group.conversation_id) else None

    async def waiting_anthropic_context(
        self, group_id: str,
    ) -> tuple[AgentToolHistory | None, set[str]]:
        return await self._run(self._waiting_anthropic_context, group_id)

    def _waiting_anthropic_context(self, group_id: str) -> tuple[AgentToolHistory | None, set[str]]:
        db = self._ready()
        row = db.execute(
            f"SELECT checkpoint FROM tool_groups WHERE {_OWNER} AND id = :group AND state <> 'settled'",
            {**self._owner, "group": group_id},
        ).fetchone()
        if row is None:
            return None, set()
        context = json.loads(row["checkpoint"]).get("anthropic")
        identifiers = {row[0] for row in db.execute(
            "SELECT external_id FROM tool_call_ids WHERE group_id = ?", (group_id,),
        )}
        return AgentToolHistory.model_validate(context, strict=True) if context is not None else None, identifiers

    def _find(self, identifier: str, protocol: str) -> StoredGroup | None:
        db = self._ready()
        row = db.execute(
            """
            SELECT g.* FROM tool_call_ids AS c JOIN tool_groups AS g ON g.id = c.group_id
            WHERE c.external_id = ? AND g.protocol = ? AND g.gateway_key = ?
              AND g.upstream_url = ? AND g.upstream_key = ?
            """, (identifier, protocol, self._gateway_key, self._upstream_url, self._upstream_key),
        ).fetchone()
        return self._decode(db, row) if row is not None else None

    async def dialog_deadline(self, uuid: str) -> float | None:
        return await self._run(self._dialog_deadline, uuid)

    def _dialog_deadline(self, uuid: str) -> float | None:
        row = self._ready().execute(
            "SELECT expires_at FROM tool_groups WHERE upstream_url = ? AND conversation_id = ? AND state <> 'settled'",
            (self._upstream_url, uuid),
        ).fetchone()
        return row[0] if row is not None else None

    async def renew_deadline(self, group: StoredGroup) -> StoredGroup:
        return await self._run(self._renew_deadline, group)

    def _renew_deadline(self, group: StoredGroup) -> StoredGroup:
        with self._transaction() as db:
            self._verify_group_dialog(db, group)
            deadline = time() + self._ttl
            updated = db.execute(
                f"""
                UPDATE tool_groups SET expires_at = :deadline, revision = revision + 1
                WHERE {_OWNER} AND id = :id AND state = :state AND revision = :revision
                """, {
                    **self._owner, "deadline": deadline, "id": group.id,
                    "state": group.state, "revision": group.revision,
                },
            )
            if updated.rowcount != 1:
                raise AgentStorageError("состояние сохранённой группы изменилось")
        return replace(group, expires_at=deadline, revision=group.revision + 1)

    async def publish(
        self, group: StoredGroup, previous: StoredGroup | None, *, response: ResponseWrite | None = None,
        replay: TurnReplayWrite | None = None,
    ) -> tuple[StoredGroup, StoredGroup | None]:
        if replay is not None:
            return await self._run(self._publish, group, previous, response, replay)
        if response is None:
            return await self._run(self._publish, group, previous)
        return await self._run(self._publish, group, previous, response)

    def _publish(
        self, group: StoredGroup, previous: StoredGroup | None, response: ResponseWrite | None = None,
        replay: TurnReplayWrite | None = None,
    ) -> tuple[StoredGroup, StoredGroup | None]:
        checkpoint = _encode(group.checkpoint)
        identifiers = [
            (identifier, group.id, upstream, index)
            for index, (identifier, upstream) in enumerate(group.call_ids.items())
        ]
        with self._transaction() as db:
            if previous is not None:
                previous = self._update(db, "sending", previous)
            else:
                db.execute(
                    """
                    DELETE FROM tool_groups WHERE upstream_url = ? AND conversation_id = ?
                    AND state <> 'settled' AND expires_at <= ?
                    """, (self._upstream_url, group.conversation_id, time()),
                )
            # Start the deadline at the write, after waiting for the worker and preparing the payload.
            published_at = time()
            group = replace(group, expires_at=published_at + self._ttl)
            db.execute(
                """
                INSERT INTO tool_groups
                    (id, protocol, gateway_key, upstream_url, upstream_key, conversation_id,
                     state, expires_at, checkpoint, external_confirmed, client_session)
                VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?, ?, 0, ?)
                """, (
                    group.id, group.protocol, self._gateway_key, self._upstream_url, self._upstream_key,
                    group.conversation_id, group.expires_at, checkpoint, _encode(group.client_session),
                ),
            )
            db.executemany(
                "INSERT INTO tool_call_ids (external_id, group_id, upstream_id, position) VALUES (?, ?, ?, ?)",
                identifiers,
            )
            context = group.checkpoint.dialog_context if group.checkpoint is not None else None
            if context is not None:
                if previous is not None and context.history_digest is not None:
                    self._adopt_zcode(db, group.conversation_id, previous.id, context.generation, group.checkpoint.zcode)
                updated = db.execute(
                    f"""
                    UPDATE agent_dialogs SET state = 'waiting', group_id = :group_id, last_used_at = :last_used_at
                    WHERE {_OWNER} AND conversation_id = :conversation AND generation = :generation
                    AND state = :previous_state AND group_id IS :previous_group
                    """, {
                        **self._owner, "conversation": group.conversation_id, "generation": context.generation,
                        "previous_state": "waiting" if previous else "sending",
                        "previous_group": previous.id if previous else None,
                        "group_id": group.id, "last_used_at": published_at,
                    },
                )
                if updated.rowcount != 1:
                    raise AgentStorageError("состояние диалога агента изменилось")
                self._confirm_dialog_operation(db, group.conversation_id, context.generation)
            if response is not None:
                write_response(db, self._owner, response)
            if replay is not None:
                self._write_turn_replay(db, replay)
        return group, previous

    async def save(
        self, expected: StoredGroup, group: StoredGroup, reply: AgentReply | None = None,
        *, client_tool_names: list[str] | None = None, response: ResponseWrite | None = None,
        transfer: ResponseTransfer | None = None, replay: TurnReplayWrite | None = None,
    ) -> StoredGroup:
        if replay is not None:
            return await self._run(self._save, expected, group, reply, client_tool_names, response, transfer, replay)
        if reply is None and client_tool_names is None and response is None and transfer is None:
            return await self._run(self._save, expected, group)
        if response is None and transfer is None:
            return await self._run(self._save, expected, group, reply, client_tool_names)
        return await self._run(self._save, expected, group, reply, client_tool_names, response, transfer)

    def _verify_group_dialog(self, db: sqlite3.Connection, group: StoredGroup) -> int | None:
        context = group.checkpoint.dialog_context if group.checkpoint is not None else None
        if context is None:
            return None
        exists = db.execute(
            f"""
            SELECT 1 FROM agent_dialogs WHERE {_OWNER}
            AND conversation_id = :conversation AND state = 'waiting' AND group_id = :group_id
            AND generation = :generation
            """, {
                **self._owner, "conversation": group.conversation_id,
                "group_id": group.id, "generation": context.generation,
            },
        ).fetchone()
        if exists is None:
            raise AgentStorageError("состояние диалога агента изменилось")
        return context.generation

    def _save(
        self, expected: StoredGroup, group: StoredGroup, reply: AgentReply | None = None,
        client_tool_names: list[str] | None = None, response: ResponseWrite | None = None,
        transfer: ResponseTransfer | None = None, replay: TurnReplayWrite | None = None,
    ) -> StoredGroup:
        if group.id != expected.id or group.revision != expected.revision:
            raise AgentStorageError("состояние сохранённой группы изменилось")
        with self._transaction() as db:
            generation = self._verify_group_dialog(db, expected)
            if transfer is not None:
                write_transfer(db, transfer)
            updated = self._update(db, expected.state, group)
            if client_tool_names is not None and generation is not None:
                db.execute(
                    f"""
                    UPDATE agent_dialogs SET client_tool_names = :names
                    WHERE {_OWNER} AND conversation_id = :conversation AND group_id = :group_id
                    AND generation = :generation
                    """, {
                        **self._owner, "conversation": group.conversation_id, "group_id": group.id,
                        "generation": generation, "names": json.dumps(client_tool_names),
                    },
                )
            old_followup = expected.attempt.followup if expected.attempt is not None else None
            followup = group.attempt.followup if group.attempt is not None else None
            if (
                old_followup is not None and old_followup.phase == "saving_results"
                and followup is not None and followup.phase == "results_saved"
                and followup.context is not None and followup.context.compact_session
            ):
                self._mark_compacted(db, group, followup.context.compact_session)
            if group.state == "settled" and (generation is not None or group.protocol == "anthropic"):
                if reply is not None and generation is not None:
                    self._adopt_zcode(db, group.conversation_id, group.id, generation, reply.zcode)
                self._complete_dialog(db, group.conversation_id, generation, group_id=group.id, reply=reply)
            if response is not None:
                write_response(db, self._owner, response)
            if replay is not None:
                self._write_turn_replay(db, replay)
            return updated

    def _update(self, db: sqlite3.Connection, previous_state: str, group: StoredGroup) -> StoredGroup:
        checkpoint, attempt = _encode(group.checkpoint), _encode(group.attempt)
        if group.state == "settled":
            now = time()
            group = replace(group, expires_at=now + self._ttl, settled_at=now)
        elif previous_state == "waiting" and group.state == "sending":
            group = replace(group, expires_at=time() + self._ttl)
        updated = db.execute(
            f"""
            UPDATE tool_groups SET state = :state, expires_at = :deadline, checkpoint = :checkpoint,
                attempt = :attempt, external_confirmed = :external_confirmed, outcome = :outcome,
                settled_at = :settled_at, client_session = COALESCE(client_session, :client_session), revision = revision + 1,
                reconciliation = :reconciliation
            WHERE {_OWNER} AND id = :id AND state = :previous_state AND revision = :revision
            """, {
                **self._owner, "id": group.id, "state": group.state, "deadline": group.expires_at,
                "client_session": _encode(group.client_session),
                "checkpoint": checkpoint, "attempt": attempt, "external_confirmed": group.external_confirmed,
                "outcome": group.outcome, "settled_at": group.settled_at, "previous_state": previous_state,
                "revision": group.revision,
                "reconciliation": _encode(group.reconciliation),
            },
        )
        if updated.rowcount != 1:
            raise AgentStorageError("состояние сохранённой группы изменилось")
        if group.state == "settled":
            if group.protocol == "responses":
                assert group.outcome is not None
                mark_tool_outcome(db, self._owner, group.id, group.outcome)
            self._trim_settled(db)
        return replace(group, revision=group.revision + 1)

    async def save_reconciliation(
        self, group: StoredGroup, reconciliation: ToolReconciliation, confirmed: int,
    ) -> StoredGroup:
        outcome = "received" if confirmed == len(group.call_ids) else "partial" if confirmed else "unknown"

        def write() -> None:
            with self._transaction() as db:
                updated = db.execute(
                    f"""
                    UPDATE tool_groups SET reconciliation = :proof, external_confirmed = :confirmed,
                        outcome = :outcome, revision = revision + 1
                    WHERE {_OWNER} AND id = :id AND state = 'settled' AND revision = :revision
                    """, {
                        **self._owner, "id": group.id, "revision": group.revision, "proof": _encode(reconciliation),
                        "confirmed": confirmed, "outcome": outcome,
                    },
                )
                if updated.rowcount != 1:
                    raise AgentStorageError("состояние сохранённой группы изменилось")
                if group.protocol == "responses":
                    mark_tool_outcome(db, self._owner, group.id, outcome)
        await self._run(write)
        return replace(group, reconciliation=reconciliation, external_confirmed=confirmed, outcome=outcome,
                       revision=group.revision + 1)
