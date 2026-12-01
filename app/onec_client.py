"""Async HTTP client for 1C.ai with session management and SSE streaming."""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Optional, AsyncGenerator, Dict, Any

import httpx

from .request_observation import record_conversation, record_failure, record_incomplete, record_upstream_event
from .token_usage import read_measurement

from .config import get_settings, Settings
from .http_client import create_async_http_client, naparnik_trace_hooks, trace_naparnik_confirm, trace_naparnik_error, trace_naparnik_packet
from .onec_models import (
    ConversationResponse,
    MessageChunk,
    ConversationSession,
    ApiError,
    ToolResultItem,
    ToolResultRequest,
)
from .onec_protocol import OneCProtocol
from .onec_public import PublicConversations
from .chat_custom_tools import (
    INSTRUCTION_CARRIER_NAME,
    MCP_FIND_MAPPING_TOOL_NAME,
    MCP_MAPPING_TOOL_NAME,
    PUBLIC_INSTRUCTION_CARRIER_NAME,
    McpRequestError,
    McpToolSnapshot,
    call_mcp_tool,
    mcp_result_to_text,
    redact_mcp_secret,
)

logger = logging.getLogger(__name__)


class OneCApiClient:
    """Client to interact with 1C.ai chat API over SSE."""

    def __init__(self, settings: Optional[Settings] = None):
        self.settings: Settings = settings or get_settings()
        self.protocol = OneCProtocol(self.settings)
        self.sessions: Dict[str, ConversationSession] = {}

        # Create async HTTP client
        # Use infinite read timeout for SSE, while keeping bounded connect/write/pool timeouts
        self.client = create_async_http_client(
            settings=self.settings,
            timeout=httpx.Timeout(
                connect=self.settings.ONEC_AI_TIMEOUT,
                read=None,
                write=self.settings.ONEC_AI_TIMEOUT,
                pool=self.settings.ONEC_AI_TIMEOUT,
            ),
            headers=self.protocol.headers(),
            event_hooks=naparnik_trace_hooks(),
        )
        self.public = (
            PublicConversations(self.client, self.protocol, self.sessions)
            if self.protocol.is_public else None
        )

    async def create_conversation(
        self,
        programming_language: Optional[str] = None,
    ) -> str:
        """Create a new conversation and track it in sessions."""
        if self.public is not None:
            return await self.public.create(programming_language)
        try:
            url = self.protocol.conversations_url()
            payload = self.protocol.conversation_payload(programming_language)
            request_headers = {"Session-Id": ""}

            logger.debug("Creating EDT conversation")

            resp = await self.client.post(
                url,
                json=payload,
                headers=request_headers,
            )

            if resp.status_code != 200:
                raise ApiError(
                    f"Conversation create error: {resp.status_code}", resp.status_code
                )

            data = resp.json()
            conv = ConversationResponse(**data)
            conversation_id = conv.uuid
            record_conversation(conversation_id)
            trace_naparnik_confirm(resp, conversation_id, data)

            self.sessions[conversation_id] = ConversationSession(
                conversation_id=conversation_id
            )

            logger.debug("Created EDT conversation")

            return conversation_id

        except httpx.RequestError as e:
            trace_naparnik_error(e)
            raise ApiError(f"Network error creating conversation: {str(e)}")
        except ApiError:
            raise
        except Exception as e:
            raise ApiError(f"Unexpected error creating conversation: {str(e)}")

    async def iter_message_stream(
        self,
        conversation_id: str,
        message: str,
        parent_uuid: Optional[str] = None,
        *,
        extra_tools: Optional[list[dict[str, Any]]] = None,
        mcp_snapshot: Optional[McpToolSnapshot] = None,
        mcp_snapshots: Optional[dict[str, McpToolSnapshot]] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Send a message and yield streaming updates.
        Yields dicts:
          {"text": str, "reasoning_delta": str, "finished": bool, "message_id": str}
          {"tool_call": {"tool_call_id": str, "tool_name": str, "request_markdown": str}}
          {"tool_result": {"tool_call_id": str, "tool_name": str, "response_markdown": str,
                            "response_details": list, "hide_after": bool}}
          {"tool_followup": {"tool_call_id": str, "text": str}}
        """
        if self.public is not None:
            snapshots = dict(mcp_snapshots or {})
            if mcp_snapshot:
                snapshots.setdefault(MCP_MAPPING_TOOL_NAME, mcp_snapshot)

            async def handle_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                return await self._public_tool_result(name, arguments, snapshots)

            async with self.public.open_turn(
                conversation_id, message, parent_uuid, tools=extra_tools,
                handler=handle_tool,
            ) as stream:
                async for update in stream:
                    for key in ("tool_call", "tool_result", "tool_progress"):
                        item = update.get(key)
                        snapshot = snapshots.get(item["tool_name"]) if item else None
                        if snapshot:
                            name = item["tool_name"]
                            item["tool_name"] = snapshot.upstream_name
                            if key == "tool_call":
                                args = item["request_markdown"].removeprefix(name)
                                item["request_markdown"] = snapshot.upstream_name + args
                    yield update
            return

        try:
            # Ensure session exists
            if conversation_id not in self.sessions:
                self.sessions[conversation_id] = ConversationSession(
                    conversation_id=conversation_id
                )

            session = self.sessions[conversation_id]
            session.update_usage()

            # Fallback parent_uuid to last known assistant uuid from session
            if parent_uuid is None and session.last_message_uuid:
                parent_uuid = session.last_message_uuid

            url = self.protocol.messages_url(conversation_id)
            request_headers = {"Accept": "text/event-stream"}

            # First payload: user message
            payload = self.protocol.user_payload(message, parent_uuid, extra_tools)

            # last_sent_tool_calls хранится МЕЖДУ итерациями while — для per-item fallback
            last_sent_tool_calls: list = []
            displayed_mapped_tool_results: set[str] = set()
            assistant_segments: list[str] = []
            visible_text = ""

            def build_visible_text(current_round_text: str) -> str:
                prefix = "\n\n".join(assistant_segments).strip()
                current = (current_round_text or "").strip()
                if prefix and current:
                    return f"{prefix}\n\n{current}"
                if prefix:
                    return prefix
                if current:
                    return current
                return ""

            def append_assistant_segment(segment_text: str) -> str:
                segment = (segment_text or "").strip()
                if not segment:
                    return build_visible_text("")
                if assistant_segments and assistant_segments[-1] == segment:
                    return build_visible_text("")
                assistant_segments.append(segment)
                return build_visible_text("")

            def get_mapped_snapshot(tool_name: str) -> Optional[McpToolSnapshot]:
                snapshot = (mcp_snapshots or {}).get(tool_name)
                if not snapshot and mcp_snapshot and tool_name == MCP_MAPPING_TOOL_NAME:
                    snapshot = mcp_snapshot
                return snapshot

            def format_mapped_request_markdown(snapshot: McpToolSnapshot, func: dict[str, Any]) -> str:
                raw_args = func.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    parsed_args = raw_args
                if isinstance(parsed_args, (dict, list)):
                    args_text = json.dumps(parsed_args, ensure_ascii=False, indent=2)
                else:
                    args_text = str(parsed_args or "")
                if not args_text:
                    return f"Выполняем **{snapshot.upstream_name}**"
                return f"Выполняем **{snapshot.upstream_name}**\n\n```json\n{args_text}\n```"

            while True:
                async with self.client.stream(
                    "POST", url, json=payload, headers=request_headers,
                ) as response:
                    if response.status_code != 200:
                        raise ApiError(
                            f"Message send error: {response.status_code}",
                            response.status_code,
                        )
                    record_conversation(conversation_id)
                    trace_naparnik_confirm(response, conversation_id)

                    response.encoding = "utf-8"
                    accumulated_text = ""
                    accumulated_reasoning = ""
                    cleaned_text = ""
                    cleaned_reasoning = ""
                    tool_calls_pending: list = []
                    buffered_text_updates: list[dict[str, Any]] = []

                    try:
                        async for line in response.aiter_lines():
                            if not line or not line.startswith("data: "):
                                continue

                            data_str = line[6:]
                            try:
                                data = json.loads(data_str)
                            except ValueError:
                                trace_naparnik_packet(response, None)
                                logger.warning("EDT SSE packet is not JSON")
                                continue

                            trace_naparnik_packet(response, data if isinstance(data, dict) else None)
                            if isinstance(data, dict):
                                record_upstream_event(data)
                                if "error_type" in data or "error" in data:
                                    record_failure()
                            try:
                                chunk = MessageChunk(**data)
                            except Exception as e:
                                logger.warning("Invalid EDT SSE packet (%s)", type(e).__name__)
                                continue

                            # --- Tool echo (role=tool): per-item ri_by_id с fallback ---
                            if chunk.role == "tool" and chunk.finished:
                                ri_by_id = {
                                    ri["tool_call_id"]: ri
                                    for ri in (chunk.render_info or [])
                                    if isinstance(ri, dict) and "tool_call_id" in ri
                                }
                                for tc in last_sent_tool_calls:
                                    tc_id = tc.get("id", "")
                                    if tc_id in displayed_mapped_tool_results:
                                        continue
                                    ri = ri_by_id.get(tc_id, {})
                                    func = tc.get("function", {})
                                    yield {
                                        "tool_result": {
                                            "tool_call_id": tc_id,
                                            "tool_name": ri.get("tool_name") or func.get("name", ""),
                                            "response_markdown": ri.get("response_markdown") or "✓ Инструмент выполнен",
                                            "response_details": (ri.get("details") or {}).get("response_details") or [],
                                            "hide_after": ri.get("hide_after", True),
                                        }
                                    }
                                continue

                            # --- Пропускаем user echo ---
                            if chunk.role == "user" and chunk.finished:
                                logger.debug("Received user message echo, skipping")
                                continue

                            # --- Извлечение текста и reasoning ---
                            is_delta_format = False
                            raw_text = ""
                            reasoning_delta = ""

                            if chunk.content and chunk.content.get("content") is not None:
                                raw_text = chunk.content["content"]
                                is_delta_format = False
                            elif chunk.content_delta and chunk.content_delta.content is not None:
                                raw_text = chunk.content_delta.content
                                is_delta_format = True

                            if chunk.content_delta and chunk.content_delta.reasoning_content is not None:
                                reasoning_delta = chunk.content_delta.reasoning_content

                            # Проверяем наличие tool_calls в этом чанке
                            has_tool_calls = bool((chunk.content or {}).get("tool_calls"))

                            if (raw_text or reasoning_delta) and (chunk.role == "assistant" or chunk.content_delta):
                                if is_delta_format:
                                    accumulated_text += raw_text
                                    final_text = accumulated_text
                                else:
                                    final_text = raw_text

                                accumulated_reasoning += reasoning_delta

                                cleaned_text = final_text.encode("utf-8", errors="ignore").decode("utf-8", errors="ignore")
                                cleaned_reasoning = reasoning_delta.encode("utf-8", errors="ignore").decode("utf-8", errors="ignore")

                                logger.debug(
                                    f"[UPSTREAM] format={'delta' if is_delta_format else 'cumulative'}, "
                                    f"chunk_len={len(raw_text)}, total_len={len(cleaned_text)}, "
                                    f"reasoning_len={len(reasoning_delta)}, has_tool_calls={has_tool_calls}"
                                )

                                # Reasoning отдаём сразу, но с текущим visible_text, чтобы
                                # не ломать монотонный текстовый контракт стрима.
                                if cleaned_reasoning:
                                    yield {
                                        "text": visible_text,
                                        "reasoning_delta": cleaned_reasoning,
                                        "finished": False,
                                        "message_id": chunk.uuid,
                                    }

                                if cleaned_text:
                                    buffered_text_updates.append(
                                        {
                                            "text": cleaned_text,
                                            "reasoning_delta": "",
                                            "finished": bool(chunk.finished),
                                            "message_id": chunk.uuid,
                                        }
                                    )
                                    current_round_text = buffered_text_updates[-1]["text"]
                                    candidate_visible_text = build_visible_text(current_round_text)
                                    if candidate_visible_text != visible_text:
                                        visible_text = candidate_visible_text
                                        yield {
                                            "text": visible_text,
                                            "reasoning_delta": "",
                                            "finished": False,
                                            "message_id": chunk.uuid,
                                        }

                            # --- Финальный ассистентский чанк ---
                            if chunk.finished and chunk.role == "assistant":
                                session.last_message_uuid = chunk.uuid

                                tc_list = (chunk.content or {}).get("tool_calls") or []
                                if tc_list:
                                    round_text = buffered_text_updates[-1].get("text") if buffered_text_updates else ""
                                    append_assistant_segment(round_text)
                                    new_visible_text = build_visible_text("")
                                    if new_visible_text != visible_text:
                                        visible_text = new_visible_text
                                        yield {
                                            "text": visible_text,
                                            "reasoning_delta": "",
                                            "finished": False,
                                            "message_id": chunk.uuid,
                                        }

                                    # Есть tool calls — формируем события для UI
                                    tool_calls_pending = tc_list
                                    buffered_text_updates = []
                                    ri_by_id = {
                                        ri["tool_call_id"]: ri
                                        for ri in (chunk.render_info or [])
                                        if isinstance(ri, dict) and "tool_call_id" in ri
                                    }
                                    for tc in tc_list:
                                        tc_id = tc.get("id", "")
                                        ri = ri_by_id.get(tc_id, {})
                                        func = tc.get("function", {})
                                        mapped_snapshot = get_mapped_snapshot(func.get("name", ""))
                                        if mapped_snapshot:
                                            display_tool_name = mapped_snapshot.upstream_name
                                            req_md = format_mapped_request_markdown(mapped_snapshot, func)
                                        else:
                                            display_tool_name = ri.get("tool_name") or func.get("name", "")
                                            req_md = (ri.get("request_markdown") or
                                                      f"`{func.get('name', '?')}({func.get('arguments', '')})`")
                                        yield {
                                            "tool_call": {
                                                "tool_call_id": tc_id,
                                                "tool_name": display_tool_name,
                                                "request_markdown": req_md,
                                            }
                                        }
                                else:
                                    # Финальный round уже стримился в реальном времени.
                                    # Здесь только добиваем последнее состояние и завершаем поток.
                                    current_round_text = buffered_text_updates[-1].get("text") if buffered_text_updates else ""
                                    final_visible_text = build_visible_text(current_round_text)
                                    if final_visible_text != visible_text:
                                        visible_text = final_visible_text
                                        yield {
                                            "text": visible_text,
                                            "reasoning_delta": "",
                                            "finished": False,
                                            "message_id": chunk.uuid,
                                        }
                                    yield {
                                        "text": visible_text,
                                        "reasoning_delta": "",
                                        "finished": True,
                                        "message_id": chunk.uuid,
                                        **read_measurement(data),
                                    }
                                break
                        else:
                            record_incomplete()

                    except (GeneratorExit, asyncio.CancelledError):
                        logger.debug("Stream cancelled or client disconnected")
                        raise

                # Выходим если нет tool_calls
                if not tool_calls_pending:
                    break

                # Сохраняем ДО очистки — нужны для fallback в следующем round-trip
                last_sent_tool_calls = list(tool_calls_pending)
                # Подготавливаем tool result POST
                payload, ui_tool_results = await self._build_tool_result_payload(
                    tool_calls_pending,
                    session.last_message_uuid,
                    mcp_snapshot=mcp_snapshot,
                    mcp_snapshots=mcp_snapshots,
                )
                for ui_result in ui_tool_results:
                    displayed_mapped_tool_results.add(ui_result["tool_result"]["tool_call_id"])
                    yield ui_result
                tool_calls_pending = []

        except httpx.RequestError as e:
            trace_naparnik_error(e)
            raise ApiError(f"Network error sending message: {str(e)}")
        except ApiError:
            raise
        except Exception as e:
            raise ApiError(f"Unexpected error sending message: {str(e)}")


    async def send_message_full(self, conversation_id: str, message: str, parent_uuid: Optional[str] = None) -> str:
        """Send a message and return the final full text."""
        final_text = ""
        async for update in self.iter_message_stream(conversation_id, message, parent_uuid):
            if self.public is not None and update.get("finished"):
                final_text = update["text"]
            else:
                final_text = update.get("text") or final_text
        return (final_text or "").strip()

    @staticmethod
    async def _public_tool_result(
        name: str, arguments: dict[str, Any], snapshots: dict[str, McpToolSnapshot],
    ) -> dict[str, Any]:
        if name in (INSTRUCTION_CARRIER_NAME, PUBLIC_INSTRUCTION_CARRIER_NAME):
            return {"status": "rejected", "content": "Объявление содержит инструкции рабочего пространства."}
        snapshot = snapshots.get(name)
        if snapshot is None:
            return {"status": "rejected", "content": "Клиентский инструмент недоступен."}
        return await OneCApiClient._run_mcp_tool(snapshot, arguments)

    @staticmethod
    async def _run_mcp_tool(snapshot: McpToolSnapshot, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await call_mcp_tool(
                snapshot.server_url, snapshot.tool_name, arguments, snapshot.bearer_token,
            )
            status = "error" if result.get("isError") else "ok"
            result = redact_mcp_secret(result, snapshot.bearer_token)
            item = {"status": status, "content": mcp_result_to_text(result)}
            if isinstance(result.get("structuredContent"), dict):
                item["structured_content"] = result["structuredContent"]
            return item
        except (httpx.TimeoutException, TimeoutError):
            return {"status": "timeout", "content": "Внешний MCP не ответил вовремя."}
        except McpRequestError as error:
            return {"status": "error", "content": str(error)}
        except Exception as error:
            logger.warning("External MCP tool failed: %s", type(error).__name__)
            return {"status": "error", "content": "Ошибка вызова внешнего MCP."}

    async def _build_tool_result_payload(
        self,
        tool_calls: list[dict],
        parent_uuid: str,
        mcp_snapshot: Optional[McpToolSnapshot] = None,
        mcp_snapshots: Optional[dict[str, McpToolSnapshot]] = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Build upstream role=tool payload for server-side and client-side tools."""
        items = []
        ui_results: list[dict[str, Any]] = []
        for tc in tool_calls:
            tool_call_id = tc.get("id", "")
            func = tc.get("function") or {}
            tool_name = func.get("name") or ""

            mapped_snapshot = (mcp_snapshots or {}).get(tool_name)
            if not mapped_snapshot and mcp_snapshot and tool_name == MCP_MAPPING_TOOL_NAME:
                mapped_snapshot = mcp_snapshot

            if tool_name in {MCP_MAPPING_TOOL_NAME, MCP_FIND_MAPPING_TOOL_NAME}:
                if not mapped_snapshot:
                    item = ToolResultItem(
                        status="error",
                        tool_call_id=tool_call_id,
                        content="Active MCP mapping is not available.",
                    )
                    items.append(item)
                    ui_results.append(
                        {
                            "tool_result": {
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                                "response_markdown": "Ошибка MCP инструмента: active mapping is not available.",
                                "response_details": [],
                                "hide_after": True,
                            }
                        }
                    )
                    continue

                raw_args = func.get("arguments") or "{}"
                try:
                    arguments = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except (ValueError, RecursionError):
                    result = {"status": "error", "content": "Некорректные аргументы инструмента."}
                else:
                    result = await self._run_mcp_tool(
                        mapped_snapshot, arguments if isinstance(arguments, dict) else {},
                    )
                status = "ok" if result["status"] == "ok" else "error"
                content = result["content"]
                items.append(ToolResultItem(status=status, tool_call_id=tool_call_id, content=content))
                ui_results.append({
                    "tool_result": {
                        "tool_call_id": tool_call_id,
                        "tool_name": mapped_snapshot.upstream_name,
                        "response_markdown": content if status == "ok" else f"Ошибка MCP инструмента: {content}",
                        "response_details": [],
                        "hide_after": True,
                    }
                })
                continue

            if tool_name == INSTRUCTION_CARRIER_NAME:
                items.append(
                    ToolResultItem(
                        status="rejected",
                        tool_call_id=tool_call_id,
                        content="FormEdit is reserved for workspace instructions in this chat.",
                    )
                )
                continue

            item = ToolResultItem(
                status="accepted",
                tool_call_id=tool_call_id,
                content=None,
            )
            items.append(item)

        request = ToolResultRequest(parent_uuid=parent_uuid, content=items)
        return request.model_dump(), ui_results

    async def get_or_create_session(
        self, create_new: bool = False, programming_language: Optional[str] = None
    ) -> str:
        """Return an active session id, or create a new one."""
        if self.public is not None:
            if create_new or not self.sessions:
                return await self.create_conversation(programming_language)
            return max(self.sessions, key=lambda key: self.sessions[key].last_used)
        await self._cleanup_old_sessions()

        if create_new or not self.sessions:
            return await self.create_conversation(programming_language=programming_language)

        # Enforce max active sessions
        if len(self.sessions) >= self.settings.MAX_ACTIVE_SESSIONS:
            oldest_session_id = min(
                self.sessions.keys(), key=lambda k: self.sessions[k].last_used
            )
            del self.sessions[oldest_session_id]
            logger.debug("Removed oldest EDT session")

        # Return most recently used
        recent_session_id = max(
            self.sessions.keys(), key=lambda k: self.sessions[k].last_used
        )
        return recent_session_id

    async def _cleanup_old_sessions(self):
        """Remove expired sessions by TTL."""
        now = datetime.now()
        ttl_delta = timedelta(seconds=self.settings.SESSION_TTL)
        expired = [
            sid
            for sid, sess in self.sessions.items()
            if now - sess.last_used > ttl_delta
        ]
        for sid in expired:
            del self.sessions[sid]

    async def close(self):
        """Close underlying HTTP client."""
        await self.client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()
