"""Read client session headers used to scope Public conversation history."""

import hashlib
from typing import Literal

from pydantic import BaseModel
from starlette.datastructures import Headers


SESSION_HEADER = "x-session-id"
CLAUDE_SESSION = "x-claude-code-session-id"
CLAUDE_AGENT = "x-claude-code-agent-id"
CLAUDE_CLASS = "x-claude-code-request-class"
CLAUDE_HEADERS = (
    CLAUDE_SESSION, CLAUDE_CLASS, CLAUDE_AGENT,
    "x-claude-code-compaction", "x-claude-code-context-compacted",
)
HARNESS_SESSION = "x-deepseek-harness-session-id"
HARNESS_COMPACT = "x-deepseek-harness-compact"
_CLAUDE_SIDE_CLASSES = {"compaction", "auxiliary", "workflow"}


def session_identifier(value: str) -> bool:
    return 0 < len(value) <= 256 and all("!" <= char <= "~" and char != "," for char in value)


def header_value(headers: Headers, name: str) -> str | None:
    values = headers.getlist(name)
    return values[0] if len(values) == 1 and session_identifier(values[0]) else None


def session_digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def session_header_agrees(headers: Headers, name: str, expected: str | None) -> bool:
    if name not in headers:
        return True
    value = header_value(headers, name)
    return value is not None and session_digest(value) == expected


class ClientSession(BaseModel):
    family: Literal["shared", "claude", "deepseek"]
    session_id: str
    agent_id: str | None = None

    @property
    def digest(self) -> str:
        if self.agent_id is not None:
            return session_digest(f"{self.session_id}:{self.agent_id}")
        return self.session_id

    def agrees(self, headers: Headers) -> bool:
        claude = header_value(headers, CLAUDE_SESSION)
        harness = header_value(headers, HARNESS_SESSION)
        claude_class = header_value(headers, CLAUDE_CLASS)
        if claude_class in _CLAUDE_SIDE_CLASSES or header_value(headers, HARNESS_COMPACT) == "1":
            return False
        if self.family == "claude":
            return (
                not harness and (claude_class != "subagent" or self.agent_id is not None)
                and (claude_class != "main" or self.agent_id is None or CLAUDE_AGENT in headers)
                and session_header_agrees(headers, CLAUDE_SESSION, self.session_id)
                and session_header_agrees(headers, CLAUDE_AGENT, self.agent_id)
            )
        if self.family == "deepseek":
            return (
                not claude and claude_class != "subagent" and not header_value(headers, CLAUDE_AGENT)
                and session_header_agrees(headers, HARNESS_SESSION, self.session_id)
            )
        return (
            not claude and not harness and claude_class != "subagent" and not header_value(headers, CLAUDE_AGENT)
            and session_header_agrees(headers, SESSION_HEADER, self.session_id)
        )


def client_session(headers: Headers) -> ClientSession | None:
    claude = header_value(headers, CLAUDE_SESSION)
    harness = header_value(headers, HARNESS_SESSION)
    if claude and harness:
        return None
    if claude:
        agent = header_value(headers, CLAUDE_AGENT)
        return ClientSession(
            family="claude", session_id=session_digest(claude), agent_id=session_digest(agent) if agent else None,
        )
    if harness:
        return ClientSession(family="deepseek", session_id=session_digest(harness))
    shared = header_value(headers, SESSION_HEADER)
    return ClientSession(family="shared", session_id=session_digest(shared)) if shared else None


def separate_client_history(headers: Headers) -> bool:
    claude_class = header_value(headers, CLAUDE_CLASS)
    claude = header_value(headers, CLAUDE_SESSION)
    agent = header_value(headers, CLAUDE_AGENT)
    return (
        bool(claude and header_value(headers, HARNESS_SESSION))
        or header_value(headers, HARNESS_COMPACT) == "1"
        or claude_class in _CLAUDE_SIDE_CLASSES
        or (claude_class == "subagent" and not (claude and agent))
        or bool(agent and not claude)
    )
