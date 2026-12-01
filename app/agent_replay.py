"""Durable replies for operations the normal conversation router identifies as repeats."""

import hashlib
import json
import logging
from contextlib import nullcontext
from dataclasses import asdict
from typing import Any

from fastapi import Request
from starlette._utils import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .agent_continuations import AgentContinuations, AgentToolProgress, outcome_message
from .agent_state import AgentStorageError, StoredGroup, TurnReplayWrite, complete_state_change, text_digest
from .onec_models import ApiError
from .onec_public import PublicToolAttempt
from .request_observation import record_conversation
from .request_trace import trace_step


_REPLAY_HEADERS = (
    "x-session-id", "x-parent-session-id", "x-1c-conversation-id", "x-1c-create-new-session",
    "x-claude-code-session-id", "x-claude-code-agent-id", "x-claude-code-request-class",
    "x-claude-code-compaction", "x-claude-code-context-compacted",
    "x-deepseek-harness-session-id", "x-deepseek-harness-compact", "x-zcode-query-source", "x-zcode-session-type",
)
_API_PATHS = frozenset({"/v1/chat/completions", "/v1/messages", "/v1/responses"})
logger = logging.getLogger(__name__)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class TurnReplay:
    def __init__(self, state: AgentContinuations, protocol: str, fingerprint: str):
        self.state = state
        self.store = state.store
        self.protocol = protocol
        self.fingerprint = fingerprint
        self.proof: dict[str, Any] | None = None
        self.delivery: tuple[str, str] | None = None
        self.result_metadata: dict[str, dict[str, Any]] = {}
        self.source_group: str | None = None
        self.explicit_conversation: str | None = None
        self.explicit_parent: str | None = None
        self._locked_reply: tuple[str, dict[str, Any]] | None = None
        self._wire_content: str | None = None
        self._parents: dict[str, str] = {}
        self._branch_head: str | None = None
        self._finished: set[str] = set()
        self._branch_valid = True
        self._batches: list[dict[str, Any]] = []
        self._batches_valid = True

    def note_results(self, messages) -> None:
        for message in messages:
            for result in message.results:
                details = {
                    key: value for key in ("status", "structured_content", "details")
                    if (value := getattr(result, key)) is not None
                }
                if details:
                    self.result_metadata[result.id] = details

    async def sending(self, conversation: str, payload: dict[str, Any]) -> None:
        if self.proof is not None and self.proof["conversation"] == conversation and self.proof["role"] == payload["role"]:
            return
        dialog = await self.store.dialog(conversation)
        if dialog is None and self.source_group is None and self.explicit_conversation != conversation and payload["role"] == "user":
            return
        self._wire_content = text_digest(payload["content"]) if payload["role"] == "user" else None
        self._parents.clear()
        self._finished.clear()
        self._branch_head = payload.get("parent_uuid")
        self._branch_valid = True
        self.proof = {
            "conversation": conversation, "parent": payload.get("parent_uuid"), "role": payload["role"],
            "wire_digest": text_digest(_json(payload)),
            "tools": [tool["name"] for tool in payload.get("tools") or ()],
            "generation": dialog.generation if dialog is not None else None,
            "operation": dialog.request_digest if dialog is not None else None,
            "source_group": self.source_group,
        }
        await complete_state_change(self.store.save_turn_replay(self._record(self.proof)))

    def _record(self, proof: dict[str, Any], reply: dict[str, Any] | None = None) -> TurnReplayWrite:
        return TurnReplayWrite(self.protocol, self.fingerprint, proof["conversation"], proof, reply)

    async def abandoned(self) -> None:
        if self.proof is not None:
            await complete_state_change(self.store.discard_turn_intent(self._record(self.proof)))
            self.proof = None

    async def observe(self, event: dict[str, Any]) -> None:
        proof = self.proof
        identifier, role, parent = event.get("uuid"), event.get("role"), event.get("parent_uuid")
        if proof is None or not isinstance(identifier, str) or not identifier or role not in (None, "user", "assistant", "tool"):
            return
        if role == "user":
            if proof["role"] != "user":
                self._branch_valid = False
                return
            content = event.get("content")
            if isinstance(content, dict):
                content = content.get("content")
            if (
                ("parent_uuid" in event and parent != proof["parent"])
                or (isinstance(content, str) and text_digest(content) != self._wire_content)
                or ("accepted" in proof and proof["accepted"] != identifier)
            ):
                self._branch_valid = False
            if self._branch_valid and event.get("finished") is True and "accepted" not in proof:
                proof["accepted"] = identifier
                self._branch_head = identifier
                self._finished.add(identifier)
                await complete_state_change(self.store.save_turn_replay(self._record(proof)))
            return
        if isinstance(parent, str) and parent:
            same_parent = self._parents.setdefault(identifier, parent) == parent
            if not same_parent or parent not in self._finished and parent != self._branch_head:
                self._branch_valid = False
            if role in (None, "assistant") and identifier not in self._finished and parent != self._branch_head:
                self._branch_valid = False
        if event.get("finished") is True and identifier not in self._finished:
            self._finished.add(identifier)
            self._branch_head = identifier

    def snapshot(
        self, step, parent: str | None, *, calls=None, group: str | None = None, deferred: bool = False,
    ) -> TurnReplayWrite | None:
        if self.proof is None or self.proof["conversation"] != step.conversation_id:
            return None
        parent_proven = (parent or step.limited_at) in self._finished or (
            deferred and group is not None and self.proof["role"] == "tool" and bool(self._batches)
        )
        if not self._branch_valid or not self._batches_valid or not parent_proven or (
            self.proof["role"] == "user" and "accepted" not in self.proof
        ):
            return None
        external_calls = step.calls if calls is None else calls
        proof = {
            **self.proof, "end": parent, "limited_at": step.limited_at,
            "group": group, "batches": self._batches, "deferred": deferred,
            "published_calls": [call.id for call in external_calls],
        }
        reply = {
            "id": step.id, "model": step.model, "tracked": step.tracked, "input_tokens": step.input_tokens,
            "initial_input_tokens": step.initial_input_tokens, "text": step.text, "blocks": step.blocks,
            "calls": [asdict(call) for call in external_calls], "finish_reason": "tools" if external_calls else step.finish_reason,
            "block_tokens": step._block_tokens, "usage": step.upstream_usage,
            "result_metadata": self.result_metadata,
        }
        return self._record(proof, reply)

    def confirmed_batch(self, attempt: PublicToolAttempt) -> None:
        parent, pending = attempt.result_branch()
        if parent is None and not pending:
            self._batches_valid = False
        self._batches.append(attempt.model_dump())

    def committed(self, record: TurnReplayWrite | None) -> None:
        if record is not None and record.reply is not None:
            self.delivery = (record.conversation, record.reply["id"])

    async def recover(self, error: ApiError) -> tuple[str, dict[str, Any]] | None:
        conversation = error.data.get("replay_conversation")
        if error.status_code != 409 or not isinstance(conversation, str):
            return None
        if self._locked_reply is not None and self._locked_reply[0] == conversation:
            return self._locked_reply if await self.store.conversation_available(conversation) else None
        saved = await self._read_reply(conversation, current=False)
        if saved is None:
            if (group := error.data.get("replay_group")) is not None:
                updated = await self.recheck_group(group)
                error.message = outcome_message(updated)
        return saved

    async def recover_current(
        self, conversation: str | None, *, requested_parent: str | None = None,
    ) -> tuple[str, dict[str, Any]] | None:
        self.explicit_conversation = conversation
        self.explicit_parent = requested_parent
        if conversation is None:
            return None
        return await self._read_reply(conversation, current=True, requested_parent=requested_parent)

    async def _read_reply(
        self, conversation: str, *, current: bool, requested_parent: str | None = None, locked: bool = False,
    ) -> tuple[str, dict[str, Any]] | None:
        if not await self.store.conversation_available(conversation):
            return None
        public = self.state.public
        if not locked and conversation in public.active_dialogs():
            if current:
                raise ApiError(
                    "В этом диалоге уже отправляется сообщение.", 409, {"upstream_error_type": "conversation_busy"},
                )
            return None
        with nullcontext() if locked else public.lock_dialog(conversation, read_replay=True):
            saved = await self.store.turn_replay(self.protocol, self.fingerprint, conversation, current=current)
            if saved is None:
                return None
            proof, reply = saved
            if requested_parent is not None and proof.get("parent") != requested_parent:
                return None
            if reply is None:
                if proof.get("source_group") is not None:
                    return None
                raise ApiError(
                    "Исход отправки неизвестен. Продолжите с актуальной историей беседы.", 409,
                    {"upstream_error_type": "tool_continuation_conflict", "terminal_conflict": True},
                )
            if current and requested_parent is None and proof.get("generation") is None and proof.get("group") is None:
                parent = await public.parent(conversation, None, recheck=True)
                if parent != (proof.get("end") or proof.get("limited_at")):
                    return None
        metadata = reply.get("result_metadata", {})
        if any(
            metadata.get(identifier, {}).get(field) != value
            for identifier, fields in self.result_metadata.items() for field, value in fields.items()
        ):
            return None
        self.delivery = (conversation, reply["id"])
        record_conversation(conversation)
        trace_step("routing", decision="saved_reply")
        return conversation, reply

    async def verify_locked(self, conversation: str) -> None:
        if conversation != self.explicit_conversation:
            return
        self._locked_reply = await self._read_reply(
            conversation, current=True, requested_parent=self.explicit_parent, locked=True,
        )
        if self._locked_reply is not None:
            raise replay_conflict(ApiError("Ответ на этот запрос уже сохранён.", 409), conversation)

    async def recheck_group(self, group: StoredGroup) -> StoredGroup:
        if group.reconciliation is None or group.conversation_id in self.state.public.active_dialogs():
            return group
        if not await self.store.has_turn_intent(self.protocol, self.fingerprint, group):
            return group
        if not await self.store.conversation_available(group.conversation_id):
            return group
        try:
            with self.state.public.lock_dialog(group.conversation_id, read_replay=True):
                return await AgentToolProgress(self.state, group).recheck_settled()
        except ApiError as error:
            if error.data.get("upstream_error_type") == "conversation_busy":
                return group
            raise ApiError(
                "Не удалось повторно сверить результаты инструментов. Повторите запрос позже.",
                504 if error.status_code == 504 else 503,
                {"upstream_error_type": "tool_reconciliation_unavailable"},
            ) from None


def start_turn_replay(request: Request, protocol: str, body) -> TurnReplay | None:
    state = getattr(request.app.state, "agent_continuations", None)
    if state is None:
        return None
    content = body.model_dump(exclude={"stream", "stream_options", "dsh_session_log"})
    headers = [request.headers.getlist(name) for name in _REPLAY_HEADERS]
    try:
        fingerprint = hashlib.sha256(_json([content, headers]).encode()).hexdigest()
    except (ValueError, UnicodeError):
        return None
    replay = TurnReplay(state, protocol, fingerprint)
    request.state.turn_replay = replay
    return replay


def replay_conflict(error: ApiError, conversation: str, *, group: StoredGroup | None = None) -> ApiError:
    error.data["replay_conversation"] = conversation
    if group is not None:
        error.data["replay_group"] = group
    return error


class TurnReplayDeliveryMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or get_route_path(scope) not in _API_PATHS:
            await self.app(scope, receive, send)
            return

        status = None
        streaming = False
        terminal = False
        failed = False

        async def send_and_confirm(message: Message) -> None:
            nonlocal status, streaming, terminal, failed
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
                streaming = any(
                    key == b"content-type" and value.startswith(b"text/event-stream") for key, value in message["headers"]
                )
                return
            if status != 200 or message["type"] != "http.response.body":
                return
            body = message.get("body", b"")
            if streaming:
                terminal = terminal or body.startswith((
                    b"data: [DONE]", b"event: message_stop\n", b"event: response.completed\n",
                    b"event: response.incomplete\n",
                ))
                failed = failed or body.startswith((b'data: {"error":', b"event: error\n", b"event: response.failed\n"))
            if message.get("more_body", False) or (streaming and (not terminal or failed)) or not (body or streaming):
                return
            replay = scope.get("state", {}).get("turn_replay")
            if replay is not None and replay.delivery is not None:
                try:
                    await complete_state_change(replay.store.turn_delivered(
                        replay.protocol, replay.fingerprint, *replay.delivery,
                    ))
                except AgentStorageError as error:
                    logger.warning("Не удалось отметить доставку ответа (%s).", error.reason)

        await self.app(scope, receive, send_and_confirm)
