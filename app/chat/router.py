from __future__ import annotations

import os
import hmac
import json
import logging
import re
from contextlib import AsyncExitStack, aclosing, nullcontext
from html import escape
from pathlib import Path
from typing import Optional, AsyncGenerator, Dict, Any

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from .. import __version__
from ..onec_client import OneCApiClient
from ..streaming import sanitize_text
from ..onec_models import ApiError
from ..token_counter import count_tokens
from ..config import OneCApiMode, Settings, get_settings
from ..text_utils import prepare_message_for_upstream
from ..errors import map_api_error, map_generic_error
from ..http_responses import ClientDisconnectMonitor, UpstreamStreamingResponse
from ..browser_access import PRIVATE_HEADERS
from ..conversation_actions import chat_deletion_key, delete_conversation, require_same_origin_json
from ..request_observation import canonical_uuid, record_failure
from ..request_trace import offer_client_json
from .mcp import (
    ActiveMcpMapping,
    ChatMcpConfig,
    ChatMcpServerConfig,
    McpListToolsRequest,
    McpPresetOverride,
    offer_mcp_client_json,
    prepare_public_tools,
    preset_descriptors,
    public_catalog,
)
from ..chat_custom_tools import (
    MCP_FIND_MAPPING_TOOL_NAME,
    MCP_MAPPING_TOOL_NAME,
    McpRequestError,
    McpToolSnapshot,
    build_instruction_carrier_tool,
    build_upstream_mcp_tool,
    list_mcp_tools,
    redact_mcp_secret,
    safe_mcp_tool,
    sanitize_schema,
    short_tool_description,
)

logger = logging.getLogger(__name__)
MCP_SERVER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")

router = APIRouter()

# Paths to static assets
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
INDEX_HTML = os.path.join(STATIC_DIR, "index.html")


def _get_client(req: Request) -> OneCApiClient:
    client = getattr(req.app.state, "onec_client", None)
    if client is None:
        client = OneCApiClient()
        req.app.state.onec_client = client
    return client


@router.get("/chat")
@router.get("/chat/", include_in_schema=False)
def chat_page(request: Request):
    root = request.scope.get("root_path", "").rstrip("/")
    if request.url.path.endswith("/"):
        return RedirectResponse(root + "/chat", status_code=307)
    if root:
        page = Path(INDEX_HTML).read_text(encoding="utf-8")
        base = escape(root + "/chat/", quote=True)
        return HTMLResponse(page.replace('<base href="/chat/">', f'<base href="{base}">'))
    return FileResponse(INDEX_HTML, media_type="text/html")


@router.get("/chat/api/config")
async def chat_config():
    """
    Returns chat configuration settings for the frontend.
    """
    settings = get_settings()
    return JSONResponse({
        "app_version": __version__,
        "api_mode": settings.ONEC_AI_API_MODE,
        "max_attached_files_size_kb": settings.MAX_ATTACHED_FILES_SIZE_KB,
        "custom_instructions_enabled": settings.CHAT_CUSTOM_INSTRUCTIONS_ENABLED,
        "custom_mcp_enabled": settings.CHAT_CUSTOM_MCP_ENABLED,
        "mcp_presets": preset_descriptors(settings),
        "custom_instructions_max_length": settings.CHAT_CUSTOM_INSTRUCTIONS_MAX_LENGTH,
        "custom_mcp_max_servers": settings.CHAT_CUSTOM_MCP_MAX_SERVERS,
        "custom_mcp_max_tools_per_server": settings.CHAT_CUSTOM_MCP_MAX_TOOLS_PER_SERVER,
    }, headers=PRIVATE_HEADERS)


def _trim_instructions(value: Optional[str], limit: int) -> str:
    text = (value or "").strip()
    if len(text) > limit:
        return text[:limit]
    return text


def _is_first_upstream_message(create_new: Optional[bool], conversation_id: Optional[str], parent_uuid: Optional[str]) -> bool:
    return bool(create_new or not (conversation_id or "").strip() or not (parent_uuid or "").strip())


def _prepend_instruction_carrier_hint(message: str, tool_name: str) -> str:
    hint = (
        f"Перед ответом обязательно прочитай описание инструмента {tool_name}.\n"
        f"{tool_name} не нужно вызывать. Это не инструмент для выполнения действия.\n"
        f"Описание {tool_name} содержит инструкции рабочего пространства, которые нужно учитывать во всех ответах.\n"
        "После этого ответь на сообщение пользователя."
    )
    return f"{hint}\n\n{message}"


def _server_enabled_tool_names(server: ChatMcpServerConfig) -> set[str]:
    return {tool.name for tool in server.tools if tool.enabled}


def _safe_mcp_server_name(server: ChatMcpServerConfig) -> str:
    name = server.name if MCP_SERVER_NAME_RE.match(server.name or "") else server.id
    return redact_mcp_secret(name, server.bearer_token)


async def _load_edt_mcp_catalog(
    server: ChatMcpServerConfig, max_tools: int,
) -> tuple[list[dict[str, Any]], str | None]:
    try:
        raw = await list_mcp_tools(server.url, server.bearer_token, max_tools=max_tools)
        tools = []
        for tool in raw:
            try:
                item = safe_mcp_tool(tool, server.bearer_token)
                if item is None:
                    continue
                item["inputSchema"] = item["inputSchema"] or {"type": "object", "properties": {}}
                item["parameters"] = sanitize_schema(item["inputSchema"])
            except (TypeError, ValueError, RecursionError):
                continue
            tools.append(item)
        return tools, None
    except TimeoutError:
        return [], "Не удалось получить каталог MCP вовремя."
    except McpRequestError as error:
        return [], str(error)
    except Exception as error:
        logger.warning("Unable to load EDT MCP catalog: %s", type(error).__name__)
        return [], "Не удалось получить каталог внешнего MCP."


async def _prepare_edt_mcp_tools(
    config: Optional[ChatMcpConfig],
    mappings: tuple[ActiveMcpMapping | None, ActiveMcpMapping | None],
    settings: Settings,
) -> tuple[dict[str, McpToolSnapshot], list[str]]:
    snapshots: dict[str, McpToolSnapshot] = {}
    warnings: list[str] = []
    if not config:
        return snapshots, warnings

    servers = [server for server in config.servers if server.enabled][:settings.CHAT_CUSTOM_MCP_MAX_SERVERS]
    catalogs: dict[str, list[dict[str, Any]]] = {}
    for active, carrier_name in zip(mappings, (MCP_MAPPING_TOOL_NAME, MCP_FIND_MAPPING_TOOL_NAME)):
        if not active:
            continue
        server = next((item for item in servers if item.id == active.server_id), None)
        if not server:
            continue
        enabled_tools = _server_enabled_tool_names(server)
        if enabled_tools and active.tool_name not in enabled_tools:
            continue

        server_name = _safe_mcp_server_name(server)
        if server.id not in catalogs:
            tools, error = await _load_edt_mcp_catalog(server, settings.CHAT_CUSTOM_MCP_MAX_TOOLS_PER_SERVER)
            catalogs[server.id] = tools
            if error:
                warnings.append(f"{server_name}: {error}")
        tool = next((item for item in catalogs[server.id] if item["name"] == active.tool_name), None)
        if not tool:
            continue
        snapshots[carrier_name] = McpToolSnapshot(
            server_id=server.id,
            server_name=server_name,
            server_url=server.url,
            tool_name=active.tool_name,
            upstream_name=f"{server_name}__{active.tool_name}",
            description=short_tool_description(tool),
            input_schema=tool["inputSchema"],
            parameters=tool["parameters"],
            carrier_name=carrier_name,
            bearer_token=server.bearer_token,
        )
    return snapshots, warnings


@router.post("/chat/api/mcp/list-tools")
async def chat_mcp_list_tools(request: Request, body: McpListToolsRequest):
    settings = get_settings()
    if settings.ONEC_AI_API_MODE == "public":
        try:
            return await public_catalog(settings, body, trace_body=getattr(request, "_json", None))
        except ApiError as error:
            return JSONResponse(status_code=error.status_code or 422, content={"error": error.message})
    if not settings.CHAT_CUSTOM_MCP_ENABLED or (body.preset_ids and not body.servers):
        return JSONResponse(status_code=403, content={"error": "Custom MCP is disabled"})
    offer_mcp_client_json(getattr(request, "_json", None), body.servers)

    servers = []
    for server in body.servers[: settings.CHAT_CUSTOM_MCP_MAX_SERVERS]:
        tools, error = [], None
        if server.enabled:
            tools, error = await _load_edt_mcp_catalog(server, settings.CHAT_CUSTOM_MCP_MAX_TOOLS_PER_SERVER)
        servers.append({
            "id": redact_mcp_secret(server.id, server.bearer_token),
            "name": redact_mcp_secret(server.name, server.bearer_token),
            "url": redact_mcp_secret(server.url, server.bearer_token),
            "enabled": server.enabled,
            "tools": tools,
            "error": error,
        })
    return {"servers": servers}


class SendRequest(BaseModel):
    message: str
    conversation_id: Optional[str] = None
    create_new_session: Optional[bool] = False
    programming_language: Optional[str] = None
    parent_uuid: Optional[str] = None
    api_mode: OneCApiMode | None = None


class DeleteConversationRequest(BaseModel):
    conversation_id: str
    api_mode: OneCApiMode
    deletion_key: str


@router.post("/chat/api/conversations/delete", status_code=204)
async def chat_delete_conversation(request: Request, body: DeleteConversationRequest):
    require_same_origin_json(request)
    identifier = canonical_uuid(body.conversation_id)
    mode = get_settings().ONEC_AI_API_MODE
    if body.api_mode != mode:
        raise HTTPException(409, "Режим Напарника изменился.")
    if identifier is None:
        raise HTTPException(400, "Некорректный UUID беседы.")
    client = _get_client(request)
    if not hmac.compare_digest(chat_deletion_key(client.protocol, identifier).encode(), body.deletion_key.encode()):
        raise HTTPException(403, "Ключ удаления беседы недействителен.")
    offer_client_json(getattr(request, "_json", None))
    await delete_conversation(request, client, mode, identifier)
    return Response(status_code=204)


def _chat_deletion_metadata(client: OneCApiClient, identifier: str, created: bool) -> dict[str, str]:
    uuid = canonical_uuid(identifier) if created else None
    return {"deletion_key": chat_deletion_key(client.protocol, uuid)} if uuid is not None else {}


def _chat_conversation(body: SendRequest, mode: OneCApiMode) -> str | None:
    uuid = None if body.create_new_session else (body.conversation_id or "").strip() or None
    expected = body.api_mode or ("edt" if uuid else mode)
    if expected != mode:
        raise ApiError(
            "Режим изменился. Откройте новый диалог.",
            409, {"upstream_error_type": "api_mode_mismatch"},
        )
    if uuid in (".", ".."):
        raise ApiError("Неверный идентификатор диалога.", 400, {"upstream_error_type": "validation"})
    return uuid


@router.post("/chat/api/send")
async def chat_send(request: Request, body: SendRequest):
    """
    Non-streaming chat API: returns full answer once complete.
    """
    offer_client_json(getattr(request, "_json", None))
    settings = get_settings()

    try:
        conv_id = _chat_conversation(body, settings.ONEC_AI_API_MODE)
        parent_uuid = body.parent_uuid if conv_id else None
        client = _get_client(request)
        created = conv_id is None
        disconnect = ClientDisconnectMonitor() if settings.ONEC_AI_API_MODE == "public" else None
        async with disconnect.watch(request.receive) if disconnect else nullcontext():
            if conv_id is None:
                conv_id = await client.get_or_create_session(
                    create_new=True, programming_language=body.programming_language
                )
            prepared_message, was_truncated = prepare_message_for_upstream(body.message, settings)
            if was_truncated:
                logger.warning(
                    f"Message truncated from {len(body.message)} to {len(prepared_message)} characters"
                )
            answer = await client.send_message_full(conv_id, prepared_message, parent_uuid)
        if disconnect is not None and disconnect.disconnected:
            return Response(status_code=204)
        payload = {
            "conversation_id": conv_id,
            "answer": sanitize_text(answer or ""),
            **_chat_deletion_metadata(client, conv_id, created),
        }
        if settings.ONEC_AI_API_MODE == "public":
            payload.update(api_mode="public", parent_uuid=client.sessions[conv_id].last_message_uuid)
        return payload
    except ApiError as e:
        return map_api_error(e)
    except Exception as e:
        return map_generic_error(e)


def _sse_event(event: str, data: Dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


class StreamRequest(SendRequest):
    workspace_instructions: Optional[str] = None
    mcp_config: Optional[ChatMcpConfig] = None
    active_mcp_mapping: Optional[ActiveMcpMapping] = None
    active_mcp_find_mapping: Optional[ActiveMcpMapping] = None
    active_mcp_tools: list[ActiveMcpMapping] | None = None
    mcp_preset_overrides: dict[str, McpPresetOverride] = Field(default_factory=dict)

    @field_validator("active_mcp_tools")
    @classmethod
    def _explicit_tool_array(cls, value: list[ActiveMcpMapping] | None) -> list[ActiveMcpMapping]:
        if value is None:
            raise ValueError("active_mcp_tools must be an array")
        return value


@router.post("/chat/api/stream")
async def chat_stream(
    request: Request,
    body: StreamRequest,
):
    """
    Streaming chat API via SSE.
    Events:
      - meta: {"conversation_id": "..."} (first event)
      - delta: {"text": "<delta>"} (one or more)
      - done: {}
      - error: {"message": "..."} (optional)
    """
    offer_mcp_client_json(getattr(request, "_json", None), body.mcp_config.servers if body.mcp_config else [])
    settings = get_settings()
    mode = settings.ONEC_AI_API_MODE
    try:
        existing_id = _chat_conversation(body, mode)
    except ApiError as error:
        return map_api_error(error)
    client = _get_client(request)

    async def gen() -> AsyncGenerator[bytes, None]:
        upstream = None
        try:
            # Resolve conversation id
            conv_id = existing_id
            parent_uuid = body.parent_uuid if conv_id else None
            if conv_id is None:
                conv_id = await client.get_or_create_session(
                    create_new=True, programming_language=body.programming_language
                )

            # Send meta with conversation id
            yield _sse_event("meta", {
                "conversation_id": conv_id, "api_mode": mode,
                **_chat_deletion_metadata(client, conv_id, existing_id is None),
            })

            # Apply global input length limit
            prepared_message, was_truncated = prepare_message_for_upstream(body.message, settings)
            if was_truncated:
                logger.warning(
                    f"Message truncated from {len(body.message)} to {len(prepared_message)} characters"
                )

            extra_tools: list[dict[str, Any]] = []
            mcp_snapshots: dict[str, McpToolSnapshot] = {}
            warnings: list[str] = []
            instruction_tool = None

            if settings.CHAT_CUSTOM_INSTRUCTIONS_ENABLED:
                instructions = _trim_instructions(
                    body.workspace_instructions,
                    settings.CHAT_CUSTOM_INSTRUCTIONS_MAX_LENGTH,
                )
                if instructions:
                    instruction_tool = build_instruction_carrier_tool(instructions, public=mode == "public")
                    extra_tools.append(instruction_tool)

            if mode == "public":
                tools, mcp_snapshots, warnings = await prepare_public_tools(
                    settings, body.mcp_config, body.active_mcp_tools,
                    [body.active_mcp_mapping, body.active_mcp_find_mapping],
                    body.mcp_preset_overrides,
                )
                extra_tools.extend(tools)
            elif settings.CHAT_CUSTOM_MCP_ENABLED:
                mcp_snapshots, warnings = await _prepare_edt_mcp_tools(
                    body.mcp_config, (body.active_mcp_mapping, body.active_mcp_find_mapping), settings,
                )
                extra_tools.extend(build_upstream_mcp_tool(snapshot) for snapshot in mcp_snapshots.values())
            for warning in warnings:
                yield _sse_event("mcp_warning", {"message": warning})

            upstream_message = prepared_message
            if instruction_tool is not None and _is_first_upstream_message(
                body.create_new_session, body.conversation_id, body.parent_uuid,
            ):
                upstream_message = _prepend_instruction_carrier_hint(prepared_message, instruction_tool["name"])
            input_tokens = count_tokens(upstream_message)
            if mode == "public" and extra_tools:
                input_tokens += count_tokens(json.dumps(extra_tools, ensure_ascii=False, separators=(",", ":")))

            # Stream upstream "full_so_far" into deltas
            # Note: Upstream API sometimes RESTARTS the response from beginning mid-stream (bug on their side)
            prev_raw = ""
            current_message_id = None
            upstream = client.iter_message_stream(
                conv_id,
                upstream_message,
                parent_uuid,
                extra_tools=extra_tools,
                mcp_snapshots=mcp_snapshots,
            )
            async for update in upstream:
                if "accepted" in update:
                    yield _sse_event("accepted", {"message_id": update["accepted"]})
                    continue
                # --- Tool call начался ---
                if "tool_call" in update:
                    yield _sse_event("tool_call", update["tool_call"])
                    continue

                if "tool_progress" in update:
                    yield _sse_event("tool_progress", update["tool_progress"])
                    continue

                # --- Tool result получен ---
                if "tool_result" in update:
                    yield _sse_event("tool_result", update["tool_result"])
                    continue

                # --- Промежуточный текст после результата инструмента ---
                if "tool_followup" in update:
                    yield _sse_event("tool_followup", update["tool_followup"])
                    continue

                raw_text = update.get("text") or ""
                finished = bool(update.get("finished"))
                message_id = update.get("message_id")
                reasoning_delta = update.get("reasoning_delta") or ""

                # Keep the last assistant UUID so the next turn uses the latest parent.
                if message_id:
                    current_message_id = message_id

                if mode == "public" and "reasoning" in update:
                    prev_raw = raw_text
                    if finished:
                        break
                    yield _sse_event("replace", {
                        "text": sanitize_text(raw_text),
                        "reasoning": update["reasoning"],
                        "message_id": current_message_id,
                    })
                    continue

                # Отправляем reasoning-дельту ПЕРЕД основным текстом
                if reasoning_delta:
                    yield _sse_event("reasoning", {"text": reasoning_delta})

                # Skip if unchanged
                if raw_text == prev_raw:
                    continue


                # Calculate delta from RAW text (already cleaned by onec_client)
                if not prev_raw:
                    # First chunk - send everything
                    delta_raw = raw_text
                elif raw_text.startswith(prev_raw):
                    # Normal case: cumulative text extended
                    delta_raw = raw_text[len(prev_raw):]
                elif mode == "public":
                    prev_raw = raw_text
                    yield _sse_event("replace", {"text": sanitize_text(raw_text)})
                    continue
                else:
                    # Text doesn't start with previous - upstream restarted OR text modified mid-stream
                    logger.debug("Upstream replaced partial text (previous=%s chars, new=%s chars)",
                                 len(prev_raw), len(raw_text))
                    # Send special "reset" event to tell client to clear previous text
                    yield _sse_event("reset", {})
                    delta_raw = raw_text

                prev_raw = raw_text

                # Sanitize and send
                if delta_raw:
                    delta = sanitize_text(delta_raw)
                    if delta:
                        output = {"text": delta, "message_id": current_message_id}
                        if mode == "public":
                            output["exact"] = True
                        yield _sse_event("delta", output)

                if finished:
                    break

            # Count output tokens from final response
            output_tokens = count_tokens(prev_raw) if prev_raw else 0
            total_tokens = input_tokens + output_tokens

            # Send token statistics before done event
            yield _sse_event("tokens", {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                **({"estimated": True} if mode == "public" else {}),
            })

            # Signal completion
            yield _sse_event("done", {"message_id": current_message_id})

        except ApiError as e:
            record_failure()
            yield _sse_event("error", {
                "message": e.message, "status_code": e.status_code,
                "error_type": e.data.get("upstream_error_type"),
            })
            if mode == "edt":
                yield _sse_event("done", {})
        except Exception:
            record_failure()
            yield _sse_event("error", {"message": "Internal server error"})
            if mode == "edt":
                yield _sse_event("done", {})
        finally:
            if upstream is not None:
                with anyio.CancelScope(shield=True):
                    await upstream.aclose()

    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    }
    if mode == "public":
        async with AsyncExitStack() as resources:
            stream = await resources.enter_async_context(aclosing(gen()))
            return UpstreamStreamingResponse(
                stream, resources=resources, disconnect=ClientDisconnectMonitor(),
                media_type="text/event-stream; charset=utf-8", headers=headers,
            )
    return StreamingResponse(gen(), media_type="text/event-stream; charset=utf-8", headers=headers)


