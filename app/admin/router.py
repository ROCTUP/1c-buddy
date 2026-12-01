"""Private journal queries and live Naparnik conversation administration."""

from __future__ import annotations

import re
import sqlite3
import time
from html import escape
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import AwareDatetime, BaseModel, Field, IPvAnyAddress, ValidationError

from ..agent_api import get_client
from ..config import OneCApiMode, get_settings
from ..conversation_actions import (
    delete_conversation, is_system_conversation as _system, read_conversation,
    require_same_origin_json, upstream_object as _object, upstream_request,
)
from ..request_observation import canonical_uuid
from .trace import router as trace_router


router = APIRouter(prefix="/admin", include_in_schema=False)
router.include_router(trace_router)
STATIC_DIR = Path(__file__).with_name("static")
_CHAT_STATIC = Path(__file__).parent.parent / "chat" / "static"
_SHARED = frozenset({"styles.css", "markdown.js", "bsl.js", "xml.js"})
_SYSTEM_ID = re.compile(r"system-[a-zA-Z0-9_-]+\Z")
_Limit = Annotated[int, Query(ge=1, le=100)]
_Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]


@router.get("")
@router.get("/")
def admin_page(request: Request):
    root = request.scope.get("root_path", "").rstrip("/")
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    base = escape(root + "/admin/", quote=True)
    return HTMLResponse(
        page.replace('<base href="/admin/">', f'<base href="{base}">'),
        headers={
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                       "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
        },
    )


@router.get("/shared/{name}")
async def shared_asset(name: str):
    if name not in _SHARED:
        raise HTTPException(404)
    return FileResponse(_CHAT_STATIC / name)


@router.get("/api/config")
async def admin_config():
    settings = get_settings()
    return {
        "upstream_mode": settings.ONEC_AI_API_MODE,
        "retention_days": settings.REQUEST_LOG_RETENTION_DAYS,
        "request_log_enabled": settings.REQUEST_LOG_ENABLED,
    }


def _period(since: AwareDatetime | None, until: AwareDatetime | None) -> tuple[float, float]:
    end = until.timestamp() if until is not None else time.time()
    start = since.timestamp() if since is not None else end - 86400
    if start >= end:
        raise HTTPException(400, "Начало периода должно быть раньше окончания.")
    return start, end


def _journal(request: Request):
    journal = getattr(request.app.state, "request_journal", None)
    if journal is None:
        raise HTTPException(503, "Журнал запросов недоступен.")
    return journal


@router.get("/api/stats")
async def stats(request: Request, since: AwareDatetime | None = None, until: AwareDatetime | None = None):
    start, end = _period(since, until)
    try:
        return await _journal(request).stats(start, end)
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Не удалось прочитать журнал запросов.") from None


@router.get("/api/requests")
async def request_rows(
    request: Request,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    limit: _Limit = 50,
    offset: _Offset = 0,
    channel: Literal["chat", "api", "mcp"] | None = None,
    upstream_mode: OneCApiMode | None = None,
    protocol: Literal["openai", "anthropic", "responses"] | None = None,
    operation: str | None = None,
    tool: str | None = None,
    client_ip: IPvAnyAddress | None = None,
    conversation_id: str | None = None,
    http_status: Annotated[int | None, Query(ge=100, le=599)] = None,
    outcome: Literal["ok", "http_error", "operation_error", "cancelled", "incomplete"] | None = None,
):
    start, end = _period(since, until)
    filters = {
        "channel": channel, "upstream_mode": upstream_mode, "protocol": protocol,
        "operation": operation, "tool": tool, "client_ip": str(client_ip) if client_ip else None,
        "conversation_id": canonical_uuid(conversation_id), "http_status": http_status, "outcome": outcome,
    }
    if conversation_id is not None and filters["conversation_id"] is None:
        raise HTTPException(400, "Некорректный UUID беседы.")
    try:
        return await _journal(request).requests(start, end, filters, limit, offset)
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Не удалось прочитать журнал запросов.") from None


async def _upstream(
    request: Request, method: str, url: str, *, params: dict | None = None,
) -> httpx.Response:
    return await upstream_request(get_client(request), method, url, params=params)


def _mode(expected: OneCApiMode | None = None) -> OneCApiMode:
    current = get_settings().ONEC_AI_API_MODE
    if expected is not None and expected != current:
        raise HTTPException(409, "Режим Напарника изменился. Обновите список бесед.")
    return current


def _summary(row: dict) -> dict | None:
    identifier = row.get("uuid")
    if not isinstance(identifier, str) or not (canonical_uuid(identifier) or _SYSTEM_ID.fullmatch(identifier)):
        return None
    skill = row.get("skill_name")
    system = _system(identifier, skill)
    return {
        "uuid": identifier, "system": system,
        "deletable": bool(not system and canonical_uuid(identifier) and isinstance(skill, str) and skill.strip()),
        "skill_name": skill, "title": row.get("title"),
        "create_time": row.get("create_time"), "last_activity": row.get("last_activity"),
        "is_subagent": row.get("is_subagent") is True,
    }


def _conversation_rows(response: httpx.Response) -> list[dict]:
    rows = _object(response).get("conversations")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise HTTPException(502, "Напарник вернул некорректный список бесед.")
    return rows


@router.get("/api/conversations")
async def conversations(request: Request, limit: _Limit = 100, offset: _Offset = 0):
    url = get_client(request).protocol.conversations_url()
    rows = _conversation_rows(await _upstream(request, "GET", url, params={"limit": limit, "offset": offset}))
    items = [item for row in rows if (item := _summary(row)) is not None]
    mode = _mode()
    counted = len(rows)
    if mode == "edt":
        counted -= sum(item["system"] for item in items)
    next_offset = None
    if counted >= limit:
        next_offset = offset + counted
        try:
            following = await _upstream(request, "GET", url, params={"limit": 1, "offset": next_offset})
            if not _conversation_rows(following):
                next_offset = None
        except HTTPException:
            # Keep the page already loaded when its next page cannot be checked.
            pass
    return {"items": items, "upstream_mode": mode, "next_offset": next_offset}


async def _check_conversation_deleted(request: Request, mode: OneCApiMode, uuid: str) -> None:
    journal = getattr(request.app.state, "request_journal", None)
    if journal is not None:
        try:
            deleted = await journal.conversation_deleted(mode, uuid)
        except (sqlite3.Error, OSError):
            raise HTTPException(503, "Не удалось проверить состояние удаления беседы.") from None
        if deleted:
            raise HTTPException(410, "Беседа удалена.")


@router.get("/api/conversations/{identifier}")
async def conversation(request: Request, identifier: str, mode: OneCApiMode | None = None):
    uuid = canonical_uuid(identifier)
    if not uuid and not _SYSTEM_ID.fullmatch(identifier):
        raise HTTPException(404, "Беседа не найдена.")
    if uuid:
        await _check_conversation_deleted(request, mode or _mode(), uuid)
    _mode(mode)
    payload = await read_conversation(get_client(request), identifier)
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise HTTPException(502, "Напарник вернул некорректную историю беседы.")
    visible = [
        {key: item[key] for key in ("role", "content", "create_time") if key in item}
        for item in messages if isinstance(item, dict)
    ]
    return {**(_summary(payload) or {}), "messages": visible}


class _ConversationContext(BaseModel):
    token_count: int = Field(strict=True, ge=0)
    max_context_length: int = Field(strict=True, gt=0)


@router.get("/api/conversations/{identifier}/context_tokens")
async def conversation_context(request: Request, identifier: str):
    if _mode() != "public":
        raise HTTPException(404, "Счётчик контекста доступен в режиме Public.")
    uuid = canonical_uuid(identifier)
    if uuid is None:
        raise HTTPException(404, "Беседа не найдена.")
    await _check_conversation_deleted(request, "public", uuid)
    url = get_client(request).protocol.conversation_url(uuid) + "/context_tokens"
    payload = _object(await _upstream(request, "GET", url))
    try:
        return _ConversationContext.model_validate(payload)
    except ValidationError:
        raise HTTPException(502, "Напарник вернул некорректный счётчик контекста.") from None


class _DeleteRequest(BaseModel):
    upstream_mode: OneCApiMode
    ids: list[str] = Field(min_length=1)


@router.post("/api/conversations/delete")
async def delete_conversations(request: Request, body: _DeleteRequest):
    require_same_origin_json(request)
    mode = _mode(body.upstream_mode)
    client = get_client(request)
    results = []
    for identifier in dict.fromkeys(body.ids):
        try:
            uuid = canonical_uuid(identifier)
            if not uuid:
                raise HTTPException(400, "Удаляются только обычные беседы с UUID.")
            await delete_conversation(request, client, mode, uuid)
        except HTTPException as error:
            results.append({"uuid": identifier, "deleted": False, "status": error.status_code, "message": error.detail})
        else:
            results.append({"uuid": identifier, "deleted": True})
    return {"results": results}


class _BudgetWindow(BaseModel):
    used_percent: float = Field(ge=0, allow_inf_nan=False)
    resets_at: AwareDatetime | None


class _BudgetLimits(BaseModel):
    sliding_5h: _BudgetWindow
    weekly: _BudgetWindow


@router.get("/api/budget")
async def budget(request: Request):
    if _mode() != "public":
        return {"limits": None}
    protocol = get_client(request).protocol
    response = await _upstream(request, "GET", protocol.api_url + "/budget")
    try:
        limits = _BudgetLimits.model_validate(_object(response).get("limits"))
    except ValidationError:
        raise HTTPException(502, "Напарник вернул некорректные данные лимитов.") from None
    return {"limits": limits.model_dump(mode="json")}
