"""Metadata carried by client tools, including the Harness Messages extension."""

from typing import Any, Literal


ClientToolStatus = Literal["ok", "error", "timeout", "rejected", "ignored"]
CLIENT_TOOL_STATUSES = frozenset({"ok", "error", "timeout", "rejected", "ignored"})


def harness_tool_events(log: Any, session_id: str | None) -> dict[str, dict[str, Any] | None]:
    if not session_id or not isinstance(log, dict) or type(log.get("version")) is not int or log["version"] != 1:
        return {}
    session = log.get("session")
    after, through, events = log.get("afterSeq"), log.get("throughSeq"), log.get("events")
    if (
        not isinstance(session, dict) or session.get("id") != session_id or not isinstance(events, list)
        or type(after) is not int or type(through) is not int or after < -1 or through - after != len(events)
    ):
        return {}
    results: dict[str, dict[str, Any] | None] = {}
    for sequence, event in enumerate(events, after + 1):
        if not isinstance(event, dict) or type(event.get("seq")) is not int or event["seq"] != sequence:
            return {}
        data = event.get("data")
        if event.get("type") != "tool/result" or not isinstance(data, dict):
            continue
        message = data.get("message")
        if isinstance(message, dict) and message.get("role") == "tool":
            identifier = message.get("toolCallId")
            if isinstance(identifier, str) and identifier:
                results[identifier] = None if identifier in results else data
    return results


def harness_tool_metadata(event: dict[str, Any] | None) -> dict[str, Any]:
    if event is None:
        return {}
    message = event["message"]
    fields: dict[str, Any] = {}
    status = message.get("status")
    if isinstance(status, str) and status in CLIENT_TOOL_STATUSES:
        fields["status"] = status
    if type(message.get("isError")) is bool:
        fields["is_error"] = message["isError"]
    for key in ("structured_content", "structuredContent"):
        if isinstance(message.get(key), dict):
            fields["structured_content"] = message[key]
            break
    if isinstance(message.get("details"), dict):
        fields["details"] = message["details"]
    else:
        details = dict(event["meta"]) if isinstance(event.get("meta"), dict) else {}
        if isinstance(event.get("error"), dict):
            details["error"] = event["error"]
        if details:
            fields["details"] = details
    return fields
