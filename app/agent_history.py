"""Resume Public agent conversations by their exact client-visible history."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any, Literal

import anyio

from .agent_api import AgentMessage, FunctionCall, conflict, history_message_data, json_text
from .agent_continuations import AgentContinuations
from .agent_replay import TurnReplay, replay_conflict
from .agent_sessions import ClientSession
from .agent_state import (
    AgentDialog, AgentReply, AgentStorageError, AgentToolHistory, AnthropicCapacityError, StoredGroup, TurnReplayWrite,
    complete_state_change, history_prefix_key, text_digest,
)
from .onec_models import ApiError, ConversationSession
from .onec_protocol import public_message_not_saved
from .onec_public import PublicToolTurn
from .response_state import ResponseWrite
from .zcode_sessions import ZCodeOrigin


_HISTORY_SEED = text_digest("anthropic-history-v1")


def digest_history(messages: Sequence[AgentMessage], digest: str = _HISTORY_SEED) -> str:
    for message in messages:
        if message.results:
            message = replace(message, results=tuple(sorted(message.results, key=lambda result: result.id)))
        digest = hashlib.sha256(bytes.fromhex(digest) + json_text(history_message_data(message)).encode()).hexdigest()
    return digest


def digest_parent_operation(
    system: str, parent: str, suffix: Sequence[AgentMessage], text: str, tools: list[dict[str, Any]] | None, choice: str,
) -> str:
    return text_digest(json_text([system, parent, digest_history(suffix), text, tools, choice]))


def history_reply(
    digest: str | None, system: str, parent: str | None, text: str, context_tokens: int | None,
    replay_text: str | None, *, replay_base: str | None = None,
) -> AgentReply | None:
    if digest is None or parent is None:
        return None
    primary = digest_history([AgentMessage("assistant", text)], digest)
    replay = None
    if replay_base is not None or replay_text is not None:
        echo = text if replay_text is None else replay_text
        replay = digest_history([AgentMessage("assistant", echo)], replay_base or digest)
    return AgentReply(parent, primary, system, context_tokens, replay if replay != primary else None)


def extend_tool_history(
    history: list[AgentMessage], tail: int, context: AgentToolHistory, system_digest: str, system_present: bool,
    *, original_assistant: AgentMessage | None = None,
) -> tuple[str | None, str | None, str | None]:
    prefix = digest_history(history[:tail - 1])
    assistant = original_assistant if original_assistant is not None else history[tail - 1]
    suffix = prefix == context.suffix_digest
    if context.history_digest is None or (prefix not in (context.history_digest, context.replay_history_digest) and not suffix):
        return None, None, None
    if system_digest != context.system_digest and not (suffix and not system_present):
        return None, None, None
    if context.assistant_message_digest is not None:
        if digest_history([assistant]) not in (context.assistant_message_digest, context.assistant_replay_digest):
            return None, None, None
    elif context.assistant_text_digest not in (
        text_digest(assistant.text), text_digest(assistant.text.removesuffix("\n")),
    ):
        return None, None, None
    messages = history[tail - 1:]
    full = digest_history(messages, context.history_digest if suffix else prefix)
    replay = (
        digest_history(history[tail:], context.replay_after_call_digest)
        if context.replay_after_call_digest is not None else None
    )
    short = digest_history(messages, context.suffix_digest) if context.suffix_digest is not None else None
    return full, short, replay if replay != full else None


@dataclass(frozen=True)
class _Match:
    dialog: AgentDialog
    prefix_key: str
    text: str
    truncated: bool
    operation: str


@dataclass(frozen=True)
class _Prepared:
    dialog: AgentDialog
    session: ConversationSession
    client_tool_names: frozenset[str]


class _HistoryChanged(Exception):
    """A candidate became stale before the upstream POST."""


class _HistoryUnavailable(Exception):
    """Public confirmed that the selected conversation or parent is unavailable."""


class AgentHistoryTurn:
    def __init__(
        self, protocol: Literal["anthropic", "openai", "responses"], *, system: str = "",
        client_session: ClientSession | None = None, isolated: bool = False,
        zcode: ZCodeOrigin | None = None, initial_operation: str | None = None, first_request_digest: str | None = None,
        anchor: tuple[str, str] | None = None, suffix_index: int | None = None, new_context: bool = False,
    ) -> None:
        self.protocol = protocol
        self.zcode = zcode
        self.client_session = client_session
        self.isolated = isolated
        self.session_id = zcode.scope if zcode is not None else client_session.digest if client_session else None
        self.routing = "zcode" if zcode is not None else client_session.family if client_session else "history"
        self.initial_operation = initial_operation
        self.first_request_digest = first_request_digest
        self.anchor = anchor
        self.suffix_index = suffix_index
        self.new_context = new_context
        self.matched_system = None
        self.system_digest = text_digest(system)
        self.history_digest: str | None = None
        self.suffix_digest: str | None = None
        self.generation: int | None = None
        self.dialog: AgentDialog | None = None
        self.decision = "standalone"
        self.sent_chars = 0
        self.sent_text = ""
        self._prepared: _Prepared | None = None

    @staticmethod
    def _split(history: list[AgentMessage]) -> int:
        index = len(history)
        while index and history[index - 1].role in ("user", "system", "developer"):
            index -= 1
        if index and history[index - 1].role == "assistant" and not history[index - 1].calls:
            return index
        return 0

    @staticmethod
    def _repeat(state: AgentContinuations, dialog: AgentDialog, accepted: bool, *, owns_lock: bool = False) -> None:
        if accepted:
            raise replay_conflict(
                conflict("Этот ход уже был принят. Продолжите с новым сообщением или начните новый диалог."),
                dialog.conversation_id,
            )
        if not owns_lock and dialog.conversation_id in state.public.active_dialogs():
            raise conflict("В этом диалоге уже выполняется ход.", terminal=False)
        raise replay_conflict(
            conflict("Исход отправки неизвестен. Начните новый ход с клиентским контекстом."), dialog.conversation_id,
        )

    async def _match(
        self, state: AgentContinuations, prefix_key: str | None, suffix: list[AgentMessage],
        render: Callable[[list[AgentMessage] | None], tuple[str, bool]],
        operation: Callable[[str | None, str], str],
    ) -> tuple[_Match | None, bool]:
        if prefix_key is None:
            return None, False
        active_before_lookup = state.public.active_dialogs()
        observed, ambiguous = await state.store.history_parent(
            prefix_key, **({"anchor": self.anchor} if self.anchor is not None else {}),
        )
        if observed is None:
            return None, ambiguous
        dialog, parent = observed.dialog, observed.parent_uuid
        uuid = dialog.conversation_id
        was_active = uuid in active_before_lookup or uuid in state.public.active_dialogs()
        if observed.can_continue or observed.has_operations:
            self.matched_system = dialog.system_digest
            text, truncated = render(suffix)
            digest = operation(parent, text)
            if observed.has_operations:
                accepted = await state.store.history_attempt(uuid, parent, digest)
                if accepted is not None:
                    self._repeat(state, dialog, accepted)
            if observed.can_continue:
                if self.protocol == "responses" and dialog.system_digest not in (
                    None, text_digest(""), self.system_digest,
                ):
                    return None, False
                return _Match(dialog, prefix_key, text, truncated, digest), False
        if was_active or uuid in state.public.active_dialogs():
            if dialog.parent_uuid != parent:
                raise conflict("Диалог изменился. Повторите запрос с актуальной историей.")
            raise conflict("В этом диалоге уже выполняется ход.", terminal=False)
        return None, False

    @asynccontextmanager
    async def open(
        self, state: AgentContinuations, history: list[AgentMessage] | None,
        render: Callable[[list[AgentMessage] | None], tuple[str, bool]], *,
        conversation_id: str | None, parent_uuid: str | None, create_new: bool,
        programming_language: str | None, tools: list[dict[str, Any]] | None = None,
        choice: str = "auto", tool_turn: PublicToolTurn | None = None,
        replay: TurnReplay | None = None,
    ) -> AsyncIterator[tuple[str, AsyncIterator[dict[str, Any]]]]:
        public = state.public
        explicit = conversation_id if not create_new else None
        persistent = self.zcode is None or self.zcode.tracked or self.initial_operation is not None
        track = history is not None and not explicit and not create_new and persistent and not self.isolated
        split = self.suffix_index if self.suffix_index is not None else self._split(history or [])
        suffix = history[split:] if split and history is not None else []
        prefix = digest_history(history[:split]) if split and history is not None else None
        full = digest_history(history if history is not None else [])
        creation = text_digest(json_text(public.protocol.conversation_payload(programming_language))) if track else None
        prefix_key = history_prefix_key(
            self.protocol, self.routing, self.session_id, creation, self.system_digest, prefix,
        ) if creation is not None and prefix is not None and not self.new_context else None

        def operation(parent: str | None, text: str) -> str:
            if parent is not None:
                return digest_parent_operation(self.system_digest, parent, suffix, text, tools, choice)
            return text_digest(json_text([self.system_digest, creation, full, text, tools, choice]))

        def claim_tools() -> None:
            if tool_turn is not None:
                public.claim_tool_turn(tool_turn)

        match, ambiguous = await self._match(state, prefix_key, suffix, render, operation)
        if ambiguous:
            self.decision = "ambiguous_history"
        start_locked = False
        retried_claim = False
        replaced = False
        async with AsyncExitStack() as upstream:
            first_turn = upstream.enter_context(ExitStack())
            while True:
                self.dialog = None
                self.generation = None
                self.history_digest = None
                self.suffix_digest = None
                self._prepared = None
                replace_missing = match is not None
                interrupted = match is not None and match.dialog.state == "sending"
                async with AsyncExitStack() as registration:
                    if match is not None:
                        self.dialog = match.dialog
                        uuid = match.dialog.conversation_id
                        parent = match.dialog.parent_uuid
                        text, truncated = match.text, match.truncated
                        digest = match.operation
                        self.suffix_digest = digest_history(suffix)
                        self.decision = "history_recovery" if interrupted else "history_match"
                    else:
                        text, truncated = render(None)
                        parent, digest = parent_uuid if explicit else None, operation(None, text)
                        if explicit:
                            uuid = explicit
                            self.decision = "explicit"
                        elif track:
                            start = self.initial_operation or self.first_request_digest
                            if start is None and self.session_id is not None:
                                start = digest
                            if start is not None:
                                if not start_locked:
                                    session = self.session_id or start
                                    first_turn.enter_context(state.lock_anthropic_session(
                                        f"{self.routing}:{self.protocol}:{session}",
                                        None if self.zcode is not None else start,
                                        client_name="ZCode" if self.zcode is not None else (
                                            "DeepSeek Harness" if self.routing == "deepseek"
                                            else "Responses" if self.protocol == "responses" else "клиента"
                                        ),
                                    ))
                                    start_locked = True
                                self.dialog = await state.store.tracked_start(
                                    self.protocol, self.routing, self.session_id, start,
                                )
                                if self.dialog is not None:
                                    if self.dialog.state != "empty":
                                        self._repeat(state, self.dialog, self.dialog.initial_accepted)
                                    replace_missing = True
                            if self.dialog is None:
                                claim_tools()
                                self.dialog = await registration.enter_async_context(state.create_dialog(
                                    AgentDialog(
                                        "", protocol=self.protocol, routing=self.routing, creation_digest=creation,
                                        client_session_digest=self.session_id, system_digest=self.system_digest,
                                        request_digest=digest, initial_digest=start,
                                    ), programming_language, None,
                                ))
                                if self.dialog is None and self.initial_operation is not None:
                                    raise AnthropicCapacityError()
                            uuid = self.dialog.conversation_id if self.dialog is not None else await public.create(
                                programming_language,
                            )
                            if self.decision == "standalone":
                                self.decision = "new_context" if self.dialog is not None else "capacity_fallback"
                        else:
                            claim_tools()
                            uuid = await public.create(programming_language)
                    if self.dialog is not None and not truncated:
                        self.history_digest = full
                    self.sent_chars = len(text)
                    self.sent_text = text

                    async def before_parent() -> None:
                        current = await state.store.dialog(uuid)
                        if explicit:
                            if self.zcode is not None and self.zcode.kind == "service" and (
                                current is None or current.routing != "zcode"
                                or current.client_session_digest != self.session_id
                            ):
                                raise conflict("Явный диалог не соответствует назначению запроса ZCode.")
                            if current is not None and current.state == "waiting":
                                raise conflict("Диалог ждёт результаты инструментов.", terminal=False)
                            self.dialog = current
                        elif self.dialog != current:
                            raise _HistoryChanged()

                    async def before_post(chosen: str | None, session: ConversationSession) -> None:
                        if self.dialog is None:
                            claim_tools()
                            return
                        if not explicit and chosen != parent:
                            raise ApiError("Родительское сообщение диалога недоступно.", 409, {
                                "upstream_error_type": "parent_unavailable",
                            })
                        parent_operation = (chosen, digest) if match is not None and chosen is not None else None
                        if explicit and (
                            self.dialog.protocol == self.protocol and self.dialog.creation_digest is not None
                            and chosen is not None and prefix is not None and not truncated
                        ):
                            try:
                                equivalent = render(suffix) == (text, False)
                            except ApiError:
                                equivalent = False
                            if equivalent:
                                key = history_prefix_key(
                                    self.protocol, self.dialog.routing, self.dialog.client_session_digest,
                                    self.dialog.creation_digest, self.system_digest, prefix,
                                )
                                if await state.store.observed_history_parent(uuid, chosen, key):
                                    candidate_operation = operation(chosen, text)
                                    accepted = await state.store.history_attempt(uuid, chosen, candidate_operation)
                                    if accepted is not None:
                                        self._repeat(state, self.dialog, accepted, owns_lock=True)
                                    self.history_digest = full
                                    self.suffix_digest = digest_history(suffix)
                                    parent_operation = chosen, candidate_operation
                        claim_tools()
                        await self._claim(
                            state, session, tool_turn.names if tool_turn is not None else set(), digest,
                            match.prefix_key if match is not None else None, parent_operation,
                        )

                    try:
                        stream = await upstream.enter_async_context(public.open_turn(
                            uuid, text, parent, tools=tools, tool_turn=tool_turn,
                            before_parent=before_parent if explicit or self.dialog is not None else None,
                            before_post=before_post if explicit or self.dialog is not None else None,
                            on_open_error=self._open_error(state, automatic=replace_missing),
                            recheck_parent=interrupted,
                            prepare_agent_tools=state.prepare_agent_tools,
                            replay=replay,
                        ))
                    except _HistoryUnavailable:
                        if replaced:
                            raise conflict("Диалог изменился. Повторите запрос с актуальной историей.") from None
                        replaced = True
                        self.decision = "changed_history"
                        match = None
                        continue
                    except _HistoryChanged:
                        if match is not None:
                            current, ambiguous = await self._match(state, prefix_key, suffix, render, operation)
                            if ambiguous and not replaced:
                                replaced = True
                                self.decision = "ambiguous_history"
                                match = None
                                continue
                            if current is not None and current.dialog.conversation_id == uuid:
                                if retried_claim:
                                    raise conflict("Диалог занят. Повторите запрос.", terminal=False) from None
                                retried_claim = True
                                match = current
                                continue
                            raise conflict("Диалог изменился. Повторите запрос с актуальной историей.") from None
                        raise conflict("Диалог изменился. Повторите запрос с актуальной историей.", terminal=False) from None
                    except ApiError as error:
                        if match is not None and error.data.get("upstream_error_type") == "conversation_busy":
                            current, ambiguous = await self._match(state, prefix_key, suffix, render, operation)
                            if not ambiguous and (current is None or current.dialog.conversation_id != uuid):
                                raise conflict("Диалог изменился. Повторите запрос с актуальной историей.") from None
                            if current is not None and not retried_claim and uuid not in public.active_dialogs():
                                retried_claim = True
                                match = current
                                continue
                        raise
                if self.dialog is not None:
                    first_turn.close()
                yield uuid, stream
                return

    async def _claim(
        self, state: AgentContinuations, session: ConversationSession, names: set[str], digest: str,
        claim_prefix: str | None, parent_operation: tuple[str, str] | None,
    ) -> None:
        dialog = self.dialog
        assert dialog is not None
        original_names = frozenset(session.client_tool_names)
        updated = replace(
            dialog, state="sending", generation=dialog.generation + 1, request_digest=digest,
            client_tool_names=tuple(sorted(original_names | set(dialog.client_tool_names) | names)),
        )

        async def commit() -> None:
            saved = await state.store.update_dialog(
                dialog, updated, claim_prefix=claim_prefix, parent_operation=parent_operation,
                **({"claim_anchor": self.anchor} if claim_prefix is not None and self.anchor is not None else {}),
            )
            if saved is None:
                raise _HistoryChanged()
            self.dialog = saved
            self.generation = saved.generation
            self._prepared = _Prepared(dialog, session, original_names)
            session.client_tool_names.update(saved.client_tool_names)

        try:
            await complete_state_change(commit())
            await anyio.lowlevel.checkpoint_if_cancelled()
        except asyncio.CancelledError:
            await self._rollback(state, retire=False)
            raise

    def _open_error(
        self, state: AgentContinuations, *, automatic: bool,
    ) -> Callable[[ApiError], Awaitable[Exception | None]]:
        async def handle(error: ApiError) -> Exception | None:
            kind = error.data.get("upstream_error_type")
            status = error.data.get("upstream_status")
            missing = kind in ("parent_unavailable", "api_mode_mismatch") or (status, kind) in {
                (404, "resource_not_found"), (403, "user_conversation_conflict"),
            }
            if automatic and missing:
                await self._rollback(state, retire=True)
                return _HistoryUnavailable()
            if public_message_not_saved(error):
                await self._rollback(state, retire=False)
            return None
        return handle

    async def _rollback(self, state: AgentContinuations, *, retire: bool) -> None:
        dialog, prepared = self.dialog, self._prepared
        if dialog is None or (prepared is None and not retire):
            return
        restored = replace(prepared.dialog, generation=dialog.generation) if prepared is not None else dialog
        if retire:
            restored = replace(restored, state="retired")

        async def restore() -> None:
            saved = await state.store.update_dialog(dialog, restored, rollback=prepared is not None)
            if saved is None:
                raise AgentStorageError("состояние диалога изменилось при откате отправки")
            if prepared is not None:
                prepared.session.client_tool_names.clear()
                prepared.session.client_tool_names.update(prepared.client_tool_names)
            self.dialog = saved
            self._prepared = None

        await complete_state_change(restore())

    def accept_results(
        self, group: StoredGroup, history: list[AgentMessage], tail: int, *, original_assistant: AgentMessage | None = None,
    ) -> None:
        assert group.checkpoint is not None
        context = group.checkpoint.history
        if context is not None:
            self.generation = context.generation
            self.history_digest, self.suffix_digest, _ = extend_tool_history(
                history, tail, context, self.system_digest, True, original_assistant=original_assistant,
            )

    def tool_context(self, text: str, calls: Sequence[FunctionCall], replay_text: str | None) -> AgentToolHistory | None:
        if self.generation is None:
            return None
        return AgentToolHistory(
            generation=self.generation, history_digest=self.history_digest, suffix_digest=self.suffix_digest,
            system_digest=self.system_digest, assistant_text_digest=text_digest(text),
            assistant_message_digest=digest_history([AgentMessage("assistant", text, tuple(calls))]),
            assistant_replay_digest=(
                digest_history([AgentMessage("assistant", replay_text, tuple(calls))]) if replay_text is not None else None
            ),
        )

    def reply(self, parent: str | None, text: str, context_tokens: int | None, replay_text: str | None) -> AgentReply | None:
        return history_reply(self.history_digest, self.system_digest, parent, text, context_tokens, replay_text)

    async def finish(
        self, state: AgentContinuations, parent: str | None, text: str, context_tokens: int | None = None,
        replay_text: str | None = None, *, response: ResponseWrite | None = None, replay: TurnReplayWrite | None = None,
    ) -> None:
        if self.dialog is not None and self.generation is not None:
            await complete_state_change(state.store.finish_dialog(
                self.dialog, self.reply(parent, text, context_tokens, replay_text), accepted=parent is not None,
                response=response, replay=replay,
            ))
        elif response is not None:
            await complete_state_change(state.store.save_response(response, replay=replay))
        elif replay is not None:
            await complete_state_change(state.store.save_turn_replay(replay))
