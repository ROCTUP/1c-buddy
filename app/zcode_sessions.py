"""Interpret ZCode routing headers without using request or trace IDs as chat IDs."""

from pydantic import BaseModel
from starlette.datastructures import Headers

from .agent_sessions import (
    CLAUDE_HEADERS, HARNESS_COMPACT, HARNESS_SESSION, SESSION_HEADER,
    header_value, session_digest,
)


_SESSION_TYPE = "x-zcode-session-type"
_SOURCE = "x-zcode-query-source"
_OTHER_ORIGINS = (*CLAUDE_HEADERS, HARNESS_SESSION, HARNESS_COMPACT)


def competing_origin(headers: Headers) -> bool:
    return any(header_value(headers, name) is not None for name in _OTHER_ORIGINS)


class ZCodeOrigin(BaseModel):
    session: str | None = None
    kind: str | None = None
    source: str | None = None
    session_type: str | None = None
    ambiguous: bool = False

    @property
    def scope(self) -> str | None:
        if self.session is not None and self.kind is not None:
            return session_digest(f"zcode:{self.kind}:{self.source}:{self.session_type}:{self.session}")
        return None

    @property
    def tracked(self) -> bool:
        return not self.ambiguous and self.session is not None and (self.kind, self.source) in (
            ("main", "main_turn"), ("subagent", "subagent"),
        )

    def agrees(self, saved: "ZCodeOrigin") -> bool:
        return not self.ambiguous and all(
            observed is None or observed == expected
            for observed, expected in (
                (self.session, saved.session), (self.session_type, saved.session_type), (self.source, saved.source),
            )
        )


def zcode_origin(headers: Headers) -> ZCodeOrigin | None:
    if _SESSION_TYPE not in headers and _SOURCE not in headers:
        return None
    session = header_value(headers, SESSION_HEADER)
    session_type, source = header_value(headers, _SESSION_TYPE), header_value(headers, _SOURCE)
    kind = session_type
    if source and source not in ("main_turn", "subagent"):
        kind = "service"
    elif kind not in (None, "main", "subagent"):
        kind = "service"
    elif kind is None and source in ("main_turn", "subagent"):
        kind = "main" if source == "main_turn" else "subagent"
        session_type = kind
    ambiguous = any(
        name in headers and header_value(headers, name) is None for name in (SESSION_HEADER, _SESSION_TYPE, _SOURCE)
    )
    return ZCodeOrigin(
        session=session_digest(session) if session else None, kind=kind, source=source,
        session_type=session_type, ambiguous=ambiguous,
    )


def zcode_routing(headers: Headers) -> ZCodeOrigin | None:
    origin = zcode_origin(headers)
    if origin is not None and competing_origin(headers):
        return origin.model_copy(update={"kind": "service", "ambiguous": True})
    return origin


def zcode_result_agrees(headers: Headers, saved: ZCodeOrigin) -> bool:
    origin = zcode_origin(headers)
    if origin is not None:
        return origin.agrees(saved)
    if SESSION_HEADER not in headers:
        return True
    session = header_value(headers, SESSION_HEADER)
    return session is not None and session_digest(session) == saved.session
