"""Private links and scoped sessions for the browser routes."""

from __future__ import annotations

import hmac
import time
from dataclasses import dataclass

from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import get_settings


PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


@dataclass(frozen=True)
class _BrowserSession:
    path: str
    cookie: str
    setting: str
    lifetime: int
    rolling: bool = False

    def signature(self, secret: bytes, expires: str) -> bytes:
        key = hmac.digest(secret, self.cookie.encode("ascii"), "sha256")
        return hmac.digest(key, expires.encode("ascii"), "sha256").hex().encode("ascii")

    def authenticated_until(self, request: Request, secret: bytes) -> int | None:
        expires, separator, signature = request.cookies.get(self.cookie, "").partition(".")
        if (
            separator and 0 < len(expires) <= 12
            and expires.isascii() and expires.isdecimal()
            and len(signature) == 64 and int(expires) > time.time()
            and hmac.compare_digest(self.signature(secret, expires), signature.encode("utf-8"))
        ):
            return int(expires)
        return None

    def issue(self, response: Response, request: Request, secret: bytes) -> None:
        expires = str(int(time.time()) + self.lifetime)
        response.set_cookie(
            self.cookie, expires + "." + self.signature(secret, expires).decode("ascii"),
            max_age=self.lifetime, path=request.scope.get("root_path", "").rstrip("/") + self.path, httponly=True,
            secure=request.url.scheme == "https", samesite="lax",
        )


_ADMIN = _BrowserSession("/admin", "onec_buddy_admin", "ADMIN_TOKEN", 24 * 3600)
_CHAT = _BrowserSession("/chat", "onec_buddy_chat", "CHAT_ACCESS_TOKEN", 30 * 24 * 3600, rolling=True)


class BrowserAccessMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = get_route_path(scope)
        session = next(
            (item for item in (_ADMIN, _CHAT) if path == item.path or path.startswith(item.path + "/")),
            None,
        )
        if session is None:
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        setting = getattr(get_settings(), session.setting)
        secret = setting.get_secret_value().strip().encode("utf-8") if setting else b""
        if request.method == "GET" and path in (session.path, session.path + "/"):
            tokens = request.query_params.getlist("token")
            if tokens:
                location = scope.get("root_path", "").rstrip("/") + session.path
                response = RedirectResponse(location, status_code=303, headers=PRIVATE_HEADERS)
                if secret and len(tokens) == 1 and hmac.compare_digest(secret, tokens[0].encode("utf-8")):
                    session.issue(response, request, secret)
                await response(scope, receive, send)
                return

        if not secret:
            if session is _ADMIN:
                await JSONResponse(
                    {"message": "Админка отключена."}, status_code=404, headers=PRIVATE_HEADERS,
                )(scope, receive, send)
            else:
                await self.app(scope, receive, send)
            return
        expires = session.authenticated_until(request, secret)
        if expires is None:
            await JSONResponse(
                {"message": "Откройте ссылку с токеном доступа."}, status_code=401, headers=PRIVATE_HEADERS,
            )(scope, receive, send)
            return
        if session is _ADMIN:
            request.state.admin_session_expires = expires

        async def send_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(PRIVATE_HEADERS)
                if session.rolling:
                    holder = Response()
                    session.issue(holder, request, secret)
                    headers.append("Set-Cookie", holder.headers["Set-Cookie"])
            await send(message)

        await self.app(scope, receive, send_private)
