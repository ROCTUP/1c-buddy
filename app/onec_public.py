"""Public API conversations and the lifecycle of one streamed turn."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import time
from typing import Any, Iterator, Protocol

import anyio
import httpx

from .request_observation import record_conversation, record_upstream_event
from .token_usage import read_measurement
from pydantic import BaseModel, Field

from .http_client import (
    close_stream_response, iter_sse_data, protect_stream_close, trace_naparnik_confirm, trace_naparnik_packet,
)
from .onec_models import ApiError, ConversationSession
from .onec_protocol import (
    PUBLIC_RESERVED_TOOL_NAMES,
    OneCProtocol,
    check_public_response,
    public_api_error,
    public_json_object,
    public_message_not_saved,
    public_network_error,
)

ToolHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
_MAX_TOOL_ROUNDS = 512


def _invalid_stream(message: str) -> ApiError:
    return ApiError(message, 502, {"upstream_error_type": "invalid_stream"})


def _tool_unavailable() -> ApiError:
    return ApiError(
        "Public API Напарника не вернул результат запрошенного инструмента.",
        502,
        {"upstream_error_type": "tool_unavailable"},
    )


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _tool_result_finished(item: dict[str, Any]) -> bool:
    status = _text(item.get("status"))
    structured = item.get("structured_content")
    return bool(status) and (
        status != "accepted" or bool(_text(item.get("content")).strip())
        or isinstance(structured, dict) and bool(structured)
    )


def _result_digest(content: Any) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _valid_history_message(message: dict[str, Any]) -> bool:
    parent = message.get("parent_uuid")
    if "parent_uuid" not in message or (parent is not None and not _text(parent).strip()):
        return False
    role, content = message.get("role"), message.get("content")
    if role == "user":
        return isinstance(content, str)
    if role == "assistant":
        return isinstance(content, dict)
    if role != "tool":
        return False
    results = content if isinstance(content, list) else [content]
    return bool(results) and all(
        isinstance(result, dict) and _text(result.get("tool_call_id")).strip() and _text(result.get("status")).strip()
        for result in results
    )


async def _events(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    async with aclosing(iter_sse_data(response)) as events:
        async for body in events:
            if body == "[DONE]":
                return
            event = _decode_event(body, response)
            record_upstream_event(event, implicit_assistant=True)
            yield event


def _decode_event(body: str, response: httpx.Response) -> dict[str, Any]:
    try:
        event = json.loads(body)
    except ValueError:
        event = None
    if not isinstance(event, dict):
        trace_naparnik_packet(response, None)
        raise _invalid_stream("Public API Напарника вернул некорректное событие SSE.")
    if "error_type" in event or "error" in event:
        error = public_api_error(event)
        trace_naparnik_packet(response, event, category=error.data["upstream_error_type"])
        raise error
    trace_naparnik_packet(response, event)
    return event


@dataclass
class _ToolCall:
    parent: str
    raw: dict[str, Any]
    sent: bool = False
    result_status: str | None = None
    confirmed_status: str | None = None

    @property
    def id(self) -> str:
        return self.raw["id"]

    @property
    def name(self) -> str:
        return self.raw["function"]["name"]

    def arguments(self) -> dict[str, Any] | None:
        try:
            arguments = json.loads(self.raw["function"].get("arguments", ""))
            json.dumps(arguments, allow_nan=False, ensure_ascii=False).encode()
        except (TypeError, ValueError):
            return None
        return arguments if isinstance(arguments, dict) else None

    def announcement(self) -> dict[str, Any]:
        raw_args = _text(self.raw["function"].get("arguments"))
        return {
            "tool_call": {
                "tool_call_id": self.id,
                "parent_uuid": self.parent,
                "tool_name": self.name,
                "request_markdown": f"{self.name}\n\n```json\n{raw_args}\n```",
            },
            "raw_tool_call": self.raw,
        }


def _tool_result(call: _ToolCall, item: dict[str, Any]) -> dict[str, Any]:
    details = item.get("details")
    structured = item.get("structured_content")
    text = _text(item.get("content"))
    markdown = _text(details.get("response_markdown")) if isinstance(details, dict) else ""
    response_details = details.get("response_details") if isinstance(details, dict) else None
    if structured and not response_details:
        response_details = [structured]
    status = _text(item.get("status"))
    return {
        "tool_result": {
            "tool_call_id": call.id,
            "parent_uuid": call.parent,
            "tool_name": call.name,
            "response_markdown": markdown or text or status,
            "response_details": response_details if isinstance(response_details, list) else [],
            "hide_after": True,
            "status": status,
        }
    }


@dataclass
class _Turn:
    expected_tool: tuple[str, dict[str, Any]] | None
    calls: dict[str, dict[str, _ToolCall]] = field(default_factory=dict)
    tool_messages: dict[tuple[str, str], _ToolCall] = field(default_factory=dict)
    ready_parents: set[str] = field(default_factory=set)
    drafts: dict[str, str] = field(default_factory=dict)
    finalized: set[str] = field(default_factory=set)
    text: str = ""
    reasoning: str = ""
    last_assistant: str | None = None
    exact_call: _ToolCall | None = None
    accepted: str | None = None
    measurements: dict[str, dict[str, Any]] = field(default_factory=dict)

    def find_call(self, call_id: str, parent: str, reply_parent: str | None) -> _ToolCall | None:
        if parent in self.finalized:
            return self.calls.get(parent, {}).get(call_id)
        if call := self.tool_messages.get((parent, call_id)):
            return call
        # Some packets omit the parent or refer to the stored tool message.
        if reply_parent is not None and (call := self.calls[reply_parent].get(call_id)):
            return call
        matches = [group[call_id] for group in self.calls.values() if call_id in group]
        return matches[0] if len(matches) == 1 else None

    def receive(self, event: dict[str, Any], reply_parent: str | None) -> list[dict[str, Any]]:
        uuid, role = event.get("uuid"), event.get("role")
        parent = _text(event.get("parent_uuid"))
        if uuid == "" and role in ("tool", None):
            delta = event.get("content_delta")
            if not isinstance(delta, dict):
                return []
            if call := self.find_call(_text(delta.get("tool_call_id")), parent, reply_parent):
                return [{"tool_progress": {
                    "tool_call_id": call.id, "parent_uuid": call.parent, "tool_name": call.name,
                }}]
            return []
        if not isinstance(uuid, str) or not uuid:
            return []
        final = event.get("finished") is True
        if role == "user":
            if final and not self.accepted:
                self.accepted = uuid
                return [{"accepted": uuid}]
            return []
        if role == "tool":
            return self.receive_tool(uuid, event.get("content"), parent, reply_parent) if final else []
        if role not in ("assistant", None) or uuid in self.finalized:
            return []
        if final:
            return self.finalize(uuid, event)
        delta = event.get("content_delta")
        if not isinstance(delta, dict):
            return []
        self.drafts[uuid] = self.drafts.get(uuid, "") + _text(delta.get("content"))
        preview = self.join(self.text, self.drafts[uuid])
        return [{"text": preview, "reasoning_delta": _text(delta.get("reasoning_content"))}]

    @staticmethod
    def join(first: str, second: str) -> str:
        if first and second:
            return first + "\n\n" + second
        return first or second

    def finalize(self, uuid: str, event: dict[str, Any]) -> list[dict[str, Any]]:
        content = event.get("content")
        if not isinstance(content, dict):
            raise _invalid_stream("В финальном событии Напарника отсутствует сообщение ассистента.")
        self.drafts.pop(uuid, None)
        self.finalized.add(uuid)
        self.last_assistant = uuid
        new_text = self.join(self.text, _text(content.get("content")))
        new_reasoning = self.join(self.reasoning, _text(content.get("reasoning_content")))
        final = {
            "text": new_text,
            "reasoning": new_reasoning,
            "committed_text": new_text[len(self.text):],
            "committed_reasoning": new_reasoning[len(self.reasoning):],
            "message_id": uuid,
        }
        if measurement := read_measurement(event):
            final.update(measurement)
            self.measurements[uuid] = measurement
        self.text, self.reasoning = new_text, new_reasoning
        group = self.parse_calls(uuid, content.get("tool_calls"))
        if group:
            if self.expected_tool is not None:
                name, arguments = self.expected_tool
                call = next(iter(group.values()))
                if (
                    self.exact_call is not None or len(group) != 1 or call.name != name
                    or json.dumps(call.arguments(), sort_keys=True) != json.dumps(arguments, sort_keys=True)
                ):
                    raise _tool_unavailable()
                self.exact_call = call
            self.calls[uuid] = group
        return [final, *(call.announcement() for call in group.values())]

    @staticmethod
    def parse_calls(parent: str, value: Any) -> dict[str, _ToolCall]:
        if value is None:
            return {}
        if not isinstance(value, list):
            raise _invalid_stream("Public API Напарника вернул некорректный список инструментов.")
        calls: dict[str, _ToolCall] = {}
        for item in value:
            function = item.get("function") if isinstance(item, dict) else None
            call_id = _text(item.get("id")) if isinstance(item, dict) else ""
            if not call_id.strip() or not isinstance(function, dict) or not _text(function.get("name")).strip():
                raise _invalid_stream("В вызове инструмента отсутствует имя или идентификатор.")
            if call_id in calls and calls[call_id].raw["function"] != function:
                raise _invalid_stream("Public API Напарника повторил идентификатор с другим вызовом.")
            calls.setdefault(call_id, _ToolCall(parent, item))
        return calls

    def receive_tool(self, uuid: str, content: Any, parent: str, reply_parent: str | None) -> list[dict[str, Any]]:
        updates = []
        for item in content if isinstance(content, list) else [content]:
            if not isinstance(item, dict):
                continue
            call_id = _text(item.get("tool_call_id"))
            key = (uuid, call_id)
            call = self.tool_messages.get(key) or self.find_call(call_id, parent, reply_parent)
            if call is None:
                continue
            self.tool_messages[key] = call
            status = _text(item.get("status"))
            if status:
                call.confirmed_status = status
            if call.result_status is not None:
                continue
            if not _tool_result_finished(item):
                continue
            call.result_status = status
            updates.append(_tool_result(call, item))
        return updates

    def pending_calls(self) -> list[_ToolCall]:
        if self.last_assistant in self.calls:
            # An EOF on a tool call makes the announced groups eligible for submission.
            self.ready_parents.update(self.calls)
        for parent, group in self.calls.items():
            if parent in self.ready_parents:
                pending = [call for call in group.values() if not call.sent and call.result_status is None]
                if pending:
                    return pending
        return []

    def finish(self) -> dict[str, Any]:
        if (
            not self.accepted or self.drafts or not self.last_assistant or self.last_assistant in self.calls
            or any(call.result_status is None for group in self.calls.values() for call in group.values())
        ):
            raise _invalid_stream("Поток Напарника завершился до получения полного ответа.")
        if self.expected_tool is not None and (
            self.exact_call is None or self.exact_call.result_status not in ("ok", "accepted")
        ):
            raise _tool_unavailable()
        return {"text": self.text, "reasoning": self.reasoning, "finished": True, "message_id": self.last_assistant}


class PublicToolReceipt(BaseModel):
    uuid: str | None
    parent: str | None
    statuses: dict[str, str | None]
    finished: list[str]
    complete: bool

    def agrees_with(self, confirmed: PublicToolReceipt) -> bool:
        return (
            (self.uuid is None or self.uuid == confirmed.uuid)
            and (self.parent is None or self.parent == confirmed.parent)
            and self.statuses.keys() <= confirmed.statuses.keys()
            and all(
                status in (None, confirmed.statuses[call_id])
                or status == "accepted" and call_id not in self.finished
                for call_id, status in self.statuses.items()
            )
            and set(self.finished) <= set(confirmed.finished)
        )


@dataclass
class _FollowupBranch:
    user: str
    parent: str
    previous_messages: set[str]
    messages: set[str] = field(default_factory=set)

    def observe(self, event: dict[str, Any]) -> None:
        identifier, role = _text(event.get("uuid")), event.get("role")
        if not identifier or role not in (None, "user", "assistant", "tool"):
            return
        parent = _text(event.get("parent_uuid"))
        if role == "user":
            if identifier != self.user or parent != self.parent:
                raise _invalid_stream("Поток продолжения подтвердил другое пользовательское сообщение.")
            return
        if identifier == self.user or identifier in self.previous_messages:
            raise _invalid_stream("Поток продолжения повторил сообщение прежнего хода.")
        if parent and parent != self.user and parent not in self.messages:
            raise _invalid_stream("Сообщение Напарника принадлежит другой ветке продолжения.")
        if event.get("finished") is True:
            self.messages.add(identifier)


class PublicToolAttempt(BaseModel):
    parent: str
    expected: dict[str, str]
    confirmed: list[str] = Field(default_factory=list)
    content_digests: dict[str, str] = Field(default_factory=dict)
    result_metadata: dict[str, dict[str, Any]] = Field(default_factory=dict)
    receipts: list[PublicToolReceipt] = Field(default_factory=list)
    unexpected_message: bool = False

    def matches(self, call_id: str, status: str | None) -> bool:
        expected = self.expected.get(call_id)
        return expected is not None and (
            status == expected or (
                expected == "accepted" and status in {"ok", "error", "timeout", "ignored", "rejected"}
            )
        )

    def with_confirmations(self, confirmed: set[str]) -> PublicToolAttempt:
        return self.model_copy(update={
            "confirmed": [call_id for call_id in self.expected if call_id in confirmed],
        })

    def receipt(self, message: dict[str, Any], *, streaming: bool = False) -> PublicToolReceipt:
        identifier = _text(message.get("uuid")) or None
        parent = _text(message.get("parent_uuid")) or None
        if identifier is not None and identifier == parent:
            raise ValueError("Tool receipt is its own parent")
        complete = bool(identifier and parent)
        content = message.get("content")
        statuses, finished = {}, []
        for item in content if isinstance(content, list) else [content]:
            if not isinstance(item, dict):
                complete = False
                continue
            call_id, status = _text(item.get("tool_call_id")), _text(item.get("status")) or None
            if not call_id:
                complete = False
                continue
            if call_id in statuses or call_id not in self.expected:
                raise ValueError("Tool receipt contradicts the submitted batch")
            if status is not None and not self.matches(call_id, status):
                if not streaming:
                    raise ValueError("Tool receipt contradicts the submitted batch")
                status = None
            digest = self.content_digests.get(call_id)
            content_verified = True
            if digest is not None:
                result = item.get("content")
                content_verified = "content" in item
                if content_verified and (
                    not isinstance(result, (str, type(None))) or _result_digest(result) != digest
                ):
                    raise ValueError("Tool receipt contains a different result")
                for key, value in self.result_metadata.get(call_id, {}).items():
                    if key == "status":
                        continue
                    if key in item and item[key] != value:
                        raise ValueError("Tool receipt contains different result metadata")
                    content_verified = content_verified and key in item
            complete = complete and status is not None and content_verified
            statuses[call_id] = status
            if status is not None and content_verified and _tool_result_finished(item):
                finished.append(call_id)
        return PublicToolReceipt(
            uuid=identifier, parent=parent, statuses=statuses, finished=finished,
            complete=complete and bool(statuses),
        )

    def with_receipt(self, receipt: PublicToolReceipt) -> PublicToolAttempt | None:
        if receipt in self.receipts:
            return self
        same_id = [item for item in self.receipts if receipt.uuid and item.uuid == receipt.uuid]
        if receipt.complete:
            if any(not item.agrees_with(receipt) for item in same_id):
                return None
            receipts = [item for item in self.receipts if item not in same_id]
            updated = self.with_confirmations(set(self.confirmed) | receipt.statuses.keys())
            return updated.model_copy(update={"receipts": [*receipts, receipt]})
        complete = next((item for item in same_id if item.complete), None)
        if complete is not None:
            return self if receipt.agrees_with(complete) else None
        return self.model_copy(update={"receipts": [*self.receipts, receipt]})

    def result_branch(self) -> tuple[str | None, bool]:
        """Return the complete chain's end, or whether a server result is still pending."""
        if self.unexpected_message or any(not receipt.complete for receipt in self.receipts):
            return None, False
        children = {receipt.parent: receipt for receipt in self.receipts}
        if len(children) != len(self.receipts):
            return None, False
        parent = self.parent
        seen: set[str] = set()
        finished: set[str] = set()
        visited = {parent}
        while (receipt := children.pop(parent, None)) is not None:
            if receipt.uuid is None or receipt.uuid in visited:
                return None, False
            for call_id in receipt.statuses:
                if call_id in seen and (self.expected[call_id] != "accepted" or call_id in finished):
                    return None, False
                seen.add(call_id)
            finished.update(receipt.finished)
            parent = receipt.uuid
            visited.add(parent)
        if children or seen != self.expected.keys():
            return None, False
        if finished != self.expected.keys():
            return None, True
        return parent, False


class PublicToolProgress(Protocol):
    async def before_post(self, attempt: PublicToolAttempt) -> None: ...
    async def confirmed(self, attempt: PublicToolAttempt) -> None: ...
    async def rejected(self) -> None: ...


class PublicTurnRecorder(Protocol):
    async def verify_locked(self, conversation: str) -> None: ...
    async def sending(self, conversation: str, payload: dict[str, Any]) -> None: ...
    async def observe(self, event: dict[str, Any]) -> None: ...
    async def abandoned(self) -> None: ...
    def confirmed_batch(self, attempt: PublicToolAttempt) -> None: ...


class PublicFollowupProgress(PublicToolProgress, Protocol):
    async def response_accepted(self, uuid: str) -> None: ...
    async def response_rejected(self, error: ApiError) -> ApiError: ...


@dataclass
class PendingPublicTools:
    calls: list[_ToolCall]
    prepared: dict[str, dict[str, Any]]
    client_arguments: dict[str, dict[str, Any]]
    attempt: PublicToolAttempt | None = None

    @property
    def parent(self) -> str:
        return self.calls[0].parent

    def payload(self, results: dict[str, dict[str, Any]]) -> dict[str, Any]:
        items = [
            {"tool_call_id": call.id, **(results[call.id] if call.id in results else self.prepared[call.id])}
            for call in self.calls
        ]
        self.attempt = PublicToolAttempt(
            parent=self.parent, expected={item["tool_call_id"]: item["status"] for item in items},
            content_digests={
                item["tool_call_id"]: _result_digest(item.get("content")) for item in items
                if item["status"] != "accepted"
            },
            result_metadata={
                identifier: {key: value for key, value in result.items() if key != "content"}
                for identifier, result in results.items()
            },
        )
        return {"role": "tool", "parent_uuid": self.parent, "content": items}

    def payload_without_generation(
        self, results: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, Any], PublicToolAttempt]:
        payload = self.payload(results)
        assert self.attempt is not None
        payload["no_generate"] = True
        return payload, self.attempt

    def record_confirmations(self, event: dict[str, Any]) -> PublicToolAttempt | None:
        assert self.attempt is not None
        previous = self.attempt
        try:
            receipt = previous.receipt(event, streaming=True)
            parents = {previous.parent, *(item.uuid for item in previous.receipts)}
            updated = previous.with_receipt(receipt) if receipt.parent in parents or receipt.parent is None else None
        except ValueError:
            updated = None
        if updated is None:
            self.attempt = previous.model_copy(update={"unexpected_message": True})
        else:
            confirmed = set(updated.confirmed)
            confirmed.update(call for call, status in receipt.statuses.items() if updated.matches(call, status))
            self.attempt = updated.with_confirmations(confirmed)
        return None if self.attempt == previous else self.attempt

    @property
    def confirmed_count(self) -> int:
        return len(self.attempt.confirmed) if self.attempt is not None else 0


@dataclass(eq=False)
class PublicToolTurn:
    names: set[str]
    parser: _Turn = field(default_factory=lambda: _Turn(None))
    conversation_id: str | None = None
    rounds: int = 0
    transfer_id: str | None = None
    name_owners: dict[str, str] | None = None

    def has_other_pending_calls(self, parent: str) -> bool:
        return any(
            call_parent != parent and any(call.result_status is None for call in calls.values())
            for call_parent, calls in self.parser.calls.items()
        )


@dataclass(frozen=True)
class AgentToolCatalog:
    tools: list[dict[str, Any]] | None
    name_owners: dict[str, str]
    rollback: Callable[[Callable[[], Awaitable[Exception | None]]], Awaitable[Exception | None]] | None = None


HandlePostError = Callable[[ApiError], Awaitable[Exception | None]]
PrepareAgentTools = Callable[
    [ConversationSession, list[dict[str, Any]] | None], Awaitable[AgentToolCatalog],
]


class _SavedToolCall(BaseModel):
    parent: str
    id: str
    name: str
    arguments: str | None
    sent: bool
    result_status: str | None
    confirmed_status: str | None


class _SavedToolMessage(BaseModel):
    uuid: str
    call_parent: str
    call_id: str


class PublicToolCheckpoint(BaseModel):
    names: list[str]
    rounds: int = Field(ge=0, le=_MAX_TOOL_ROUNDS)
    calls: list[_SavedToolCall]
    tool_messages: list[_SavedToolMessage]
    ready_parents: list[str]
    finalized: list[str]
    text: str
    reasoning: str
    last_assistant: str | None
    accepted: str
    parent: str
    pending_ids: list[str]
    prepared: dict[str, dict[str, Any]]
    client_arguments: dict[str, dict[str, Any]]
    last_message_uuid: str | None
    refresh_parent: bool
    client_tool_names: list[str]
    last_used: float
    name_owners: dict[str, str] | None = None
    measurements: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def contains_deferred(self, group: PendingPublicTools) -> bool:
        if group.parent == self.parent or group.parent not in self.finalized:
            return False
        saved = {
            (call.id, call.name, call.arguments) for call in self.calls if call.parent == group.parent and not call.sent
        }
        return all(
            (call.id, call.name, _text(call.raw["function"].get("arguments"))) in saved for call in group.calls
        )

    @classmethod
    def capture(cls, turn: PublicToolTurn, group: PendingPublicTools, session: ConversationSession) -> PublicToolCheckpoint:
        parser = turn.parser
        if parser.drafts or not parser.accepted:
            raise ValueError("The Public turn has no completed checkpoint")
        return cls(
            names=sorted(turn.names), rounds=turn.rounds,
            calls=[
                _SavedToolCall(
                    parent=call.parent, id=call.id, name=call.name,
                    arguments=_text(call.raw["function"].get("arguments")),
                    sent=call.sent, result_status=call.result_status, confirmed_status=call.confirmed_status,
                )
                for calls in parser.calls.values() for call in calls.values()
            ],
            tool_messages=[
                _SavedToolMessage(uuid=message, call_parent=call.parent, call_id=identifier)
                for (message, identifier), call in parser.tool_messages.items()
            ],
            ready_parents=sorted(parser.ready_parents), finalized=sorted(parser.finalized),
            text=parser.text, reasoning=parser.reasoning, last_assistant=parser.last_assistant, accepted=parser.accepted,
            parent=group.parent, pending_ids=[call.id for call in group.calls],
            prepared=group.prepared, client_arguments=group.client_arguments,
            last_message_uuid=session.last_message_uuid, refresh_parent=session.refresh_parent,
            client_tool_names=sorted(session.client_tool_names), last_used=session.last_used.timestamp(),
            name_owners=turn.name_owners, measurements=parser.measurements,
        )

    def restore(self, conversation_id: str) -> tuple[PublicToolTurn, PendingPublicTools, ConversationSession]:
        parser = _Turn(
            None, ready_parents=set(self.ready_parents), finalized=set(self.finalized),
            text=self.text, reasoning=self.reasoning, last_assistant=self.last_assistant, accepted=self.accepted,
            measurements=self.measurements.copy(),
        )
        for saved in self.calls:
            calls = parser.calls.setdefault(saved.parent, {})
            if saved.id in calls or saved.parent not in parser.finalized or not saved.id or not saved.name:
                raise ValueError("Invalid Public tool call in checkpoint")
            calls[saved.id] = _ToolCall(
                saved.parent, {"id": saved.id, "function": {"name": saved.name, "arguments": saved.arguments}},
                saved.sent, saved.result_status, saved.confirmed_status,
            )
        for reference in self.tool_messages:
            parser.tool_messages[(reference.uuid, reference.call_id)] = parser.calls[reference.call_parent][reference.call_id]
        pending = set(self.pending_ids)
        if (
            not self.accepted or (self.last_assistant is not None and self.last_assistant not in parser.finalized)
            or not pending or len(pending) != len(self.pending_ids)
            or pending != self.prepared.keys() | self.client_arguments.keys()
            or not self.client_arguments or self.prepared.keys() & self.client_arguments.keys()
            or not parser.ready_parents <= parser.calls.keys()
        ):
            raise ValueError("Invalid pending Public group in checkpoint")
        group = PendingPublicTools(
            [parser.calls[self.parent][identifier] for identifier in self.pending_ids],
            self.prepared, self.client_arguments,
        )
        if group.calls != parser.pending_calls():
            raise ValueError("Pending Public group does not match the turn checkpoint")
        names = set(self.names)
        if self.name_owners is not None and any(
            call.name not in names for call in group.calls if call.id in group.client_arguments
        ):
            raise ValueError("Saved client tool call is outside the Public catalog")
        turn = PublicToolTurn(names, parser, conversation_id, self.rounds, name_owners=self.name_owners)
        last_used = datetime.fromtimestamp(self.last_used)
        session = ConversationSession(
            conversation_id=conversation_id, created_at=last_used, last_used=last_used,
            last_message_uuid=self.last_message_uuid, refresh_parent=self.refresh_parent,
            client_tool_names=set(self.client_tool_names),
        )
        return turn, group, session


class PublicConversations:
    def __init__(
        self, client: httpx.AsyncClient, protocol: OneCProtocol,
        sessions: dict[str, ConversationSession] | None = None,
    ):
        self.client = client
        self.protocol = protocol
        self.sessions = {} if sessions is None else sessions
        self._active: set[str] = set()
        self._tool_turns: set[PublicToolTurn] = set()
        self._waiting_for_tools: dict[str, float] = {}
        self.deleted_dialogs: set[str] = set()
        self.pending_deletions: set[str] = set()
        self.verify_pending_deletion: Callable[[str], Awaitable[None]] | None = None
        self._response_transfers: dict[str, tuple[float, str | None]] = {}
        self._active_response_transfers: set[str] = set()
        self.refresh_tool_hold: Callable[[str], Awaitable[None]] | None = None
        self.timeout = protocol.settings.ONEC_AI_TIMEOUT

    def _expire_sessions(self) -> None:
        self._expire_tool_turns()
        threshold = datetime.now() - timedelta(seconds=self.protocol.settings.SESSION_TTL)
        inactive = sorted(
            (session for key, session in self.sessions.items()
             if key not in self._active and key not in self._waiting_for_tools),
            key=lambda session: session.last_used,
        )
        capacity = max(1, self.protocol.settings.MAX_ACTIVE_SESSIONS)
        for session in inactive:
            if session.last_used < threshold or len(self.sessions) >= capacity:
                self.sessions.pop(session.conversation_id, None)
            else:
                break

    def _expire_tool_turns(self) -> None:
        now = time()
        for uuid, expires_at in list(self._waiting_for_tools.items()):
            if uuid not in self._active and expires_at <= now:
                self._waiting_for_tools.pop(uuid)
        for identifier, (expires_at, target) in tuple(self._response_transfers.items()):
            if expires_at <= now and target not in self._active and identifier not in self._active_response_transfers:
                self._response_transfers.pop(identifier)

    def reserve_tool_turn(self, tools: list[dict[str, Any]]) -> PublicToolTurn:
        turn = PublicToolTurn({tool["name"] for tool in tools})
        self.claim_tool_turn(turn)
        return turn

    def claim_tool_turn(self, turn: PublicToolTurn) -> None:
        self._expire_tool_turns()
        if turn.names and turn not in self._tool_turns:
            occupied = len(self._waiting_for_tools) + len(self._response_transfers) + sum(
                item.conversation_id not in self._waiting_for_tools and item.transfer_id not in self._response_transfers
                for item in self._tool_turns
            )
            if turn.transfer_id in self._response_transfers:
                occupied -= 1
            if occupied >= max(1, self.protocol.settings.MAX_ACTIVE_SESSIONS):
                raise ApiError(
                    "Слишком много диалогов с ожидающими вызовами инструментов.",
                    429, {"upstream_error_type": "rate_limit_error"},
                )
            self._tool_turns.add(turn)

    def wait_for_tool_results(self, uuid: str, expires_at: float) -> None:
        self._waiting_for_tools[uuid] = expires_at

    def release_tool_dialog(self, uuid: str) -> None:
        self._waiting_for_tools.pop(uuid, None)

    def wait_for_response_transfer(self, group_id: str, expires_at: float, target: str | None = None) -> None:
        self._response_transfers[group_id] = (expires_at, target)

    def assign_response_target(self, group_id: str, uuid: str) -> None:
        if group_id in self._response_transfers:
            deadline, _ = self._response_transfers[group_id]
            self.wait_for_response_transfer(group_id, deadline, uuid)

    def finish_response_transfer(self, group_id: str) -> None:
        self._response_transfers.pop(group_id, None)

    @contextmanager
    def use_response_transfer(self, group_id: str) -> Iterator[None]:
        self._active_response_transfers.add(group_id)
        try:
            yield
        finally:
            self._active_response_transfers.discard(group_id)

    def active_response_transfers(self) -> set[str]:
        return self._active_response_transfers.copy()

    def release_tool_turn(self, turn: PublicToolTurn) -> None:
        self._tool_turns.discard(turn)

    def active_dialogs(self) -> set[str]:
        return self._active | {
            uuid for deadline, uuid in self._response_transfers.values() if uuid is not None and deadline > time()
        }

    @contextmanager
    def lock_dialog(
        self, uuid: str, *, transfer_id: str | None = None, deletion: bool = False, read_replay: bool = False,
    ) -> Iterator[None]:
        self._expire_tool_turns()
        if not deletion and uuid in self.deleted_dialogs:
            raise ApiError("Беседа удалена.", 404, {"upstream_error_type": "resource_not_found", "upstream_status": 404})
        if uuid in self._active or (uuid in self._waiting_for_tools and not (deletion or read_replay)) or any(
            target == uuid and identifier != transfer_id and (not deletion or identifier in self._active_response_transfers)
            for identifier, (_, target) in self._response_transfers.items()
        ):
            raise ApiError(
                "В этом диалоге уже отправляется сообщение.",
                409, {"upstream_error_type": "conversation_busy"},
            )
        self._active.add(uuid)
        try:
            yield
        finally:
            self._active.discard(uuid)

    @contextmanager
    def lock_tool_dialog(self, uuid: str) -> Iterator[None]:
        self._expire_tool_turns()
        if uuid not in self._waiting_for_tools:
            raise ApiError("Состояние вызова инструмента больше недоступно.", 409, {
                "upstream_error_type": "tool_continuation_unavailable", "terminal_conflict": True,
            })
        if uuid in self._active:
            raise ApiError("Результаты инструментов уже отправляются.", 409, {
                "upstream_error_type": "tool_continuation_conflict",
            })
        self._active.add(uuid)
        try:
            yield
        finally:
            self._active.discard(uuid)

    async def create(self, programming_language: str | None) -> str:
        self._expire_sessions()
        data, response = await self._request_json(
            "POST", self.protocol.conversations_url(), self.protocol.conversation_payload(programming_language),
        )
        uuid = _text(data.get("uuid")).strip()
        if not uuid or uuid in (".", ".."):
            raise _invalid_stream("Public API Напарника не вернул UUID нового диалога.")
        self.sessions[uuid] = ConversationSession(conversation_id=uuid)
        record_conversation(uuid)
        trace_naparnik_confirm(response, uuid, data)
        return uuid

    async def compact(self, uuid: str, instruction: str | None) -> dict[str, Any]:
        payload = {} if instruction is None else {"instruction": instruction}
        if self.verify_pending_deletion is not None:
            await self.verify_pending_deletion(uuid)
        with self.lock_dialog(uuid):
            result, response = await self._request_json("POST", self.protocol.conversation_url(uuid) + "/compact", payload)
            detail = result.get("result")
            status = detail.get("status") if isinstance(detail, dict) else None
            if result.get("success") is not True or status not in ("compact_finished", "compact_limited"):
                raise _invalid_stream("Напарник вернул неизвестный результат сжатия.")
            record_conversation(uuid)
            trace_naparnik_confirm(response, uuid, result)
            return {"success": True, "result": {"status": status}}

    async def title(self, uuid: str) -> str:
        if self.verify_pending_deletion is not None:
            await self.verify_pending_deletion(uuid)
        if uuid in self.deleted_dialogs:
            raise ApiError("Беседа удалена.", 404, {"upstream_error_type": "resource_not_found"})
        result, response = await self._request_json("POST", self.protocol.conversation_url(uuid) + "/title")
        title = _text(result.get("title")).strip()
        if not title:
            raise _invalid_stream("Напарник не вернул название беседы.")
        record_conversation(uuid)
        trace_naparnik_confirm(response, uuid, result)
        return title

    async def parent(self, uuid: str, requested: str | None, *, recheck: bool = False) -> str | None:
        session = self.sessions.get(uuid)
        if recheck and session is not None:
            session.refresh_parent = True
        if session is not None and not session.refresh_parent and (
            not requested or requested == session.last_message_uuid
        ):
            return session.last_message_uuid
        messages = await self._history(uuid, validate_messages=recheck)
        by_uuid = {item["uuid"]: item for item in messages}
        parent_ids = {_text(item.get("parent_uuid")) for item in messages}
        leaves = set(by_uuid) - parent_ids
        chosen = requested or (next(iter(leaves)) if len(leaves) == 1 else None)
        parent_message = by_uuid.get(chosen)
        if messages or requested:
            content = parent_message.get("content") if parent_message else None
            if (
                not parent_message or parent_message.get("role") != "assistant"
                or not isinstance(content, dict) or content.get("tool_calls")
            ):
                raise ApiError(
                    "Укажите завершённое сообщение-родитель или начните новый диалог.",
                    409, {"upstream_error_type": "parent_unavailable"},
                )
        if session is None:
            self._expire_sessions()
            session = self.sessions[uuid] = ConversationSession(conversation_id=uuid, refresh_parent=recheck)
        if not recheck:
            session.last_message_uuid = chosen
            session.refresh_parent = False
        return chosen

    async def _history(self, uuid: str, *, validate_messages: bool = False) -> list[dict[str, Any]]:
        history, response = await self._request_json("GET", self.protocol.conversation_url(uuid))
        skill = _text(history.get("skill_name"))
        messages = history.get("messages")
        if history.get("uuid") != uuid or not skill.strip() or not isinstance(messages, list) or any(
            not isinstance(item, dict) or not _text(item.get("uuid")).strip() for item in messages
        ):
            raise _invalid_stream("Public API Напарника вернул некорректную историю диалога.")
        if validate_messages:
            if len({item["uuid"] for item in messages}) != len(messages) or any(
                not _valid_history_message(item) for item in messages
            ):
                raise _invalid_stream("Public API Напарника вернул некорректные сообщения диалога.")
            for item in messages:
                if item["role"] == "assistant":
                    _Turn.parse_calls(item["uuid"], item["content"].get("tool_calls"))
        if skill != "public_api":
            raise ApiError(
                "Этот диалог не принадлежит Public API. Начните новый диалог.",
                409, {"upstream_error_type": "api_mode_mismatch"},
            )
        trace_naparnik_confirm(response, uuid, history)
        return messages

    async def _request_json(
        self, method: str, url: str, payload: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], httpx.Response]:
        request = self.client.build_request(method, url, json=payload, timeout=self.timeout)
        try:
            response = await self.client.send(request, stream=True)
            protect_stream_close(response)
            try:
                await response.aread()
                await check_public_response(response)
            finally:
                await close_stream_response(response)
        except httpx.RequestError as error:
            raise public_network_error(error) from None
        return public_json_object(response), response

    async def _open_message(self, uuid: str, payload: dict[str, Any]) -> httpx.Response:
        request = self.client.build_request(
            "POST", self.protocol.messages_url(uuid), json=payload,
            headers={"Accept": "text/event-stream"}, timeout=self.timeout,
        )
        try:
            response = await self.client.send(request, stream=True)
            protect_stream_close(response)
            try:
                await check_public_response(response)
                if response.headers.get("content-type", "").split(";")[0].strip().lower() != "text/event-stream":
                    raise _invalid_stream("Public API Напарника не открыл поток SSE.")
                record_conversation(uuid)
                trace_naparnik_confirm(response, uuid)
            except BaseException:
                await close_stream_response(response)
                raise
        except httpx.RequestError as error:
            raise public_network_error(error) from None
        return response

    async def _open_user_message(
        self, session: ConversationSession, message: str, parent: str | None, tools: list[dict[str, Any]] | None,
        tool_turn: PublicToolTurn | None, before_post: Callable[[str | None, ConversationSession], Awaitable[None]] | None,
        prepare_agent_tools: PrepareAgentTools | None, on_open_error: HandlePostError | None,
        replay: PublicTurnRecorder | None = None,
    ) -> tuple[httpx.Response, set[str], dict[str, str] | None]:
        catalog = None
        sending = False
        recording_replay = False
        added_to_session: set[str] = set()
        try:
            if prepare_agent_tools is not None:
                catalog = await prepare_agent_tools(session, tools)
                tools = catalog.tools
                if tool_turn is not None:
                    tool_turn.names.clear()
                    tool_turn.names.update(tool["name"] for tool in tools or [])
                    tool_turn.name_owners = catalog.name_owners
                await anyio.lowlevel.checkpoint_if_cancelled()
            owners = catalog.name_owners if catalog is not None else None
            if before_post is not None:
                await before_post(parent, session)
            session.update_usage()
            if tool_turn is not None:
                tool_turn.conversation_id = session.conversation_id
                added_to_session = tool_turn.names - session.client_tool_names
                session.client_tool_names.update(added_to_session)
            elif tools is None and (session.client_tool_names or owners):
                tools = []
            payload = self.protocol.user_payload(message, parent, tools)
            if replay is not None:
                recording_replay = True
                await replay.sending(session.conversation_id, payload)
                await anyio.lowlevel.checkpoint_if_cancelled()
                recording_replay = False
            session.refresh_parent = True
            sending = True
            response = await self._open_message(session.conversation_id, payload)
            return response, {tool["name"] for tool in tools or []}, owners
        except BaseException as failure:
            error = public_network_error(failure) if isinstance(failure, httpx.RequestError) else failure
            not_saved = not sending or isinstance(error, ApiError) and public_message_not_saved(error)
            restore_error = error
            if recording_replay:
                restore_error = ApiError("Запрос ещё не отправлен.", 503, {"request_not_sent": True})

            async def restore_post() -> Exception | None:
                replacement = await on_open_error(restore_error) if isinstance(restore_error, ApiError) and on_open_error is not None else None
                if not_saved and catalog is not None:
                    session.client_tool_names.difference_update(added_to_session)
                return replacement

            with anyio.CancelScope(shield=recording_replay):
                if not_saved and catalog is not None and catalog.rollback is not None:
                    replacement = await catalog.rollback(restore_post)
                else:
                    replacement = await restore_post()
                if not_saved and replay is not None:
                    await replay.abandoned()
            if replacement is not None and not recording_replay:
                raise replacement from error
            if error is not failure:
                raise error from None
            raise

    @asynccontextmanager
    async def open_turn(
        self, uuid: str, message: str, parent_uuid: str | None = None, *,
        tools: list[dict[str, Any]] | None = None,
        handler: ToolHandler | None = None,
        expected_tool: tuple[str, dict[str, Any]] | None = None,
        tool_turn: PublicToolTurn | None = None,
        before_parent: Callable[[], Awaitable[None]] | None = None,
        before_post: Callable[[str | None, ConversationSession], Awaitable[None]] | None = None,
        on_open_error: HandlePostError | None = None,
        recheck_parent: bool = False,
        prepare_agent_tools: PrepareAgentTools | None = None,
        replay: PublicTurnRecorder | None = None,
    ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        if self.verify_pending_deletion is not None:
            await self.verify_pending_deletion(uuid)
        if self.refresh_tool_hold is not None and uuid in self._waiting_for_tools:
            await self.refresh_tool_hold(uuid)
        with self.lock_dialog(uuid, **({"transfer_id": tool_turn.transfer_id} if tool_turn and tool_turn.transfer_id else {})):
            try:
                try:
                    if replay is not None:
                        await replay.verify_locked(uuid)
                    if before_parent is not None:
                        await before_parent()
                    parent_uuid = await self.parent(uuid, parent_uuid, recheck=recheck_parent)
                    session = self.sessions[uuid]
                except (ApiError, httpx.RequestError) as failure:
                    error = public_network_error(failure) if isinstance(failure, httpx.RequestError) else failure
                    replacement = await on_open_error(error) if on_open_error is not None else None
                    raise (replacement or error) from None
                response, declared_tools, owners = await self._open_user_message(
                    session, message, parent_uuid, tools, tool_turn, before_post, prepare_agent_tools, on_open_error,
                    replay,
                )
                try:
                    async with aclosing(self._iter_turn(
                        session, response, declared_tools, handler, expected_tool, tool_turn=tool_turn,
                        name_owners=owners, replay=replay,
                    )) as stream:
                        yield stream
                finally:
                    await close_stream_response(response)
            except httpx.RequestError as error:
                raise public_network_error(error) from None

    @asynccontextmanager
    async def resume_tool_turn(
        self, tool_turn: PublicToolTurn, group: PendingPublicTools, results: dict[str, dict[str, Any]],
        progress: PublicToolProgress, replay: PublicTurnRecorder | None = None,
    ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        uuid = tool_turn.conversation_id
        assert uuid is not None and uuid in self._active
        try:
            session = self.sessions[uuid]
            session.update_usage()
            self._tool_turns.add(tool_turn)
            response = await self._post_tool_group(session, tool_turn, group, results, progress, replay)
            try:
                async with aclosing(self._iter_turn(
                    session, response, tool_turn.names, None, None, tool_turn=tool_turn, reply=group, progress=progress,
                    replay=replay,
                )) as stream:
                    yield stream
            finally:
                await close_stream_response(response)
        except httpx.RequestError as error:
            raise public_network_error(error) from None

    async def store_tool_results(
        self, uuid: str, payload: dict[str, Any], attempt: PublicToolAttempt,
        progress: PublicToolProgress,
    ) -> str:
        assert uuid in self._active
        try:
            response = await self._open_message(uuid, payload)
        except ApiError as error:
            if public_message_not_saved(error):
                await progress.rejected()
            raise
        try:
            async with aclosing(_events(response)) as events:
                async for event in events:
                    role = event.get("role")
                    if event.get("uuid") and role in (None, "user", "assistant"):
                        await progress.confirmed(attempt.model_copy(update={"unexpected_message": True}))
                        raise _invalid_stream("Напарник начал ответ при сохранении результатов без генерации.")
                    if role != "tool" or event.get("finished") is not True:
                        continue
                    try:
                        updated = attempt.with_receipt(attempt.receipt(event))
                    except ValueError:
                        updated = None
                    if updated is None:
                        await progress.confirmed(attempt.model_copy(update={"unexpected_message": True}))
                        raise _invalid_stream("Напарник подтвердил другой результат инструмента.")
                    if updated != attempt:
                        await progress.confirmed(updated)
                        attempt = updated
        except httpx.RequestError as error:
            raise public_network_error(error) from None
        finally:
            await close_stream_response(response)
        parent, pending = attempt.result_branch()
        if parent is None:
            verified = await self.reconcile_saved_results(uuid, attempt)
            if verified != attempt:
                await progress.confirmed(verified)
            parent, pending = verified.result_branch()
        if pending:
            raise ApiError("Напарник ещё выполняет встроенный инструмент.", 503)
        if parent is None:
            raise _invalid_stream("Не удалось подтвердить одну ветку со всеми результатами инструментов.")
        return parent

    async def reconcile_saved_results(self, uuid: str, attempt: PublicToolAttempt) -> PublicToolAttempt:
        children = defaultdict(list)
        for message in await self._history(uuid):
            if message.get("role") in ("tool", "user", "assistant"):
                children[_text(message.get("parent_uuid"))].append(message)
        parent = attempt.parent
        observed = attempt.model_copy(update={"receipts": []})
        visited = {parent}
        while descendants := children.pop(parent, ()):
            if len(descendants) != 1 or descendants[0].get("role") != "tool":
                return observed.model_copy(update={"unexpected_message": True})
            try:
                receipt = attempt.receipt(descendants[0])
            except ValueError:
                return observed.model_copy(update={"unexpected_message": True})
            if not receipt.complete or receipt.uuid is None or receipt.uuid in visited:
                return observed.model_copy(update={"unexpected_message": True})
            updated = observed.with_receipt(receipt)
            assert updated is not None
            observed = updated
            parent = receipt.uuid
            visited.add(parent)
        if any(not any(receipt.agrees_with(item) for item in observed.receipts) for receipt in attempt.receipts):
            return observed.model_copy(update={"unexpected_message": True})
        return observed

    async def reconcile_followup_response(
        self, uuid: str, parent: str, content_digest: str, accepted_uuid: str | None,
    ) -> set[str]:
        messages = await self._history(uuid)
        matching = [
            item["uuid"] for item in messages
            if item.get("role") == "user" and item.get("parent_uuid") == parent
            and isinstance(item.get("content"), str)
            and hashlib.sha256(item["content"].encode()).hexdigest() == content_digest
        ]
        # Without the SSE receipt history can identify a possible write, but not the tools it declared.
        if accepted_uuid is None or matching != [accepted_uuid]:
            return set()
        children = defaultdict(list)
        for item in messages:
            children[_text(item.get("parent_uuid"))].append(item["uuid"])
        proven, pending = set(), deque([accepted_uuid])
        while pending:
            identifier = pending.popleft()
            if identifier in proven:
                return set()
            proven.add(identifier)
            pending.extend(children.pop(identifier, ()))
        return proven

    @asynccontextmanager
    async def open_tool_followup(
        self, tool_turn: PublicToolTurn, message: str, parent: str, tools: list[dict[str, Any]],
        saved: PublicToolAttempt, progress: PublicFollowupProgress, *,
        before_post: Callable[[str | None, ConversationSession], Awaitable[None]],
        prepare_agent_tools: PrepareAgentTools,
        replay: PublicTurnRecorder | None = None,
    ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        uuid = tool_turn.conversation_id
        assert uuid is not None and uuid in self._active
        previous_messages = set(tool_turn.parser.finalized)
        previous_messages.update(identifier for identifier, _ in tool_turn.parser.tool_messages)
        previous_messages.update(receipt.uuid for receipt in saved.receipts if receipt.uuid is not None)
        if tool_turn.parser.accepted:
            previous_messages.add(tool_turn.parser.accepted)
        session = self.sessions[uuid]
        self._tool_turns.add(tool_turn)

        async def rejected(error: ApiError) -> ApiError | None:
            if public_message_not_saved(error):
                return await progress.response_rejected(error)
            return None

        response, _, _ = await self._open_user_message(
            session, message, parent, tools, tool_turn, before_post, prepare_agent_tools, rejected,
            replay,
        )
        try:
            async with aclosing(_events(response)) as events:
                event = await anext(events, None)
                if (
                    event is None or event.get("role") != "user" or event.get("finished") is not True
                    or event.get("parent_uuid") != parent or not _text(event.get("uuid"))
                    or event["uuid"] in previous_messages
                ):
                    raise _invalid_stream("Напарник не подтвердил сообщение с обновлёнными инструментами.")
                await progress.response_accepted(event["uuid"])
                if replay is not None:
                    await replay.observe(event)
                tool_turn.parser = _Turn(None, accepted=event["uuid"])
                tool_turn.rounds += 1
                branch = _FollowupBranch(event["uuid"], parent, previous_messages)
                async with aclosing(self._iter_turn(
                    session, response, tool_turn.names, None, None, tool_turn=tool_turn,
                    progress=progress, first_events=events, branch=branch, replay=replay,
                )) as stream:
                    yield stream
        except httpx.RequestError as error:
            raise public_network_error(error) from None
        finally:
            await close_stream_response(response)

    async def reconcile_tool_attempt(self, uuid: str, attempt: PublicToolAttempt) -> PublicToolAttempt:
        children = defaultdict(list)
        for message in await self._history(uuid):
            if message.get("role") == "tool":
                children[_text(message.get("parent_uuid"))].append(message)
        confirmed = set(attempt.confirmed)
        verified = attempt
        parent = attempt.parent
        visited = {parent}
        while rows := children.pop(parent, ()):
            if len(rows) != 1:
                return attempt.model_copy(update={"unexpected_message": True})
            try:
                receipt = attempt.receipt(rows[0])
            except ValueError:
                return attempt.model_copy(update={"unexpected_message": True})
            if receipt.uuid is None or receipt.uuid in visited:
                return attempt.model_copy(update={"unexpected_message": True})
            updated = verified.with_receipt(receipt)
            if updated is None:
                return attempt.model_copy(update={"unexpected_message": True})
            verified = updated
            confirmed.update(identifier for identifier, status in receipt.statuses.items() if attempt.matches(identifier, status))
            parent = receipt.uuid
            visited.add(parent)
        return verified.with_confirmations(confirmed)

    async def _post_tool_group(
        self, session: ConversationSession, turn: PublicToolTurn, group: PendingPublicTools,
        results: dict[str, dict[str, Any]], progress: PublicToolProgress | None = None,
        replay: PublicTurnRecorder | None = None,
    ) -> httpx.Response:
        payload = group.payload(results)
        if replay is not None:
            await replay.sending(session.conversation_id, payload)
        if progress is not None:
            assert group.attempt is not None
            await progress.before_post(group.attempt)
        try:
            response = await self._open_message(session.conversation_id, payload)
        except ApiError as error:
            http_status = error.data.get("upstream_status")
            error_type = error.data.get("upstream_error_type")
            upstream_rejected = http_status in (401, 402, 403, 404, 409, 422, 429) and error_type in {
                "no_token", "invalid_token", "token_not_found", "budget_exceeded", "no_active_tariff",
                "access_denied", "user_conversation_conflict", "resource_not_found", "conflict",
                "validation", "rate_limit_exceeded",
            }
            if progress is not None and (error.data.get("request_not_sent") is True or upstream_rejected):
                await progress.rejected()
                if replay is not None:
                    await replay.abandoned()
            raise
        for call in group.calls:
            call.sent = True
        turn.parser.last_assistant = None
        turn.rounds += 1
        return response

    @staticmethod
    def _known_client_tool(
        name: str, session: ConversationSession, owners: dict[str, str] | None,
    ) -> bool:
        if owners is None:
            return name in session.client_tool_names
        return name not in PUBLIC_RESERVED_TOOL_NAMES and (name in session.client_tool_names or name in owners)

    @classmethod
    def _prepare_tool_group(
        cls, pending: list[_ToolCall], declared_tools: set[str], session: ConversationSession,
        owners: dict[str, str] | None,
    ) -> PendingPublicTools:
        prepared = {}
        client_arguments = {}
        for call in pending:
            from_client = call.name in declared_tools
            if not from_client and cls._known_client_tool(call.name, session, owners):
                raise _invalid_stream("Напарник вызвал инструмент клиента из предыдущего набора.")
            arguments = call.arguments()
            if from_client:
                if arguments is not None:
                    client_arguments[call.id] = arguments
                    continue
                status = "error"
            else:
                status = "accepted" if arguments is not None else "rejected"
            prepared[call.id] = {
                "status": status,
                "content": None if arguments is not None else "Некорректные аргументы инструмента.",
            }
        return PendingPublicTools(pending, prepared, client_arguments)

    async def _iter_turn(
        self, session: ConversationSession, response: httpx.Response, declared_tools: set[str],
        handler: ToolHandler | None, expected_tool: tuple[str, dict[str, Any]] | None,
        *, tool_turn: PublicToolTurn | None = None, reply: PendingPublicTools | None = None,
        progress: PublicToolProgress | None = None,
        first_events: AsyncIterator[dict[str, Any]] | None = None,
        branch: _FollowupBranch | None = None, replay: PublicTurnRecorder | None = None,
        name_owners: dict[str, str] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        turn = tool_turn.parser if tool_turn is not None else _Turn(expected_tool)
        reply_parent = reply.parent if reply is not None else None
        try:
            for round_index in range(tool_turn.rounds if tool_turn is not None else 0, _MAX_TOOL_ROUNDS + 1):
                deferred_assistants: list[dict[str, Any]] = []
                try:
                    async with aclosing(first_events if first_events is not None else _events(response)) as events:
                        first_events = None
                        async for event in events:
                            if branch is not None:
                                branch.observe(event)
                            if replay is not None:
                                await replay.observe(event)
                            updates = turn.receive(event, reply_parent)
                            if reply is not None and event.get("role") == "tool" and event.get("finished") is True:
                                receipt = reply.record_confirmations(event)
                                if receipt is not None and progress is not None:
                                    await progress.confirmed(receipt)
                                if reply.attempt is not None and reply.attempt.unexpected_message:
                                    raise _invalid_stream("Напарник подтвердил другой результат инструмента.")
                            if reply is not None and reply.confirmed_count != len(reply.calls):
                                deferred_assistants.extend(update for update in updates if "committed_text" in update)
                                continue
                            for committed in deferred_assistants:
                                yield committed
                            deferred_assistants.clear()
                            for update in updates:
                                yield update
                finally:
                    await close_stream_response(response)

                if reply is not None and reply.confirmed_count != len(reply.calls):
                    raise _invalid_stream("Напарник подтвердил не все результаты инструментов.")
                if replay is not None and reply is not None and reply.attempt is not None:
                    replay.confirmed_batch(reply.attempt)
                pending = turn.pending_calls()
                if not pending:
                    complete = {**turn.finish(), **turn.measurements.get(turn.last_assistant, {})}
                    session.last_message_uuid = turn.last_assistant
                    session.refresh_parent = False
                    yield complete
                    return
                if turn.drafts or not turn.accepted:
                    raise _invalid_stream("Поток вызова инструмента завершился преждевременно.")
                if round_index == _MAX_TOOL_ROUNDS:
                    raise _invalid_stream("Public API Напарника превысил число раундов инструментов.")

                if tool_turn is not None:
                    group = self._prepare_tool_group(pending, declared_tools, session, tool_turn.name_owners)
                    if group.client_arguments:
                        yield {"pending_tools": group, "message_id": group.parent, **turn.measurements.get(group.parent, {})}
                        return
                    response = await self._post_tool_group(session, tool_turn, group, {}, progress)
                    reply = group
                    reply_parent = group.parent
                    continue

                items = []
                for call in pending:
                    if call.name not in declared_tools and self._known_client_tool(call.name, session, name_owners):
                        raise _invalid_stream("Напарник вызвал инструмент клиента из предыдущего набора.")
                    item = {"tool_call_id": call.id, "status": "accepted", "content": None}
                    if call.name in declared_tools:
                        item = await self._client_tool(call, handler)
                        call.result_status = item["status"]
                        yield _tool_result(call, item)
                    items.append(item)
                    call.sent = True
                reply_parent = pending[0].parent
                payload = {"role": "tool", "parent_uuid": reply_parent, "content": items}
                turn.last_assistant = None
                response = await self._open_message(session.conversation_id, payload)
        except httpx.RequestError as error:
            raise public_network_error(error) from None

    @staticmethod
    async def _client_tool(call: _ToolCall, handler: ToolHandler | None) -> dict[str, Any]:
        arguments = call.arguments()
        if arguments is None:
            result = {"status": "error", "content": "Некорректные аргументы инструмента."}
        elif handler is None:
            result = {"status": "rejected", "content": "Клиентский инструмент недоступен."}
        else:
            result = await handler(call.name, arguments)
        return {**result, "tool_call_id": call.id}
