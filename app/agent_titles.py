"""Use the Public title endpoint for confirmed agent title requests."""

import json

from fastapi import Request

from .agent_api import AgentMessage, json_text
from .agent_sessions import (
    CLAUDE_AGENT, CLAUDE_CLASS, CLAUDE_SESSION, HARNESS_COMPACT, HARNESS_SESSION, SESSION_HEADER,
    header_value, session_digest,
)
from .onec_models import ApiError
from .zcode_sessions import ZCodeOrigin, zcode_routing


_HARNESS_SYSTEM = "Create a concise title for an AI coding-assistant session from the supplied human messages."
_HARNESS_FIRST = "Generate the session title from this JSON array of human messages:"
_CLAUDE_SYSTEM = "You are naming a coding session so the user can pick it out of a long list of sessions."
_CLAUDE_SCHEMA = {
    "type": "object", "properties": {"title": {"type": "string"}},
    "required": ["title"], "additionalProperties": False,
}


async def native_title(
    request: Request, messages: list[AgentMessage], system: str, *, tools: bool, output_format=None,
) -> tuple[str, str] | None:
    state = getattr(request.app.state, "agent_continuations", None)
    headers = request.headers
    if (
        state is None or tools or any(message.calls or message.results for message in messages)
        or "x-1c-conversation-id" in headers or "x-1c-parent-uuid" in headers
        or any(value.lower() == "true" for value in headers.getlist("x-1c-create-new-session"))
        or header_value(headers, HARNESS_COMPACT) == "1"
        or "x-claude-code-compaction" in headers or "x-claude-code-context-compacted" in headers
    ):
        return None
    inputs = [message for message in messages if message.role not in ("system", "developer")]
    if not any(message.role == "user" and message.text for message in inputs):
        return None
    system = "\n".join(filter(None, [system, *(m.text for m in messages if m.role in ("system", "developer"))]))
    user_text = inputs[0].text if len(inputs) == 1 and inputs[0].role == "user" else None
    found = _title_session(request, system, user_text, output_format)
    if found is None:
        return None
    family, session, as_json = found
    identifier = await state.store.title_conversation(family, session)
    if identifier is None or identifier in state.public.deleted_dialogs:
        return None
    try:
        title = await state.public.title(identifier)
    except ApiError as error:
        if error.data.get("upstream_error_type") in {"insufficient_context", "resource_not_found"}:
            return None
        raise
    return identifier, json_text({"title": title}) if as_json else title


def _title_session(
    request: Request, system: str, user_text: str | None, output_format,
) -> tuple[str, str, bool] | None:
    headers = request.headers
    if output_format == {"type": "text"}:
        output_format = None
    zcode = zcode_routing(headers)
    harness = header_value(headers, HARNESS_SESSION)
    claude = header_value(headers, CLAUDE_SESSION)
    if harness and not claude and zcode is None and output_format is None and user_text is not None:
        heading, separator, payload = user_text.partition("\n")
        if system.startswith(_HARNESS_SYSTEM + "\n") and heading == _HARNESS_FIRST and separator:
            try:
                entries = json.loads(payload)
            except ValueError:
                return None
            if isinstance(entries, list) and entries and all(
                isinstance(item, dict) and type(item.get("seq")) is int and isinstance(item.get("text"), str)
                for item in entries
            ):
                return "deepseek", session_digest(harness), False
    if claude and not harness and zcode is None and user_text is not None and CLAUDE_AGENT not in headers:
        if (
            header_value(headers, CLAUDE_CLASS) in (None, "auxiliary") and _CLAUDE_SYSTEM in system
            and user_text.startswith("<session>") and "</session>" in user_text
            and isinstance(output_format, dict)
            and output_format.get("type") == "json_schema" and output_format.get("schema") == _CLAUDE_SCHEMA
        ):
            return "claude", session_digest(claude), True
    if output_format is not None:
        return None
    if (
        zcode is not None and not zcode.ambiguous and zcode.session and zcode.source == "session_title"
        and zcode.session_type == "other" and user_text is not None
        and not any(header in headers for header in (HARNESS_SESSION, CLAUDE_SESSION, CLAUDE_AGENT, CLAUDE_CLASS))
    ):
        origin = ZCodeOrigin(session=zcode.session, kind="main", source="main_turn", session_type="main")
        assert origin.scope is not None
        return "zcode", origin.scope, False
    shared = header_value(headers, SESSION_HEADER)
    if (
        not any((harness, claude, zcode)) and shared and shared.startswith("title-") and len(shared) > 6
        and any(part.startswith("kilo/") for part in headers.get("user-agent", "").lower().split())
    ):
        return "shared", session_digest(shared.removeprefix("title-")), False
    return None
