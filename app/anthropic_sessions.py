"""Route Anthropic requests and track the client-visible branch of a Public dialog."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from time import time
from typing import Any, Literal

import anyio
from starlette.datastructures import Headers

from .agent_api import AgentMessage, FunctionCall, conflict, invalid_request
from .agent_continuations import AgentContinuations
from .agent_history import AgentHistoryTurn, digest_history, digest_parent_operation, extend_tool_history, history_reply
from .agent_replay import replay_conflict
from .agent_sessions import (
    CLAUDE_HEADERS as _CLAUDE_ROUTING_HEADERS, HARNESS_COMPACT as _HARNESS_COMPACT,
    HARNESS_SESSION as _HARNESS_SESSION, ClientSession, client_session, separate_client_history,
    header_value as _hint, session_identifier as _identifier,
)
from .agent_state import (
    AgentStorageError, AgentDialog, AnthropicOrigin, AgentReply, AnthropicResultContext,
    AgentToolHistory, StoredGroup, complete_state_change, text_digest,
)
from .onec_models import ApiError, ConversationSession


_CLASSES = {"main", "auxiliary", "compaction", "subagent", "workflow"}
_CLAUDE_COMPACTION_PREFIX = "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools."
_CLAUDE_COMPACTION_FORMATS = {
    "- Your entire response must be plain text: a <summary> block.",
    "- Your entire response must be plain text: an <analysis> block followed by a <summary> block.",
}
_REJECTED_BEFORE_STREAM = {
    (401, "no_token"), (401, "invalid_token"), (401, "token_not_found"),
    (402, "budget_exceeded"), (402, "no_active_tariff"), (403, "access_denied"),
    (403, "user_conversation_conflict"), (409, "conflict"), (422, "validation"),
    (424, "insufficient_context"), (429, "rate_limit_exceeded"),
}


@dataclass(frozen=True)
class _PreparedPost:
    dialog: AgentDialog
    session: ConversationSession
    client_tool_names: frozenset[str]


def _request_digest(system: str, history: str) -> str:
    return text_digest(system + history)


def _new_context() -> ApiError:
    return conflict("Контекст диалога недоступен. Начните новый диалог с полной клиентской историей.")


class AnthropicTurn:
    def __init__(
        self, headers: Headers, system: str, system_present: bool, *, show_thinking: bool,
        harness_purpose: Literal["compaction", "auxiliary"] | None = None,
    ):
        if _hint(headers, _HARNESS_COMPACT) == "1":
            harness_purpose = "compaction"
        request_class = _hint(headers, "x-claude-code-request-class")
        if request_class not in _CLASSES:
            request_class = None
        if "x-claude-code-agent-id" in headers and request_class in (None, "main"):
            request_class = "subagent"
        session_id = _hint(headers, "x-claude-code-session-id")
        agent_id = _hint(headers, "x-claude-code-agent-id")
        claude_hints = any(name in headers for name in _CLAUDE_ROUTING_HEADERS)
        harness_hints = _HARNESS_SESSION in headers or _HARNESS_COMPACT in headers
        harness_session = _hint(headers, _HARNESS_SESSION)
        self._result_identities = []
        if session_id or agent_id:
            self._result_identities.append(("claude", text_digest(session_id) if session_id else None))
        if harness_session:
            self._result_identities.append(("deepseek", text_digest(harness_session)))
        if (harness_session and not claude_hints) or harness_purpose is not None:
            provider = "deepseek"
            request_class = harness_purpose if harness_purpose is not None else request_class
            origin_session = harness_session if not claude_hints else None
            origin_agent = None
        else:
            provider = "claude" if session_id or agent_id or request_class is not None else None
            origin_session = session_id
            origin_agent = agent_id
        self.origin = AnthropicOrigin(
            request_class=request_class, session_id=text_digest(origin_session) if origin_session else None,
            agent_id=text_digest(origin_agent) if origin_agent else None, provider=provider,
        )
        self.side_request = request_class in _CLASSES - {"main"}
        self.harness_compaction = harness_purpose == "compaction"
        self._claude_binding = not harness_hints and provider != "deepseek"
        self.explicit = headers.getlist("x-1c-conversation-id")
        self.create_new = (_hint(headers, "x-1c-create-new-session") or "").lower() == "true"
        self.without_class = self._claude_binding and bool(session_id) and not (self.explicit or self.create_new) and not any(
            name in headers for name in _CLAUDE_ROUTING_HEADERS[1:]
        )
        self.compacted = self._claude_binding and request_class == "main" and session_id is not None and _hint(
            headers, "x-claude-code-context-compacted",
        ) in ("auto", "manual", "reactive", "idle")
        self.system = system
        self.system_present = system_present
        self.show_thinking = show_thinking
        self.system_digest = text_digest(system)
        selected = client_session(headers)
        shared = selected if selected and selected.family == "shared" and not separate_client_history(headers) else None
        self._history_enabled = not (self.explicit or self.create_new) and (
            shared is not None or (not claude_hints and (not harness_hints or harness_session is not None))
        )
        self._history_session = (
            ClientSession(family="deepseek", session_id=text_digest(harness_session)) if harness_session else shared
        )
        self.dialog: AgentDialog | None = None
        self.short_history: list[AgentMessage] | None = None
        self.generation: int | None = None
        self.history_digest: str | None = None
        self.suffix_digest: str | None = None
        self.replay_history_digest: str | None = None
        self.request_digest: str | None = None
        self.applied_compaction: str | None = None
        self.compaction_source: AgentDialog | None = None
        self.previous_main: AgentDialog | None = None
        self.decision = "standalone"
        self._adopt_main = False
        self._split = 0
        self._prefix_digest = digest_history([])
        self._full_digest: str | None = None
        self._prepared_post: _PreparedPost | None = None
        self._exact_tool_history = False

    @property
    def session_id(self) -> str | None:
        if self._claude_binding and self.origin.request_class == "main" and (self.create_new or not self.explicit):
            return self.origin.session_id
        return None

    @property
    def automatic_session(self) -> str | None:
        if self.explicit or self.create_new:
            return None
        return self.origin.session_id if self.without_class else self.session_id

    @property
    def tracked_user(self) -> bool:
        return not self.side_request and bool(self.explicit or self.create_new or self.automatic_session)

    def history_turn(self) -> AgentHistoryTurn | None:
        if not self.side_request and self._history_enabled:
            return AgentHistoryTurn("anthropic", system=self.system, client_session=self._history_session)
        return None

    def prepare_compaction(self, history: list[AgentMessage], tail_index: int) -> int:
        tail = history[tail_index]
        if (
            self.origin.request_class is None
            and tail.text.startswith(_CLAUDE_COMPACTION_PREFIX)
            and any(line in _CLAUDE_COMPACTION_FORMATS for line in tail.text.splitlines())
        ):
            self.origin = self.origin.model_copy(update={"request_class": "compaction"})
            self.side_request = True
            self.without_class = False

        if self.origin.request_class == "compaction" and tail.role == "tool":
            # Claude Code can append the summary prompt to the last tool results in one user message.
            if tail.text.strip():
                history[tail_index] = replace(tail, text="")
                history.insert(tail_index + 1, AgentMessage("user", tail.text))
                return tail_index + 1
            if self.harness_compaction:
                raise invalid_request("Запрос на сжатие требует пользовательского текста.", "messages")
        return tail_index

    def explicit_dialog(self, *, results: bool = False) -> str | None:
        if not self.explicit:
            return None
        value = self.explicit[0]
        uuid = value.removeprefix("public:")
        if len(self.explicit) == 1 and value.startswith("public:") and _identifier(uuid) and uuid not in (".", ".."):
            return uuid
        if results:
            raise conflict("Указанный диалог не совпадает с ожидающей группой вызовов.")
        raise invalid_request("Укажите идентификатор диалога в формате public:<uuid>.", "X-1C-Conversation-Id")

    def prepare_user(self, history: list[AgentMessage], tail_index: int) -> None:
        split = tail_index
        while split and history[split - 1].role == "system":
            split -= 1
        self._split = split
        self._prefix_digest = digest_history(history[:split])
        self._full_digest = digest_history(history[split:], self._prefix_digest)
        self.history_digest = self._full_digest
        self.request_digest = _request_digest(self.system_digest, self._full_digest)
        self.decision = "new_context"

    async def select_user(self, state: AgentContinuations, history: list[AgentMessage]) -> None:
        if self.create_new:
            self.applied_compaction = self.request_digest if self.compacted else None
            return

        explicit_id = self.explicit_dialog()
        if explicit_id is not None:
            await self._select_explicit(state, history, explicit_id)
        else:
            await self._select_automatic(state, history)

    async def _select_explicit(
        self, state: AgentContinuations, history: list[AgentMessage], explicit_id: str,
    ) -> None:
        dialog = await state.store.anthropic_dialog(conversation_id=explicit_id)
        if dialog is None or dialog.state == "retired":
            raise _new_context()
        if dialog.conversation_id in state.public.active_dialogs():
            raise self._dialog_busy()
        if dialog.state == "waiting":
            raise replay_conflict(self._waiting(), dialog.conversation_id)
        if dialog.compact_pending or (self.compacted and dialog.compacted_digest != self.request_digest):
            raise _new_context()
        short = self._split == 0 and dialog.state != "empty"
        if not short and dialog.state != "empty" and dialog.request_digest == self.request_digest:
            self._reject_repeat(dialog)
        if dialog.state == "empty":
            self.dialog = dialog
            return
        if short and not self.system_present and dialog.system_digest is not None:
            self.system_digest = dialog.system_digest
        if dialog.state != "ready" or self.system_digest != dialog.system_digest or (
            not short and not self._matches_prefix(dialog)
        ):
            raise _new_context()
        self._continue_from(dialog, history)
        if short:
            assert dialog.history_digest is not None and self.short_history is not None
            self.history_digest = digest_history(self.short_history, dialog.history_digest)
            self.suffix_digest = digest_history(self.short_history)
            if dialog.replay_history_digest is not None:
                self.replay_history_digest = digest_history(self.short_history, dialog.replay_history_digest)
            self.request_digest = None

    async def _select_automatic(self, state: AgentContinuations, history: list[AgentMessage]) -> None:
        session = self.automatic_session
        assert session is not None and self.request_digest is not None
        dialogs = await state.store.anthropic_candidates(session)
        pointer = next((d for d in dialogs if self.session_id is not None and d.session_id == self.session_id), None)
        candidates = [dialog for dialog in dialogs if dialog.state != "retired"]
        current = pointer if pointer in candidates else None
        await self._check_unfinished(state, candidates, current, history)

        ready = [dialog for dialog in candidates if dialog.state == "ready" and self._matches_prefix(dialog)]
        related = current
        if len(ready) == 1 and (current is None or (current not in ready and ready[0].compact_pending)):
            related = ready[0]
        applied = any(
            dialog.compacted_digest == self.request_digest
            and (dialog.request_digest == self.request_digest or (dialog.state == "empty" and dialog.request_digest is None))
            and (current is None or dialog is current or dialog.provisional)
            for dialog in candidates
        )
        # An explicit new compacted context can have the same body as a previous completed turn.
        if (self.compacted and not applied) or (related is not None and related.compact_pending):
            self.applied_compaction = self.request_digest
            if related is not None and related.state == "ready":
                self.compaction_source = related
            return

        for dialog in candidates:
            if dialog.request_digest != self.request_digest:
                continue
            if dialog.state == "needs_context" or (dialog.state == "ready" and (
                not dialog.provisional or self.session_id is not None or dialog.compacted_digest == self.request_digest
            )):
                self._reject_repeat(dialog)

        if current is not None and current in ready:
            self._continue_from(current, history)
        elif current is None and len(ready) == 1:
            self._continue_from(ready[0], history)
        elif current is None and len(ready) > 1:
            self.decision = "ambiguous_history"
        else:
            empty = [d for d in candidates if d.state == "empty" and d.request_digest == self.request_digest]
            if len(empty) == 1:
                self.dialog = empty[0]
                self.decision = "empty_dialog"
            elif current is not None and current.state == "empty":
                self.dialog = current
            elif len(empty) > 1:
                self.decision = "ambiguous_history"
        self._adopt_main = self.session_id is not None and self.dialog is not None and self.dialog is not pointer
        if self._adopt_main:
            self.previous_main = pointer

    async def _check_unfinished(
        self, state: AgentContinuations, candidates: list[AgentDialog], current: AgentDialog | None,
        history: list[AgentMessage],
    ) -> None:
        active = state.public.active_dialogs()
        calls = {call.id for message in history for call in message.calls}
        previous_request = _request_digest(self.system_digest, self._prefix_digest)
        for dialog in candidates:
            relevant = dialog.request_digest == self.request_digest or self._matches_prefix(dialog)
            if (relevant or dialog is current) and dialog.conversation_id in active:
                raise self._dialog_busy()
            if dialog.state == "sending" and relevant:
                self._reject_repeat(dialog)
            if dialog.group_id is None:
                continue
            if dialog.request_digest == self.request_digest:
                raise replay_conflict(self._waiting(), dialog.conversation_id)
            if relevant or dialog.request_digest == previous_request:
                raise self._waiting()
            if dialog is not current and dialog.system_digest not in (None, self.system_digest):
                continue
            context, identifiers = await state.store.waiting_anthropic_context(dialog.group_id)
            if dialog is current and calls.intersection(identifiers):
                raise self._waiting()
            if context is not None and context.system_digest == self.system_digest and (
                calls.intersection(identifiers) or self._prefix_digest == context.history_digest
            ):
                raise self._waiting()

    def _matches_prefix(self, dialog: AgentDialog) -> bool:
        return (
            dialog.parent_uuid is not None and dialog.system_digest == self.system_digest
            and self._prefix_digest in (dialog.history_digest, dialog.replay_history_digest)
        )

    def _continue_from(self, dialog: AgentDialog, history: list[AgentMessage]) -> None:
        self.dialog = dialog
        self.short_history = history[self._split:]
        self.decision = "history_match"

    @staticmethod
    def _reject_repeat(dialog: AgentDialog) -> None:
        if dialog.state == "sending":
            error = conflict("Исход отправки неизвестен. Начните новый ход с клиентским контекстом.")
        else:
            error = conflict("Этот ход уже был принят. Продолжите с новым сообщением или начните новый диалог.")
        raise replay_conflict(error, dialog.conversation_id)

    @staticmethod
    def _dialog_busy() -> ApiError:
        return conflict("В этом диалоге уже выполняется ход.", terminal=False)

    @staticmethod
    def _waiting() -> ApiError:
        return conflict("Диалог ждёт результаты инструментов.", terminal=False)

    def new_dialog(self) -> AgentDialog:
        return AgentDialog(
            "", session_id=self.session_id, client_session_digest=self.automatic_session or self.session_id,
            system_digest=self.system_digest, request_digest=self.request_digest,
            compacted_digest=self.applied_compaction, provisional=self.without_class,
        )

    async def before_parent(self, state: AgentContinuations) -> None:
        dialog = self.dialog
        assert dialog is not None
        current = await state.store.anthropic_dialog(conversation_id=dialog.conversation_id)
        if current is None or (
            current.generation != dialog.generation or current.state != dialog.state
            or current.parent_uuid != dialog.parent_uuid
            or current.client_session_digest != dialog.client_session_digest or current.compact_pending != dialog.compact_pending
            or (self.session_id is not None and current.session_id != dialog.session_id)
        ):
            raise conflict("Диалог изменился. Повторите запрос с актуальной историей.", terminal=False)

    async def before_post(
        self, state: AgentContinuations, names: set[str], parent: str | None, session: ConversationSession,
        *, text: str, tools: list[dict[str, Any]], choice: str,
    ) -> None:
        dialog = self.dialog
        assert dialog is not None
        if dialog.parent_uuid != parent:
            raise ApiError("Родительское сообщение диалога недоступно.", 409, {
                "upstream_error_type": "parent_unavailable",
            })
        original_names = frozenset(dialog.client_tool_names) | session.client_tool_names
        client_names = original_names | names
        updated = replace(
            dialog, generation=dialog.generation + 1, state="sending",
            request_digest=self.request_digest, client_tool_names=tuple(sorted(client_names)),
            system_digest=self.system_digest if dialog.state == "empty" else dialog.system_digest,
            provisional=dialog.provisional and self.short_history is None and not self._adopt_main,
            session_id=self.session_id if self._adopt_main else dialog.session_id,
        )
        expected_session = None if self._adopt_main else self.session_id
        parent_operation = None
        if dialog.routing != "legacy" and self.short_history is not None and parent is not None:
            digest = digest_parent_operation(self.system_digest, parent, self.short_history, text, tools, choice)
            parent_operation = parent, digest
        async def commit() -> None:
            saved = await state.store.update_dialog(
                dialog, updated, session_id=expected_session, previous_main=self.previous_main,
                parent_operation=parent_operation,
            )
            if saved is None:
                raise conflict("Диалог изменился. Повторите запрос с актуальной историей.", terminal=False)
            self._prepared_post = _PreparedPost(dialog, session, original_names)
            self.dialog = saved
            self.generation = saved.generation
            session.client_tool_names.update(client_names)

        try:
            await complete_state_change(commit())
            await anyio.lowlevel.checkpoint_if_cancelled()
        except asyncio.CancelledError:
            await self._restore_post(state, retire=False)
            raise

    async def user_rejected(self, state: AgentContinuations, error: ApiError) -> ApiError | None:
        dialog = self.dialog
        if dialog is None:
            return
        kind = error.data.get("upstream_error_type")
        external = error.data.get("upstream_status")
        unavailable = kind == "parent_unavailable" or (external, kind) == (404, "resource_not_found")
        declined = (
            external == 413 or (external, kind) in _REJECTED_BEFORE_STREAM
            or error.data.get("request_not_sent") is True
        )
        if not unavailable and not declined:
            return

        await self._restore_post(state, retire=unavailable)
        if not unavailable:
            return
        if self.automatic_session is None and self.session_id is None:
            return _new_context()
        self.dialog = None
        self.short_history = None
        self.history_digest = self._full_digest
        self.compaction_source = None
        self.previous_main = None
        self._adopt_main = False
        self.decision = "missing_parent"
        return None

    async def _restore_post(self, state: AgentContinuations, *, retire: bool) -> None:
        dialog, prepared = self.dialog, self._prepared_post
        if dialog is None or (prepared is None and not retire):
            return
        restored = dialog
        if prepared is not None:
            restored = replace(prepared.dialog, generation=dialog.generation)
        if retire:
            restored = replace(restored, state="retired")

        async def commit() -> None:
            saved = await state.store.update_dialog(
                dialog, restored, previous_main=self.previous_main, rollback=prepared is not None,
            )
            if saved is None:
                raise AgentStorageError("состояние диалога Anthropic изменилось при откате отправки")
            if prepared is not None:
                prepared.session.client_tool_names.clear()
                prepared.session.client_tool_names.update(prepared.client_tool_names)
            self.dialog = saved
            self._prepared_post = None

        await complete_state_change(commit())

    def accept_results(
        self, group: StoredGroup, history: list[AgentMessage], tail_index: int,
    ) -> AnthropicResultContext:
        assert group.checkpoint is not None
        followup = group.attempt.followup if group.attempt is not None else None
        saved = followup.context if followup is not None else None
        previous = saved.origin if saved is not None else group.checkpoint.origin
        incoming = self.origin
        context = group.checkpoint.dialog_context
        self._exact_tool_history = context is not None and context.assistant_message_digest is not None
        if previous is not None:
            provider = previous.provider
            if provider is None and (previous.session_id or previous.agent_id):
                provider = "claude"  # Checkpoints produced before provider names were stored.
            for hinted_provider, hinted_session in self._result_identities:
                if (provider and hinted_provider != provider) or (
                    previous.session_id and hinted_session and hinted_session != previous.session_id
                ):
                    raise conflict("Источник результатов не совпадает с ожидающей группой вызовов.")
            values = {}
            preserve_origin = self._exact_tool_history or previous.provider == "deepseek"
            for name in ("request_class", "session_id", "agent_id", "provider"):
                expected = provider if name == "provider" else getattr(previous, name)
                observed = getattr(incoming, name)
                if expected and observed and expected != observed:
                    raise conflict("Источник результатов не совпадает с ожидающей группой вызовов.")
                values[name] = expected if preserve_origin else expected or observed
            self.origin = AnthropicOrigin(**values)
        if saved is not None:
            self.origin = saved.origin
            self.generation = saved.generation
            self.system_digest = saved.system_digest
            self.history_digest = saved.history_digest
            self.suffix_digest = saved.suffix_digest
            self.replay_history_digest = saved.replay_history_digest
            return saved

        if context is not None:
            self.generation = context.generation
            self.system_digest = context.system_digest
            self.history_digest, self.suffix_digest, self.replay_history_digest = extend_tool_history(
                history, tail_index, context, text_digest(self.system), self.system_present,
            )
        return AnthropicResultContext(
            origin=self.origin, generation=self.generation, system_digest=self.system_digest,
            history_digest=self.history_digest, suffix_digest=self.suffix_digest,
            compact_session=incoming.session_id if group.checkpoint.anthropic is not None and self.compacted else None,
            replay_history_digest=self.replay_history_digest,
        )

    @property
    def _stores_replay(self) -> bool:
        return self._exact_tool_history or (self.dialog is not None and self.dialog.routing != "legacy")

    def tool_context(self, text: str, calls: list[FunctionCall], replay_text: str | None) -> AgentToolHistory | None:
        if self.generation is None:
            return None
        exact = self._stores_replay
        replay_message = AgentMessage("assistant", replay_text if replay_text is not None else text, tuple(calls))
        return AgentToolHistory(
            generation=self.generation, history_digest=self.history_digest, suffix_digest=self.suffix_digest,
            system_digest=self.system_digest, assistant_text_digest=text_digest(text),
            assistant_message_digest=digest_history([AgentMessage("assistant", text, tuple(calls))]) if exact else None,
            assistant_replay_digest=(
                digest_history([replay_message]) if exact and replay_text is not None else None
            ),
            replay_history_digest=self.replay_history_digest,
            replay_after_call_digest=(
                digest_history([replay_message], self.replay_history_digest)
                if self.replay_history_digest is not None else None
            ),
        )

    def reply(self, parent: str | None, text: str, context_tokens: int | None, replay_text: str | None) -> AgentReply | None:
        return history_reply(
            self.history_digest, self.system_digest, parent, text, context_tokens,
            replay_text if self._stores_replay else None, replay_base=self.replay_history_digest,
        )
