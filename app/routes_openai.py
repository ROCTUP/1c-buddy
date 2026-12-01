import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Optional, Dict, Any
from contextlib import AsyncExitStack, aclosing, nullcontext

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .agent_api import (
    AgentMessage, AgentStep, FunctionCall, client_tool_result,
    _instruction, api_error_status, api_retry_headers, get_client, invalid_request, normalize_history,
    json_text, open_agent_step, request_id, restored_step, text_reply_step, tool_definition, validate_tools,
)
from .agent_history import AgentHistoryTurn
from .agent_replay import start_turn_replay
from .agent_sessions import client_session, separate_client_history
from .agent_titles import native_title
from .config import check_gateway_auth_headers, get_settings
from .http_responses import ClientDisconnectMonitor, UpstreamStreamingResponse, close_stream_resources
from .openai_models import (
    ModelList,
    ModelData,
    ChatCompletionsRequest,
    ChatCompletion,
    ChatChoice,
    ChatMessageResponse,
    Usage,
    ContentPart,
)
from .streaming import (
    sanitize_text,
    openai_stream_from_upstream,
    format_openai_tool_call_annotation,
    format_openai_tool_result_annotation,
    format_openai_tool_followup_annotation,
    _chunk_payload,
    _sse_encode,
    _sse_done,
)
from .onec_client import OneCApiClient
from .errors import error_response, map_api_error, map_generic_error
from .onec_models import ApiError
from .request_observation import canonical_uuid, record_failure
from .request_trace import offer_client_json, trace_step
from .text_utils import prepare_message_for_upstream
from .token_counter import count_tokens
from .token_usage import openai_usage
from .zcode_sessions import zcode_routing

import logging

logger = logging.getLogger(__name__)

router = APIRouter()
public_router = APIRouter()


def _auth_guard(req: Request, *, api_key: Optional[str] = None) -> Optional[JSONResponse]:
    if not check_gateway_auth_headers(req.headers.get("authorization"), api_key, get_settings()):
        return error_response("Invalid or missing API key", "authentication_error", 401)
    return None


@router.get("/v1/models", response_model=ModelList)
async def list_models(request: Request):
    if (resp := _auth_guard(request, api_key=request.headers.get("x-api-key"))) is not None:
        return resp

    settings = get_settings()
    created = int(time.time())
    return ModelList(
        object="list",
        data=[ModelData(id=settings.PUBLIC_MODEL_ID, created=created)],
    )


def _content_to_text(content: Any) -> str:
    # Convert OpenAI content (string or array-of-parts) into plain text
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, ContentPart):
                if item.text is not None:
                    parts.append(item.text)
            elif isinstance(item, dict):
                # OpenAI content part: prefer 'text'
                t = item.get("text")
                if isinstance(t, str):
                    parts.append(t)
            else:
                parts.append(str(item))
        return "\n".join([p for p in parts if p])
    # Fallback for unexpected types
    return str(content)


def _extract_instruction(
    body: ChatCompletionsRequest,
    *,
    use_session_history: bool,
) -> Optional[str]:
    system_parts = [_content_to_text(m.content) for m in body.messages if m.role == "system"]
    user_msgs = [_content_to_text(m.content) for m in body.messages if m.role == "user"]

    if not user_msgs:
        return None

    if not use_session_history:
        transcript_lines: list[str] = []
        for message in body.messages:
            text = (_content_to_text(message.content) or "").strip()
            if not text:
                continue
            role_label = {
                "system": "System",
                "user": "User",
                "assistant": "Assistant",
            }.get(message.role, message.role.title())
            transcript_lines.append(f"{role_label}:\n{text}")

        if not transcript_lines:
            return None

        return (
            "Use the full conversation context below and answer the last user message.\n\n"
            + "\n\n".join(transcript_lines)
        )

    user_last = (user_msgs[-1] or "").strip()
    preface = "\n\n".join([p for p in system_parts if (p or "").strip()]).strip()

    if preface:
        return f"{preface}\n\n{user_last}"
    return user_last


def _extract_metadata(body: ChatCompletionsRequest, request: Request) -> Dict[str, Any]:
    meta = body.metadata or {}
    headers = request.headers

    conv_id = headers.get("x-1c-conversation-id") or meta.get("conversation_id")
    create_new_header = headers.get("x-1c-create-new-session", "")
    create_new = meta.get("create_new_session")
    # Interpret header truthy strings
    if isinstance(create_new_header, str) and create_new_header:
        create_new = create_new or create_new_header.strip().lower() in ("1", "true", "yes", "y")

    programming_language = meta.get("programming_language")

    return {
        "conversation_id": conv_id,
        "create_new_session": bool(create_new),
        "programming_language": programming_language if programming_language else None,
        "parent_uuid": meta.get("parent_uuid"),
    }

async def _collect_openai_response_text(
    upstream: AsyncIterator[dict[str, Any]], *, authoritative: bool,
) -> tuple[str, str | None, dict[str, int]]:
    blocks: list[str] = []
    final_text = ""
    parent = None
    usage = {}

    async for update in upstream:
        if "tool_call" in update:
            blocks.append(format_openai_tool_call_annotation(update["tool_call"]).strip())
            continue
        if "tool_result" in update:
            blocks.append(format_openai_tool_result_annotation(update["tool_result"]).strip())
            continue
        if "tool_followup" in update:
            annotation = format_openai_tool_followup_annotation(update["tool_followup"]).strip()
            if annotation:
                blocks.append(annotation)
            continue
        if update.get("finished"):
            usage = update.get("usage", {})

        if authoritative:
            if update.get("finished"):
                parent = update.get("message_id")
            text = update.get("committed_text", "").strip()
            if text:
                blocks.append(text)
            continue
        text = (update.get("text") or "").strip()
        if text:
            final_text = text

    if final_text:
        blocks.append(final_text)

    return sanitize_text("\n\n".join(part for part in blocks if part).strip()), parent, usage


def _agent_messages(body: ChatCompletionsRequest) -> list[AgentMessage]:
    messages = []
    for message in body.messages:
        if isinstance(message.content, list):
            parts = []
            for part in message.content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, ContentPart) and part.type in (None, "text") and part.text is not None:
                    parts.append(part.text)
                else:
                    raise invalid_request("Поддерживаются только текстовые части сообщений.", "messages")
            text = "\n".join(parts)
        else:
            text = message.content or ""
        if message.role == "tool":
            if (
                not message.tool_call_id or message.tool_calls
                or (message.content is None and message.status not in ("ignored", "rejected"))
            ):
                raise invalid_request("Результат инструмента требует tool_call_id и текст.", "messages")
            result = client_tool_result(message.tool_call_id, text, message.model_dump(include={
                "status", "is_error", "structured_content", "details",
            }), "messages")
            messages.append(AgentMessage("tool", results=(result,)))
            continue
        if message.tool_call_id or (message.tool_calls and message.role != "assistant"):
            raise invalid_request("Неверная роль для полей вызова инструмента.", "messages")
        calls = []
        for call in message.tool_calls:
            try:
                arguments = json.loads(call.function.arguments)
                json_text(arguments)
            except (TypeError, ValueError):
                raise invalid_request("Аргументы вызова должны содержать допустимый JSON.", "messages") from None
            if not call.id or not isinstance(arguments, dict):
                raise invalid_request("Для вызова нужны ID и JSON-объект аргументов.", "messages")
            calls.append(FunctionCall(call.id, call.function.name, arguments))
        if message.content is None and not calls:
            raise invalid_request("Сообщение требует текст или вызовы ассистента.", "messages")
        messages.append(AgentMessage(message.role, text, tuple(calls)))
    return messages


def _openai_call(call: FunctionCall) -> dict[str, Any]:
    return {"id": call.id, "type": "function", "function": {
        "name": call.name, "arguments": json_text(call.arguments),
    }}


def _agent_usage(step: AgentStep) -> dict[str, Any]:
    return openai_usage(step.upstream_usage, step.input_tokens, step.output_tokens)


def _agent_error_payload(error: ApiError) -> dict[str, Any]:
    code = error.data.get("upstream_error_type", "upstream_error")
    category = "invalid_request_error" if api_error_status(error) == 400 else code
    return {"error": {"message": error.message, "type": category, "code": code, "param": error.data.get("param")}}


def openai_agent_error(error: ApiError) -> JSONResponse:
    return JSONResponse(_agent_error_payload(error), status_code=api_error_status(error), headers=api_retry_headers(error))


class CompactRequest(BaseModel):
    instruction: str | None = None


@public_router.post("/v1/conversations/{identifier}/compact")
async def compact_conversation(request: Request, identifier: str, body: CompactRequest | None = None):
    if (rejected := _auth_guard(request, api_key=request.headers.get("x-api-key"))) is not None:
        return rejected
    offer_client_json(getattr(request, "_json", None))
    try:
        uuid = canonical_uuid(identifier)
        if uuid is None:
            raise invalid_request("Некорректный UUID беседы.", "identifier")
        public = get_client(request).public
        if public is None:
            raise ApiError("Маршрут доступен только в Public.", 404)
        return await public.compact(uuid, body.instruction if body else None)
    except ApiError as error:
        return openai_agent_error(error)


async def _agent_openai_stream(step: AgentStep, include_usage: bool):
    created = int(time.time())

    def chunk(**values):
        payload = _chunk_payload(step.id, step.model, created, **values)
        if include_usage:
            payload["usage"] = None
        return _sse_encode(payload)

    try:
        yield chunk(delta_role="assistant")
        async with aclosing(step.block_chunks()) as blocks:
            async for _, kind, part in blocks:
                yield chunk(**({"delta_reasoning": part} if kind == "thinking" else {"delta_content": part}))
        if step.calls:
            yield chunk(delta_tool_calls=[
                {"index": index, **_openai_call(call)} for index, call in enumerate(step.calls)
            ])
        yield chunk(finish_reason="tool_calls" if step.calls else "stop")
        if include_usage:
            usage_chunk = _chunk_payload(step.id, step.model, created)
            yield _sse_encode({**usage_chunk, "choices": [], "usage": _agent_usage(step)})
    except ApiError as error:
        record_failure()
        yield _sse_encode(_agent_error_payload(error))
    except Exception as error:
        record_failure()
        logger.error("OpenAI stream failed: %s", type(error).__name__)
        yield _sse_encode({"error": {"message": "Internal server error", "type": "internal_error"}})
    yield _sse_done()


async def _agent_openai_response(
    step: AgentStep, body: ChatCompletionsRequest, resources: AsyncExitStack, disconnect=None,
):
    headers = {"X-1C-Conversation-Id": f"public:{step.conversation_id}"}
    if body.stream:
        include_usage = body.stream_options.include_usage if body.stream_options else False
        stream = await resources.enter_async_context(aclosing(_agent_openai_stream(step, include_usage)))
        return UpstreamStreamingResponse(
            stream, resources=resources, disconnect=disconnect, media_type="text/event-stream",
            headers={**headers, "Cache-Control": "no-cache"},
        )
    message = {"role": "assistant", "content": step.text if step.text or not step.calls else None}
    if step.calls:
        message["tool_calls"] = [_openai_call(call) for call in step.calls]
    return JSONResponse({
        "id": step.id, "object": "chat.completion", "created": int(time.time()), "model": step.model,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if step.calls else "stop"}],
        "usage": _agent_usage(step),
    }, headers=headers)


async def _agent_completions(
    request: Request, body: ChatCompletionsRequest, client: OneCApiClient, *, routing: AgentHistoryTurn, **session,
):
    resources = AsyncExitStack()
    disconnect = ClientDisconnectMonitor()
    try:
        tools = None
        if body.tools is not None:
            tools = []
            for tool in body.tools:
                function = tool.function
                if function.strict:
                    raise invalid_request("Public API не поддерживает strict для функций.", "tools")
                tools.append(tool_definition(function.name, function.description, function.parameters))
        choice = "forced" if isinstance(body.tool_choice, dict) else body.tool_choice
        validate_tools(tools, choice, body.parallel_tool_calls is False)
        messages = _agent_messages(body)
        replay = start_turn_replay(request, "openai", body)
        if replay is not None:
            replay.note_results(messages)
        async with disconnect.prepare(request.receive, resources, stream=body.stream):
            try:
                explicit = session.get("conversation_id") if not session.get("create_new") else None
                saved = await replay.recover_current(
                    explicit, requested_parent=session.get("parent_uuid"),
                ) if replay is not None else None
                if saved is not None:
                    step = restored_step("openai", saved)
                else:
                    step = await resources.enter_async_context(open_agent_step(
                        request, client, protocol="openai", messages=messages, tools=tools, choice=choice,
                        disconnect=disconnect, history_turn=routing, zcode=routing.zcode, **session,
                    ))
            except ApiError as error:
                saved = await replay.recover(error) if replay is not None else None
                if saved is None:
                    raise
                step = restored_step("openai", saved)
            if not body.stream:
                await step.collect()
        if disconnect.disconnected:
            return Response(status_code=204)
        return await _agent_openai_response(step, body, resources, disconnect)
    except ApiError as error:
        return openai_agent_error(error)
    except Exception as error:
        logger.error("OpenAI completion failed: %s", type(error).__name__)
        return error_response("Internal server error", "internal_error", 500)
    finally:
        await resources.aclose()


@router.post("/v1/chat/completions")
async def chat_completions(request: Request, body: ChatCompletionsRequest, response: Response):
    if (resp := _auth_guard(request)) is not None:
        return resp
    # FastAPI filled this cache while parsing the existing body parameter.
    offer_client_json(getattr(request, "_json", None))

    settings = get_settings()
    client = get_client(request)
    model_id = body.model or settings.PUBLIC_MODEL_ID

    meta = _extract_metadata(body, request)
    conversation_id: Optional[str] = meta["conversation_id"]
    create_new_session: bool = meta["create_new_session"]
    programming_language: Optional[str] = meta["programming_language"]
    public = client.public
    zcode = zcode_routing(request.headers) if public is not None else None
    parent_uuid = None
    if conversation_id and not create_new_session:
        if not isinstance(conversation_id, str):
            return error_response("Неверный идентификатор диалога.", "invalid_request_error", 400)
        has_public_prefix = conversation_id.startswith("public:")
        if has_public_prefix != (public is not None):
            return error_response(
                "Режим диалога изменился. Начните новый диалог.",
                "api_mode_mismatch", 409, "api_mode_mismatch",
            )
        if has_public_prefix:
            conversation_id = conversation_id.removeprefix("public:")
            if not conversation_id or conversation_id in (".", ".."):
                return error_response("Неверный идентификатор диалога.", "invalid_request_error", 400)
            parent_uuid = meta["parent_uuid"]
            if parent_uuid is not None and (not isinstance(parent_uuid, str) or not parent_uuid.strip()):
                return error_response("Неверный UUID родителя.", "invalid_request_error", 400)
    use_session_history = bool(conversation_id) and not create_new_session
    routing = None
    if public is not None:
        isolated = zcode is None and separate_client_history(request.headers)
        automatic = zcode is None and not (isolated or use_session_history or create_new_session)
        routing = AgentHistoryTurn(
            "openai", zcode=zcode, isolated=isolated,
            client_session=client_session(request.headers) if automatic else None,
        )

    has_tool_history = any(m.role == "tool" or m.tool_calls or m.tool_call_id for m in body.messages)
    native = has_tool_history or bool(body.tools) or body.tool_choice not in (None, "auto", "none")
    if public is not None and not native and not create_new_session and not conversation_id:
        headers = request.headers
        if any(name in headers for name in ("x-deepseek-harness-session-id", "x-zcode-query-source", "x-session-id")):
            try:
                title_input = _agent_messages(body)
            except ApiError:
                title_input = []
            try:
                title = await native_title(
                    request, title_input, "", tools=False, output_format=body.response_format,
                )
                if title is not None:
                    step = text_reply_step(
                        "openai", model_id, *title, _extract_instruction(body, use_session_history=False),
                    )
                    if not body.stream:
                        await step.collect()
                    async with AsyncExitStack() as title_resources:
                        return await _agent_openai_response(step, body, title_resources)
            except ApiError as error:
                return openai_agent_error(error)
    if native and routing is not None:
        return await _agent_completions(
            request, body, client, model=model_id, conversation_id=conversation_id, parent_uuid=parent_uuid,
            create_new=create_new_session, programming_language=programming_language, routing=routing,
        )
    if native and (has_tool_history or body.tool_choice != "none"):
        return openai_agent_error(invalid_request("Вызовы инструментов доступны только в режиме public.", "tools"))
    if any(message.content is None for message in body.messages):
        return openai_agent_error(invalid_request("Сообщение требует текст.", "messages"))

    def render(short: list[AgentMessage] | None) -> tuple[str, bool]:
        if short is None:
            instruction = _extract_instruction(body, use_session_history=use_session_history)
        else:
            instruction = _instruction(short, 0, use_session=True, ordered=True).text
        if not instruction:
            raise ApiError("messages must include at least one user message", 400)
        prepared, truncated = prepare_message_for_upstream(instruction, settings)
        if truncated:
            logger.warning("OpenAI API message truncated from %s to %s characters", len(instruction), len(prepared))
        return prepared, truncated

    resources = AsyncExitStack()
    disconnect = ClientDisconnectMonitor() if public is not None else None
    prepare = disconnect.prepare(request.receive, resources, stream=body.stream) if disconnect else nullcontext()
    replay = start_turn_replay(request, "openai", body) if public is not None else None
    identifier = f"chatcmpl-{uuid.uuid4().hex}"
    state = getattr(request.app.state, "agent_continuations", None)
    persist_turn = public is not None and state is not None and state.public is public

    async def complete_text(parent: str | None, blocks: list[tuple[str, str]], measured: dict[str, int]) -> None:
        final_text = "".join(text for kind, text in blocks if kind == "text")
        frozen = None
        if replay is not None:
            step = text_reply_step("openai", model_id, conversation_id, "", instruction, identifier=identifier)
            step.blocks = blocks
            step.text = final_text
            step._block_tokens = count_tokens(final_text) + count_tokens("".join(
                text for kind, text in blocks if kind == "thinking"
            ))
            step.upstream_usage = measured
            frozen = replay.snapshot(step, parent)
        if persist_turn:
            await routing.finish(state, parent, final_text, replay=frozen)
        if replay is not None:
            replay.committed(frozen)

    try:
        include_usage = bool(body.stream_options and body.stream_options.include_usage)
        async with prepare:
            if replay is not None and use_session_history:
                saved = await replay.recover_current(conversation_id, requested_parent=parent_uuid)
                if saved is not None:
                    return await _agent_openai_response(restored_step("openai", saved), body, resources, disconnect)
            if persist_turn:
                assert routing is not None
                try:
                    history, tail = normalize_history(_agent_messages(body))
                    for message in history:
                        message.text.encode()
                    if not history[tail].text.strip():
                        history = None
                except (ValueError, ApiError):
                    # The text endpoint also accepts inputs that have no resumable user turn.
                    history = None
                await state.prune()
                conversation_id, upstream = await resources.enter_async_context(routing.open(
                    state, history, render, conversation_id=conversation_id, parent_uuid=parent_uuid,
                    create_new=create_new_session, programming_language=programming_language,
                    choice=body.tool_choice or "auto",
                    replay=replay,
                ))
                instruction = routing.sent_text
                trace_step("routing", decision=routing.decision, sent_chars=routing.sent_chars)
                logger.debug(
                    "Public routing request_id=%s protocol=openai decision=%s sent_chars=%s",
                    request_id(request), routing.decision, routing.sent_chars,
                )
            else:
                instruction, _ = render(None)
                if create_new_session or not conversation_id:
                    conversation_id = await client.get_or_create_session(
                        create_new=True, programming_language=programming_language,
                    )
                if public is not None:
                    upstream = await resources.enter_async_context(
                        public.open_turn(conversation_id, instruction, parent_uuid)
                    )
                else:
                    upstream = await resources.enter_async_context(
                        aclosing(client.iter_message_stream(conversation_id, instruction))
                    )
            if not body.stream:
                final_text, parent, measured = await _collect_openai_response_text(
                    upstream, authoritative=public is not None,
                )
                await complete_text(parent, [("text", final_text)] if final_text else [], measured)
        if disconnect is not None and disconnect.disconnected:
            return Response(status_code=204)

        response_id = f"public:{conversation_id}" if public is not None else conversation_id
        if body.stream:
            async def gen():
                try:
                    chunks = openai_stream_from_upstream(
                        model=model_id,
                        upstream=upstream,
                        request_id=identifier,
                        authoritative=public is not None,
                        complete=complete_text if persist_turn else None,
                        final_usage=(lambda measured, text, reasoning: openai_usage(
                            measured, count_tokens(instruction), count_tokens(text) + count_tokens(reasoning),
                        )) if include_usage else None,
                    )
                    async with aclosing(chunks):
                        async for chunk in chunks:
                            yield chunk
                except ApiError as e:
                    record_failure()
                    if public is not None:
                        category = e.data.get("upstream_error_type", "upstream_error")
                        payload = {"error": {"message": e.message, "type": category, "code": category}}
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                    yield b"data: [DONE]\n\n"
                except Exception:
                    record_failure()
                    if public is not None:
                        yield b'data: {"error":{"message":"Internal server error","type":"internal_error"}}\n\n'
                    yield b"data: [DONE]\n\n"

            headers = {
                "X-1C-Conversation-Id": response_id,
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            }
            stream = await resources.enter_async_context(aclosing(gen()))
            return UpstreamStreamingResponse(
                stream, resources=resources, disconnect=disconnect,
                media_type="text/event-stream; charset=utf-8", headers=headers,
            )
        created = int(time.time())

        completion = ChatCompletion(
            id=identifier,
            created=created,
            model=model_id,
            choices=[
                ChatChoice(
                    index=0,
                    message=ChatMessageResponse(content=final_text),
                    finish_reason="stop",
                )
            ],
            usage=Usage(**openai_usage(measured, count_tokens(instruction), count_tokens(final_text))),
        )

        response.headers["X-1C-Conversation-Id"] = response_id
        return completion

    except ApiError as e:
        try:
            saved = await replay.recover(e) if replay is not None else None
        except ApiError as recovery_error:
            e, saved = recovery_error, None
        if saved is not None:
            async with AsyncExitStack() as replay_resources:
                return await _agent_openai_response(restored_step("openai", saved), body, replay_resources, disconnect)
        if e.data.get("upstream_error_type") in {"conversation_deletion_unavailable", "tool_reconciliation_unavailable"}:
            return openai_agent_error(e)
        mapped = map_api_error(e)
        mapped.headers.update(api_retry_headers(e))
        return mapped
    except Exception as e:
        return map_generic_error(e)
    finally:
        if disconnect is None:
            await close_stream_resources(resources)
        else:
            await resources.aclose()
