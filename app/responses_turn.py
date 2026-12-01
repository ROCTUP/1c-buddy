"""Translate Responses input and state to the common Public agent turn."""

from __future__ import annotations

import json
from dataclasses import asdict
from time import time
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers

from .agent_api import (
    AgentInput, AgentMessage, AgentStep, FunctionCall, ToolResult, client_tool_result,
    conflict, history_message_data, invalid_request,
    json_text, tool_definition, validate_tool_name, validate_tools,
)
from .agent_continuations import AgentContinuations, outcome_message
from .agent_history import AgentHistoryTurn, digest_history
from .agent_replay import TurnReplay
from .agent_sessions import client_session, separate_client_history
from .agent_state import AgentCheckpoint, AgentDialog, AgentStorageError, StoredGroup, ToolOrigin, history_prefix_key, text_digest
from .agent_tool_names import alias_base
from .onec_models import ApiError
from .response_state import ResponseTransfer, ResponseWrite, SavedResponse, history_operation, legacy_response_tool_names
from .zcode_sessions import competing_origin, zcode_origin, zcode_routing


class ResponsesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    input: str | list[dict[str, Any]] | None = None
    model: str | None = None
    instructions: str | None = None
    previous_response_id: str | None = None
    store: bool | None = None
    stream: bool = False
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    max_output_tokens: int | None = Field(None, gt=0)
    metadata: dict[str, Any] | None = None


def _text(value: Any, param: str) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for index, part in enumerate(value):
            if (
                not isinstance(part, dict) or part.get("type") not in ("input_text", "output_text")
                or not isinstance(part.get("text"), str)
            ):
                raise invalid_request("Поддерживаются текстовые части Responses.", f"{param}[{index}]")
            parts.append(part["text"])
        return "\n".join(parts)
    raise invalid_request("Ожидается текст или список текстовых частей.", param)


def _message_input(value: str | list[dict[str, Any]] | None) -> list[AgentMessage]:
    if value is None:
        return []
    if isinstance(value, str):
        return [AgentMessage("user", value)]
    messages: list[AgentMessage] = []
    for index, item in enumerate(value):
        kind = item.get("type", "message")
        param = f"input[{index}]"
        if kind == "message":
            role = item.get("role")
            if role not in ("user", "assistant", "system", "developer"):
                raise invalid_request("Некорректная роль сообщения.", f"{param}.role")
            text = _text(item.get("content"), f"{param}.content")
            if role == "assistant" and messages and messages[-1].role == "assistant" and not messages[-1].calls:
                previous = messages.pop()
                text = "\n".join(part for part in (previous.text, text) if part)
            messages.append(AgentMessage(role, text))
        elif kind == "function_call":
            identifier, name = item.get("call_id"), item.get("name")
            if not isinstance(identifier, str) or not identifier or not isinstance(name, str):
                raise invalid_request("Вызову функции нужны call_id и имя.", param)
            validate_tool_name(name, f"{param}.name")
            try:
                arguments = json.loads(item["arguments"])
                if not isinstance(arguments, dict):
                    raise ValueError
                json_text(arguments).encode()
            except (TypeError, ValueError, KeyError):
                raise invalid_request("Аргументы функции должны быть строкой с JSON-объектом.", f"{param}.arguments") from None
            before = messages.pop() if messages and messages[-1].role == "assistant" else AgentMessage("assistant")
            messages.append(AgentMessage("assistant", before.text, before.calls + (FunctionCall(identifier, name, arguments),)))
        elif kind == "function_call_output":
            identifier = item.get("call_id")
            if not isinstance(identifier, str) or not identifier:
                raise invalid_request("Укажите call_id результата функции.", f"{param}.call_id")
            attributes = dict(item)
            if attributes.get("status") in ("completed", "in_progress", "incomplete"):
                del attributes["status"]
            output = item.get("output")
            text = "" if output is None and attributes.get("status") in ("ignored", "rejected") else _text(
                output, f"{param}.output",
            )
            result = client_tool_result(identifier, text, attributes, param)
            before = messages.pop().results if messages and messages[-1].role == "tool" else ()
            messages.append(AgentMessage("tool", results=before + (result,)))
        elif kind != "reasoning":
            raise invalid_request("Этот тип элемента Responses недоступен.", f"{param}.type")
    return messages


def _transcript(messages: list[AgentMessage]) -> list[dict[str, Any]]:
    items = []
    for message in messages:
        item = history_message_data(message, include_metadata=True)
        item["results"] = sorted(item["results"], key=lambda result: result["id"])
        items.append(item)
    return items


def _read_transcript(items: list[dict[str, Any]]) -> list[AgentMessage]:
    return [
        AgentMessage(
            item["role"], item["text"], tuple(FunctionCall(**call) for call in item["calls"]),
            tuple(ToolResult(**result) for result in item["results"]),
        ) for item in items
    ]


def _request_tools(body: ResponsesRequest) -> tuple[list[dict[str, Any]] | None, str | None]:
    tools = None
    if body.tools is not None:
        tools = []
        for index, tool in enumerate(body.tools):
            param = f"tools[{index}]"
            if tool.get("type") != "function":
                raise invalid_request("Поддерживаются клиентские функции.", f"{param}.type")
            strict = tool.get("strict")
            if strict is not None and strict is not False:
                raise invalid_request("Public API не поддерживает strict для функций.", f"{param}.strict")
            name, description, parameters = tool.get("name"), tool.get("description"), tool.get("parameters")
            if not isinstance(name, str):
                raise invalid_request("Укажите имя функции.", f"{param}.name")
            if description is not None and not isinstance(description, str):
                raise invalid_request("Описание функции должно быть строкой.", f"{param}.description")
            if parameters is not None and not isinstance(parameters, dict):
                raise invalid_request("Схема функции должна быть JSON-объектом.", f"{param}.parameters")
            tools.append(tool_definition(name, description, parameters))
    choice = "forced" if isinstance(body.tool_choice, dict) else body.tool_choice
    validate_tools(tools, choice, False)
    return tools, choice


def _validate_modes(body: ResponsesRequest) -> None:
    extra = body.model_extra or {}
    for field in ("conversation", "prompt", "context_management", "max_tool_calls"):
        if extra.get(field) is not None:
            raise invalid_request("Эта возможность Responses недоступна в Public.", field)
    if extra.get("background") not in (None, False):
        raise invalid_request("Фоновая генерация Responses недоступна.", "background")
    if extra.get("truncation") not in (None, "disabled"):
        raise invalid_request("Управление усечением Responses недоступно.", "truncation")
    text = extra.get("text")
    if text is not None:
        formatting = text.get("format") if isinstance(text, dict) else text
        if formatting is not None and (not isinstance(formatting, dict) or formatting.get("type") != "text"):
            raise invalid_request("Public поддерживает текстовое представление ответа.", "text.format")


def _trailing_results(messages: list[AgentMessage]) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        role = messages[index].role
        if role == "tool":
            return index
        if role == "assistant":
            break
    return None


def _verify_results(calls: tuple[FunctionCall, ...], results: tuple[ToolResult, ...]) -> None:
    expected = {call.id for call in calls}
    if len(expected) != len(calls) or len(expected) != len(results) or expected != {item.id for item in results}:
        raise conflict("Нужен один результат для каждого ожидающего call_id.")


def _role_text(message: AgentMessage, *, plain_user: bool = False) -> str:
    parts = []
    if message.text:
        parts.append(message.text if plain_user and message.role == "user" else f"{message.role.title()}:\n{message.text}")
    if message.calls:
        parts.append("Tool calls:\n" + json_text([asdict(call) for call in message.calls]))
    if message.results:
        parts.append("Tool results:\n" + json_text(history_message_data(message, include_metadata=True)["results"]))
    return "\n".join(parts)


class ResponsesTurn:
    def __init__(self, body: ResponsesRequest, headers: Headers, default_model: str):
        _validate_modes(body)
        self.body = body
        self.origin = zcode_routing(headers)
        self.isolated = self.origin is None and separate_client_history(headers)
        self.client_session = client_session(headers) if self.origin is None and not self.isolated else None
        self.model = body.model or default_model
        self.instructions = body.instructions or ""
        self.instructions_digest = text_digest(self.instructions)
        self.id = "resp_" + uuid4().hex
        self.created = int(time())
        self.store = body.store is not False
        self.tools, self.choice = _request_tools(body)
        self.history = _message_input(body.input)
        self.routing: AgentHistoryTurn
        self.tail_index = len(self.history) - 1
        self.live_results = False
        self.source_group: StoredGroup | None = None
        self.previous: SavedResponse | None = None
        self.prior_instructions: str | None = None
        self.operation: str | None = None
        self.history_request: tuple[str, str] | None = None
        self.result_message: AgentMessage | None = None
        self.issued_history: list[dict[str, Any]] | None = None
        self.frozen: SavedResponse | None = None
        self.output: dict[str, Any] | None = None
        self.after_results: list[AgentMessage] = []
        self.rebase = False
        self.transfer_id: str | None = None
        self.anchor: tuple[str, str] | None = None
        self.creation_digest: str

    @classmethod
    async def prepare(
        cls, body: ResponsesRequest, headers: Headers, default_model: str, state: AgentContinuations,
        *, replay: TurnReplay | None = None,
    ) -> "ResponsesTurn":
        turn = cls(body, headers, default_model)
        turn.creation_digest = text_digest(json_text(state.public.protocol.conversation_payload(None)))
        turn._validate_encoding()
        await state.prune()
        await turn._select_input(state, headers, replay=replay)
        return turn

    async def _select_input(self, state: AgentContinuations, headers: Headers, *, replay: TurnReplay | None) -> None:
        messages = self.history
        prefix: list[AgentMessage] = []
        prior = None
        result_index = _trailing_results(messages)
        if self.body.previous_response_id is not None:
            prior = await state.store.response(self.body.previous_response_id)
            if prior is None:
                raise ApiError("Предыдущий ответ Responses недоступен.", 404, {
                    "param": "previous_response_id", "upstream_error_type": "response_not_found",
                })
            self._use_saved_origin(prior, headers)
            self.previous = prior
            self.prior_instructions = prior.instructions
            prefix = _read_transcript(await state.store.response_history(prior))
            self.model = self.body.model or prior.body["model"]
        first_result = next((index for index, item in enumerate(messages) if item.role == "tool"), None)
        if prior is not None and prior.group_id is not None:
            if first_result is None:
                raise conflict("Передайте результаты функций из предыдущего ответа.")
            result_index = first_result
        elif result_index is None and first_result is not None and not any(item.calls for item in messages[:first_result]):
            result_index = first_result

        transfer = None
        if result_index is not None:
            messages, transfer = await self._select_results(state, headers, prior, prefix, messages, result_index, replay=replay)
            if self.frozen is not None:
                return

        suffix_index = None
        if not self.live_results and transfer is None:
            if prior is not None:
                self._set_operation(prior.group_id or prior.body["id"], messages)
                self.frozen = await self.replay(state)
                if self.frozen is not None:
                    return
                suffix_index = len(prefix)
                self.history = [*prefix, *messages]
                if prior.parent_uuid and prior.group_id is None and prior.body["status"] == "completed":
                    self.anchor = (prior.conversation_id, prior.parent_uuid)
            elif self.origin is not None and self.origin.tracked:
                self._set_operation(self.origin.scope, messages)
            elif self.origin is None and self.operation is None and not self.isolated:
                self._set_history_request(messages)
            if prior is None:
                self.frozen = await self.replay(state)
                if self.frozen is not None:
                    return
            self.tail_index = len(self.history) - 1
        self._validate_input()
        self.routing = AgentHistoryTurn(
            "responses", system=self.instructions, zcode=self.origin, client_session=self.client_session,
            initial_operation=self.operation, isolated=self.isolated,
            first_request_digest=self._fingerprint(self.history) if self.client_session is not None else None,
            anchor=self.anchor, suffix_index=suffix_index, new_context=prior is not None and self.anchor is None,
        )
        if self.anchor is not None and prior is not None and prior.instructions in (text_digest(""), self.instructions_digest):
            await self._restore_anchor(state, prior, prefix)
        self.rebase = self.live_results and self.prior_instructions not in (None, text_digest(""), self.instructions_digest)
        if transfer is not None:
            self.activate_transfer(transfer)

    async def _select_results(
        self, state: AgentContinuations, headers: Headers,
        prior: SavedResponse | None, prefix: list[AgentMessage], messages: list[AgentMessage], index: int,
        *, replay: TurnReplay | None,
    ) -> tuple[list[AgentMessage], ResponseTransfer | None]:
        group = await state.store.find(messages[index].results[0].id, "responses")
        issued = await state.store.response_for_group(group.id) if group is not None else None
        if group is not None and issued is None:
            raise AgentStorageError("отсутствует отправленный ответ группы Responses")
        if issued is not None and competing_origin(headers):
            incoming = zcode_origin(headers)
            if incoming is not None and incoming.kind != "service":
                if prior is None and self._historical_followup(messages, index):
                    return messages, None
                raise conflict("Запрос содержит несовместимые заголовки источника результатов.")
        if prior is not None:
            if group is not None and prior.group_id != group.id:
                raise conflict("Результаты относятся к другой группе функций.")
            if prior.group_id is not None:
                issued = prior
        elif issued is not None and self.origin is not None and self.origin.kind == "service":
            if issued.origin is None or not self.origin.agrees(issued.origin):
                issued = group = None
        if (
            prior is None and issued is not None and (
                self.isolated or (
                    (issued.client_session is not None or issued.origin is not None)
                    and not self._agrees_with_saved_origin(issued, headers)
                )
            )
            and self._historical_followup(messages, index)
        ):
            issued = group = None
        if issued is None:
            if not self._is_history(messages, index, partial=self.origin is not None and self.origin.kind == "service"):
                raise conflict("Состояние вызова недоступно. Передайте полную историю вызова и его результата.")
            return messages, None

        self._use_saved_origin(issued, headers)
        self.source_group = group
        self.prior_instructions = issued.instructions
        self.model = self.body.model or issued.body["model"]
        if self.tools is None:
            self.tools = [
                tool_definition(item["name"], item["description"], item["parameters"]) for item in issued.body["tools"]
            ]
        if self.choice is None:
            self.choice = issued.body["tool_choice"]
        suffix, result_index = self._result_suffix(issued, messages, index)
        self._set_operation(issued.group_id, suffix)
        self.frozen = await self.replay(state)
        if self.frozen is not None:
            return suffix, None
        transfer = await state.store.response_transfer(group.id) if group is not None else None
        if transfer is not None:
            assert self.result_message is not None
            if transfer.results_digest != digest_history([self.result_message]):
                raise conflict("Результаты отличаются от уже сохранённых.")
            self.history = [*_read_transcript(transfer.history), *suffix]
            self.tail_index = len(self.history) - 1
        elif group is not None and group.state != "settled" and group.expires_at > time():
            self._attach_group(group, suffix, result_index, prefix)
        else:
            if group is not None and replay is not None:
                group = await replay.recheck_group(group)
            outcome = issued.tool_outcome or (group.outcome if group is not None else None)
            if outcome in ("received", "partial", "unknown"):
                raise conflict("Исход предыдущей отправки результатов неизвестен. Начните новый ход с полной историей.")
            if prior is None:
                assert group is not None
                raise conflict(outcome_message(group))
        return suffix, transfer

    def _result_suffix(
        self, issued: SavedResponse, messages: list[AgentMessage], index: int,
    ) -> tuple[list[AgentMessage], int]:
        calls = tuple(call for message in _message_input(issued.body["output"]) for call in message.calls)
        identifiers = {call.id for call in calls}
        echo = next((
            i for i in range(index - 1, -1, -1) if any(call.id in identifiers for call in messages[i].calls)
        ), None)
        if echo is not None:
            self._verify_echo(AgentMessage("assistant", calls=calls), messages[echo])
            repeated_prefix = bool(echo) and digest_history(messages[:echo]) == issued.input_digest
            if echo and not repeated_prefix and self.previous is None:
                raise conflict("История вызова отличается от выданной шлюзом.")
            leading = [] if repeated_prefix else messages[:echo]
            suffix = [*leading, *messages[echo + 1:]]
            index = index - echo - 1 + len(leading)
        else:
            suffix = messages
        if any(message.calls for message in suffix[:index]) or any(message.calls for message in suffix[index + 1:]):
            raise conflict("Передайте результаты только текущей группы функций.")
        results = tuple(result for message in suffix if message.role == "tool" for result in message.results)
        _verify_results(calls, results)
        self.result_message = AgentMessage("tool", results=results)
        self.after_results = [message for message in suffix if message.role != "tool"]
        return suffix, index

    def _set_history_request(self, messages: list[AgentMessage]) -> None:
        split = AgentHistoryTurn._split(messages)
        if split:
            key = self._history_prefix(messages[:split])
            self.history_request = (key, self._fingerprint(messages[split:]))

    def _history_prefix(self, messages: list[AgentMessage]) -> str:
        session = self.client_session
        return history_prefix_key(
            "responses", session.family if session else "history", session.digest if session else None,
            self.creation_digest, "", digest_history(messages),
        )

    async def replay(self, state: AgentContinuations) -> SavedResponse | None:
        if self.operation is not None:
            return await state.store.response_for_operation(self.operation)
        if self.history_request is not None:
            return await state.store.response_for_history(*self.history_request)
        return None

    async def _restore_anchor(
        self, state: AgentContinuations, prior: SavedResponse, prefix: list[AgentMessage],
    ) -> None:
        uuid, parent = prior.conversation_id, prior.parent_uuid
        if await state.store.dialog(uuid) is not None:
            return
        public = state.public
        with public.lock_dialog(uuid):
            if await state.store.dialog(uuid) is not None:
                return
            try:
                actual = await public.parent(uuid, None, recheck=True)
            except ApiError as error:
                if error.data.get("upstream_error_type") == "parent_unavailable" or (
                    error.data.get("upstream_status"), error.data.get("upstream_error_type")
                ) in {(404, "resource_not_found"), (403, "user_conversation_conflict")}:
                    return
                raise
            if actual != parent:
                return
            if prior.public_tool_names is not None:
                names = set(prior.public_tool_names)
            else:
                names = legacy_response_tool_names(prior.body)
                names.update(call.name for message in prefix for call in message.calls if alias_base(call.name) is None)
            await state.restore_response_dialog(AgentDialog(
                uuid, state="ready", protocol="responses", routing=self.routing.routing,
                client_session_digest=self.routing.session_id, system_digest=prior.instructions,
                creation_digest=self.creation_digest, parent_uuid=parent, history_digest=digest_history(prefix),
                context_tokens=prior.body["usage"]["input_tokens"], client_tool_names=tuple(sorted(names)),
            ))
            session = public.sessions[uuid]
            session.last_message_uuid = parent
            session.refresh_parent = False
            session.client_tool_names.update(names)

    def _set_operation(self, source: str | None, messages: list[AgentMessage]) -> None:
        self.operation = text_digest(json_text(["responses-v1", source, self._fingerprint(messages)]))

    def _fingerprint(self, messages: list[AgentMessage]) -> str:
        scope: str | list[str] | None = self.origin.scope if self.origin is not None else None
        if self.client_session is not None:
            scope = [self.client_session.family, self.client_session.digest]
        return text_digest(json_text([
            scope,
            digest_history(messages), self.instructions_digest, self.model, self.tools, self.choice,
            self.store, self.body.max_output_tokens, self.body.parallel_tool_calls, self.body.metadata,
        ]))

    @staticmethod
    def _agrees_with_saved_origin(saved: SavedResponse, headers: Headers) -> bool:
        source = ToolOrigin.capture(saved.client_session, saved.origin, None)
        return source.agrees(headers) if source is not None else zcode_origin(headers) is None

    def _use_saved_origin(self, saved: SavedResponse, headers: Headers) -> None:
        if not self._agrees_with_saved_origin(saved, headers):
            raise conflict("Источник запроса не соответствует сохранённому ответу.")
        self.origin = saved.origin
        self.client_session = saved.client_session
        self.isolated = False

    @staticmethod
    def _is_history(messages: list[AgentMessage], index: int, *, partial: bool = False) -> bool:
        if index == 0 or not messages[index - 1].calls:
            return False
        calls, results = messages[index - 1].calls, messages[index].results
        if partial:
            return {result.id for result in results} <= {call.id for call in calls}
        _verify_results(calls, results)
        return True

    def _historical_followup(self, messages: list[AgentMessage], index: int) -> bool:
        return any(message.role == "user" for message in messages[index + 1:]) and self._is_history(messages, index)

    @staticmethod
    def _verify_echo(issued: AgentMessage, echo: AgentMessage) -> None:
        def calls(message: AgentMessage) -> str:
            return json_text(sorted((asdict(call) for call in message.calls), key=lambda call: call["id"]))
        if calls(issued) != calls(echo):
            raise conflict("Имя или аргументы вызова отличаются от выданных шлюзом.")

    def _attach_group(
        self, group: StoredGroup, messages: list[AgentMessage], index: int, prefix: list[AgentMessage],
    ) -> None:
        checkpoint = group.checkpoint
        if checkpoint is None or checkpoint.response_history is None:
            raise AgentStorageError("отсутствует сохранённая история вызова Responses")
        saved = _read_transcript(checkpoint.response_history)
        if prefix and digest_history(prefix) != digest_history(saved):
            raise conflict("Предыдущий ответ относится к другой истории функций.")
        self.issued_history = checkpoint.response_history
        self.history = [*saved, *messages]
        self.tail_index = len(saved) + index
        self.live_results = True

    def _validate_input(self) -> None:
        if self.body.parallel_tool_calls is False and self.tools and self.choice != "none":
            raise invalid_request("Public API не позволяет запретить параллельные вызовы.", "parallel_tool_calls")
        if not self.instructions.strip() and not any(item.text.strip() or item.calls or item.results for item in self.history):
            raise invalid_request("Укажите содержимое запроса.", "input")

    def _validate_encoding(self) -> None:
        for field in ("model", "instructions", "previous_response_id"):
            value = getattr(self.body, field)
            if value is not None:
                try:
                    value.encode()
                except UnicodeError:
                    raise invalid_request("Поле должно содержать текст UTF-8.", field) from None
        try:
            json_text(_transcript(self.history)).encode()
            json_text(self.body.metadata).encode()
        except ValueError:
            raise invalid_request("Запрос должен содержать JSON и текст UTF-8.", "input") from None

    def accept_results(self, group: StoredGroup) -> None:
        assert group.checkpoint is not None and self.source_group is not None and group.id == self.source_group.id
        context = group.checkpoint.dialog_context
        if context is not None:
            self.routing.generation = context.generation
            self.routing.history_digest = digest_history(self.history)

    def transfer(self) -> ResponseTransfer:
        assert self.source_group is not None and self.result_message is not None and self.issued_history is not None
        return ResponseTransfer(self.source_group.id, digest_history([self.result_message]), self.issued_history)

    def activate_transfer(self, transfer: ResponseTransfer) -> None:
        self.transfer_id = transfer.group_id
        self.live_results = False
        self.tail_index = len(self.history) - 1
        self.routing = AgentHistoryTurn(
            "responses", system=self.instructions, zcode=self.origin, client_session=self.client_session,
            initial_operation="transfer:" + transfer.group_id, new_context=True,
        )

    def render(self, short: list[AgentMessage] | None) -> AgentInput:
        instruction = self.instructions
        if short is not None and self.routing.matched_system == self.instructions_digest:
            instruction = ""
        messages = self.history if short is None else short
        chunks = [_role_text(message, plain_user=short is not None) for message in messages]
        if instruction:
            chunks.insert(0, f"System:\n{instruction}")
        if messages and messages[-1].role == "tool":
            chunks.append("Продолжи после приведённых результатов инструментов.")
        text = "\n\n".join(part for part in chunks if part)
        if not text:
            text = "Продолжи беседу."
        return AgentInput(text, len(instruction), sum(len(message.text) for message in messages if message.role == "user"))

    def followup(
        self, checkpoint: AgentCheckpoint, tools: list[dict[str, Any]], choice: str, in_progress: bool,
    ) -> str | None:
        parts = [_role_text(message, plain_user=True) for message in self.after_results]
        if self.instructions and self.instructions_digest != self.prior_instructions:
            parts.insert(0, f"System:\n{self.instructions}")
        content = "\n\n".join(part for part in parts if part)
        if content:
            return content
        if in_progress or choice != checkpoint.choice or tools != checkpoint.tools:
            return "Продолжи после полученных результатов инструментов."
        return None

    def visible_history(self, text: str, calls: list[FunctionCall]) -> list[dict[str, Any]]:
        return _transcript([*self.history, AgentMessage("assistant", text, tuple(calls))])

    def response(self, *, status: str, output: list[dict[str, Any]], usage: dict | None = None, error: dict | None = None) -> dict:
        return {
            "id": self.id, "object": "response", "created_at": self.created, "status": status,
            "model": self.model, "output": output, "error": error,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "parallel_tool_calls": self.body.parallel_tool_calls is not False,
            "tools": [{"type": "function", "strict": False, **tool} for tool in self.tools or []],
            "tool_choice": self.choice or "auto", "usage": usage, "metadata": self.body.metadata or {},
            "instructions": self.body.instructions, "previous_response_id": self.body.previous_response_id,
            "max_output_tokens": self.body.max_output_tokens, "store": self.store,
        }

    def message(self, text: str, status: str, *, start: bool = False) -> dict[str, Any]:
        return {
            "id": "msg_" + self.id.removeprefix("resp_"), "type": "message", "role": "assistant", "status": status,
            "content": [] if start else [{"type": "output_text", "text": text, "annotations": [], "logprobs": []}],
        }

    def finish(
        self, step: AgentStep, parent: str | None, calls: list[FunctionCall], group: str | None,
        public_tool_names: set[str],
    ) -> ResponseWrite | None:
        status = "incomplete" if step.finish_reason == "max_tokens" else "completed"
        output = [self.message(step.text, status)] if step.text or not calls else []
        output.extend({
            "id": "fc_" + call.id.removeprefix("call_"), "type": "function_call", "name": call.name,
            "call_id": call.id, "arguments": json_text(call.arguments), "status": "completed",
        } for call in calls)
        measured = step.usage(calls)
        usage = {
            "input_tokens": measured["prompt_tokens"],
            "input_tokens_details": {"cached_tokens": measured.get("cached_tokens", 0)},
            "output_tokens": measured["completion_tokens"],
            "output_tokens_details": {"reasoning_tokens": measured.get("reasoning_tokens", 0)},
            "total_tokens": measured["total_tokens"],
        }
        self.output = self.response(status=status, output=output, usage=usage)
        source_group = self.source_group.id if self.source_group else None
        if self.store or group is not None or source_group is not None:
            record = SavedResponse(
                step.conversation_id, parent, self.origin, self.instructions_digest, digest_history(self.history), group, self.output,
                public_tool_names=tuple(sorted(public_tool_names)),
                client_session=self.client_session,
            )
            operation = self.operation
            dialog = self.routing.dialog
            if (
                operation is None and self.history_request is not None and dialog is not None and dialog.parent_uuid
                and self.routing.decision in ("history_match", "history_recovery")
            ):
                operation = history_operation(dialog.conversation_id, dialog.parent_uuid, self.history_request[1])
            prefix = None
            if (
                self.store and self.origin is None and not self.isolated and status == "completed"
                and group is None and parent is not None
            ):
                history = [*self.history, AgentMessage("assistant", step.text)]
                prefix = self._history_prefix(history)
            return ResponseWrite(
                record, self.visible_history(step.text, calls) if self.store else [], self.store, operation, source_group,
                prefix,
            )
        return None
