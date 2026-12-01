"""Wire formats of the two 1C.ai APIs."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from .config import Settings
from .http_client import trace_naparnik_error
from .onec_models import ApiError, ConversationRequest, MessageRequest


PUBLIC_RESERVED_TOOL_NAMES = frozenset({"TodoWrite"})

_PUBLIC_ERRORS = {
    "no_token": (401, "Public API Напарника требует ключ."),
    "invalid_token": (401, "Public API Напарника отклонил ключ шлюза."),
    "token_not_found": (401, "Public API Напарника не нашёл ключ шлюза."),
    "budget_exceeded": (402, "Лимит Напарника исчерпан."),
    "no_active_tariff": (402, "У ключа Напарника нет активного тарифа."),
    "access_denied": (403, "Public API Напарника отказал в доступе."),
    "user_conversation_conflict": (403, "Диалог недоступен для ключа Напарника."),
    "resource_not_found": (404, "Диалог или сообщение не найдено."),
    "conflict": (409, "В диалоге уже идёт генерация или его состояние изменилось."),
    "validation": (422, "Public API Напарника отклонил параметры запроса."),
    "insufficient_context": (424, "Для запроса недостаточно контекста."),
    "rate_limit_exceeded": (429, "Слишком много запросов к Public API Напарника."),
    "internal": (500, "Внутренняя ошибка Public API Напарника."),
    "connection": (500, "Не удалось установить соединение на стороне Напарника."),
    "database": (500, "Ошибка хранилища на стороне Напарника."),
    "llm": (500, "Модель Напарника недоступна."),
}


def public_api_error(body: Any, status: int | None = None) -> ApiError:
    error_type = body.get("error_type") if isinstance(body, dict) else None
    if not isinstance(error_type, str) or error_type not in _PUBLIC_ERRORS:
        error_type = "upstream_error"
    _, message = _PUBLIC_ERRORS.get(error_type, (None, "Ошибка запроса к Public API Напарника."))
    data: dict[str, Any] = {"upstream_error_type": error_type}
    detail = body.get("error") if isinstance(body, dict) else None
    if (
        error_type == "validation" and isinstance(detail, str)
        and detail.startswith("Tool name(s) ") and detail.endswith(" are reserved for server tools")
    ):
        message = "Имя функции зарезервировано Напарником. Укажите другое имя."
        data["param"] = "tools"
    if status is not None:
        data["upstream_status"] = status
    return ApiError(message, status, data)


def public_error_status(error: ApiError) -> int | None:
    """Resolve an SSE error category while preserving the original HTTP status."""
    known = _PUBLIC_ERRORS.get(error.data.get("upstream_error_type"))
    if error.status_code is None and known is not None:
        return known[0]
    return error.status_code


def public_message_not_saved(error: ApiError) -> bool:
    status = error.data.get("upstream_status")
    if error.data.get("request_not_sent") is True or status == 413:
        return True
    documented = _PUBLIC_ERRORS.get(error.data.get("upstream_error_type"))
    return documented is not None and status == documented[0] and 400 <= documented[0] < 500


async def check_public_response(response: httpx.Response) -> None:
    if response.is_success:
        return
    await response.aread()
    try:
        body = response.json()
    except ValueError:
        body = None
    raise public_api_error(body, response.status_code)


def public_json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ApiError("Public API Напарника вернул некорректный JSON.", 502)
    return body


def public_network_error(error: httpx.RequestError) -> ApiError:
    trace_naparnik_error(error)
    # HTTPX reports proxy negotiation failures before sending the upstream request.
    before_send = isinstance(
        error, (httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError),
    )
    phase = {"request_not_sent": True} if before_send else {}
    if isinstance(error, httpx.TimeoutException):
        return ApiError(
            "Public API Напарника не ответил вовремя.", 504,
            {**phase, "upstream_error_type": "upstream_timeout"},
        )
    return ApiError(
        "Не удалось подключиться к Public API Напарника.", 502,
        {**phase, "upstream_error_type": "upstream_connection_error"},
    )


def _public_language(value: str) -> str:
    aliases = {"russian": "ru", "english": "en", "ru": "ru", "en": "en"}
    language = aliases.get(value.strip().lower())
    if language is None:
        raise ApiError(
            "Для языка интерфейса и комментариев Public API укажите ru или en.", 422,
            {"upstream_error_type": "validation"},
        )
    return language


class OneCProtocol:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.is_public = settings.ONEC_AI_API_MODE == "public"
        self.base_url = settings.ONEC_AI_BASE_URL.rstrip("/")
        self.api_url = self.base_url + ("/public/v1" if self.is_public else "/chat_api/v1")

    def headers(self) -> dict[str, str]:
        settings = self.settings
        if self.is_public:
            token = settings.ONEC_AI_TOKEN.strip()
            parts = token.split(None, 1)
            if parts and parts[0].lower() == "bearer":
                token = parts[1] if len(parts) == 2 else ""
            return {
                "Accept": "application/json",
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            }
        return {
            "Accept": "*/*",
            "Accept-Charset": "ISO-8859-1,utf-8;q=0.7,*;q=0.7",
            "Accept-Encoding": "gzip, inflate",
            "Accept-Language": "en-us;q=0.8,en;q=0.7",
            "Authorization": settings.ONEC_AI_TOKEN,
            "Content-Type": "application/json",
            "Origin": settings.ONEC_AI_BASE_URL,
            "Referer": f"{settings.ONEC_AI_BASE_URL}/chat/",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "Session-Id": "",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/620.1 (KHTML, like Gecko) JavaFX/17 Version/18.4 Safari/620.1"
            ),
        }

    def conversations_url(self) -> str:
        return self.api_url + ("/conversations" if self.is_public else "/conversations/")

    def conversation_url(self, conversation_id: str) -> str:
        return self.api_url + "/conversations/" + quote(conversation_id, safe="")

    def messages_url(self, conversation_id: str) -> str:
        return self.conversation_url(conversation_id) + "/messages"

    def conversation_payload(self, programming_language: str | None) -> dict[str, Any]:
        settings = self.settings
        if not self.is_public:
            return ConversationRequest(
                is_chat=True,
                skill_name="custom",
                ui_language=settings.ONEC_AI_UI_LANGUAGE,
                programming_language=programming_language or settings.ONEC_AI_PROGRAMMING_LANGUAGE,
            ).model_dump()
        ui_language = _public_language(settings.ONEC_AI_UI_LANGUAGE)
        script_language = _public_language(settings.ONEC_AI_SCRIPT_LANGUAGE.strip() or ui_language)
        language = (programming_language or "").strip() or settings.ONEC_AI_PROGRAMMING_LANGUAGE.strip()
        return {
            "ui_language": ui_language,
            "programming_language": "1c" if language.lower() in ("", "bsl", "1c") else language,
            "script_language": script_language,
        }

    def user_payload(
        self,
        message: str,
        parent_uuid: str | None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if self.is_public:
            payload: dict[str, Any] = {"role": "user", "parent_uuid": parent_uuid, "content": message}
            if tools is not None:
                payload["tools"] = tools
            return payload
        payload = MessageRequest.from_instruction(message, parent_uuid=parent_uuid).model_dump()
        if tools:
            payload["content"]["tools"].extend(tools)
        return payload
