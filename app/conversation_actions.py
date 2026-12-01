"""Shared server-side deletion and browser capability for a chat conversation."""

import asyncio
import hashlib
import hmac
import logging
import sqlite3
from contextlib import nullcontext
from typing import Any

import httpx
from fastapi import HTTPException, Request

from .agent_state import AgentStorageError, complete_state_change
from .onec_models import ApiError
from .onec_protocol import check_public_response
from .request_observation import canonical_uuid, record_conversation
from .http_client import trace_naparnik_confirm, trace_naparnik_error


logger = logging.getLogger(__name__)


class ConversationMissing(HTTPException):
    def __init__(self) -> None:
        super().__init__(404, "Беседа не найдена.")


def _upstream_identity(protocol) -> bytes:
    return str(httpx.URL(protocol.api_url)).encode("utf-8")


def upstream_owner(protocol) -> str:
    return hmac.digest(protocol.headers()["Authorization"].encode(), _upstream_identity(protocol), hashlib.sha256).hex()


def chat_deletion_key(protocol, identifier: str) -> str:
    data = b"chat-delete-v1\0" + _upstream_identity(protocol) + b"\0" + identifier.encode("ascii")
    return hmac.digest(protocol.headers()["Authorization"].encode(), data, hashlib.sha256).hex()


def require_same_origin_json(request: Request) -> None:
    if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Источник запроса не совпадает с адресом шлюза.")
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Ожидается запрос в формате JSON.")


def is_system_conversation(identifier: str, skill: object) -> bool:
    return identifier.startswith("system-") or (isinstance(skill, str) and skill.strip().lower() == "system")


async def upstream_request(client, method: str, url: str, *, params: dict | None = None) -> httpx.Response:
    try:
        response = await client.client.request(method, url, params=params, timeout=client.settings.ONEC_AI_TIMEOUT)
        if client.protocol.is_public:
            await check_public_response(response)
        elif response.status_code == 404:
            raise ConversationMissing()
        elif not response.is_success:
            raise ApiError("Напарник отклонил запрос.", response.status_code)
    except httpx.TimeoutException as error:
        trace_naparnik_error(error)
        raise HTTPException(504, "Напарник не ответил вовремя.") from None
    except httpx.RequestError as error:
        trace_naparnik_error(error)
        raise HTTPException(502, "Не удалось связаться с Напарником.") from None
    except ApiError as error:
        status = error.status_code
        if status == 404 and error.data.get("upstream_error_type") == "resource_not_found":
            raise ConversationMissing() from None
        if status not in (404, 409, 429, 504):
            status = 502
        raise HTTPException(status, error.message) from None
    return response


def upstream_object(response: httpx.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise HTTPException(502, "Напарник вернул некорректный ответ.")
    return value


async def read_conversation(client, identifier: str) -> dict[str, Any]:
    response = await upstream_request(client, "GET", client.protocol.conversation_url(identifier))
    payload = upstream_object(response)
    upstream_id = payload.get("uuid")
    if upstream_id != identifier and (
        canonical_uuid(identifier) is None or canonical_uuid(upstream_id) != canonical_uuid(identifier)
    ):
        raise HTTPException(502, "Напарник вернул данные другой беседы.")
    trace_naparnik_confirm(response, identifier, payload)
    return payload


def _mark_deleted(app, client, identifier: str) -> None:
    sessions = getattr(client, "sessions", None)
    if sessions is not None:
        sessions.pop(identifier, None)
    public = getattr(client, "public", None)
    if public is not None:
        public.deleted_dialogs.add(identifier)
        public.release_tool_dialog(identifier)
    state = getattr(app.state, "agent_continuations", None)
    if state is not None and state.public is public:
        state.store.deleted_dialogs.add(identifier)


async def _purge(app, client, identifier: str) -> None:
    _mark_deleted(app, client, identifier)
    public = getattr(client, "public", None)
    state = getattr(app.state, "agent_continuations", None)
    if state is not None and state.public is public:
        groups = await state.store.purge_deleted_conversation(identifier)
        for group in groups:
            public.finish_response_transfer(group)


async def _confirm_deleted(app, client, mode: str, owner: str, identifier: str) -> None:
    journal = app.state.request_journal
    _mark_deleted(app, client, identifier)
    await journal.record_deletion(mode, owner, identifier, confirmed=True)
    public = getattr(client, "public", None)
    if public is not None:
        public.pending_deletions.discard(identifier)
    await _purge(app, client, identifier)


async def delete_conversation(request: Request, client, mode: str, identifier: str) -> None:
    journal = getattr(request.app.state, "request_journal", None)
    if journal is None:
        raise HTTPException(503, "Хранилище отметок об удалении недоступно.")
    public = getattr(client, "public", None)
    owner = upstream_owner(client.protocol)
    try:
        with public.lock_dialog(identifier, deletion=True) if public is not None else nullcontext():
            saved = await journal.conversation_deletions(mode, owner, identifier)
            if saved.get(identifier) is not None:
                await _purge(request.app, client, identifier)
                return
            try:
                metadata = await read_conversation(client, identifier)
            except ConversationMissing:
                if identifier not in saved:
                    raise
            else:
                skill = metadata.get("skill_name")
                if not isinstance(skill, str) or not skill.strip() or is_system_conversation(identifier, skill):
                    raise HTTPException(403, "Служебную или неподтверждённую беседу удалить нельзя.")
                await journal.record_deletion(mode, owner, identifier, confirmed=False)
                if public is not None:
                    public.pending_deletions.add(identifier)
                try:
                    result = await upstream_request(client, "DELETE", client.protocol.conversation_url(identifier))
                    if client.protocol.is_public and result.status_code != 204:
                        raise HTTPException(502, "Напарник не подтвердил удаление беседы.")
                except ConversationMissing:
                    pass
            record_conversation(identifier)
            await complete_state_change(_confirm_deleted(request.app, client, mode, owner, identifier))
    except (sqlite3.Error, OSError, AgentStorageError):
        raise HTTPException(503, "Не удалось сохранить состояние удаления беседы.") from None
    except ApiError as error:
        raise HTTPException(error.status_code, error.message) from None


async def reconcile_deletions(app, client, mode: str) -> None:
    journal = app.state.request_journal
    owner = upstream_owner(client.protocol)
    public = getattr(client, "public", None)
    loaded = False
    loading = asyncio.Lock()

    async def load_deletions() -> dict:
        nonlocal loaded
        async with loading:
            if loaded:
                return {}
            deletions = await journal.conversation_deletions(mode, owner)
            for identifier, timestamp in deletions.items():
                if timestamp is not None:
                    _mark_deleted(app, client, identifier)
                elif public is not None:
                    public.pending_deletions.add(identifier)
            loaded = True
            for identifier, timestamp in deletions.items():
                if timestamp is not None:
                    try:
                        await _purge(app, client, identifier)
                    except AgentStorageError as error:
                        logger.warning("Не удалось очистить состояние удалённой беседы (%s).", error.reason)
            return deletions

    async def resolve_pending(identifier: str) -> None:
        with public.lock_dialog(identifier, deletion=True) if public is not None else nullcontext():
            try:
                await read_conversation(client, identifier)
            except ConversationMissing:
                await complete_state_change(_confirm_deleted(app, client, mode, owner, identifier))
            else:
                await journal.clear_pending_deletion(mode, owner, identifier)
                if public is not None:
                    public.pending_deletions.discard(identifier)

    async def verify_on_read(identifier: str) -> None:
        try:
            if not loaded:
                await load_deletions()
            if identifier in public.pending_deletions:
                await resolve_pending(identifier)
        except (HTTPException, sqlite3.Error, OSError, AgentStorageError):
            raise ApiError(
                "Не удалось сверить удаление беседы. Повторите запрос позже.", 503,
                {"upstream_error_type": "conversation_deletion_unavailable"},
            ) from None

    if public is not None:
        public.verify_pending_deletion = verify_on_read
        state = getattr(app.state, "agent_continuations", None)
        if state is not None and state.public is public:
            state.store.verify_pending_deletion = verify_on_read

    try:
        deletions = await load_deletions()
    except (sqlite3.Error, OSError):
        logger.warning("Не удалось прочитать состояние удалённых бесед.")
        return
    for identifier, deleted_at in deletions.items():
        if deleted_at is not None:
            continue
        try:
            await resolve_pending(identifier)
        except (ApiError, HTTPException, sqlite3.Error, OSError, AgentStorageError) as error:
            logger.warning("Не удалось сверить удаление беседы (%s).", type(error).__name__)
