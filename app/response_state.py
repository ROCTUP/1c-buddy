"""Stored Responses output and its client-visible conversation prefix."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from .agent_sessions import ClientSession
from .onec_protocol import PUBLIC_RESERVED_TOOL_NAMES
from .zcode_sessions import ZCodeOrigin


RESPONSE_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS agent_responses (
        response_id TEXT PRIMARY KEY NOT NULL,
        gateway_key TEXT NOT NULL,
        upstream_url TEXT NOT NULL,
        upstream_key TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        parent_uuid TEXT,
        origin TEXT,
        instructions TEXT NOT NULL,
        input_digest TEXT NOT NULL,
        history_digest TEXT,
        output_prefix TEXT,
        group_id TEXT,
        tool_outcome TEXT,
        source_group_id TEXT,
        operation TEXT,
        body TEXT NOT NULL,
        public_tool_names TEXT,
        stored INTEGER NOT NULL CHECK (stored IN (0, 1))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS agent_response_prefix
    ON agent_responses(gateway_key, upstream_url, upstream_key, output_prefix) WHERE output_prefix IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS agent_response_operation
    ON agent_responses(gateway_key, upstream_url, upstream_key, operation) WHERE operation IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS agent_response_group
    ON agent_responses(gateway_key, upstream_url, upstream_key, group_id) WHERE group_id IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_response_history (
        gateway_key TEXT NOT NULL,
        upstream_url TEXT NOT NULL,
        upstream_key TEXT NOT NULL,
        digest TEXT NOT NULL,
        previous TEXT,
        item TEXT NOT NULL,
        PRIMARY KEY (gateway_key, upstream_url, upstream_key, digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_response_transfers (
        group_id TEXT PRIMARY KEY NOT NULL REFERENCES tool_groups(id) ON DELETE CASCADE,
        verified_results TEXT NOT NULL,
        history TEXT NOT NULL,
        target_uuid TEXT,
        creating INTEGER NOT NULL DEFAULT 0 CHECK (creating IN (0, 1)),
        CHECK (creating = 0 OR target_uuid IS NULL)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_dialog_creations (
        gateway_key TEXT NOT NULL,
        upstream_url TEXT NOT NULL,
        upstream_key TEXT NOT NULL,
        operation TEXT NOT NULL,
        target_uuid TEXT,
        PRIMARY KEY (gateway_key, upstream_url, upstream_key, operation)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_zcode_replacements (
        gateway_key TEXT NOT NULL,
        upstream_url TEXT NOT NULL,
        upstream_key TEXT NOT NULL,
        target_uuid TEXT NOT NULL,
        victim_uuid TEXT NOT NULL,
        victim_generation INTEGER NOT NULL,
        PRIMARY KEY (gateway_key, upstream_url, upstream_key, target_uuid),
        UNIQUE (gateway_key, upstream_url, upstream_key, victim_uuid)
    )
    """,
)


@dataclass(frozen=True)
class SavedResponse:
    conversation_id: str
    parent_uuid: str | None
    origin: ZCodeOrigin | None
    instructions: str
    input_digest: str
    group_id: str | None
    body: dict[str, Any]
    history_digest: str | None = None
    tool_outcome: str | None = None
    public_tool_names: tuple[str, ...] | None = None
    client_session: ClientSession | None = None


@dataclass(frozen=True)
class ResponseWrite:
    response: SavedResponse
    history: list[dict[str, Any]]
    stored: bool
    operation: str | None
    source_group_id: str | None
    output_prefix: str | None = None


@dataclass(frozen=True)
class ResponseTransfer:
    group_id: str
    results_digest: str
    history: list[dict[str, Any]]


OWNER = "gateway_key = :gateway_key AND upstream_url = :upstream_url AND upstream_key = :upstream_key"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def legacy_response_tool_names(body: dict[str, Any]) -> set[str]:
    names = {item["name"] for item in body["output"] if item.get("type") == "function_call"}
    if body.get("tool_choice") != "none":
        names.update(tool["name"] for tool in body["tools"])
    return names - PUBLIC_RESERVED_TOOL_NAMES


def _decode(row: sqlite3.Row | None) -> SavedResponse | None:
    if row is None:
        return None
    return SavedResponse(
        row["conversation_id"], row["parent_uuid"],
        ZCodeOrigin.model_validate_json(row["origin"]) if row["origin"] else None, row["instructions"],
        row["input_digest"], row["group_id"], json.loads(row["body"]), row["history_digest"], row["tool_outcome"],
        tuple(json.loads(row["public_tool_names"])) if row["public_tool_names"] is not None else None,
        ClientSession.model_validate_json(row["client_session"]) if row["client_session"] else None,
    )


def write_response(db: sqlite3.Connection, owner: dict[str, str], write: ResponseWrite) -> None:
    response = write.response
    digest = None
    if write.stored:
        items = []
        for item in write.history:
            encoded = _dump(item)
            previous = digest
            digest = hashlib.sha256(((previous or "") + ":" + encoded).encode()).hexdigest()
            items.append({**owner, "digest": digest, "previous": previous, "item": encoded})
        db.executemany(
            """
            INSERT OR IGNORE INTO agent_response_history
                (gateway_key, upstream_url, upstream_key, digest, previous, item)
            VALUES (:gateway_key, :upstream_url, :upstream_key, :digest, :previous, :item)
            """, items,
        )
    db.execute(
        """
        INSERT INTO agent_responses
            (response_id, gateway_key, upstream_url, upstream_key, conversation_id, parent_uuid,
             origin, instructions, input_digest, history_digest, output_prefix, group_id, source_group_id,
             operation, body, public_tool_names, stored, client_session)
        VALUES (:id, :gateway_key, :upstream_url, :upstream_key, :conversation, :parent,
                :origin, :instructions, :input_digest, :history, :prefix, :group_id, :source_group,
                :operation, :body, :public_tool_names, :stored, :client_session)
        """, {
            **owner, "id": response.body["id"], "conversation": response.conversation_id, "parent": response.parent_uuid,
            "origin": response.origin.model_dump_json() if response.origin is not None else None,
            "instructions": response.instructions, "input_digest": response.input_digest, "history": digest,
            "prefix": write.output_prefix,
            "group_id": response.group_id, "source_group": write.source_group_id, "operation": write.operation,
            "body": _dump(response.body), "stored": write.stored,
            "public_tool_names": _dump(response.public_tool_names) if response.public_tool_names is not None else None,
            "client_session": response.client_session.model_dump_json() if response.client_session is not None else None,
        },
    )
    if write.source_group_id is not None:
        db.execute("DELETE FROM agent_response_transfers WHERE group_id = ?", (write.source_group_id,))
        mark_tool_outcome(db, owner, write.source_group_id, "completed")


def mark_tool_outcome(db: sqlite3.Connection, owner: dict[str, str], group_id: str, outcome: str) -> None:
    db.execute(
        f"UPDATE agent_responses SET tool_outcome = :outcome WHERE {OWNER} AND group_id = :group_id",
        {**owner, "outcome": outcome, "group_id": group_id},
    )


def write_transfer(db: sqlite3.Connection, transfer: ResponseTransfer) -> None:
    db.execute(
        "INSERT INTO agent_response_transfers (group_id, verified_results, history) VALUES (?, ?, ?)",
        (transfer.group_id, transfer.results_digest, _dump(transfer.history)),
    )


def read_transfer(db: sqlite3.Connection, owner: dict[str, str], group_id: str) -> ResponseTransfer | None:
    row = db.execute(
        f"""
        SELECT t.* FROM agent_response_transfers t JOIN tool_groups g ON g.id = t.group_id
        WHERE {OWNER} AND t.group_id = :group_id
        """, {**owner, "group_id": group_id},
    ).fetchone()
    if row is None:
        return None
    return ResponseTransfer(group_id, row["verified_results"], json.loads(row["history"]))


def read_response(db: sqlite3.Connection, owner: dict[str, str], identifier: str) -> SavedResponse | None:
    return _decode(db.execute(
        f"SELECT * FROM agent_responses WHERE {OWNER} AND response_id = :id AND stored = 1",
        {**owner, "id": identifier},
    ).fetchone())


def read_operation(db: sqlite3.Connection, owner: dict[str, str], operation: str) -> SavedResponse | None:
    return _decode(db.execute(
        f"SELECT * FROM agent_responses WHERE {OWNER} AND operation = :operation",
        {**owner, "operation": operation},
    ).fetchone())


def history_operation(conversation: str, parent: str, request: str) -> str:
    return hashlib.sha256(_dump(["responses-history", conversation, parent, request]).encode()).hexdigest()


def read_group_response(db: sqlite3.Connection, owner: dict[str, str], group_id: str) -> SavedResponse | None:
    return _decode(db.execute(
        f"SELECT * FROM agent_responses WHERE {OWNER} AND group_id = :group_id",
        {**owner, "group_id": group_id},
    ).fetchone())


def read_history(db: sqlite3.Connection, owner: dict[str, str], digest: str | None) -> list[dict[str, Any]]:
    items = []
    seen = set()
    while digest is not None:
        row = db.execute(
            f"SELECT previous, item FROM agent_response_history WHERE {OWNER} AND digest = :digest",
            {**owner, "digest": digest},
        ).fetchone()
        if row is None or digest in seen:
            raise ValueError("Invalid stored Responses history")
        seen.add(digest)
        items.append(json.loads(row["item"]))
        digest = row["previous"]
    items.reverse()
    return items


def prune_response_replies(db: sqlite3.Connection) -> None:
    db.execute(
        """
        DELETE FROM agent_responses AS response WHERE response.stored = 0
        AND NOT EXISTS (
            SELECT 1 FROM tool_groups WHERE id IN (response.group_id, response.source_group_id)
        )
        """,
    )


def purge_conversation_history(db: sqlite3.Connection, values: dict[str, str]) -> None:
    db.execute(
        """
        WITH RECURSIVE removed(gateway_key, digest) AS (
            SELECT gateway_key, history_digest FROM agent_responses
            WHERE upstream_url = :upstream_url AND upstream_key = :upstream_key
              AND conversation_id = :uuid AND history_digest IS NOT NULL
            UNION
            SELECT node.gateway_key, node.previous FROM agent_response_history AS node JOIN removed AS branch
              ON node.gateway_key = branch.gateway_key AND node.digest = branch.digest
            WHERE node.upstream_url = :upstream_url AND node.upstream_key = :upstream_key AND node.previous IS NOT NULL
        ), retained(gateway_key, digest) AS (
            SELECT gateway_key, history_digest FROM agent_responses
            WHERE upstream_url = :upstream_url AND upstream_key = :upstream_key
              AND conversation_id <> :uuid AND history_digest IS NOT NULL
              AND gateway_key IN (SELECT gateway_key FROM removed)
            UNION
            SELECT node.gateway_key, node.previous FROM agent_response_history AS node JOIN retained AS branch
              ON node.gateway_key = branch.gateway_key AND node.digest = branch.digest
            WHERE node.upstream_url = :upstream_url AND node.upstream_key = :upstream_key AND node.previous IS NOT NULL
        )
        DELETE FROM agent_response_history AS node
        WHERE node.upstream_url = :upstream_url AND node.upstream_key = :upstream_key
          AND EXISTS (SELECT 1 FROM removed WHERE gateway_key = node.gateway_key AND digest = node.digest)
          AND NOT EXISTS (SELECT 1 FROM retained WHERE gateway_key = node.gateway_key AND digest = node.digest)
        """, values,
    )
