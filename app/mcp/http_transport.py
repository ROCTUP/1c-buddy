from __future__ import annotations

import hmac
import logging
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

from .. import __version__
from .constants import MCP_SERVER_NAME
from .models import (
    JsonRpcRequest,
    JsonRpcResponse,
    JsonRpcError,
    InitializeParams,
    InitializeResult,
    ToolsCallParams,
    ToolsListResult,
)
from .session import McpSessionStore, validate_origin
from .handlers import McpHandlers, ToolNotFoundError
from .upstream_tools_client import McpUpstreamToolsClient
from ..onec_models import ApiError
from ..config import get_settings
from ..http_client import trace_naparnik_error
from ..request_observation import record_failure, record_mcp_method
from ..request_trace import offer_client_json


def _require_mcp_access(request: Request) -> None:
    setting = get_settings().MCP_ACCESS_TOKEN
    expected = setting.get_secret_value().strip() if setting else ""
    if not expected:
        return
    parts = request.headers.get("authorization", "").split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not hmac.compare_digest(
        expected.encode("utf-8"), parts[1].encode("utf-8"),
    ):
        raise HTTPException(401, "Требуется токен доступа MCP.", headers={"WWW-Authenticate": "Bearer"})


router = APIRouter(dependencies=[Depends(_require_mcp_access)])


def _get_session_store(request: Request) -> McpSessionStore:
    store: Optional[McpSessionStore] = getattr(request.app.state, "mcp_session_store", None)
    if store is None:
        # TTL for MCP sessions: 1 hour default
        store = McpSessionStore(ttl_seconds=3600)
        request.app.state.mcp_session_store = store
    return store


def _get_mcp_upstream_client(request: Request) -> McpUpstreamToolsClient:
    client: Optional[McpUpstreamToolsClient] = getattr(
        request.app.state, "mcp_upstream_client", None
    )
    if client is None:
        client = McpUpstreamToolsClient()
        request.app.state.mcp_upstream_client = client
    return client


async def shutdown_mcp_state(app) -> None:
    """Release what this router lazily put on app.state.

    The router owns the creation of these objects, so it owns their disposal
    too. Both app shells — app.main and the minimal one in the MCP-only wheel —
    call this instead of each carrying its own copy of the state keys.
    """
    client: Optional[McpUpstreamToolsClient] = getattr(app.state, "mcp_upstream_client", None)
    if client is not None:
        try:
            await client.close()
            logger.info("MCP upstream client closed successfully")
        except Exception as e:
            logger.error("Error closing MCP upstream client (%s)", type(e).__name__)


def _jsonrpc_error(id_value: Any, code: int, message: str, data: Any = None, http_status: int = 200) -> JSONResponse:
    record_failure()
    body = JsonRpcResponse(
        jsonrpc="2.0",
        id=id_value,
        error=JsonRpcError(code=code, message=message, data=data),
    ).model_dump(exclude_none=True)
    return JSONResponse(status_code=http_status, content=body)


def _bad_request(message: str, data: Any = None) -> JSONResponse:
    # Transport error (invalid HTTP usage) → 400 without JSON-RPC id
    body = JsonRpcResponse(
        jsonrpc="2.0",
        id=None,
        error=JsonRpcError(code=-32600, message=message, data=data),
    ).model_dump(exclude_none=True)
    return JSONResponse(status_code=400, content=body)


def _api_error_data(err: ApiError, *, is_public: bool) -> Dict[str, Any]:
    data: Dict[str, Any] = dict(err.data or {})
    if not is_public and err.status_code is not None and "upstream_status" not in data:
        data["upstream_status"] = err.status_code
    if "detail" not in data:
        data["detail"] = str(err)
    return data


@router.post("/mcp")
async def mcp_endpoint(request: Request, response: Response):
    # Origin validation for DNS rebinding mitigation
    if not validate_origin(request):
        return JSONResponse(status_code=403, content={"error": "Forbidden origin"})

    # Parse JSON body
    try:
        payload: Dict[str, Any] = await request.json()
        if not isinstance(payload, dict):
            return _bad_request("Request body must be a single JSON-RPC object (dict).")
    except (ValueError, UnicodeError):
        return _bad_request("Invalid JSON.")
    offer_client_json(payload)

    # Distinguish message types
    is_request = "method" in payload
    has_id = "id" in payload and payload.get("id") is not None
    is_notification = is_request and not has_id
    is_response_from_client = ("result" in payload or "error" in payload) and not is_request
    if isinstance(payload.get("method"), str):
        record_mcp_method(payload["method"])

    # Per spec: accept client notifications/responses with 202 and no body
    if is_response_from_client or (is_notification and payload.get("method") != "initialize"):
        return Response(status_code=202)

    # Handle JSON-RPC request
    if is_request:
        # Try to parse as JsonRpcRequest
        try:
            req = JsonRpcRequest(**payload)
        except Exception:
            return _bad_request("Invalid JSON-RPC request object.")

        method = req.method
        req_id = req.id  # may be None for notification (but we handled non-initialize notification above)

        # Initialize handshake (no session required)
        if method == "initialize":
            # Create session - no version negotiation
            store = _get_session_store(request)
            sess = store.create(protocol_version="")

            # Build result
            try:
                params = InitializeParams(**(req.params or {}))
            except Exception:
                return _jsonrpc_error(req_id, -32602, "Invalid params for initialize")

            handlers = McpHandlers(_get_mcp_upstream_client(request), store)
            # Use protocol version from params or default
            result: InitializeResult = await handlers.initialize(params, params.protocolVersion or "")

            # Transport headers
            response.headers["MCP-Session-Id"] = sess.session_id

            json_response = JSONResponse(
                status_code=200,
                content=JsonRpcResponse(jsonrpc="2.0", id=req_id, result=result.model_dump()).model_dump(exclude_none=True),
            )
            json_response.headers["MCP-Session-Id"] = sess.session_id
            return json_response

        # Everything else requires a valid session
        session_id = request.headers.get("mcp-session-id")
        if not session_id:
            return _bad_request("Missing Mcp-Session-Id header.")

        store = _get_session_store(request)
        sess = store.get(session_id)
        if not sess:
            # Per spec: 404 for unknown/expired session
            return JSONResponse(status_code=404, content={"error": "Unknown or expired session"})

        # Dispatch methods
        client = _get_mcp_upstream_client(request)
        is_public = client.settings.ONEC_AI_API_MODE == "public"
        handlers = McpHandlers(client, store)

        if method == "initialized":
            if req_id is None:
                # Notification acknowledged
                return Response(status_code=202)
            # Per JSON-RPC, requests with id must get a response
            return _jsonrpc_error(req_id, -32600, "'initialized' must be sent as a notification")

        if method == "tools/list":
            try:
                result: ToolsListResult = await handlers.tools_list()
                return JSONResponse(
                    status_code=200,
                    content=JsonRpcResponse(jsonrpc="2.0", id=req_id, result=result.model_dump()).model_dump(exclude_none=True),
                )
            except ApiError as e:
                return _jsonrpc_error(
                    req_id, -32603, "Internal error", _api_error_data(e, is_public=is_public),
                )
            except Exception as e:
                return _jsonrpc_error(req_id, -32603, "Internal error", {"detail": str(e)})

        if method == "tools/call":
            try:
                params = ToolsCallParams(**(req.params or {}))
            except Exception:
                return _jsonrpc_error(req_id, -32602, "Invalid params for tools/call")

            try:
                result = await handlers.tools_call(params, session_id)
                return JSONResponse(
                    status_code=200,
                    content=JsonRpcResponse(jsonrpc="2.0", id=req_id, result=result.model_dump()).model_dump(exclude_none=True),
                )
            except ToolNotFoundError:
                return _jsonrpc_error(req_id, -32601, "Tool not found", {"name": params.name})
            except ApiError as e:
                return _jsonrpc_error(
                    req_id, -32603, "Internal error", _api_error_data(e, is_public=is_public),
                )
            except Exception as e:
                if isinstance(e, httpx.RequestError):
                    trace_naparnik_error(e)
                return _jsonrpc_error(req_id, -32603, "Internal error", {"detail": str(e)})

        # Unknown method
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    # Not a request/notification/response we understand
    return _bad_request("Unsupported JSON-RPC message type.")
@router.get("/mcp")
async def mcp_get(request: Request):
    # Return server info for discovery
    if not validate_origin(request):
        return JSONResponse(status_code=403, content={"error": "Forbidden origin"})

    # Return endpoint info
    return JSONResponse(status_code=200, content={
        "name": MCP_SERVER_NAME,
        "version": __version__,
        "endpoint": "/mcp"
    })
