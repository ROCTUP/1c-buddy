"""Shared request history and Public tool continuation for the LLM APIs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, aclosing, asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from time import time
from typing import TYPE_CHECKING, Any, Literal

import anyio
from fastapi import Request
from starlette.datastructures import Headers

from .agent_continuations import AgentContinuations, AgentToolProgress, outcome_message
from .agent_replay import TurnReplay, replay_conflict
from .agent_sessions import separate_client_history
from .agent_state import (
    AgentCheckpoint, AgentStorageError, AnthropicResultContext, SavedFollowup, StoredGroup, ToolOrigin,
    complete_state_change, text_digest,
)
from .http_responses import ClientDisconnectMonitor
from .onec_client import OneCApiClient
from .onec_models import ApiError, ConversationSession
from .onec_protocol import public_error_status
from .agent_tool_names import client_tool_name
from .onec_public import PendingPublicTools, PublicConversations, PublicToolAttempt, PublicToolCheckpoint, PublicToolTurn
from .request_observation import canonical_uuid
from .request_trace import trace_step
from .response_state import ResponseTransfer
from .streaming import sanitize_text
from .token_counter import count_tokens, truncate_tokens
from .token_usage import resolved_usage
from .tool_result_metadata import CLIENT_TOOL_STATUSES, ClientToolStatus
from .zcode_sessions import ZCodeOrigin, competing_origin, zcode_origin, zcode_result_agrees

if TYPE_CHECKING:
    from .agent_history import AgentHistoryTurn
    from .anthropic_sessions import AnthropicTurn
    from .responses_turn import ResponsesTurn

logger = logging.getLogger(__name__)
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ISSUED_TOOL_ID = re.compile(r"(?:call|toolu)_[0-9a-f]{32}")


def get_client(request: Request) -> OneCApiClient:
    client = getattr(request.app.state, "onec_client", None)
    if client is None:
        client = OneCApiClient()
        request.app.state.onec_client = client
    return client


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def request_id(request: Request) -> str:
    value = getattr(request.state, "api_request_id", None)
    if value is None:
        value = request.state.api_request_id = f"req_{uuid.uuid4().hex}"
    return value


def invalid_request(message: str, param: str | None = None) -> ApiError:
    return ApiError(message, 400, {"upstream_error_type": "invalid_request_error", "param": param})


def conflict(message: str, *, terminal: bool = True) -> ApiError:
    return ApiError(message, 409, {
        "upstream_error_type": "tool_continuation_conflict", "terminal_conflict": terminal,
    })


def api_error_status(error: ApiError) -> int:
    status = public_error_status(error)
    if status == 422:
        return 400
    if status is not None and 400 <= status <= 599:
        return status
    return 502


def api_retry_headers(error: ApiError) -> dict[str, str]:
    return {"x-should-retry": "false"} if error.data.get("terminal_conflict") else {}


def validate_tool_name(name: str, param: str) -> None:
    if not _TOOL_NAME.fullmatch(name):
        raise invalid_request("Неверное имя функции.", param)


def tool_definition(name: str, description: str | None, parameters: dict[str, Any] | None) -> dict[str, Any]:
    validate_tool_name(name, "tools")
    return {
        "name": name,
        "description": description or "",
        "parameters": parameters if parameters is not None else {
            "type": "object", "properties": {}, "additionalProperties": False,
        },
    }


def validate_tools(tools: list[dict[str, Any]] | None, choice: str | None, single_call: bool) -> None:
    names = [tool["name"] for tool in tools or []]
    if len(set(names)) != len(names):
        raise invalid_request("Имена функций в списке должны быть уникальными.", "tools")
    if choice not in (None, "auto", "none"):
        raise invalid_request("Public API поддерживает выбор инструментов auto и none.", "tool_choice")
    if single_call and (tools or tools is None) and choice != "none":
        raise invalid_request("Public API не позволяет запретить несколько вызовов в одном ответе.", "tool_choice")
    try:
        json_text(tools).encode()
    except ValueError:
        raise invalid_request("Схема функции должна содержать допустимый JSON.", "tools") from None


@dataclass(frozen=True)
class FunctionCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    id: str
    text: str
    is_error: bool = False
    status: ClientToolStatus | None = None
    structured_content: dict[str, Any] | None = None
    details: dict[str, Any] | None = None

    def public_result(self, previous: dict[str, Any] | None = None) -> dict[str, Any]:
        previous = previous or {}
        status = self.status or previous.get("status") or ("error" if self.is_error else "ok")
        content = None if status == "ignored" or (status == "rejected" and not self.text) else self.text
        result = {"status": status, "content": content}
        for field in ("structured_content", "details"):
            value = getattr(self, field)
            if value is None:
                value = previous.get(field)
            if value is not None:
                result[field] = value
        return result


def client_tool_result(identifier: str, text: str, attributes: dict[str, Any], param: str) -> ToolResult:
    status = attributes.get("status")
    if status is not None and (not isinstance(status, str) or status not in CLIENT_TOOL_STATUSES):
        raise invalid_request("Некорректный статус результата инструмента.", param)
    structured, details = attributes.get("structured_content"), attributes.get("details")
    if any(value is not None and not isinstance(value, dict) for value in (structured, details)):
        raise invalid_request("Метаданные результата инструмента должны быть объектами.", param)
    try:
        json_text([structured, details]).encode()
    except (ValueError, UnicodeError):
        raise invalid_request("Метаданные результата инструмента должны содержать допустимый JSON.", param) from None
    return ToolResult(identifier, text, attributes.get("is_error") is True, status, structured, details)


@dataclass(frozen=True)
class AgentMessage:
    role: str
    text: str = ""
    calls: tuple[FunctionCall, ...] = ()
    results: tuple[ToolResult, ...] = ()


def normalize_history(messages: list[AgentMessage], *, historical: bool = False) -> tuple[list[AgentMessage], int]:
    history: list[AgentMessage] = []
    for message in messages:
        if message.role == "tool" and history and history[-1].role == "tool":
            previous = history[-1]
            history[-1] = replace(previous, text=previous.text + message.text, results=previous.results + message.results)
        else:
            history.append(message)
    tail_index = next((index for index in range(len(history) - 1, -1, -1) if history[index].role != "system"), -1)
    if historical and tail_index >= 0:
        return history, tail_index
    if tail_index < 0 or history[tail_index].role not in ("user", "tool") or not any(m.role == "user" for m in history):
        raise invalid_request("Последнее сообщение должно содержать запрос пользователя или результаты вызовов.", "messages")
    for index, message in enumerate(history):
        if message.calls and (index + 1 == len(history) or history[index + 1].role != "tool"):
            raise invalid_request("За вызовами ассистента должны следовать их результаты.", "messages")
        if message.role == "tool":
            calls = history[index - 1].calls if index and history[index - 1].role == "assistant" else ()
            identifiers = {call.id for call in calls}
            if not identifiers or len(identifiers) != len(calls) or (
                {result.id for result in message.results} != identifiers or len(message.results) != len(calls)
            ):
                raise invalid_request("Нужен один результат для каждого вызова в сообщении ассистента.", "messages")
    return history, tail_index


def history_message_data(message: AgentMessage, *, include_metadata: bool = False) -> dict[str, Any]:
    data = asdict(message)
    for result in data["results"]:
        for key in ("status", "structured_content", "details"):
            if not include_metadata or result[key] is None:
                del result[key]
    return data


def _history_data(history: list[AgentMessage], *, sort_results: bool = False) -> list[dict[str, Any]]:
    data = [history_message_data(message) for message in history]
    if sort_results:
        for message in data:
            if message["results"]:
                message["results"] = sorted(message["results"], key=lambda result: result["id"])
    return data


def _history_digest(history: list[AgentMessage], *, sort_results: bool = False) -> str:
    return hashlib.sha256(json_text(_history_data(history, sort_results=sort_results)).encode()).hexdigest()


@dataclass(frozen=True)
class AgentInput:
    text: str
    system_chars: int
    user_chars: int


def _instruction(
    history: list[AgentMessage], tail_index: int, *, use_session: bool, ordered: bool = False,
) -> AgentInput:
    lines: list[tuple[str, str]] = []
    if use_session and ordered:
        lines.extend(
            (message.role, f"System:\n{message.text}" if message.role == "system" else message.text)
            for message in history if message.text
        )
    elif use_session:
        lines.extend(("system", m.text.strip()) for m in history if m.role == "system" and m.text.strip())
        lines.append(("user", history[tail_index].text.strip()))
    else:
        for index, message in enumerate(history):
            if message.role == "tool":
                lines.append(("history", "Tool results:\n" + json_text([asdict(r) for r in message.results])))
                if message.text:
                    lines.append(("history", "User:\n" + message.text))
                continue
            text = message.text
            if message.calls:
                text += "\nTool calls:\n" + json_text([asdict(call) for call in message.calls])
            if text:
                category = "user" if index == tail_index else "system" if message.role == "system" else "history"
                lines.append((category, f"{message.role.title()}:\n{text}"))
    instruction = "\n\n".join(text for _, text in lines)
    if not use_session:
        instruction = "Use the full conversation context below and answer the last user message.\n\n" + instruction
    return AgentInput(
        instruction,
        sum(len(text) for role, text in lines if role == "system"),
        sum(len(text) for role, text in lines if role == "user"),
    )


async def _get_group(
    state: AgentContinuations, identifier: str, protocol: str, *, check_deadline: bool = True,
) -> StoredGroup:
    group = await state.store.find(identifier, protocol)
    if group is None or ((check_deadline or group.state == "settled") and group.expires_at <= time()):
        raise conflict("Состояние вызова инструмента недоступно. Начните новый ход с имеющимся результатом.")
    if group.state == "settled":
        raise replay_conflict(conflict(outcome_message(group)), group.conversation_id, group=group)
    return group


@dataclass
class AgentStep:
    id: str
    model: str
    conversation_id: str
    input_tokens: int
    stream: AsyncIterator[dict[str, Any]]
    emit_tools: Callable[[PendingPublicTools, str, int | None, str | None], Awaitable[list[FunctionCall]]] | None
    max_tokens: int | None
    complete_turn: Callable[[str | None, str, int | None, str | None], Awaitable[None]] | None = None
    continuation: bool = False
    anthropic: bool = False
    show_thinking: bool = False
    reasoning_continuation: bool = False
    identifier: str = ""
    tracked: bool = False
    initial_input_tokens: int | None = None
    tool_name_owners: dict[str, str] | None = None
    frozen: bool = False
    text: str = ""
    calls: list[FunctionCall] = field(default_factory=list)
    finish_reason: str = "stop"
    blocks: list[tuple[str, str]] = field(default_factory=list)
    upstream_usage: dict[str, int] = field(default_factory=dict)
    limited_at: str | None = None
    _block_tokens: int = 0

    @property
    def output_tokens(self) -> int:
        return self.tokens_for(self.calls)

    def tokens_for(self, calls: list[FunctionCall]) -> int:
        return self._block_tokens + sum(
            count_tokens(call.name) + count_tokens(json_text(call.arguments)) for call in calls
        )

    def usage(self, calls: list[FunctionCall] | None = None) -> dict[str, int]:
        return resolved_usage(self.upstream_usage, self.input_tokens, self.tokens_for(self.calls if calls is None else calls))

    @property
    def echo_text(self) -> str:
        return "\n".join(text for kind, text in self.blocks if kind == "text")

    def assistant_echo(self) -> tuple[str, str | None]:
        if not self.anthropic:
            return self.text, None
        text = self.echo_text
        # pi-ai can return the exact unsigned thinking blocks as plain text.
        replay = "\n".join(block for _, block in self.blocks if block.strip())
        return text, replay if replay != text else None

    def _append_block(self, kind: Literal["thinking", "text"], part: str) -> str:
        append_text = kind == "text" and bool(self.blocks) and self.blocks[-1][0] == "text"
        before = self.blocks[-1][1] if append_text else ""
        spent = self._block_tokens - count_tokens(before)
        combined = before + part
        tokens = count_tokens(combined)
        if self.max_tokens is not None and spent + tokens > self.max_tokens:
            combined = truncate_tokens(combined, self.max_tokens - spent)
            self.finish_reason = "max_tokens"
            if not combined.startswith(before):
                return ""
            part = combined[len(before):]
            tokens = count_tokens(combined)
        if part:
            self._block_tokens = spent + tokens
            if append_text:
                self.blocks[-1] = (kind, combined)
            else:
                self.blocks.append((kind, combined))
            if kind == "text":
                self.text += part
        return part

    def _use_measurement(self, packet: dict[str, Any] | None) -> int | None:
        if not packet:
            return None
        usage = packet.get("usage", {})
        self.upstream_usage = usage
        self.input_tokens = usage.get("prompt_tokens", self.input_tokens)
        total, window = usage.get("total_tokens"), packet.get("max_context_length")
        if total is not None or window is not None:
            logger.debug("Public context request_id=%s total_tokens=%s max_context_length=%s", self.identifier, total, window)
        return total if total is not None else usage.get("prompt_tokens")

    async def block_chunks(self) -> AsyncIterator[tuple[int, str, str]]:
        if self.frozen:
            for index, (kind, text) in enumerate(self.blocks):
                yield index, kind, text
            return
        measurements: dict[str, dict[str, Any]] = {}
        parent = None
        context_tokens = None
        async for event in self.stream:
            if "usage" in event or "max_context_length" in event:
                measurements[event["message_id"]] = {
                    "usage": event.get("usage", {}), "max_context_length": event.get("max_context_length"),
                }
            if self.show_thinking:
                reasoning = event.get("committed_reasoning", "")
                if reasoning and self.reasoning_continuation:
                    reasoning = reasoning.removeprefix("\n\n")
                    self.reasoning_continuation = False
                if reasoning:
                    part = self._append_block("thinking", reasoning)
                    if part:
                        yield len(self.blocks) - 1, "thinking", part
                    if self.finish_reason == "max_tokens":
                        self.limited_at = event.get("message_id")
                        self._use_measurement(measurements.get(event.get("message_id")))
                        break
            part = sanitize_text(event.get("committed_text", ""))
            if part:
                if self.continuation:
                    part = part.removeprefix("\n\n")
                    self.continuation = False
                part = self._append_block("text", part)
                if part:
                    yield len(self.blocks) - 1, "text", part
                if self.finish_reason == "max_tokens":
                    self.limited_at = event.get("message_id")
                    self._use_measurement(measurements.get(event.get("message_id")))
                    break
            if group := event.get("pending_tools"):
                size = sum(
                    count_tokens(client_tool_name(self.tool_name_owners, call.name))
                    + count_tokens(json_text(group.client_arguments[call.id]))
                    for call in group.calls if call.id in group.client_arguments
                ) if self.max_tokens is not None else 0
                if self.max_tokens is not None and self._block_tokens + size > self.max_tokens:
                    self.finish_reason = "max_tokens"
                    self.limited_at = group.parent
                    self._use_measurement(measurements.get(group.parent))
                    break
                context_tokens = self._use_measurement(measurements.get(group.parent))
                text, replay = self.assistant_echo()
                assert self.emit_tools is not None

                self.calls = await self.emit_tools(group, text, context_tokens, replay)
                self.finish_reason = "tools"
                return
            if event.get("finished"):
                parent = event.get("message_id")
                if parent is not None:
                    context_tokens = self._use_measurement(measurements.get(parent))
                break
        if self.complete_turn is not None:
            text, replay = self.assistant_echo()
            await self.complete_turn(parent, text, context_tokens, replay)

    async def text_chunks(self) -> AsyncIterator[str]:
        async with aclosing(self.block_chunks()) as chunks:
            async for _, kind, part in chunks:
                if kind == "text":
                    yield part

    async def collect(self) -> None:
        async with aclosing(self.block_chunks()) as chunks:
            async for _ in chunks:
                pass


def text_reply_step(
    protocol: str, model: str, conversation_id: str, text: str, input_text: str, *, identifier: str | None = None,
    max_tokens: int | None = None,
) -> AgentStep:
    async def events():
        yield {"committed_text": text, "finished": True}

    prefix = "msg_" if protocol == "anthropic" else "chatcmpl-"
    return AgentStep(
        identifier or prefix + uuid.uuid4().hex, model, conversation_id, count_tokens(input_text),
        events(), None, max_tokens, anthropic=protocol == "anthropic", tracked=True,
    )


def restored_step(protocol: str, replay: tuple[str, dict[str, Any]]) -> AgentStep:
    conversation, reply = replay
    step = text_reply_step(protocol, reply["model"], conversation, "", "", identifier=reply["id"])
    step.tracked = reply["tracked"]
    step.input_tokens = reply["input_tokens"]
    step.initial_input_tokens = reply["initial_input_tokens"]
    step.upstream_usage = reply["usage"]
    step.text = reply["text"]
    step.blocks = [tuple(block) for block in reply["blocks"]]
    step.calls = [FunctionCall(**call) for call in reply["calls"]]
    step.finish_reason = reply["finish_reason"]
    step._block_tokens = reply["block_tokens"]
    step.frozen = True
    return step


def _issued_client_calls(record: StoredGroup, group: PendingPublicTools) -> dict[str, FunctionCall]:
    assert record.checkpoint is not None
    names = record.checkpoint.public.name_owners
    public_calls = {call.id: call for call in group.calls}
    return {
        identifier: FunctionCall(
            identifier, client_tool_name(names, public_calls[raw_id].name), group.client_arguments[raw_id],
        )
        for identifier, raw_id in record.call_ids.items()
    }


def _join_hermes_parts(
    original: FunctionCall, parts: list[FunctionCall], results: dict[str, ToolResult],
) -> ToolResult:
    operations = original.arguments.get("calls")
    if original.name != "tool_call" or original.arguments.keys() != {"calls"} or (
        not isinstance(operations, list) or len(operations) != len(parts)
    ):
        raise conflict("Разделённый вызов не соответствует выданному пакету инструментов.")
    outputs = []
    for operation, part in zip(operations, parts, strict=True):
        if (
            not isinstance(operation, dict) or operation.keys() != {"name", "arguments"}
            or not isinstance(operation["name"], str) or not isinstance(operation["arguments"], dict)
            or part.name != original.name or json_text(part.arguments) != json_text({"calls": [operation]})
        ):
            raise conflict("Разделённый вызов не соответствует выданному пакету инструментов.")
        outputs.append(results[part.id].public_result())
    status = "ok" if all(output["status"] == "ok" for output in outputs) else "error"
    return ToolResult(original.id, json_text(outputs), status=status)


def _join_split_tool_results(
    assistant: AgentMessage, tail: AgentMessage, issued: dict[str, FunctionCall],
) -> tuple[AgentMessage, AgentMessage]:
    groups: dict[str, list[FunctionCall]] = {}
    parts = None
    for call in assistant.calls:
        if call.id in issued:
            parts = groups[call.id] = []
        elif parts is None or _ISSUED_TOOL_ID.fullmatch(call.id):
            raise conflict("Некорректный идентификатор части вызова инструмента.")
        parts.append(call)
    if list(groups) != list(issued):
        raise conflict("Набор или порядок исходных вызовов инструмента не совпадает с выданным шлюзом.")

    by_id = {result.id: result for result in tail.results}
    joined = []
    for identifier, original in issued.items():
        parts = groups[identifier]
        if len(parts) == 1:
            call = parts[0]
            if call.name != original.name or json_text(call.arguments) != json_text(original.arguments):
                raise conflict("Имя или аргументы вызова отличаются от выданных шлюзом.")
            joined.append(by_id[identifier])
        else:
            joined.append(_join_hermes_parts(original, parts, by_id))
    return replace(assistant, calls=tuple(issued.values())), replace(tail, results=tuple(joined))


def _validate_continuation(
    record: StoredGroup, group: PendingPublicTools, history: list[AgentMessage], tail_index: int,
    model: str, tools: list[dict[str, Any]] | None, choice: str | None,
    conversation_id: str | None, parent_uuid: str | None, create_new: bool, *, zcode: bool = False,
    result_message: AgentMessage | None = None, original_assistant: AgentMessage | None = None,
    verify_legacy_echo: bool = False,
) -> None:
    checkpoint = record.checkpoint
    assert checkpoint is not None
    tail = result_message if result_message is not None else history[tail_index]
    if record.call_ids.keys() != {result.id for result in tail.results}:
        raise conflict("Результаты не соответствуют ожидающей группе вызовов инструментов.")
    if record.protocol == "openai" or verify_legacy_echo:
        assistant = original_assistant if original_assistant is not None else history[tail_index - 1]
        calls = _issued_client_calls(record, group)
        if json_text({call.id: asdict(call) for call in assistant.calls}) != json_text(
            {identifier: asdict(call) for identifier, call in calls.items()}
        ):
            raise conflict("Имя или аргументы вызова отличаются от выданных шлюзом.")
    if (
        (conversation_id is not None and conversation_id != record.conversation_id)
        or (parent_uuid is not None and parent_uuid != group.parent)
        or create_new
    ):
        raise conflict("Диалог или родительское сообщение не совпадают с ожидающей группой вызовов.")
    # Anthropic results use the saved IDs even if the client normalized the echoed assistant message.
    if record.protocol == "openai" and not zcode:
        prefix = history[:tail_index - 1]
        if (
            checkpoint.model != model or checkpoint.text_digest != text_digest(assistant.text)
            or (checkpoint.context_digest != _history_digest(prefix, sort_results=True)
                and checkpoint.context_digest != _history_digest(prefix))
        ):
            raise conflict("Модель или история не совпадают с исходным запросом вызова инструмента.")
    if record.protocol == "openai" and not zcode and (
        (tools is not None and sorted(tools, key=lambda tool: tool["name"])
         != sorted(checkpoint.tools, key=lambda tool: tool["name"]))
        or (choice is not None and choice != checkpoint.choice)
    ):
        raise invalid_request("На шаге результатов нельзя изменить набор или режим выбора инструментов.", "tools")


def _tools_json(tools: list[dict[str, Any]]) -> str:
    return json_text(sorted(tools, key=lambda tool: tool["name"]))


async def _tool_results_before_text(
    state: AgentContinuations, history: list[AgentMessage], tail_index: int, protocol: str, headers: Headers,
    zcode: ZCodeOrigin | None = None, *, use_assistant_ids: bool = False,
) -> tuple[int, str] | None:
    index = tail_index - 1
    while index >= 0 and history[index].role in ("user", "system"):
        index -= 1
    if index < 0 or history[index].role != "tool":
        return None
    if use_assistant_ids:
        calls = history[index - 1].calls
        # A malformed split can put an unknown call before the actual group.
        identifiers = [calls[0].id, *(call.id for call in calls[1:] if _ISSUED_TOOL_ID.fullmatch(call.id))]
    else:
        identifiers = [history[index].results[0].id]
    # Keep settled groups on the continuation path so an exact retry cannot start another turn.
    for identifier in identifiers:
        group = await state.store.find(identifier, protocol)
        if group is None:
            continue
        saved = group.tool_origin
        if zcode is not None and (saved is None or saved.zcode is None):
            continue
        if saved is None or saved.agrees(headers):
            return index, identifier
    return None


def _followup_text(
    history: list[AgentMessage], tail_index: int, checkpoint: AgentCheckpoint,
    tools: list[dict[str, Any]], choice: str,
) -> str | None:
    text = history[tail_index].text
    parts = [text] if text.strip() else []
    parts.extend(
        f"System:\n{message.text}" if message.role == "system" else message.text
        for message in history[tail_index + 1:] if message.text.strip()
    )
    if parts:
        return "\n\n".join(parts)
    if choice != checkpoint.choice or _tools_json(tools) != _tools_json(checkpoint.tools):
        return "Список инструментов клиента обновлён."
    return None


async def _confirm_tool_results(
    public: PublicConversations, turn: PublicToolTurn, group: PendingPublicTools,
    results: dict[str, dict[str, Any]], progress: AgentToolProgress, context: AnthropicResultContext | None,
    content: str, messages: list[AgentMessage], tools: list[dict[str, Any]], choice: str,
    *, allow_revision: bool = False, replay: TurnReplay | None = None,
) -> tuple[str, PublicToolAttempt]:
    uuid = turn.conversation_id
    assert uuid is not None
    limit = public.protocol.settings.ONEC_AI_INPUT_MAX_LENGTH
    if len(content) > limit:
        raise ApiError(
            f"Текст запроса к Напарнику содержит {len(content)} символов. Допустимый размер — {limit}.",
            413, {"upstream_error_type": "request_too_large"},
        )
    payload, batch = group.payload_without_generation(results)
    message_texts = [(message.role, message.text) for message in messages]
    generation = [content, message_texts, _tools_json(tools), choice]
    request_digest = text_digest(json_text(generation if allow_revision else [payload, *generation]))
    results_digest = text_digest(json_text(payload)) if allow_revision else None
    followup = progress.followup
    if followup is not None:
        if followup.results_digest is not None and followup.results_digest != results_digest:
            raise conflict("Результаты отличаются от уже сохранённых.")
        if followup.request_digest != request_digest and not followup.revisable:
            raise conflict("Результаты или данные продолжения отличаются от сохранённой попытки.")
    if turn.has_other_pending_calls(group.parent):
        raise conflict("У Напарника ожидаются результаты нескольких сообщений. Обновление требует одной ветки вызовов.")

    public.sessions[uuid].refresh_parent = True
    if followup is None:
        record = progress.record
        assert record is not None
        if record.state == "sending":
            await progress.reconcile()
            assert progress.record is not None
            raise conflict(outcome_message(progress.record))
        if replay is not None:
            await replay.sending(uuid, payload)
        await progress.begin_followup(batch, SavedFollowup(
            request_digest=request_digest, content_digest=text_digest(content), context=context,
            results_digest=results_digest,
        ))
        parent = await public.store_tool_results(uuid, payload, batch, progress)
        await progress.results_saved(parent)
    else:
        await progress.reconcile()
        assert progress.record is not None
        if progress.record.state == "settled":
            raise conflict(outcome_message(progress.record))
        followup = progress.followup
        assert followup is not None
        if followup.phase == "saving_results":
            raise ApiError("Напарник ещё выполняет встроенный инструмент.", 503)
        assert followup.phase == "results_saved" and followup.result_parent is not None
        parent = followup.result_parent
        if followup.request_digest != request_digest:
            await progress.revise_response(request_digest, text_digest(content))
    assert progress.record is not None and progress.record.attempt is not None
    return parent, progress.record.attempt.batch


@asynccontextmanager
async def _open_tool_followup(
    public: PublicConversations, turn: PublicToolTurn, group: PendingPublicTools,
    results: dict[str, dict[str, Any]], progress: AgentToolProgress, context: AnthropicResultContext | None,
    content: str, messages: list[AgentMessage], tools: list[dict[str, Any]], choice: str,
    *, allow_revision: bool = False, replay: TurnReplay | None = None,
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    parent, batch = await _confirm_tool_results(
        public, turn, group, results, progress, context, content, messages, tools, choice, allow_revision=allow_revision,
        replay=replay,
    )
    if replay is not None:
        replay.confirmed_batch(batch)
    declared_tools = [] if choice == "none" else tools

    async def before_post(_parent: str | None, _session: ConversationSession) -> None:
        await progress.start_response(turn.names)
        record = progress.record
        assert record is not None and record.attempt is not None
        logger.info(
            "Public tool followup start request_id=%s group_id=%s results=%s tools=%s sent_chars=%s",
            progress.request_id, record.id, len(results), len(declared_tools), len(content),
        )

    async with public.open_tool_followup(
        turn, content, parent, declared_tools, batch, progress, before_post=before_post,
        prepare_agent_tools=progress.state.prepare_agent_tools,
        replay=replay,
    ) as stream:
        yield stream


def _results_for_group(record: StoredGroup, tail: AgentMessage) -> dict[str, dict[str, Any]]:
    saved = record.attempt.batch.result_metadata if record.attempt is not None else {}
    return {
        record.call_ids[result.id]: result.public_result(saved.get(record.call_ids[result.id]))
        for result in tail.results
    }


async def transfer_response_results(
    state: AgentContinuations, responses: ResponsesTurn, identifier: str, transfer: ResponseTransfer,
) -> None:
    record = responses.source_group
    assert record is not None
    tail = responses.result_message
    assert tail is not None
    public = state.public
    with public.lock_tool_dialog(record.conversation_id):
        record = await _get_group(state, tail.results[0].id, "responses")
        checkpoint = record.checkpoint
        assert checkpoint is not None
        turn, group, session = checkpoint.public.restore(record.conversation_id)
        _validate_continuation(
            record, group, responses.history, responses.tail_index, responses.model,
            responses.tools, responses.choice, record.conversation_id, group.parent, False,
            result_message=tail,
        )
        public.sessions.setdefault(record.conversation_id, session)
        progress = AgentToolProgress(state, record, identifier)
        await _confirm_tool_results(
            public, turn, group, _results_for_group(record, tail), progress, None, responses.render(None).text,
            responses.history[responses.tail_index:], responses.tools or [], responses.choice or "auto",
            allow_revision=True,
        )
        await progress.transfer_response(transfer)


@asynccontextmanager
async def _open_user_turn(
    request: Request, state: AgentContinuations, history: list[AgentMessage], tail_index: int,
    tools: list[dict[str, Any]], conversation_id: str | None, parent_uuid: str | None,
    create_new: bool, programming_language: str | None, anthropic: AnthropicTurn | None, received_chars: int,
    history_turn: AgentHistoryTurn | None, choice: str, responses: ResponsesTurn | None = None,
) -> AsyncIterator[tuple[PublicToolTurn, AsyncIterator[dict[str, Any]]]]:
    public = state.public
    replay = getattr(request.state, "turn_replay", None)
    limit = public.protocol.settings.ONEC_AI_INPUT_MAX_LENGTH

    def render(short: list[AgentMessage] | None) -> tuple[str, bool]:
        continuing = short is not None or (anthropic is None and bool(conversation_id) and not create_new)
        if responses is not None:
            prompt = responses.render(short)
        elif short is not None:
            suffix_tail = tail_index - (len(history) - len(short))
            prompt = _instruction(short, suffix_tail, use_session=True, ordered=True)
        elif anthropic is not None and anthropic.system:
            prompt = _instruction(
                [AgentMessage("system", anthropic.system), *history], tail_index + 1, use_session=False,
            )
        else:
            prompt = _instruction(history, tail_index, use_session=continuing)
        size = len(prompt.text)
        if size > limit:
            if anthropic is not None:
                logger.info(
                    "Anthropic input limit request_id=%s source=local request_class=%s continuation=%s "
                    "system_chars=%s user_chars=%s history_chars=%s total_chars=%s limit=%s",
                    request_id(request), anthropic.origin.request_class or "unknown", continuing,
                    prompt.system_chars, prompt.user_chars, size - prompt.system_chars - prompt.user_chars, size, limit,
                )
            raise ApiError(
                f"Текст запроса к Напарнику содержит {size} символов. Допустимый размер — {limit}."
                if anthropic is not None else "История превышает допустимую длину запроса к Напарнику.",
                413, {"upstream_error_type": "request_too_large"},
            )
        return prompt.text, False

    if history_turn is not None:
        turn = PublicToolTurn(
            {tool["name"] for tool in tools}, transfer_id=responses.transfer_id if responses is not None else None,
        )
        try:
            async with history_turn.open(
                state, history, render, conversation_id=conversation_id, parent_uuid=parent_uuid,
                create_new=create_new, programming_language=programming_language, tools=tools, choice=choice, tool_turn=turn,
                replay=replay,
            ) as (_, stream):
                trace_step("routing", decision=history_turn.decision, sent_chars=history_turn.sent_chars)
                logger.debug(
                    "Public routing request_id=%s protocol=%s decision=%s received_chars=%s sent_chars=%s",
                    request_id(request), history_turn.protocol, history_turn.decision, received_chars, history_turn.sent_chars,
                )
                yield turn, stream
        finally:
            public.release_tool_turn(turn)
        return

    track_user = anthropic is not None and anthropic.tracked_user
    turn = None
    with ExitStack() as routing:
        if track_user:
            assert anthropic is not None
            anthropic.prepare_user(history, tail_index)
            if anthropic.automatic_session is not None:
                assert anthropic.request_digest is not None
                routing.enter_context(state.lock_anthropic_session(anthropic.automatic_session, anthropic.request_digest))
            if anthropic.session_id is not None:
                routing.enter_context(state.lock_anthropic_session(anthropic.session_id))
            await anthropic.select_user(state, history)
            if anthropic.previous_main is not None:
                routing.enter_context(state.hold_dialog(anthropic.previous_main.conversation_id))
        async with AsyncExitStack() as upstream:
            try:
                for attempt in range(2):
                    short = anthropic.short_history if anthropic is not None else None
                    continuing = short is not None or (anthropic is None and bool(conversation_id) and not create_new)
                    text, _ = render(short)
                    if turn is None:
                        turn = public.reserve_tool_turn(tools)
                    async with AsyncExitStack() as registration:
                        if track_user and anthropic is not None and anthropic.dialog is None:
                            anthropic.dialog = await registration.enter_async_context(state.create_dialog(
                                anthropic.new_dialog(), programming_language, anthropic.compaction_source,
                            ))
                            if anthropic.dialog is None:
                                anthropic.decision = "capacity_fallback"
                        bound = anthropic is not None and anthropic.dialog is not None
                        before_parent = before_post = on_open_error = None
                        if bound:
                            assert anthropic is not None and anthropic.dialog is not None
                            conversation_id, parent_uuid = anthropic.dialog.conversation_id, anthropic.dialog.parent_uuid
                            before_parent = partial(anthropic.before_parent, state)
                            before_post = partial(anthropic.before_post, state, turn.names, text=text, tools=tools, choice=choice)
                            on_open_error = partial(anthropic.user_rejected, state)
                        elif not continuing:
                            conversation_id = await public.create(programming_language)
                            parent_uuid = None
                        if anthropic is not None:
                            trace_step("routing", decision=anthropic.decision, sent_chars=len(text),
                                       conversation=canonical_uuid(conversation_id))
                            logger.debug(
                                "Anthropic routing request_id=%s decision=%s request_class=%s received_chars=%s sent_chars=%s",
                                request_id(request), anthropic.decision, anthropic.origin.request_class or "unknown",
                                received_chars, len(text),
                            )
                        assert conversation_id is not None
                        try:
                            stream = await upstream.enter_async_context(public.open_turn(
                                conversation_id, text, parent_uuid, tools=tools, tool_turn=turn,
                                before_parent=before_parent, before_post=before_post, on_open_error=on_open_error,
                                prepare_agent_tools=state.prepare_agent_tools,
                                replay=replay,
                            ))
                        except ApiError:
                            if bound and anthropic is not None and anthropic.dialog is None and not attempt:
                                continue
                            raise
                    # Standalone overflow has no durable sending record, so keep the request guard until close.
                    if bound or not track_user:
                        routing.close()
                    yield turn, stream
                    return
            finally:
                if turn is not None:
                    public.release_tool_turn(turn)


@asynccontextmanager
async def open_agent_step(
    request: Request, client: OneCApiClient, *, protocol: str, model: str,
    messages: list[AgentMessage], tools: list[dict[str, Any]] | None, choice: str | None,
    conversation_id: str | None = None, parent_uuid: str | None = None,
    create_new: bool = False, programming_language: str | None = None, max_tokens: int | None = None,
    anthropic: AnthropicTurn | None = None, disconnect: ClientDisconnectMonitor | None = None,
    history_turn: AgentHistoryTurn | None = None,
    zcode: ZCodeOrigin | None = None, responses: ResponsesTurn | None = None,
) -> AsyncIterator[AgentStep]:
    public = client.public
    assert public is not None
    continuations = getattr(request.app.state, "agent_continuations", None)
    if continuations is None or continuations.public is not public:
        raise AgentStorageError("SQLite was not initialized by the HTTP lifespan")
    replay_capture = getattr(request.state, "turn_replay", None)
    isolated = zcode is not None and not zcode.tracked
    if responses is not None:
        history, tail_index = responses.history, responses.tail_index
        history_turn = responses.routing
    else:
        history, tail_index = normalize_history(messages, historical=isolated)
    if anthropic is not None and zcode is None:
        tail_index = anthropic.prepare_compaction(history, tail_index)
    tail = history[tail_index] if history else AgentMessage("user")
    if anthropic is not None and zcode is None and tail.role == "user":
        history_turn = anthropic.history_turn()
    active_tools = tools or []
    selected_choice = choice or "auto"
    try:
        normalized_history = json_text(_history_data(history, sort_results=protocol == "openai"))
        serialized_history = normalized_history.encode()
        if anthropic is not None:
            anthropic.system.encode()
    except ValueError:
        param = "input" if responses is not None else "messages"
        raise invalid_request("История должна содержать допустимый JSON и текст UTF-8.", param) from None
    digest = hashlib.sha256(serialized_history).hexdigest() if protocol == "openai" else None
    preceding = next((message for message in reversed(history[:tail_index]) if message.role != "system"), None)
    if (
        tail.role == "tool" or active_tools or (preceding is not None and preceding.role == "tool")
        or history_turn is not None or (anthropic is not None and anthropic.tracked_user)
    ):
        await continuations.prune()

    independent_history = zcode is None and separate_client_history(request.headers)
    split_tools = (
        protocol == "openai" and zcode is None and not independent_history and not competing_origin(request.headers)
    )
    result_identifier = None
    inline_history = False
    if (
        anthropic is not None and not isolated and not (anthropic.explicit or anthropic.create_new)
        and tail.role == "tool" and tail.text.strip()
    ):
        # Messages can attach the next question to a complete tool_result block.
        group = await continuations.store.find(tail.results[0].id, protocol)
        if group is not None:
            source = group.tool_origin
            inline_history = source is not None and not source.agrees(request.headers)
            if not inline_history and independent_history:
                saved = source.anthropic if source is not None else None
                inline_history = (
                    saved is None or saved.request_class != anthropic.origin.request_class
                    or (saved.provider or "claude") != anthropic.origin.provider
                )
        if inline_history and zcode is None:
            history_turn = anthropic.history_turn()
    if responses is None and tail.role == "user" and history_turn is not None and not independent_history:
        result_location = await _tool_results_before_text(
            continuations, history, tail_index, protocol, request.headers, zcode, use_assistant_ids=split_tools,
        )
        if result_location is not None:
            tail_index, result_identifier = result_location
            tail = history[tail_index]
            if anthropic is not None and zcode is None:
                history_turn = None

    if responses is not None:
        send_results = responses.live_results
        if responses.result_message is not None:
            tail = responses.result_message
    else:
        send_results = tail.role == "tool" and not inline_history
        raw_origin = zcode_origin(request.headers) if isolated else None
        if send_results and raw_origin is not None and raw_origin.kind == "service" and not competing_origin(request.headers):
            historical = await continuations.store.find(tail.results[0].id, protocol)
            saved = historical.tool_origin if historical is not None else None
            send_results = saved is not None and saved.zcode is not None and raw_origin.agrees(saved.zcode)

    progress = None
    followup_text = None
    tool_origin = zcode
    saved_origin = None
    with ExitStack() as locks:
        if send_results:
            identifier = result_identifier
            if identifier is None:
                identifier = history[tail_index - 1].calls[0].id if split_tools else tail.results[0].id
            # Let the live dialog lock report a busy submission before rejecting an expired deadline.
            previous = await _get_group(continuations, identifier, protocol, check_deadline=False)
            try:
                locks.enter_context(public.lock_tool_dialog(previous.conversation_id))
            except ApiError as error:
                if error.data.get("upstream_error_type") == "tool_continuation_unavailable":
                    # The submission may have settled and released the dialog after our first read.
                    await _get_group(continuations, identifier, protocol)
                raise
            # A different request may have finished or published the next group before we acquired the dialog.
            previous = await _get_group(continuations, identifier, protocol)
            checkpoint = previous.checkpoint
            assert checkpoint is not None
            saved_origin = previous.tool_origin
            incoming = zcode_origin(request.headers)
            other_origin = competing_origin(request.headers)
            if incoming is not None and other_origin:
                raise conflict("Запрос содержит несовместимые заголовки источника результатов.")
            if checkpoint.zcode is not None:
                if other_origin or not zcode_result_agrees(request.headers, checkpoint.zcode):
                    raise conflict("Источник результатов не соответствует группе инструментов ZCode.")
                tool_origin = checkpoint.zcode
            elif incoming is not None and checkpoint.origin is not None and checkpoint.origin.provider is not None:
                raise conflict("Источник результатов не соответствует группе инструментов.")
            elif saved_origin is not None and not saved_origin.agrees(request.headers):
                raise conflict("Сессия результатов не совпадает с ожидающей группой вызовов инструментов.")
            try:
                turn, group, session = checkpoint.public.restore(previous.conversation_id)
            except (ValueError, KeyError, OverflowError, OSError) as error:
                logger.error("SQLite tool group restoration failed (%s)", type(error).__name__)
                raise AgentStorageError("некорректное состояние хода Public") from None
            if anthropic is not None:
                create_new = anthropic.create_new
                conversation_id = anthropic.explicit_dialog(results=True)
            adopting = zcode is not None and zcode.tracked and checkpoint.zcode is None
            original_assistant = None
            if split_tools and checkpoint.zcode is None and len(tail.results) > len(previous.call_ids):
                original_assistant, tail = _join_split_tool_results(
                    history[tail_index - 1], tail, _issued_client_calls(previous, group),
                )
            _validate_continuation(
                previous, group, history, tail_index, model, tools, choice, conversation_id, parent_uuid, create_new,
                zcode=checkpoint.zcode is not None, result_message=tail, original_assistant=original_assistant,
                verify_legacy_echo=adopting and protocol == "anthropic",
            )
            context = anthropic.accept_results(previous, history, tail_index) if anthropic is not None and zcode is None else None
            if responses is not None:
                responses.accept_results(previous)
            elif history_turn is not None:
                history_turn.accept_results(previous, history, tail_index, original_assistant=original_assistant)
            if (
                adopting and protocol == "anthropic" and conversation_id != previous.conversation_id
                and (history_turn is None or history_turn.history_digest is None)
            ):
                raise conflict("История результатов не совпадает с сохранённым вызовом.")
            progress = AgentToolProgress(continuations, previous, request_id(request))
            if replay_capture is not None:
                replay_capture.source_group = previous.id
            if previous.state == "sending" and progress.followup is None:
                await progress.reconcile()
                assert progress.record is not None
                raise conflict(outcome_message(progress.record))
            active_tools, selected_choice = checkpoint.tools, checkpoint.choice
            if context is not None or checkpoint.zcode is not None or responses is not None:
                active_tools = checkpoint.tools if tools is None else tools
                selected_choice = checkpoint.choice if choice is None else choice
            if responses is not None:
                followup_text = responses.followup(checkpoint, active_tools, selected_choice, progress.followup is not None)
            else:
                followup_text = _followup_text(history, tail_index, checkpoint, active_tools, selected_choice)
            if followup_text is None and progress.followup is not None:
                raise conflict("Данные продолжения отличаются от сохранённой попытки.")
            results = _results_for_group(previous, tail)
            current = public.sessions.setdefault(previous.conversation_id, session)
            restored_names = set(session.client_tool_names)
            if checkpoint.dialog_context is not None:
                dialog = await continuations.store.dialog(previous.conversation_id)
                if dialog is not None:
                    restored_names.update(dialog.client_tool_names)
            if progress.followup is not None:
                restored_names.update(progress.followup.client_tool_names or [])
                current.client_tool_names = restored_names
            else:
                current.client_tool_names.update(restored_names)
            if followup_text is not None:
                opener = _open_tool_followup(
                    public, turn, group, results, progress, context, followup_text, history[tail_index:],
                    active_tools, selected_choice, allow_revision=responses is not None or checkpoint.zcode is not None,
                    replay=replay_capture,
                )
            else:
                if context is not None and context.compact_session:
                    await complete_state_change(continuations.store.mark_anthropic_compacted(
                        previous, context.compact_session,
                    ))
                opener = public.resume_tool_turn(turn, group, results, progress, replay_capture)
            trace_step("agent_tool_results", count=len(results), conversation=canonical_uuid(previous.conversation_id))
            logger.info("Public tool results request_id=%s count=%s", request_id(request), len(results))
        else:
            if anthropic is not None and zcode is not None:
                create_new = anthropic.create_new
                conversation_id = anthropic.explicit_dialog()
            independent = anthropic is not None and (anthropic.tracked_user or anthropic.side_request)
            if (
                responses is None and zcode is None and not independent_history
                and preceding is not None and preceding.role == "tool"
                and (not independent or (anthropic is not None and anthropic.without_class))
            ):
                for result in preceding.results:
                    item = await continuations.store.find(result.id, protocol)
                    if item is not None and item.state != "settled" and (
                        item.expires_at > time() or item.conversation_id in public.active_dialogs()
                    ):
                        origin = item.tool_origin
                        if origin is not None and not origin.agrees(request.headers):
                            continue
                        if not independent or item.checkpoint is None or item.checkpoint.dialog_context is None:
                            raise invalid_request("Передайте ожидающие результаты до нового сообщения пользователя.", "messages")
            if responses is None and not isolated and not tail.text.strip():
                raise invalid_request("Сообщение пользователя должно содержать текст.", "messages")

        cancelled = False
        try:
            system = responses.instructions if responses is not None else anthropic.system if anthropic is not None else ""
            usage_history = [AgentMessage("system", system), *history] if system else history
            input_tokens = count_tokens(json_text({"messages": _history_data(usage_history), "tools": active_tools}))

            async def emit_tools(
                group: PendingPublicTools, text: str, context_tokens: int | None, replay_text: str | None,
            ) -> list[FunctionCall]:
                prefix = "toolu_" if protocol == "anthropic" else "call_"
                calls = {}
                public_ids = {}
                for call in group.calls:
                    if call.id in group.client_arguments:
                        identifier = prefix + uuid.uuid4().hex
                        calls[identifier] = FunctionCall(
                            identifier, client_tool_name(turn.name_owners, call.name), group.client_arguments[call.id],
                        )
                        public_ids[identifier] = call.id
                dialog = turn.conversation_id
                assert dialog is not None
                history_context = history_turn is not None or (progress is not None and checkpoint.history is not None)
                visible_calls = list(calls.values())
                tracker = history_turn if history_turn is not None else anthropic
                visible_history = tracker.tool_context(text, visible_calls, replay_text) if tracker is not None else None
                saved = AgentCheckpoint(
                    public=PublicToolCheckpoint.capture(turn, group, public.sessions[dialog]),
                    model=model, context_digest=digest,
                    text_digest=text_digest(text) if protocol == "openai" else None,
                    tools=active_tools, choice=selected_choice,
                    origin=anthropic.origin if anthropic is not None else None,
                    anthropic=visible_history if not history_context else None,
                    history=visible_history if history_context else None,
                    context_tokens=context_tokens,
                    zcode=tool_origin,
                    response_history=responses.visible_history(text, visible_calls) if responses is not None else None,
                )
                group_id = uuid.uuid4().hex
                response = responses.finish(
                    step, group.parent, visible_calls, group_id, public.sessions[dialog].client_tool_names,
                ) if responses is not None else None
                origin = saved_origin
                if tool_origin is not None:
                    origin = ToolOrigin(zcode=tool_origin)
                elif progress is None:
                    client_scope = history_turn.client_session if history_turn is not None else None
                    if anthropic is not None and client_scope is not None and client_scope.family != "shared":
                        client_scope = None
                    origin = ToolOrigin.capture(client_scope, None, saved.origin)
                frozen = replay_capture.snapshot(
                    step, group.parent, calls=visible_calls, group=group_id,
                    deferred=progress is not None and checkpoint.public.contains_deferred(group),
                ) if replay_capture is not None else None
                await continuations.publish(StoredGroup(
                    group_id, protocol, dialog, public_ids, "waiting", saved, client_session=origin,
                ), progress, response=response, replay=frozen)
                if replay_capture is not None:
                    replay_capture.committed(frozen)
                trace_step("agent_tool_calls", count=len(calls))
                logger.info("Public tool calls request_id=%s count=%s", request_id(request), len(calls))
                return visible_calls

            async def complete_turn(
                parent: str | None, text: str, context_tokens: int | None, replay_text: str | None,
            ) -> None:
                response = responses.finish(
                    step, parent, [], None, public.sessions[step.conversation_id].client_tool_names,
                ) if responses is not None else None
                frozen = replay_capture.snapshot(step, parent) if replay_capture is not None else None
                persisted = {"response": response, "replay": frozen}
                if progress is not None:
                    tracker = history_turn if history_turn is not None else anthropic
                    reply = tracker.reply(parent, text, context_tokens, replay_text) if tracker is not None else None
                    if reply is not None and tool_origin is not None:
                        reply = replace(reply, zcode=tool_origin)
                    await progress.complete(reply, **persisted)
                elif history_turn is not None:
                    await history_turn.finish(continuations, parent, text, context_tokens, replay_text, **persisted)
                    if responses is not None and responses.transfer_id:
                        public.finish_response_transfer(responses.transfer_id)
                elif anthropic is not None and anthropic.dialog is not None:
                    reply = anthropic.reply(parent, text, context_tokens, replay_text)
                    await complete_state_change(continuations.store.finish_dialog(anthropic.dialog, reply, replay=frozen))
                elif frozen is not None:
                    await complete_state_change(continuations.store.save_turn_replay(frozen))
                if replay_capture is not None:
                    replay_capture.committed(frozen)

            async with AsyncExitStack() as upstream:
                if progress is not None:
                    continuation = followup_text is None and bool(turn.parser.text)
                    reasoning_continuation = followup_text is None and bool(turn.parser.reasoning)
                    stream = await upstream.enter_async_context(opener)
                    initial_input_tokens = checkpoint.context_tokens
                else:
                    continuation = reasoning_continuation = False
                    turn, stream = await upstream.enter_async_context(_open_user_turn(
                        request, continuations, history, tail_index, [] if selected_choice == "none" else active_tools,
                        conversation_id, parent_uuid, create_new, programming_language, anthropic,
                        len(normalized_history) + (len(anthropic.system) if anthropic is not None else 0),
                        history_turn, selected_choice, responses,
                    ))
                    initial_input_tokens = None
                    if anthropic is not None and anthropic.short_history is not None and anthropic.dialog is not None:
                        initial_input_tokens = anthropic.dialog.context_tokens
                    if (
                        history_turn is not None and history_turn.dialog is not None
                        and history_turn.decision in ("history_match", "history_recovery")
                    ):
                        initial_input_tokens = history_turn.dialog.context_tokens
                assert turn.conversation_id is not None
                prefix = "msg_" if protocol == "anthropic" else "chatcmpl-"
                tracker = history_turn if history_turn is not None else anthropic
                tracked = tracker is not None and tracker.generation is not None
                step = AgentStep(
                    responses.id if responses is not None else prefix + uuid.uuid4().hex,
                    model, turn.conversation_id, input_tokens, stream, emit_tools, max_tokens,
                    complete_turn=complete_turn if progress is not None or tracked or responses is not None or replay_capture is not None else None,
                    continuation=continuation,
                    anthropic=anthropic is not None, show_thinking=anthropic is not None and anthropic.show_thinking,
                    reasoning_continuation=reasoning_continuation, identifier=request_id(request), tracked=tracked,
                    initial_input_tokens=initial_input_tokens,
                    tool_name_owners=turn.name_owners,
                )
                yield step
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if progress is not None:
                try:
                    if not cancelled and (disconnect is None or not disconnect.disconnected):
                        await anyio.lowlevel.checkpoint_if_cancelled()
                        await progress.cleanup()
                except ApiError:
                    # The attempt stays durable for the next request if the history is unavailable.
                    pass
                finally:
                    public.release_tool_turn(turn)
