"""Coordinate durable agent groups and the Public client's live dialog locks."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from time import time
from typing import Any

import anyio

from .agent_state import (
    AGENT_STATE_PATH, AgentStateStore, AgentStorageError, AnthropicCapacityError, AgentDialog, AgentReply,
    SavedAttempt, SavedFollowup, StoredGroup, ToolReconciliation, TurnReplayWrite, complete_state_change,
    creation_operation,
)
from .onec_models import ApiError, ConversationSession
from .onec_protocol import public_message_not_saved
from .onec_public import AgentToolCatalog, PublicConversations, PublicToolAttempt
from .response_state import ResponseTransfer, ResponseWrite


logger = logging.getLogger(__name__)

_OUTCOMES = {
    "completed": "Результаты этой группы уже приняты Напарником.",
    "received": "Напарник принял результаты, но итог ответа неизвестен.",
    "partial": "Напарник подтвердил только часть результатов.",
    "unknown": "Напарник мог принять результаты, но подтверждение не получено.",
}
_RETRYABLE_FOLLOWUP_REJECTIONS = {
    (402, "budget_exceeded"), (409, "conflict"), (429, "rate_limit_exceeded"),
}


def outcome_message(record: StoredGroup) -> str:
    assert record.outcome is not None
    message = _OUTCOMES[record.outcome]
    if record.outcome != "completed":
        message += " Начните новый ход с уже имеющимися результатами."
    return message


class AgentContinuations:
    def __init__(self, public: PublicConversations, store: AgentStateStore):
        self.public = public
        self.store = store
        self._unverified: dict[str, object] = {}
        self._anthropic_sessions: set[tuple[str, str | None]] = set()
        self._dialog_capacity = asyncio.Lock()
        self._dialogs_starting = 0
        self._protected_dialogs: Counter[str] = Counter()

    async def prepare_agent_tools(
        self, session: ConversationSession, tools: list[dict[str, Any]] | None,
    ) -> AgentToolCatalog:
        conversation = session.conversation_id
        added: dict[str, str] = {}

        async def reserve() -> dict[str, str]:
            nonlocal added
            owners, new_names = await self.store.reserve_tool_names(
                conversation, {tool["name"] for tool in tools or []}, set(session.client_tool_names),
            )
            added = {name: owners[name] for name in new_names}
            return owners

        async def rollback(restore_post: Callable[[], Awaitable[Exception | None]]) -> Exception | None:
            async def restore() -> Exception | None:
                error = await restore_post()
                await self.store.rollback_tool_names(conversation, added)
                return error

            return await complete_state_change(restore())

        try:
            owners = await complete_state_change(reserve())
        except asyncio.CancelledError:
            if added:
                await complete_state_change(self.store.rollback_tool_names(conversation, added))
            raise
        public_names = {client: name for name, client in owners.items() if client != name}
        declarations = [
            {**tool, "name": public_names[tool["name"]]} if tool["name"] in public_names else tool
            for tool in tools
        ] if tools is not None else None
        return AgentToolCatalog(declarations, owners, rollback if added else None)

    @contextmanager
    def lock_anthropic_session(
        self, session_id: str, request_digest: str | None = None, *, client_name: str = "Claude Code",
    ) -> Iterator[None]:
        key = session_id, request_digest
        if key in self._anthropic_sessions:
            raise ApiError(f"В сеансе {client_name} уже начинается ход.", 409, {
                "upstream_error_type": "conversation_busy",
            })
        self._anthropic_sessions.add(key)
        try:
            yield
        finally:
            self._anthropic_sessions.discard(key)

    @asynccontextmanager
    async def create_dialog(
        self, draft: AgentDialog, programming_language: str | None, compaction: AgentDialog | None,
    ) -> AsyncIterator[AgentDialog | None]:
        with ExitStack() as registration:
            with ExitStack() as locks:
                compaction_id = compaction.conversation_id if compaction is not None else None
                if compaction_id is not None:
                    locks.enter_context(self.public.lock_dialog(compaction_id))
                    current = await self.store.anthropic_dialog(conversation_id=compaction_id)
                    if current != compaction:
                        raise ApiError("Контекст диалога уже изменился.", 409, {
                            "upstream_error_type": "conversation_busy",
                        })
                try:
                    victim = await self._reserve_dialog(locks, draft, compaction_id)
                except AnthropicCapacityError:
                    if draft.routing != "legacy" or (draft.provisional and draft.compacted_digest is None):
                        operation = creation_operation(draft)
                        if operation is not None and await self.store.creation_target(operation) is not None:
                            raise
                        yield None
                        return
                    raise
                try:
                    initial = draft.initial_digest or ""
                    if draft.protocol == "responses" and initial.startswith("transfer:"):
                        uuid = await self._transfer_target(initial.removeprefix("transfer:"), programming_language)
                    elif operation := creation_operation(draft):
                        uuid = await self._create_target(
                            self.store.begin_creation(operation),
                            lambda identifier: self.store.finish_creation(operation, identifier),
                            programming_language,
                        )
                    else:
                        uuid = await self.public.create(programming_language)
                    registration.enter_context(self.hold_dialog(uuid))
                    async with self._dialog_capacity:
                        saved = await complete_state_change(self.store.register_anthropic(
                            replace(draft, conversation_id=uuid), victim, compaction,
                        ))
                finally:
                    if victim is None:
                        self._dialogs_starting -= 1
            yield saved

    async def _transfer_target(self, group_id: str, language: str | None) -> str:
        async def finish(uuid: str | None) -> None:
            await self.store.finish_transfer_target(group_id, uuid)
            if uuid is not None:
                self.public.assign_response_target(group_id, uuid)

        uuid = await self._create_target(self.store.begin_transfer_target(group_id), finish, language)
        self.public.assign_response_target(group_id, uuid)
        return uuid

    async def _create_target(
        self, begin: Coroutine[None, None, str | None], finish: Callable[[str | None], Coroutine[None, None, None]],
        language: str | None,
    ) -> str:
        armed = False

        async def record_intent() -> str | None:
            nonlocal armed
            registered = await begin
            armed = registered is None
            return registered

        try:
            uuid = await complete_state_change(record_intent())
            if uuid is not None:
                return uuid
            await anyio.lowlevel.checkpoint_if_cancelled()
        except asyncio.CancelledError:
            if armed:
                await complete_state_change(finish(None))
            raise
        try:
            uuid = await self.public.create(language)
        except ApiError as error:
            if public_message_not_saved(error):
                await complete_state_change(finish(None))
            raise
        await complete_state_change(finish(uuid))
        return uuid

    async def restore_response_dialog(self, draft: AgentDialog) -> None:
        """Restore an evicted index entry for a confirmed Public response head."""
        with ExitStack() as locks:
            victim = await self._reserve_dialog(locks, draft, None)
            try:
                async with self._dialog_capacity:
                    await complete_state_change(self.store.register_anthropic(draft, victim, None))
            finally:
                if victim is None:
                    self._dialogs_starting -= 1

    @contextmanager
    def hold_dialog(self, uuid: str) -> Iterator[None]:
        self._protected_dialogs[uuid] += 1
        try:
            yield
        finally:
            self._protected_dialogs[uuid] -= 1
            if not self._protected_dialogs[uuid]:
                del self._protected_dialogs[uuid]

    async def _reserve_dialog(self, locks: ExitStack, draft: AgentDialog, compaction_id: str | None) -> str | None:
        routing = "history" if draft.routing == "deepseek" and draft.protocol != "anthropic" else draft.routing
        async with self._dialog_capacity:
            protected = self.public.active_dialogs() | self._protected_dialogs.keys()
            while True:
                victim = await self.store.anthropic_slot(
                    self._dialogs_starting, protected, provisional=draft.provisional,
                    compaction_id=compaction_id, routing=routing,
                )
                if victim is None:
                    self._dialogs_starting += 1
                    return None
                if victim == compaction_id:
                    return victim
                try:
                    locks.enter_context(self.public.lock_dialog(victim))
                except ApiError:
                    # Another route took the candidate while SQLite was selecting it.
                    protected.add(victim)
                else:
                    return victim

    def project(self, uuid: str, deadline: float | None) -> None:
        self._unverified.pop(uuid, None)
        if deadline is None:
            self.public.release_tool_dialog(uuid)
        else:
            self.public.wait_for_tool_results(uuid, deadline)

    async def restore_projection(self, uuid: str, previous: StoredGroup | None) -> StoredGroup | None:
        """Resolve an ambiguous local commit while the request still owns the dialog."""
        try:
            deadline = await self.store.dialog_deadline(uuid)
            record = (
                await self.store.find(next(iter(previous.call_ids)), previous.protocol)
                if previous is not None else None
            )
        except AgentStorageError:
            self._unverified[uuid] = object()
            self.public.wait_for_tool_results(uuid, float("inf"))
            return None
        self.project(uuid, deadline)
        return record

    async def refresh_tool_hold(self, uuid: str) -> None:
        marker = self._unverified.get(uuid)
        if marker is None or uuid in self.public.active_dialogs():
            return
        try:
            deadline = await self.store.dialog_deadline(uuid)
        except AgentStorageError:
            return
        if self._unverified.get(uuid) is marker and uuid not in self.public.active_dialogs():
            self.project(uuid, deadline)

    async def prune(self) -> None:
        for uuid in tuple(self._unverified):
            await self.refresh_tool_hold(uuid)
        await self.store.prune(
            self.public.active_dialogs() | self._protected_dialogs.keys(), self.public.active_response_transfers(),
        )

    async def maintain(self) -> None:
        interval = min(60, max(1, self.public.protocol.settings.SESSION_TTL))
        while True:
            await asyncio.sleep(interval)
            try:
                await self.prune()
            except AgentStorageError as error:
                logger.warning("SQLite tool group maintenance failed (%s)", error.reason)

    async def require_live_deadline(self, group: StoredGroup) -> StoredGroup:
        # A slow commit can consume the TTL even though the deadline was set in the worker.
        if group.expires_at <= time():
            group = await self.store.renew_deadline(group)
            if group.expires_at <= time():
                raise AgentStorageError("срок группы истёк до завершения записи")
        return group

    async def publish(
        self, group: StoredGroup, prior: AgentToolProgress | None, *, response: ResponseWrite | None = None,
        replay: TurnReplayWrite | None = None,
    ) -> None:
        previous = prior.settled(completed=True) if prior is not None else None

        async def commit() -> None:
            try:
                saved, settled = await self.store.publish(
                    group, previous, **({"response": response} if response is not None else {}),
                    **({"replay": replay} if replay is not None else {}),
                )
                saved = await self.require_live_deadline(saved)
            except AgentStorageError as error:
                logger.error("SQLite tool group publication failed (%s)", error.reason)
                recovered = await self.restore_projection(group.conversation_id, prior.record if prior else None)
                if prior is not None:
                    prior.record = recovered
                raise
            if prior is not None:
                prior.record = settled
            if response is not None and response.source_group_id is not None:
                self.public.finish_response_transfer(response.source_group_id)
            self.project(saved.conversation_id, saved.expires_at)

        await complete_state_change(commit())


@asynccontextmanager
async def open_agent_continuations(
    public: PublicConversations, path: Path = AGENT_STATE_PATH,
) -> AsyncIterator[AgentContinuations]:
    store = AgentStateStore(path, public.protocol)
    state = AgentContinuations(public, store)
    try:
        for uuid, deadline in (await store.open()).items():
            state.project(uuid, deadline)
        for group_id, deadline, uuid in await store.transfer_reservations():
            public.wait_for_response_transfer(group_id, deadline, uuid)
        public.refresh_tool_hold = state.refresh_tool_hold
        maintenance = asyncio.create_task(state.maintain())
        try:
            yield state
        finally:
            public.refresh_tool_hold = None
            maintenance.cancel()
            with suppress(asyncio.CancelledError):
                await maintenance
    finally:
        await complete_state_change(store.close())


class AgentToolProgress:
    """Track one external group's POST and any automatic Public rounds after it."""

    def __init__(self, state: AgentContinuations, record: StoredGroup, request_id: str | None = None):
        self.state = state
        self.record: StoredGroup | None = record
        self.request_id = request_id
        self._waiting_deadline = record.expires_at
        self._posting = False

    @property
    def followup(self) -> SavedFollowup | None:
        if self.record is None or self.record.attempt is None:
            return None
        return self.record.attempt.followup

    async def _save(
        self, updated: StoredGroup, reply: AgentReply | None = None,
        *, client_tool_names: list[str] | None = None, response: ResponseWrite | None = None,
        transfer: ResponseTransfer | None = None, replay: TurnReplayWrite | None = None,
    ) -> None:
        previous = self.record
        assert previous is not None

        async def commit() -> None:
            try:
                saved = await self.state.store.save(
                    previous, updated, reply, client_tool_names=client_tool_names,
                    **({"response": response} if response is not None else {}),
                    **({"transfer": transfer} if transfer is not None else {}),
                    **({"replay": replay} if replay is not None else {}),
                )
                if previous.state == "waiting" and saved.state == "sending":
                    saved = await self.state.require_live_deadline(saved)
            except AgentStorageError as error:
                logger.error("SQLite tool group transition failed (%s)", error.reason)
                self.record = await self.state.restore_projection(previous.conversation_id, previous)
                recovered = self.record
                if (
                    client_tool_names is None or recovered is None or recovered.id != previous.id
                    or recovered.revision != previous.revision + 1 or recovered.state != updated.state
                    or recovered.attempt != updated.attempt or recovered.outcome != updated.outcome
                ):
                    raise
                saved = recovered
            self.record = saved
            deadline = saved.expires_at if saved.state != "settled" else None
            self.state.project(saved.conversation_id, deadline)
            if transfer is not None:
                self.state.public.wait_for_response_transfer(transfer.group_id, saved.expires_at)
            if client_tool_names is not None:
                self.state.public.sessions[saved.conversation_id].client_tool_names = set(client_tool_names)
            if saved.attempt is not None and saved.attempt.followup is not None:
                logger.debug(
                    "Public tool followup request_id=%s group_id=%s phase=%s confirmed=%s",
                    self.request_id, saved.id, saved.attempt.followup.phase, saved.external_confirmed,
                )

        await complete_state_change(commit())

    async def begin_followup(self, batch: PublicToolAttempt, followup: SavedFollowup) -> None:
        record = self.record
        assert record is not None and record.state == "waiting"
        async with self._recording_intent("saving_results"):
            await self._save(replace(record, state="sending", attempt=SavedAttempt(
                version=3 if followup.results_digest is not None else 2, external=True, batch=batch, followup=followup,
            )))

    @asynccontextmanager
    async def _recording_intent(self, phase: str) -> AsyncIterator[None]:
        previous = self.record
        assert previous is not None
        try:
            yield
            # The SQLite commit is shielded. Observe a pending disconnect
            # here while we can still prove that no HTTP request was sent.
            await anyio.lowlevel.checkpoint_if_cancelled()
        except (asyncio.CancelledError, AgentStorageError):
            # This scope ends before any HTTP call. A committed intent can still be undone here.
            with anyio.CancelScope(shield=True):
                try:
                    current = await self.state.restore_projection(previous.conversation_id, previous)
                    self.record = current
                    followup = self.followup
                    if (
                        current is not None and current.id == previous.id and current.revision == previous.revision + 1
                        and followup is not None and followup.phase == phase
                    ):
                        if phase == "saving_results":
                            await self.rejected()
                        else:
                            await self.response_rejected(ApiError(
                                "Отправка запроса ещё не началась.", 503, {"request_not_sent": True},
                            ))
                except AgentStorageError as error:
                    logger.error("SQLite unsent followup rollback failed (%s)", error.reason)
            raise
        self._posting = True

    async def _save_followup(self, followup: SavedFollowup, *, client_tool_names: list[str] | None = None) -> None:
        record = self.record
        assert record is not None and record.attempt is not None and record.attempt.followup is not None
        attempt = record.attempt.model_copy(update={"followup": followup})
        await self._save(replace(record, attempt=attempt), client_tool_names=client_tool_names)

    async def results_saved(self, parent: str) -> None:
        followup, record = self.followup, self.record
        assert followup is not None and followup.phase == "saving_results"
        assert record is not None and record.attempt is not None and record.attempt.batch.result_branch()[0] == parent
        await self._save_followup(followup.model_copy(update={"phase": "results_saved", "result_parent": parent}))

    async def revise_response(self, request_digest: str, content_digest: str) -> None:
        followup = self.followup
        assert followup is not None and followup.phase == "results_saved" and followup.revisable
        await self._save_followup(followup.model_copy(update={
            "request_digest": request_digest, "content_digest": content_digest, "revisable": False,
        }))

    async def start_response(self, names: set[str]) -> None:
        followup, record = self.followup, self.record
        assert record is not None and followup is not None and followup.phase == "results_saved"
        session = self.state.public.sessions[record.conversation_id]
        previous = sorted(session.client_tool_names)
        declared = sorted(session.client_tool_names | names)
        async with self._recording_intent("sending_response"):
            await self._save_followup(followup.model_copy(update={
                "phase": "sending_response", "previous_client_tool_names": previous, "client_tool_names": declared,
            }), client_tool_names=declared)

    async def response_accepted(self, uuid: str) -> None:
        followup = self.followup
        assert followup is not None and followup.phase == "sending_response"
        await self._save_followup(followup.model_copy(update={
            "phase": "response_accepted", "accepted_uuid": uuid,
        }))

    async def response_rejected(self, error: ApiError) -> ApiError:
        followup, record = self.followup, self.record
        assert record is not None and followup is not None and followup.phase == "sending_response"
        names = followup.previous_client_tool_names
        assert names is not None
        temporary = error.data.get("request_not_sent") is True or (
            error.data.get("upstream_status"), error.data.get("upstream_error_type"),
        ) in _RETRYABLE_FOLLOWUP_REJECTIONS or (
            followup.results_digest is not None and public_message_not_saved(error)
        )
        logger.info(
            "Public tool followup rejected request_id=%s group_id=%s phase=%s status=%s retry=%s",
            self.request_id, record.id, followup.phase, error.status_code, temporary,
        )
        if temporary:
            await self._save_followup(followup.model_copy(update={
                "phase": "results_saved", "previous_client_tool_names": None, "client_tool_names": None,
                "revisable": followup.results_digest is not None,
            }), client_tool_names=names)
        else:
            await self._save(self.settled(completed=False), client_tool_names=names)
        return ApiError(
            f"Результаты инструментов сохранены. {error.message}", error.status_code,
            {**error.data, **({} if temporary else {"terminal_conflict": True})},
        )

    async def before_post(self, attempt: PublicToolAttempt) -> None:
        record = self.record
        assert record is not None and record.state in ("waiting", "sending")
        self._posting = True
        if (followup := self.followup) is not None:
            assert followup.phase == "response_accepted"
            await self._save_followup(followup.model_copy(update={"automatic_batch": attempt}))
            return
        external = record.state == "waiting"
        await self._save(replace(
            record, state="sending", attempt=SavedAttempt(external=external, batch=attempt),
        ))

    async def confirmed(self, attempt: PublicToolAttempt) -> None:
        record = self.record
        assert record is not None and record.attempt is not None
        followup = self.followup
        if followup is not None and followup.phase == "response_accepted":
            await self._save_followup(followup.model_copy(update={"automatic_batch": attempt}))
            return
        saved = record.attempt.model_copy(update={"batch": attempt})
        await self._save(replace(
            record, attempt=saved,
            external_confirmed=(
                saved.confirmed_client_count(record.call_ids) if saved.external else record.external_confirmed
            ),
        ))

    async def rejected(self) -> None:
        record = self.record
        assert record is not None and record.attempt is not None
        followup = self.followup
        if record.attempt.external and (followup is None or followup.phase == "saving_results"):
            await self._save(replace(
                record, state="waiting", expires_at=self._waiting_deadline, attempt=None, external_confirmed=0,
            ))
        else:
            await self._save(self.settled(completed=False))

    def settled(self, *, completed: bool, keep_evidence: bool = False) -> StoredGroup:
        record = self.record
        assert record is not None and record.checkpoint is not None and record.state == "sending"
        if completed:
            outcome = "completed"
        elif record.external_confirmed == len(record.call_ids):
            outcome = "received"
        else:
            outcome = "partial" if record.external_confirmed else "unknown"
        evidence = None
        if keep_evidence:
            assert record.attempt is not None
            evidence = ToolReconciliation(checkpoint=record.checkpoint, attempt=record.attempt)
        return replace(
            record, state="settled", checkpoint=None, attempt=None, outcome=outcome, client_session=record.tool_origin,
            reconciliation=evidence,
        )

    async def complete(
        self, reply: AgentReply | None = None, *, response: ResponseWrite | None = None,
        replay: TurnReplayWrite | None = None,
    ) -> None:
        await self._save(self.settled(completed=True), reply, response=response, replay=replay)

    async def transfer_response(self, transfer: ResponseTransfer) -> None:
        await self._save(self.settled(completed=False), transfer=transfer)

    async def cleanup(self) -> None:
        if self._posting:
            await self.reconcile()

    async def reconcile(self) -> None:
        record = self.record
        if record is None or record.state != "sending":
            return
        assert record.attempt is not None
        if (followup := record.attempt.followup) is not None:
            await self._reconcile_followup(record, followup)
            return
        attempt = record.attempt.batch
        if attempt.result_branch()[0] is None:
            try:
                verified = await self.state.public.reconcile_tool_attempt(record.conversation_id, attempt)
            except ApiError as error:
                raise ApiError(
                    "Не удалось проверить в истории Напарника, приняты ли результаты. Повторите запрос позже.",
                    504 if error.status_code == 504 else 503,
                    {"upstream_error_type": "tool_reconciliation_unavailable"},
                ) from None
            if verified != attempt:
                await self.confirmed(verified)
        await self._save(self.settled(completed=False, keep_evidence=True))

    async def _reconcile_followup(self, record: StoredGroup, followup: SavedFollowup) -> None:
        assert record.attempt is not None
        if followup.phase == "results_saved":
            return
        public = self.state.public
        try:
            if followup.phase == "saving_results":
                verified = await public.reconcile_saved_results(record.conversation_id, record.attempt.batch)
            else:
                assert followup.result_parent is not None
                branch = await public.reconcile_followup_response(
                    record.conversation_id, followup.result_parent, followup.content_digest, followup.accepted_uuid,
                )
                logger.debug(
                    "Public followup reconciliation request_id=%s group_id=%s phase=%s branch_messages=%s",
                    self.request_id, record.id, followup.phase, len(branch),
                )
                verified = followup.automatic_batch
                if (verified is not None and verified.parent in branch
                    and len(verified.confirmed) != len(verified.expected)):
                    verified = await public.reconcile_tool_attempt(record.conversation_id, verified)
        except ApiError as error:
            raise ApiError(
                "Не удалось сверить сохранённые результаты и продолжение в истории Напарника.",
                504 if error.status_code == 504 else 503,
                {"upstream_error_type": "tool_reconciliation_unavailable"},
            ) from None
        if followup.phase == "saving_results":
            assert verified is not None
            if verified != record.attempt.batch:
                await self.confirmed(verified)
            parent, pending = verified.result_branch()
            if parent is not None:
                await self.results_saved(parent)
                return
            if pending:
                return
        elif verified is not None and verified != followup.automatic_batch:
            await self.confirmed(verified)
        await self._save(self.settled(completed=False, keep_evidence=True))

    async def recheck_settled(self) -> StoredGroup:
        record = self.record
        assert record is not None and record.reconciliation is not None
        evidence = record.reconciliation
        attempt = evidence.attempt
        followup = attempt.followup
        public = self.state.public
        if followup is not None and followup.phase == "saving_results":
            batch = await public.reconcile_saved_results(record.conversation_id, attempt.batch)
        elif followup is not None and followup.result_parent is not None:
            branch = await public.reconcile_followup_response(
                record.conversation_id, followup.result_parent, followup.content_digest, followup.accepted_uuid,
            )
            automatic = followup.automatic_batch
            if automatic is None or automatic.parent not in branch or automatic.result_branch()[0] is not None:
                return record
            verified = await public.reconcile_tool_attempt(record.conversation_id, automatic)
            if verified == automatic:
                return record
            saved = attempt.model_copy(update={"followup": followup.model_copy(update={"automatic_batch": verified})})
            return await complete_state_change(self.state.store.save_reconciliation(
                record, evidence.model_copy(update={"attempt": saved}), record.external_confirmed,
            ))
        elif attempt.batch.result_branch()[0] is not None:
            return record
        else:
            batch = await public.reconcile_tool_attempt(record.conversation_id, attempt.batch)
        if batch == attempt.batch:
            return record
        saved = attempt.model_copy(update={"batch": batch})
        confirmed = saved.confirmed_client_count(record.call_ids) if saved.external else record.external_confirmed
        return await complete_state_change(self.state.store.save_reconciliation(
            record, evidence.model_copy(update={"attempt": saved}), confirmed,
        ))
