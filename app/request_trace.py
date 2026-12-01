"""Process-local observation of gateway requests. Shared with the MCP clients."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import islice
from uuid import uuid4


_QUEUE_SIZE = 256
_JSON_BYTES = 256 * 1024
_PREVIEW_BYTES = 32 * 1024
_PREVIEW_OMITTED = "[Превью крупного значения опущено]"
_REDACTED = "[скрыто]"
_FRAGMENT = "[текстовый фрагмент скрыт]"
_MISSING = object()
_LABEL = re.compile(r"[a-zA-Z0-9_.:/-]{1,160}\Z")
_KEY = re.compile(r"[^a-z0-9]")
_AUTH_VALUE = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s,;\"'<>]+")
_TEXT_SECRET = re.compile(
    r"""(?i)(\b(?:api[-_ ]?key|(?:access|auth|bearer|refresh|id)[-_ ]?token|password|passwd|"""
    r"""(?:deletion|secret|private)[-_ ]?key|client[-_ ]?secret)["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]<>]+)"""
)
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>`]+")
_FRAME_END = re.compile(rb"\r?\n\r?\n")
_FRAME_TAIL = re.compile(rb"[\r\n]{1,3}\Z")
_SECRETS = frozenset({
    "authorization", "authorizationheader", "proxyauthorization", "cookie", "setcookie", "headers",
    "accesskey", "credentials", "privatekey", "sessionid", "deletionkey",
})
_FRAGMENTS = frozenset({"partialjson", "contentdelta", "delta", "requestmarkdown"})
_FRAGMENT_UUIDS = frozenset({"uuid", "parentuuid"})


def trace_label(value: object) -> str | None:
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else None


def trace_json(body: bytes) -> object:
    if len(body) <= _JSON_BYTES:
        try:
            data = json.loads(body)
            if isinstance(data, (dict, list)):
                return data
        except (ValueError, RecursionError):
            pass
    return _PREVIEW_OMITTED


def _url_without_credentials(match: re.Match[str]) -> str:
    scheme, _, address = match.group().partition("://")
    address = address.split("?", 1)[0].split("#", 1)[0]
    authority, separator, path = address.partition("/")
    return scheme + "://" + authority.rsplit("@", 1)[-1] + separator + path


def _ordered_secrets(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(set(filter(None, values)), key=len, reverse=True))


def _redact(value: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        value = value.replace(secret, _REDACTED)
    value = _AUTH_VALUE.sub(r"\1 " + _REDACTED, value)
    value = _TEXT_SECRET.sub(r"\1" + _REDACTED, value)
    return _URL.sub(_url_without_credentials, value)


def _sse(event: dict) -> bytes:
    text = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return b"event: trace\ndata: " + text.encode("utf-8", errors="backslashreplace") + b"\n\n"


@dataclass(frozen=True, slots=True)
class TraceFilter:
    channel: str | None = None
    protocol: str | None = None
    conversation: str | None = None
    details: bool = False

    def matches_route(self, channel: str, protocol: str | None) -> bool:
        return (self.channel is None or self.channel == channel) and (self.protocol is None or self.protocol == protocol)

    def matches_conversation(self, conversation: str | None, *, conversation_only: bool = False) -> bool:
        if self.conversation is None:
            return not conversation_only
        return self.conversation == conversation


@dataclass(eq=False, slots=True)
class TraceSubscriber:
    filters: TraceFilter
    queue: asyncio.Queue[bytes] = field(default_factory=lambda: asyncio.Queue(_QUEUE_SIZE))
    dropped: int = 0

    def put(self, packet: bytes) -> None:
        if self.queue.full():
            self.queue.get_nowait()
            self.dropped += 1
        self.queue.put_nowait(packet)


class TraceHub:
    def __init__(self, secrets: tuple[str, ...] = ()):
        self._secrets = _ordered_secrets(secrets)
        self._subscribers: set[TraceSubscriber] = set()
        self._worker = uuid4().hex
        self._sequence = 0

    def subscribe(self, filters: TraceFilter) -> TraceSubscriber:
        subscriber = TraceSubscriber(filters)
        self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: TraceSubscriber) -> None:
        self._subscribers.discard(subscriber)

    def listeners(self, channel: str, protocol: str | None):
        return (item for item in self._subscribers if item.filters.matches_route(channel, protocol))

    def redact(self, value: str) -> str:
        return _redact(value, self._secrets)

    def _preview(self, value: object, *, fragment: bool, secrets: tuple[str, ...]) -> object:
        remaining = _PREVIEW_BYTES

        def visit(item: object, depth: int, key: str = "") -> object:
            nonlocal remaining
            if depth >= 12 or remaining <= 0:
                return _PREVIEW_OMITTED
            remaining -= 32
            if key in _SECRETS or key.endswith(("apikey", "password", "passwd", "token", "secret", "secretkey")):
                return _REDACTED
            if key in _FRAGMENTS:
                return _FRAGMENT
            if key in ("b64json", "base64"):
                return _PREVIEW_OMITTED
            if isinstance(item, dict):
                result = {}
                encoded = item.get("type") == "base64" or item.get("encoding") == "base64"
                for name, child in islice(item.items(), 64):
                    if remaining <= 0:
                        break
                    name = name if isinstance(name, str) and len(name) <= 160 else _PREVIEW_OMITTED
                    remaining -= len(name)
                    normal = _KEY.sub("", name.lower())
                    result[_redact(name, secrets)] = _PREVIEW_OMITTED if normal == "data" and encoded else visit(child, depth + 1, normal)
                if len(result) < len(item):
                    result["…"] = _PREVIEW_OMITTED
                return result
            if isinstance(item, list):
                result = []
                for child in islice(item, 48):
                    if remaining <= 0:
                        break
                    result.append(visit(child, depth + 1))
                if len(result) < len(item):
                    result.append(_PREVIEW_OMITTED)
                return result
            if isinstance(item, str):
                if fragment and (depth != 1 or key not in _FRAGMENT_UUIDS or (item and trace_label(item) is None)):
                    return _FRAGMENT
                if len(item) > min(remaining, 8192) or item.startswith("data:"):
                    return _PREVIEW_OMITTED
                if key == "arguments" or item.lstrip().startswith(("{", "[")):
                    try:
                        nested = json.loads(item)
                    except (ValueError, RecursionError):
                        if key == "arguments":
                            return _REDACTED
                    else:
                        if isinstance(nested, (dict, list)):
                            return visit(nested, depth + 1)
                cleaned = _redact(item, secrets)
                remaining -= len(cleaned)
                return cleaned
            if item is None or isinstance(item, bool):
                return item
            if isinstance(item, int) and item.bit_length() <= 64:
                return item
            if isinstance(item, float) and math.isfinite(item):
                return item
            return _PREVIEW_OMITTED

        return visit(value, 0)

    def publish(self, event: dict, body: object, *, fragment: bool, details_only: bool, conversation_only: bool,
                secrets: tuple[str, ...]) -> None:
        targets = [
            item for item in self.listeners(event["channel"], event["protocol"])
            if item.filters.matches_conversation(event["conversation_id"], conversation_only=conversation_only)
        ]
        detail_targets = {item for item in targets if item.filters.details}
        if details_only:
            targets = list(detail_targets)
        if not targets:
            return
        self._sequence += 1
        event["id"] = f"{self._worker}:{self._sequence}"
        plain = _sse(event)
        detailed = None
        if body is not _MISSING and detail_targets:
            detailed = _sse({**event, "body": self._preview(body, fragment=fragment, secrets=secrets)})
            if len(detailed) > _PREVIEW_BYTES:
                detailed = _sse({**event, "body": _PREVIEW_OMITTED})
        for item in targets:
            item.put(detailed if detailed is not None and item in detail_targets else plain)


class RequestTrace:
    def __init__(self, hub: TraceHub, *, method: str, path: str, started: float, **fields):
        self.hub = hub
        self.fields = {**fields, "method": method, "path": path}
        self.started = started
        self.conversation: str | None = None
        # None marks work with an identifier outside the UUID filter.
        self.touched: set[str | None] = set()
        self.exchange_count = 0
        self.client_input: object = _MISSING
        self._secrets = hub._secrets
        self._client_buffer = bytearray()
        self._client_conversation: str | None = None
        self._client_packet_incomplete = False
        self.closed = False

    def redact(self, value: str) -> str:
        return _redact(value, self._secrets)

    def emit(self, kind: str, *, conversation: str | None = None, body: object = _MISSING,
             fragment: bool = False, details_only: bool = False, conversation_only: bool = False, **fields) -> None:
        if self.closed:
            return
        self.hub.publish({
            **self.fields, **fields, "kind": kind, "conversation_id": conversation,
            "at": time.time(), "elapsed_ms": round((time.monotonic() - self.started) * 1000),
        }, body, fragment=fragment, details_only=details_only, conversation_only=conversation_only, secrets=self._secrets)

    def interested_in_body(self, conversation: str | None, *, conversation_only: bool = False) -> bool:
        return not self.closed and any(
            item.filters.details and item.filters.matches_conversation(conversation, conversation_only=conversation_only)
            for item in self.hub.listeners(self.fields["channel"], self.fields["protocol"])
        )

    def confirm(self, conversation: str | None) -> None:
        self.touched.add(conversation)
        if conversation == self.conversation:
            return
        self.conversation = conversation
        if conversation is not None:
            self.emit("conversation", conversation=conversation)

    def unique_conversation(self) -> str | None:
        return self.conversation if len(self.touched) == 1 else None

    def offer_input(self, body: dict | list, *, secrets: Iterable[str] = ()) -> None:
        if self.closed:
            return
        extra = tuple(filter(None, secrets))
        if extra:
            self._secrets = _ordered_secrets((*self._secrets, *extra))
        if self.interested_in_body(None):
            self.emit("client_body", body=body, details_only=True)
        if any(item.filters.details and item.filters.conversation is not None
               for item in self.hub.listeners(self.fields["channel"], self.fields["protocol"])):
            self.client_input = body

    def finish_input(self, status: int | None) -> None:
        body, self.client_input = self.client_input, _MISSING
        conversation = self.unique_conversation()
        if body is not _MISSING and conversation and status not in (401, 403):
            self.emit("client_body", conversation=conversation, body=body, details_only=True, conversation_only=True)

    def close(self) -> None:
        self.closed = True
        self._secrets = ()
        self.client_input = _MISSING
        self._client_buffer.clear()

    def client_packet(self, body: bytes, content_type: str, *, more_body: bool) -> None:
        conversation = self.unique_conversation()
        if not self.interested_in_body(conversation):
            if content_type == "text/event-stream":
                self._discard_client_sse(body)
            elif body and content_type == "application/json":
                self._client_buffer.clear()
                self._client_conversation = None
                self._client_packet_incomplete = True
            return
        if not self._client_buffer and not self._client_packet_incomplete:
            self._client_conversation = conversation
        elif self._client_conversation != conversation:
            # A frame spanning a change of conversation belongs only to the whole request.
            self._client_conversation = None
        if content_type == "application/json":
            if len(self._client_buffer) + len(body) > _JSON_BYTES:
                self._client_packet_incomplete = True
                self._client_buffer.clear()
            elif not self._client_packet_incomplete:
                self._client_buffer.extend(body)
            if not more_body and (self._client_packet_incomplete or self._client_buffer):
                payload = _PREVIEW_OMITTED if self._client_packet_incomplete else trace_json(bytes(self._client_buffer))
                self.emit("client_packet", conversation=self._client_conversation, body=payload, details_only=True)
                self._client_buffer.clear()
        elif content_type == "text/event-stream":
            self._client_sse(body, conversation)

    def _discard_client_sse(self, body: bytes) -> None:
        if not body and not self._client_buffer:
            return
        # Only the trailing line breaks can complete the next frame boundary.
        ending = body[-4:] if len(body) >= 4 else bytes(self._client_buffer[-3:]) + body
        self._client_buffer.clear()
        self._client_conversation = None
        self._client_packet_incomplete = not ending.endswith((b"\n\n", b"\n\r\n"))
        if self._client_packet_incomplete and (tail := _FRAME_TAIL.search(ending)):
            self._client_buffer.extend(tail[0])

    def _client_sse(self, body: bytes, conversation: str | None) -> None:
        if len(self._client_buffer) + len(body) > _JSON_BYTES:
            self.emit("client_packet", conversation=self._client_conversation, body=_PREVIEW_OMITTED, details_only=True)
            self._discard_client_sse(body)
            return
        self._client_buffer.extend(body)
        start = 0
        for delimiter in _FRAME_END.finditer(self._client_buffer):
            if self._client_packet_incomplete:
                self._client_packet_incomplete = False
            else:
                self._client_frame(self._client_buffer[start:delimiter.start()], self._client_conversation)
            start = delimiter.end()
            self._client_conversation = conversation
        if start:
            del self._client_buffer[:start]
        elif self._client_packet_incomplete:
            self._discard_client_sse(b"")

    def _client_frame(self, frame: bytearray, conversation: str | None) -> None:
        lines = frame.splitlines()
        event = next((line[6:].strip().decode("ascii", errors="replace") for line in lines if line.startswith(b"event:")), "")
        data = b"\n".join(line[5:].lstrip(b" ") for line in lines if line.startswith(b"data:"))
        if data == b"[DONE]":
            self.emit("client_packet", conversation=conversation, packet_type="done", details_only=True)
        elif data:
            self.emit("client_packet", conversation=conversation, body=trace_json(data), details_only=True,
                      packet_type=trace_label(event), fragment=event in ("delta", "reasoning"))


current_trace = ContextVar[RequestTrace | None]("request_trace", default=None)


def offer_client_json(value: object, *, secrets: Iterable[str] = ()) -> None:
    if isinstance(value, (dict, list)) and (trace := current_trace.get()) is not None:
        trace.offer_input(value, secrets=secrets)


def trace_step(kind: str, **fields) -> None:
    if (trace := current_trace.get()) is not None:
        fields.setdefault("conversation", trace.conversation)
        trace.emit(kind, **fields)
