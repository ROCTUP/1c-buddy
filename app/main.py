"""FastAPI entrypoint for OpenAI-compatible gateway to 1C.ai"""

from contextlib import AsyncExitStack, asynccontextmanager
import logging
import os
import sys

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from starlette._utils import get_route_path

from . import __version__
from .agent_api import invalid_request, request_id
from .agent_continuations import open_agent_continuations
from .agent_replay import TurnReplayDeliveryMiddleware
from .agent_state import AGENT_STATE_PATH, AgentStorageError
from .admin.router import STATIC_DIR as ADMIN_STATIC_DIR, router as admin_router
from .routes_openai import openai_agent_error, public_router as public_conversation_router, router as openai_router
from .routes_anthropic import anthropic_error, router as anthropic_router
from .routes_responses import router as responses_router
from .mcp.http_transport import router as mcp_router, shutdown_mcp_state
from .chat.router import chat_mcp_list_tools, chat_stream, router as chat_router
from .browser_access import BrowserAccessMiddleware
from .conversation_actions import reconcile_deletions
from .config import get_settings
from .http_client import env_proxy_configured
from .onec_client import OneCApiClient
from .request_journal import RequestJournal, RequestJournalMiddleware
from .request_trace import TraceHub
from . import request_journal
from .transport_logging import install_request_metadata_filters

# Configure logging
log_level = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, log_level, logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger(__name__)
install_request_metadata_filters()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # on startup
    logger.info("Starting 1C Buddy v%s - Gateway for code.1c.ai", __version__)

    # Debug logging for OpenAI API status
    settings = get_settings()
    logger.info("1C.ai upstream API mode: %s", settings.ONEC_AI_API_MODE)
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(f"OpenAI-compatible API: {'enabled' if settings.OPENAI_COMPAT_API_KEY else 'disabled (OPENAI_COMPAT_API_KEY not set)'}")

    # Outgoing TLS/proxy policy. Never log proxy URLs, credentials or CA paths.
    if settings.SSL_VERIFY:
        if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
            logger.info("Custom CA bundle configured for outgoing HTTPS requests")
    else:
        logger.warning("TLS certificate verification is disabled for outgoing HTTPS requests")

    if env_proxy_configured():
        logger.info("Outgoing proxy configured (environment or system settings)")

    try:
        async with AsyncExitStack() as resources:
            upstream_token = settings.ONEC_AI_TOKEN.strip()
            parts = upstream_token.split(None, 1)
            app.state.request_trace = TraceHub((
                upstream_token, parts[1] if len(parts) == 2 and parts[0].lower() == "bearer" else "",
                settings.OPENAI_COMPAT_API_KEY or "",
                *(item.get_secret_value().strip() for item in
                  (settings.ADMIN_TOKEN, settings.CHAT_ACCESS_TOKEN, settings.MCP_ACCESS_TOKEN) if item),
            ))
            app.state.request_journal = await resources.enter_async_context(
                RequestJournal(request_journal.REQUEST_LOG_PATH, settings.REQUEST_LOG_RETENTION_DAYS).opened(),
            )
            client = getattr(app.state, "onec_client", None)
            if client is None:
                client = app.state.onec_client = OneCApiClient(settings)
            if settings.public_agent_api_enabled:
                assert client.public is not None
                try:
                    app.state.agent_continuations = await resources.enter_async_context(
                        open_agent_continuations(client.public, AGENT_STATE_PATH),
                    )
                except AgentStorageError as error:
                    raise RuntimeError(
                        f"Не удалось открыть или восстановить {AGENT_STATE_PATH} ({error.reason})."
                    ) from None
            await reconcile_deletions(app, client, settings.ONEC_AI_API_MODE)
            yield
    finally:
        logger.info("Shutting down gateway")
        app.state.request_trace = None
        app.state.request_journal = None
        app.state.agent_continuations = None
        client = getattr(app.state, "onec_client", None)
        app.state.onec_client = None
        if client is not None:
            try:
                await client.close()
                logger.info("HTTP client closed successfully")
            except Exception as error:
                logger.error("Error closing HTTP client (%s)", type(error).__name__)
        await shutdown_mcp_state(app)

class GatewayApplication(FastAPI):
    def build_middleware_stack(self):
        # Starlette's 500 handler sends its response from outside the registered
        # middleware. Observe that send as well as normal route responses.
        return RequestJournalMiddleware(super().build_middleware_stack())


app = GatewayApplication(
    title="Service Gateway for code.1c.ai",
    version=__version__,
    description="Exposes endpoints backed by code.1c.ai",
    lifespan=lifespan,
)

# Optional CORS for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
)

app.add_middleware(BrowserAccessMiddleware)
app.add_middleware(TurnReplayDeliveryMiddleware)

# Keep validation diagnostics independent of the request body.
@app.exception_handler(RequestValidationError)
async def handle_validation_exception(request: Request, exc: RequestValidationError):
    path = get_route_path(request.scope)
    if path in ("/v1/chat/completions", "/v1/messages"):
        errors = exc.errors()
        detail = max(errors, key=lambda item: len(item.get("loc", ())), default={}) if path == "/v1/messages" else (
            errors[0] if errors else {}
        )
        identifiers = detail.get("loc", ())
        param = identifiers[1] if len(identifiers) > 1 and isinstance(identifiers[1], str) else None
        if path == "/v1/messages" and param == "messages":
            for key in identifiers[2:]:
                if isinstance(key, int):
                    param += f"[{key}]"
                elif key in ("content", "role", "type", "text", "name", "id", "input", "tool_use_id", "is_error"):
                    param += f".{key}"
        error = invalid_request("Некорректный запрос." if param is None else f"Некорректное поле {param}.", param)
        logger.info("Validation error on %s request_id=%s", path, request_id(request))
        if path == "/v1/messages":
            return anthropic_error(error, request_id(request))
        return openai_agent_error(error)
    endpoint = request.scope.get("endpoint")
    if path.startswith("/admin/") or endpoint in (chat_mcp_list_tools, chat_stream):
        return JSONResponse(
            {"message": "Неверные параметры запроса."}, status_code=422,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
    logger.warning("422 validation error on %s %s", request.method, path)
    return await request_validation_exception_handler(request, exc)

# Mount OpenAI-compatible routes only if API key is configured
settings = get_settings()
if settings.OPENAI_COMPAT_API_KEY:
    app.include_router(openai_router)
    logger.info("OpenAI-compatible API routes mounted")
    if settings.public_agent_api_enabled:
        app.include_router(public_conversation_router)
        app.include_router(anthropic_router)
        app.include_router(responses_router)
        logger.info("Anthropic Messages and OpenAI Responses API routes mounted")
else:
    logger.debug("OpenAI-compatible API routes disabled (OPENAI_COMPAT_API_KEY not set)")

# Serve Chat UI static assets
app.mount(
    "/chat/static",
    StaticFiles(directory=os.path.join(os.path.dirname(__file__), "chat", "static")),
    name="chat-static",
)
# Mount Chat routes
app.include_router(chat_router)

app.mount("/admin/static", StaticFiles(directory=ADMIN_STATIC_DIR), name="admin-static")
app.include_router(admin_router)

# Mount MCP Streamable HTTP endpoint
app.include_router(mcp_router)

@app.get("/", include_in_schema=False)
async def root(request: Request):
    return RedirectResponse(url=request.scope.get("root_path", "").rstrip("/") + "/chat", status_code=307)

@app.get("/health")
async def health():
    return {"status": "ok", "version": __version__}

def main():
    """Entry point for the application"""
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=6002)

if __name__ == "__main__":
    main()
