"""Shared factory for outgoing HTTP clients (TLS and proxy policy)."""

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Optional
from urllib.request import getproxies

import anyio
import httpx

from .config import Settings, get_settings
from .request_observation import canonical_uuid
from .request_trace import RequestTrace, current_trace, trace_json, trace_label
from .token_usage import read_measurement


_TRACE_EXCHANGE = "onec.trace.exchange"


@dataclass(slots=True)
class _NaparnikExchange:
    trace: RequestTrace
    number: int
    started: float
    conversation: str | None
    confirmed: bool = False
    logged_error: bool = False

    def emit(self, kind: str, **fields) -> None:
        self.trace.emit(kind, conversation=self.conversation, exchange=self.number, **fields)


async def _trace_upstream_request(request: httpx.Request) -> None:
    trace = current_trace.get()
    if trace is None or trace.closed:
        return
    url = request.url
    raw_path = url.raw_path.partition(b"?")[0].decode("ascii")
    base, boundary, suffix = raw_path.rpartition("/conversations/")
    conversation = None
    path = raw_path
    if boundary and suffix and base.endswith(("/public/v1", "/chat_api/v1")):
        raw_uuid, separator, operation = suffix.partition("/")
        conversation = canonical_uuid(raw_uuid)
        known_operation = operation if operation in ("", "messages", "compact", "title", "context_tokens") else "{operation}"
        path = base + "/conversations/" + (conversation or "{uuid}") + separator + known_operation
        trace.touched.add(conversation)
    trace.exchange_count += 1
    exchange = _NaparnikExchange(trace, trace.exchange_count, time.monotonic(), conversation)
    request.extensions[_TRACE_EXCHANGE] = exchange
    exchange.emit(
        "upstream_request", upstream_method=request.method,
        destination=trace.redact(f"{url.scheme}://{url.netloc.decode('ascii')}{path}"),
    )
    _trace_upstream_body(exchange, request, None)


def _trace_upstream_body(exchange: _NaparnikExchange, request: httpx.Request, conversation: str | None) -> None:
    trace = exchange.trace
    conversation_only = conversation is not None
    if not trace.interested_in_body(conversation, conversation_only=conversation_only):
        return
    if request.headers.get("content-type", "").partition(";")[0] != "application/json":
        return
    try:
        body = request.content
    except httpx.RequestNotRead:
        return
    if body:
        trace.emit("upstream_body", exchange=exchange.number, conversation=conversation, body=trace_json(body),
                   details_only=True, conversation_only=conversation_only)


async def _trace_upstream_headers(response: httpx.Response) -> None:
    if (exchange := response.request.extensions.get(_TRACE_EXCHANGE)) is not None:
        exchange.emit("upstream_status", http_status=response.status_code,
                      duration_ms=round((time.monotonic() - exchange.started) * 1000))


def naparnik_trace_hooks() -> dict:
    return {"request": [_trace_upstream_request], "response": [_trace_upstream_headers]}


def trace_naparnik_error(error: httpx.RequestError) -> None:
    if current_trace.get() is None:
        return
    try:
        exchange = error.request.extensions.get(_TRACE_EXCHANGE)
    except RuntimeError:
        return
    if exchange is not None and not exchange.logged_error:
        exchange.logged_error = True
        exchange.emit("upstream_error", error_type=type(error).__name__,
                      duration_ms=round((time.monotonic() - exchange.started) * 1000))


def _trace_exchange(response: httpx.Response) -> _NaparnikExchange | None:
    if current_trace.get() is None:
        return None
    try:
        return response.request.extensions.get(_TRACE_EXCHANGE)
    except RuntimeError:
        return None


def trace_naparnik_confirm(response: httpx.Response, identifier: str, data: dict | None = None) -> None:
    exchange = _trace_exchange(response)
    if exchange is None:
        return
    conversation = canonical_uuid(identifier)
    if exchange.conversation not in (None, conversation):
        return
    exchange.trace.touched.add(conversation)
    exchange.conversation = conversation
    exchange.confirmed = True
    if conversation is not None:
        _trace_upstream_body(exchange, response.request, conversation)
    if data is not None and exchange.trace.interested_in_body(conversation):
        exchange.emit("upstream_packet", packet_type="json", body=data, details_only=True)


def trace_naparnik_packet(response: httpx.Response, data: dict | None, *, category: str | None = None) -> None:
    exchange = _trace_exchange(response)
    if exchange is None:
        return
    if data is None or "error" in data or "error_type" in data:
        exchange.emit("upstream_error", error_type=category or ("invalid_sse" if data is None else "upstream_error"))
        return
    content = data.get("content")
    calls = content.get("tool_calls") if isinstance(content, dict) else None
    rendered = data.get("render_info")
    delta = data.get("content_delta")
    names = []
    packet_type = "delta"
    if isinstance(calls, list) and calls:
        packet_type = "tool_calls"
        for item in calls[:32]:
            function = item.get("function") if isinstance(item, dict) else None
            if isinstance(function, dict) and (name := trace_label(function.get("name"))):
                names.append(name)
    elif data.get("role") == "tool":
        packet_type = "tool_results"
        if isinstance(rendered, list):
            names = [name for item in rendered[:32]
                     if isinstance(item, dict) and (name := trace_label(item.get("tool_name")))]
    elif isinstance(delta, dict) and delta.get("tool_call_id"):
        packet_type = "tool_progress"
        if name := trace_label(delta.get("name")):
            names.append(name)
    elif data.get("finished") is True:
        packet_type = "finished"
    role = data.get("role")
    fields = {"packet_type": packet_type, "role": role if role in ("user", "assistant", "tool", "system") else None}
    if names:
        fields["tools"] = [exchange.trace.redact(name) for name in names]
    if data.get("finished") is True:
        fields.update(read_measurement(data))
    if exchange.confirmed and exchange.trace.interested_in_body(exchange.conversation):
        exchange.emit("upstream_packet", body=data, fragment=data.get("finished") is not True,
                      details_only=packet_type == "delta", **fields)
    elif packet_type != "delta":
        exchange.emit("upstream_packet", **fields)


class _PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    def __init__(self, endpoint: httpx.URL, addresses: tuple[str, ...], *, verify: bool):
        super().__init__(verify=verify, trust_env=True)
        self._endpoint = endpoint
        self._tls_hostname = endpoint.raw_host.decode("ascii").split("%", 1)[0]
        self._destinations = tuple(
            endpoint.copy_with(host=f"[{address}]" if ":" in address else address)
            for address in addresses
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url != self._endpoint:
            raise httpx.ConnectError("Request does not match the pinned endpoint.", request=request)
        for index, destination in enumerate(self._destinations):
            # HTTPX keeps the original authority for cookies and response metadata.
            # Only the transport receives the numeric destination.
            outgoing = httpx.Request(
                request.method, destination, headers=request.headers, stream=request.stream,
                extensions={**request.extensions, "sni_hostname": self._tls_hostname},
            )
            try:
                response = await super().handle_async_request(outgoing)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Connection setup failed before the request was sent.
                if index == len(self._destinations) - 1:
                    raise
                continue
            self._destinations = (destination,)
            return response
        raise httpx.ConnectError("The endpoint has no checked addresses.", request=request)


def create_async_http_client(
    *,
    settings: Optional[Settings] = None,
    pinned_endpoint: tuple[httpx.URL, tuple[str, ...]] | None = None,
    **kwargs,
) -> httpx.AsyncClient:
    """Create an AsyncClient with the application-wide TLS and proxy policy.

    trust_env=True lets httpx honour HTTP_PROXY/HTTPS_PROXY/ALL_PROXY/NO_PROXY
    and SSL_CERT_FILE/SSL_CERT_DIR. A pinned endpoint uses a direct transport
    to checked addresses and still uses the environment's CA.
    """
    current_settings = settings or get_settings()
    if pinned_endpoint is not None:
        kwargs["transport"] = _PinnedAsyncHTTPTransport(*pinned_endpoint, verify=current_settings.SSL_VERIFY)
    return httpx.AsyncClient(
        verify=current_settings.SSL_VERIFY,
        trust_env=True,
        **kwargs,
    )


class _ProtectedResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream):
        self._stream = stream
        self._closing: asyncio.Task[None] | None = None

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._stream.__aiter__()

    async def aclose(self) -> None:
        if self._closing is None:
            # HTTPX can start closing at EOF inside a cancellable read.
            self._closing = asyncio.create_task(self._stream.aclose())
        with anyio.CancelScope(shield=True):
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                # Task.cancel() bypasses the AnyIO shield. Join the in-flight
                # close before the caller releases its conversation or pool.
                while not self._closing.done():
                    try:
                        await asyncio.shield(self._closing)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not self._closing.cancelled():
                    self._closing.exception()
                raise


def protect_stream_close(response: httpx.Response) -> None:
    if not response.is_closed and isinstance(response.stream, httpx.AsyncByteStream):
        response.stream = _ProtectedResponseStream(response.stream)


async def close_stream_response(response: httpx.Response) -> None:
    with anyio.CancelScope(shield=True):
        if response.is_closed and isinstance(response.stream, _ProtectedResponseStream):
            await response.stream.aclose()
        else:
            await response.aclose()


async def iter_sse_data(response: httpx.Response) -> AsyncIterator[str]:
    lines: list[str] = []
    async for line in response.aiter_lines():
        if not line and lines:
            yield "\n".join(lines)
            lines.clear()
        elif line.startswith("data:"):
            lines.append(line[5:].removeprefix(" "))
    if lines:
        yield "\n".join(lines)


def env_proxy_configured() -> bool:
    """True if httpx would actually route outgoing traffic through a proxy.

    Mirrors httpx._utils.get_environment_proxies() without depending on its
    private API: NO_PROXY=* disables every proxy route, and only the
    http/https/all schemes create a route at all ("no" is a bypass list).
    """
    proxies = getproxies()
    no_proxy = [host.strip() for host in proxies.get("no", "").split(",")]
    if "*" in no_proxy:
        return False
    return any(proxies.get(scheme) for scheme in ("http", "https", "all"))
