"""Anthropic Messages compatibility for the Public API of 1C Workmate."""

from __future__ import annotations

import json
import logging
from contextlib import AsyncExitStack, aclosing
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from .agent_api import (
    AgentMessage, AgentStep, FunctionCall, client_tool_result,
    api_error_status, api_retry_headers, get_client, invalid_request,
    json_text, open_agent_step, request_id, restored_step, text_reply_step, tool_definition, validate_tool_name, validate_tools,
)
from .agent_state import text_digest
from .agent_history import AgentHistoryTurn
from .agent_replay import start_turn_replay
from .agent_sessions import HARNESS_SESSION, header_value
from .agent_titles import native_title
from .anthropic_sessions import AnthropicTurn
from .zcode_sessions import zcode_routing
from .config import check_gateway_auth_headers, get_settings
from .http_responses import ClientDisconnectMonitor, UpstreamStreamingResponse
from .onec_models import ApiError
from .request_observation import record_failure
from .request_trace import offer_client_json
from .tool_result_metadata import ClientToolStatus, harness_tool_events, harness_tool_metadata

logger = logging.getLogger(__name__)
router = APIRouter()

# Fixed request templates from DeepSeek Harness Desktop 0.2.2-rc.5
# (dsh-compaction-basic and dsh-experimental-auto-review).
_HARNESS_COMPACTION_START = "You are now acting as a compaction engine for this AI coding assistant."
_HARNESS_COMPACTION_DIGEST = "3b7aa71f525b9a82afc2f1747c4434ceb7b3bc1fadf8b64c37c4e97db70d074b"
_HARNESS_REVIEW_DIGEST = "bb062ad262c8c9e6a393d7340b173cf85ceb60615f73362e80be595a6640cfa9"
_HARNESS_TITLE = "Create a concise title for an AI coding-assistant session from the supplied human messages."
_HARNESS_TITLE_CREATE = "Generate the session title from this JSON array of human messages:"
_HARNESS_TITLE_UPDATE = "Update the session title from this JSON object:"


class TextBlock(BaseModel):
    type: Literal["text"]
    text: str


class ToolUse(BaseModel):
    type: Literal["tool_use"]
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    input: dict[str, Any]


class ToolReference(BaseModel):
    type: Literal["tool_reference"]
    tool_name: str


ToolResultContent = Annotated[TextBlock | ToolReference, Field(discriminator="type")]


class ToolResultBlock(BaseModel):
    type: Literal["tool_result"]
    tool_use_id: str = Field(min_length=1)
    content: str | list[ToolResultContent] | None = None
    is_error: bool = False
    status: ClientToolStatus | None = None
    structured_content: dict[str, Any] | None = None
    details: dict[str, Any] | None = None


class ThinkingBlock(BaseModel):
    type: Literal["thinking"]
    thinking: str
    signature: str = ""


class RedactedThinkingBlock(BaseModel):
    type: Literal["redacted_thinking"]
    data: str


ContentBlock = Annotated[
    TextBlock | ToolUse | ToolResultBlock | ThinkingBlock | RedactedThinkingBlock,
    Field(discriminator="type"),
]


class Message(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str | list[ContentBlock]


class Tool(BaseModel):
    type: Literal["custom"] | None = None
    name: str
    description: str | None = None
    input_schema: dict[str, Any]
    strict: bool | None = None


class ToolChoice(BaseModel):
    type: Literal["auto", "none", "any", "tool"]
    disable_parallel_tool_use: bool = False


class MessagesRequest(BaseModel):
    model: str
    max_tokens: Annotated[int, Field(ge=0, strict=True)]
    messages: list[Message] = Field(min_length=1)
    system: str | list[TextBlock] | None = None
    stream: bool = False
    tools: list[Tool] | None = None
    tool_choice: ToolChoice | None = None
    thinking: Any = None
    dsh_session_log: Any = None
    output_config: Any = None
    output_format: Any = None


def _text(content: str | list[TextBlock] | None) -> str:
    if isinstance(content, list):
        return "\n".join(block.text for block in content)
    return content or ""


def _harness_purpose(body: MessagesRequest, system: str) -> Literal["compaction", "auxiliary"] | None:
    last = next((message for message in reversed(body.messages) if message.role != "system"), None)
    if last is None or last.role != "user":
        return None
    if isinstance(last.content, str):
        start = last.content.rfind(_HARNESS_COMPACTION_START)
        tail = last.content[start:] if start >= 0 and (start == 0 or last.content[start - 1] == "\n") else ""
    else:
        block = last.content[-1] if last.content else None
        tail = block.text if isinstance(block, TextBlock) else ""
    if tail.startswith(_HARNESS_COMPACTION_START) and text_digest(tail.replace("\r\n", "\n")) == _HARNESS_COMPACTION_DIGEST:
        return "compaction"

    # Read purpose from the actual Messages blocks before _messages joins text and results.
    title = system.startswith(_HARNESS_TITLE + "\n") and len(body.messages) == 1
    review = system.startswith("REVIEW_POLICY\n") and text_digest(system) == _HARNESS_REVIEW_DIGEST
    if not (title or review):
        return None
    parts = []
    for message in body.messages:
        if message.role != "user":
            return None
        if isinstance(message.content, str):
            parts.append(message.content)
        elif all(isinstance(block, TextBlock) for block in message.content):
            parts.extend(block.text for block in message.content)
        else:
            return None
    heading, sep, payload = "\n".join(parts).partition("\n")
    if not sep:
        return None
    try:
        if title and heading == _HARNESS_TITLE_CREATE and isinstance(json.loads(payload), list):
            return "auxiliary"
        if title and heading == _HARNESS_TITLE_UPDATE:
            data = json.loads(payload)
            if isinstance(data, dict) and isinstance(data.get("currentTitle"), str) and isinstance(data.get("messages"), list):
                return "auxiliary"
        if review and heading == "ENVIRONMENT":
            # Harness uses pretty-printed JSON for each environment and history block.
            decoder = json.JSONDecoder()
            payload = payload.strip()
            environment, offset = decoder.raw_decode(payload)
            records = 0
            while offset < len(payload):
                if not payload[offset].isspace():
                    return None
                while offset < len(payload) and payload[offset].isspace():
                    offset += 1
                entry, offset = decoder.raw_decode(payload, offset)
                if not isinstance(entry, dict):
                    return None
                records += 1
            if records and isinstance(environment, dict) and isinstance(environment.get("cwd"), str):
                return "auxiliary"
    except (ValueError, RecursionError):
        pass
    return None


def _result_text(content: str | list[ToolResultContent] | None) -> str:
    if not isinstance(content, list):
        return content or ""
    if all(isinstance(block, TextBlock) for block in content):
        return "\n".join(block.text for block in content if isinstance(block, TextBlock))
    for block in content:
        if isinstance(block, ToolReference):
            validate_tool_name(block.tool_name, "messages")
    return json_text([block.model_dump() for block in content])


def _messages(body: MessagesRequest, harness_session: str | None = None) -> list[AgentMessage]:
    messages = []
    events = harness_tool_events(body.dsh_session_log, harness_session)
    for message in body.messages:
        if isinstance(message.content, str):
            messages.append(AgentMessage(message.role, message.content))
            continue
        text = []
        calls = []
        results = []
        for block in message.content:
            if isinstance(block, TextBlock):
                text.append(block.text)
            elif isinstance(block, (ThinkingBlock, RedactedThinkingBlock)) and message.role == "assistant":
                continue
            elif isinstance(block, ToolUse) and message.role == "assistant":
                try:
                    json_text(block.input)
                except ValueError:
                    raise invalid_request("Аргументы вызова должны содержать допустимый JSON.", "messages") from None
                calls.append(FunctionCall(block.id, block.name, block.input))
            elif isinstance(block, ToolResultBlock) and message.role == "user" and not text:
                attributes = harness_tool_metadata(events.get(block.tool_use_id))
                event_error = attributes.pop("is_error", None)
                if "is_error" in block.model_fields_set:
                    supplemental = attributes.get("status")
                    if (block.is_error and supplemental in ("ok", "ignored")) or (
                        not block.is_error and supplemental in ("error", "timeout")
                    ):
                        attributes.pop("status")
                if event_error is not None and "is_error" not in block.model_fields_set and "status" not in attributes:
                    attributes["status"] = "error" if event_error else "ok"
                attributes.update(block.model_dump(
                    include={"status", "structured_content", "details"},
                    exclude_unset=True, exclude_none=True,
                ))
                attributes["is_error"] = block.is_error
                results.append(client_tool_result(
                    block.tool_use_id, _result_text(block.content), attributes, "messages",
                ))
            else:
                raise invalid_request("Проверьте роли и расположение блоков tool_use и tool_result.", "messages")
        if results and messages and messages[-1].role == "tool" and messages[-1].text:
            raise invalid_request("Текст пользователя должен следовать за всеми результатами вызовов.", "messages")
        messages.append(AgentMessage(
            "tool" if results else message.role, "\n".join(text), tuple(calls), tuple(results),
        ))
    return messages


def _error_payload(error: ApiError, identifier: str) -> dict[str, Any]:
    category = {
        400: "invalid_request_error", 401: "authentication_error", 402: "billing_error",
        403: "permission_error", 404: "not_found_error", 409: "conflict_error",
        413: "request_too_large", 429: "rate_limit_error", 504: "timeout_error", 529: "overloaded_error",
    }.get(api_error_status(error), "api_error")
    return {"type": "error", "error": {"type": category, "message": error.message}, "request_id": identifier}


def anthropic_error(error: ApiError, identifier: str) -> JSONResponse:
    return JSONResponse(
        _error_payload(error, identifier), status_code=api_error_status(error),
        headers={"request-id": identifier, **api_retry_headers(error)},
    )


def _message(step: AgentStep, content: list[dict[str, Any]], *, streaming_start: bool = False) -> dict[str, Any]:
    reason = {"stop": "end_turn", "tools": "tool_use", "max_tokens": "max_tokens"}
    if streaming_start:
        initial = step.initial_input_tokens
        usage = {"input_tokens": step.input_tokens if initial is None else initial, "output_tokens": 0}
    else:
        measured = step.usage()
        usage = {"input_tokens": measured["prompt_tokens"], "output_tokens": measured["completion_tokens"]}
        if "cached_tokens" in measured:
            usage["cache_read_input_tokens"] = measured["cached_tokens"]
            usage["input_tokens"] -= measured["cached_tokens"]
    return {
        "id": step.id, "type": "message", "role": "assistant", "model": step.model, "content": content,
        "stop_reason": None if streaming_start else reason[step.finish_reason], "stop_sequence": None,
        "usage": usage,
    }


def _call(call: FunctionCall) -> dict[str, Any]:
    return {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}


def _text_block(kind: str, content: str) -> dict[str, Any]:
    if kind == "thinking":
        return {"type": kind, "thinking": content, "signature": ""}
    return {"type": kind, "text": content}


def _event(event: str, **fields) -> bytes:
    data = json.dumps({"type": event, **fields}, ensure_ascii=False)
    return f"event: {event}\ndata: {data}\n\n".encode("utf-8")


def _log_external_limit(error: ApiError, identifier: str, turn: AnthropicTurn | None) -> None:
    if error.data.get("upstream_status") == 413:
        request_class = turn.origin.request_class if turn else None
        logger.info("Anthropic input limit request_id=%s source=upstream request_class=%s status=413",
                    identifier, request_class or "unknown")


async def _stream(step: AgentStep, identifier: str, turn: AnthropicTurn):
    try:
        yield _event("message_start", message=_message(step, [], streaming_start=True))
        current = None
        async with aclosing(step.block_chunks()) as chunks:
            async for index, kind, text in chunks:
                if index != current:
                    if current is not None:
                        yield _event("content_block_stop", index=current)
                    yield _event("content_block_start", index=index, content_block=_text_block(kind, ""))
                    current = index
                yield _event("content_block_delta", index=index, delta={"type": f"{kind}_delta", kind: text})
        if current is not None:
            yield _event("content_block_stop", index=current)
        for index, call in enumerate(step.calls, start=len(step.blocks)):
            yield _event("content_block_start", index=index, content_block={**_call(call), "input": {}})
            yield _event("content_block_delta", index=index, delta={
                "type": "input_json_delta", "partial_json": json_text(call.arguments),
            })
            yield _event("content_block_stop", index=index)
        final = _message(step, [])
        yield _event("message_delta", delta={"stop_reason": final["stop_reason"], "stop_sequence": None},
                     usage=final["usage"])
        yield _event("message_stop")
    except ApiError as error:
        record_failure()
        _log_external_limit(error, identifier, turn)
        yield _event("error", error=_error_payload(error, identifier)["error"], request_id=identifier)
    except Exception as error:
        record_failure()
        logger.error("Anthropic stream failed: %s", type(error).__name__)
        yield _event("error", error={"type": "api_error", "message": "Internal server error"}, request_id=identifier)


@router.post("/v1/messages")
async def messages(request: Request, body: MessagesRequest):
    settings = get_settings()
    identifier = request_id(request)
    if not check_gateway_auth_headers(request.headers.get("authorization"), request.headers.get("x-api-key"), settings):
        return anthropic_error(ApiError("Invalid or missing API key", 401), identifier)
    offer_client_json(getattr(request, "_json", None))
    resources = AsyncExitStack()
    disconnect = ClientDisconnectMonitor()
    turn = None
    try:
        version = request.headers.get("anthropic-version")
        if version not in ("2023-06-01", "2026-10-21"):
            raise invalid_request("Укажите anthropic-version 2023-06-01 или 2026-10-21.", "anthropic-version")
        if body.max_tokens == 0:
            raise invalid_request("Режим заполнения кеша max_tokens=0 не поддерживается.", "max_tokens")
        tools = None
        if body.tools is not None:
            tools = []
            for tool in body.tools:
                if tool.strict:
                    raise invalid_request("Public API не поддерживает strict для функций.", "tools")
                tools.append(tool_definition(tool.name, tool.description, tool.input_schema))
        choice = body.tool_choice
        validate_tools(tools, choice.type if choice else None, bool(choice and choice.disable_parallel_tool_use))

        client = get_client(request)
        if client.public is None:
            return anthropic_error(ApiError("Маршрут доступен только в Public.", 404), identifier)
        thinking = body.thinking if isinstance(body.thinking, dict) else {}
        show_thinking = thinking.get("type") != "disabled" and thinking.get("display") not in ("omitted", "updates")
        system = _text(body.system)
        zcode = zcode_routing(request.headers)
        turn = AnthropicTurn(
            request.headers, system, "system" in body.model_fields_set, show_thinking=show_thinking,
            harness_purpose=_harness_purpose(body, system),
        )
        async with disconnect.prepare(request.receive, resources, stream=body.stream):
            messages = _messages(body, header_value(request.headers, HARNESS_SESSION))
            formatted = body.output_config.get("format") if isinstance(body.output_config, dict) else body.output_format
            title = await native_title(request, messages, system, tools=bool(tools), output_format=formatted)
            model = body.model or settings.PUBLIC_MODEL_ID
            if title is None:
                replay = start_turn_replay(request, "anthropic", body)
                if replay is not None:
                    replay.note_results(messages)
                try:
                    explicit = turn.explicit_dialog() if not turn.create_new and not turn.side_request else None
                    saved = await replay.recover_current(explicit) if replay is not None else None
                    if saved is not None:
                        step = restored_step("anthropic", saved)
                    else:
                        step = await resources.enter_async_context(open_agent_step(
                            request, client, protocol="anthropic", model=model, messages=messages, tools=tools,
                            choice=choice.type if choice else None, max_tokens=body.max_tokens,
                            anthropic=turn, disconnect=disconnect, zcode=zcode,
                            history_turn=AgentHistoryTurn("anthropic", system=system, zcode=zcode) if zcode is not None else None,
                        ))
                except ApiError as error:
                    saved = await replay.recover(error) if replay is not None else None
                    if saved is None:
                        raise
                    step = restored_step("anthropic", saved)
            else:
                step = text_reply_step(
                    "anthropic", model, *title, system + "\n".join(message.text for message in messages),
                    max_tokens=body.max_tokens,
                )
            if not body.stream:
                await step.collect()
        if disconnect.disconnected:
            return Response(status_code=204)
        headers = {"request-id": identifier}
        if step.tracked or zcode is not None:
            headers["X-1C-Conversation-Id"] = f"public:{step.conversation_id}"
        if body.stream:
            source = await resources.enter_async_context(aclosing(_stream(step, identifier, turn)))
            return UpstreamStreamingResponse(
                source, resources=resources, disconnect=disconnect, media_type="text/event-stream",
                headers={**headers, "Cache-Control": "no-cache"},
            )
        content = [_text_block(kind, text) for kind, text in step.blocks]
        content.extend(_call(call) for call in step.calls)
        return JSONResponse(_message(step, content), headers=headers)
    except ApiError as error:
        _log_external_limit(error, identifier, turn)
        return anthropic_error(error, identifier)
    except Exception as error:
        logger.error("Anthropic request failed: %s", type(error).__name__)
        return anthropic_error(ApiError("Internal server error", 500), identifier)
    finally:
        await resources.aclose()
