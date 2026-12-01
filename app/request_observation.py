"""Metadata collected from one gateway operation and its upstream replies."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import UUID

from .request_trace import current_trace, trace_step
from .token_usage import read_measurement


def canonical_uuid(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = str(UUID(value))
    except ValueError:
        return None
    return parsed if parsed == value.lower() else None


def _counter(value: object, minimum: int = 0) -> int | None:
    return value if type(value) is int and minimum <= value < 2**63 else None


@dataclass
class RequestObservation:
    conversation_id: str | None = None
    operation: str | None = None
    tool: str | None = None
    failed: bool = False
    incomplete: bool = False
    samples: dict[tuple[str | None, str], dict[str, int]] = field(default_factory=dict)

    def usage(self) -> dict[str, int | None]:
        totals: dict[str, int | None] = {
            "input_tokens": None, "output_tokens": None, "reasoning_tokens": None,
            "context_tokens": None, "max_context_length": None,
        }
        for (conversation_id, _), sample in self.samples.items():
            for key in ("input_tokens", "output_tokens", "reasoning_tokens"):
                if key in sample:
                    totals[key] = (totals[key] or 0) + sample[key]
            if conversation_id == self.conversation_id and ("context_tokens" in sample or "max_context_length" in sample):
                totals["context_tokens"] = sample.get("context_tokens")
                totals["max_context_length"] = sample.get("max_context_length")
        return {key: _counter(value) for key, value in totals.items()}


current_observation = ContextVar[RequestObservation | None]("request_observation", default=None)


def record_conversation(conversation_id: str) -> None:
    observation = current_observation.get()
    trace = current_trace.get()
    if observation is not None or trace is not None:
        identifier = canonical_uuid(conversation_id)
        if observation is not None and identifier is not None:
            observation.conversation_id = identifier
        if trace is not None:
            trace.confirm(identifier)


def record_upstream_event(event: dict, *, implicit_assistant: bool = False) -> None:
    observation = current_observation.get()
    if observation is None or event.get("finished") is not True:
        return
    role = event.get("role")
    if role != "assistant" and not (implicit_assistant and role is None and isinstance(event.get("content"), dict)):
        return
    identifier = event.get("uuid")
    if not isinstance(identifier, str) or not identifier:
        return

    sample = observation.samples.setdefault((observation.conversation_id, identifier), {})
    measurement = read_measurement(event)
    usage = measurement.get("usage", {})
    for key, upstream in (
        ("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"),
        ("reasoning_tokens", "reasoning_tokens"), ("context_tokens", "total_tokens"),
    ):
        if upstream in usage:
            sample.setdefault(key, usage[upstream])
    if "max_context_length" in measurement:
        sample.setdefault("max_context_length", measurement["max_context_length"])


def record_failure() -> None:
    if (observation := current_observation.get()) is not None:
        observation.failed = True


def record_incomplete() -> None:
    if (observation := current_observation.get()) is not None:
        observation.incomplete = True


def record_mcp_method(method: str) -> None:
    observation = current_observation.get()
    if observation is not None and method in (
        "initialize", "initialized", "notifications/initialized", "notifications/cancelled",
        "notifications/progress", "tools/list", "tools/call",
    ):
        observation.operation = method
        trace_step("mcp_operation", operation=method)


def record_mcp_tool(tool: str) -> None:
    # Called only after resolution through the server's own tool catalog.
    if (observation := current_observation.get()) is not None:
        observation.tool = tool
        if (trace := current_trace.get()) is not None:
            trace_step("mcp_tool", tool=trace.redact(tool))
