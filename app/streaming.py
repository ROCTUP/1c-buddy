"""Utilities to transform 1C.ai SSE into OpenAI-compatible streaming chunks."""

import json
import logging
import time
import unicodedata
from collections.abc import Awaitable, Callable
from typing import AsyncGenerator, AsyncIterator, Dict, Any, Optional

logger = logging.getLogger(__name__)


def sanitize_text(text: str) -> str:
    """Normalize unicode and remove control chars except \n, \r, \t."""
    if not text:
        return text
    text = unicodedata.normalize("NFKC", text)
    cleaned = []
    for ch in text:
        if unicodedata.category(ch) not in ("Cc", "Cf") or ch in ("\n", "\r", "\t"):
            cleaned.append(ch)
    return "".join(cleaned)


def _quote_md(text: str) -> str:
    """Префиксирует каждую строку символом > для корректного markdown-blockquote."""
    if not text:
        return ""
    return "\n".join("> " + line for line in text.splitlines())


def _format_tool_detail(detail: Any) -> str:
    """Render one response_details item into a readable markdown-friendly string."""
    if detail is None:
        return ""
    if isinstance(detail, str):
        return detail.strip()
    if isinstance(detail, (int, float, bool)):
        return str(detail)
    if isinstance(detail, list):
        lines = [_format_tool_detail(item) for item in detail]
        lines = [line for line in lines if line]
        return "\n".join(lines)
    if isinstance(detail, dict):
        name = str(detail.get("name") or detail.get("title") or detail.get("label") or "").strip()
        value = detail.get("value")
        url = str(detail.get("url") or detail.get("href") or "").strip()
        text = str(detail.get("text") or detail.get("content") or detail.get("description") or "").strip()

        parts = [part for part in (name, text) if part]
        if value not in (None, ""):
            parts.append(str(value))
        if url:
            parts.append(url)

        if parts:
            return " | ".join(parts)
        return json.dumps(detail, ensure_ascii=False)

    return str(detail).strip()


def format_openai_tool_call_annotation(tool_call: Dict[str, Any]) -> str:
    tool_name = tool_call.get("tool_name", "")
    req_md = tool_call.get("request_markdown", "")
    return f"\n> 🔧 **{tool_name}**\n{_quote_md(req_md)}\n\n"


def format_openai_tool_result_annotation(tool_result: Dict[str, Any]) -> str:
    tool_name = tool_result.get("tool_name", "")
    resp_md = (tool_result.get("response_markdown") or "").strip()
    response_details = tool_result.get("response_details") or []

    lines = [f"> *{tool_name}*:"]
    if resp_md:
        quoted = _quote_md(resp_md)
        if quoted:
            lines.append(quoted)

    detail_lines = [_format_tool_detail(item) for item in response_details]
    detail_lines = [line for line in detail_lines if line]
    if detail_lines:
        lines.append("> ")
        lines.append("> Подробности:")
        lines.extend(f"> - {line}" for line in detail_lines)

    return "\n".join(lines) + "\n\n"


def format_openai_tool_followup_annotation(tool_followup: Dict[str, Any]) -> str:
    text = (tool_followup.get("text") or "").strip()
    if not text:
        return ""
    return f"> {_quote_md(text)[2:]}\n\n"


def _chunk_payload(
    chunk_id: str,
    model: str,
    created: int,
    delta_content: Optional[str] = None,
    delta_role: Optional[str] = None,
    delta_reasoning: Optional[str] = None,
    finish_reason: Optional[str] = None,
    delta_tool_calls: list[dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    delta: Dict[str, Any] = {}
    if delta_role is not None:
        delta["role"] = delta_role
    if delta_content is not None:
        delta["content"] = delta_content
    if delta_reasoning is not None:
        delta["reasoning_content"] = delta_reasoning
    if delta_tool_calls is not None:
        delta["tool_calls"] = delta_tool_calls

    return {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }


def _sse_encode(obj: Dict[str, Any]) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")


def _sse_done() -> bytes:
    return b"data: [DONE]\n\n"


async def openai_stream_from_upstream(
    model: str,
    upstream: AsyncIterator[Dict[str, Any]],
    request_id: str,
    authoritative: bool = False,
    complete: Callable[[str | None, list[tuple[str, str]], dict[str, int]], Awaitable[None]] | None = None,
    final_usage: Callable[[dict[str, int], str, str], dict[str, Any]] | None = None,
) -> AsyncGenerator[bytes, None]:
    """Format the existing text stream as OpenAI chat completion chunks."""
    created = int(time.time())
    parent = None
    measured = {}
    blocks: list[tuple[str, str]] = []

    def chunk(**values: Any) -> bytes:
        payload = _chunk_payload(chunk_id=request_id, model=model, created=created, **values)
        if final_usage is not None:
            payload["usage"] = None
        return _sse_encode(payload)

    def content_chunk(text: str) -> bytes:
        if complete is not None or final_usage is not None:
            blocks.append(("text", text))
        return chunk(delta_content=text)

    # Initial assistant role chunk (per OpenAI)
    yield chunk(delta_role="assistant")

    # Standard OpenAI clients: emit incremental deltas
    prev_raw = ""
    async for update in upstream:
        # --- Tool call аннотация (вариант B: markdown в контент-поток) ---
        if "tool_call" in update:
            annotation = format_openai_tool_call_annotation(update["tool_call"])
            yield content_chunk(annotation)
            continue

        # --- Tool result аннотация ---
        if "tool_result" in update:
            annotation = format_openai_tool_result_annotation(update["tool_result"])
            yield content_chunk(annotation)
            continue

        if "tool_followup" in update:
            annotation = format_openai_tool_followup_annotation(update["tool_followup"])
            if annotation:
                yield content_chunk(annotation)
            continue

        raw_text = update.get("text") or ""
        finished = bool(update.get("finished"))
        reasoning_key = "committed_reasoning" if authoritative else "reasoning_delta"
        reasoning_delta = update.get(reasoning_key) or ""

        # Emit reasoning chunk before content (standard clients ignore unknown fields)
        if reasoning_delta:
            if complete is not None or final_usage is not None:
                blocks.append(("thinking", reasoning_delta))
            yield chunk(delta_reasoning=reasoning_delta)

        delta_raw = ""
        if authoritative:
            delta_raw = update.get("committed_text") or ""
        elif raw_text:
            if not prev_raw:
                delta_raw = raw_text
            elif raw_text.startswith(prev_raw):
                delta_raw = raw_text[len(prev_raw):]
            else:
                max_overlap = min(len(prev_raw), len(raw_text))
                overlap = 0
                for i in range(max_overlap, 0, -1):
                    if prev_raw[-i:] == raw_text[:i]:
                        overlap = i
                        break
                delta_raw = raw_text[overlap:]

            prev_raw = raw_text

        delta = sanitize_text(delta_raw)
        if delta:
            yield content_chunk(delta)

        if finished:
            parent = update.get("message_id")
            measured = update.get("usage", {})
            break

    if complete is not None:
        await complete(parent, blocks, measured)
    # Final control chunk with finish reason and empty delta
    yield chunk(finish_reason="stop")
    if final_usage is not None:
        payload = _chunk_payload(chunk_id=request_id, model=model, created=created)
        payload["choices"] = []
        text = "".join(part for kind, part in blocks if kind == "text")
        reasoning = "".join(part for kind, part in blocks if kind == "thinking")
        payload["usage"] = final_usage(measured, text, reasoning)
        yield _sse_encode(payload)

    # Stream terminator
    yield _sse_done()
