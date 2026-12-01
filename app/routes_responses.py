"""OpenAI Responses HTTP and SSE for the Public API of 1C Workmate."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .agent_api import AgentStep, get_client, invalid_request, open_agent_step, request_id, restored_step, text_reply_step, transfer_response_results
from .agent_replay import start_turn_replay
from .agent_state import AgentStorageError, complete_state_change
from .agent_titles import native_title
from .config import check_gateway_api_key, get_settings
from .errors import error_response
from .http_responses import ClientDisconnectMonitor, UpstreamStreamingResponse
from .onec_models import ApiError
from .request_observation import record_conversation, record_failure
from .request_trace import offer_client_json, trace_step
from .responses_turn import ResponsesRequest, ResponsesTurn
from .routes_openai import openai_agent_error


router = APIRouter()
logger = logging.getLogger(__name__)


class _Events:
    def __init__(self) -> None:
        self.sequence = 0

    def event(self, kind: str, **values: Any) -> bytes:
        payload = {"type": kind, "sequence_number": self.sequence, **values}
        self.sequence += 1
        data = json.dumps(payload, ensure_ascii=False)
        return f"event: {kind}\ndata: {data}\n\n".encode()

    def open_text(self, item: dict[str, Any]) -> list[bytes]:
        return [
            self.event("response.output_item.added", output_index=0, item=item),
            self.event(
                "response.content_part.added", item_id=item["id"], output_index=0, content_index=0,
                part={"type": "output_text", "text": "", "annotations": [], "logprobs": []},
            ),
        ]

    def text_chunk(self, item: dict[str, Any], chunk: str) -> bytes:
        return self.event(
            "response.output_text.delta", item_id=item["id"], output_index=0, content_index=0, delta=chunk, logprobs=[],
        )

    def close_text(self, item: dict[str, Any]) -> list[bytes]:
        part = item["content"][0]
        position = {"item_id": item["id"], "output_index": 0, "content_index": 0}
        return [
            self.event("response.output_text.done", **position, text=part["text"], logprobs=[]),
            self.event("response.content_part.done", **position, part=part),
            self.event("response.output_item.done", output_index=0, item=item),
        ]

    def function(self, item: dict[str, Any], index: int) -> list[bytes]:
        position = {"output_index": index, "item_id": item["id"]}
        return [
            self.event("response.output_item.added", output_index=index, item={
                **item, "arguments": "", "status": "in_progress",
            }),
            self.event("response.function_call_arguments.delta", **position, delta=item["arguments"]),
            self.event("response.function_call_arguments.done", **position, name=item["name"], arguments=item["arguments"]),
            self.event("response.output_item.done", output_index=index, item=item),
        ]


async def _stream(turn: ResponsesTurn, step: AgentStep | None) -> AsyncIterator[bytes]:
    events = _Events()
    frozen = turn.frozen.body if turn.frozen is not None else None
    initial = (
        {**frozen, "status": "in_progress", "output": [], "usage": None, "incomplete_details": None}
        if frozen is not None else turn.response(status="in_progress", output=[])
    )
    yield events.event("response.created", response=initial)
    opened = False
    try:
        if step is not None:
            start = turn.message("", "in_progress", start=True)
            async with aclosing(step.text_chunks()) as chunks:
                async for chunk in chunks:
                    if not opened:
                        for event in events.open_text(start):
                            yield event
                        opened = True
                    yield events.text_chunk(start, chunk)
        final = frozen if frozen is not None else turn.output
        if final is None:
            raise AgentStorageError("ответ Responses не зафиксирован")
        for index, item in enumerate(final["output"]):
            if item["type"] == "message":
                if not opened:
                    for event in events.open_text({**item, "status": "in_progress", "content": []}):
                        yield event
                    text = item["content"][0]["text"]
                    if text:
                        yield events.text_chunk(item, text)
                for event in events.close_text(item):
                    yield event
            else:
                for event in events.function(item, index):
                    yield event
        yield events.event(f"response.{final['status']}", response=final)
    except ApiError as error:
        record_failure()
        yield events.event("response.failed", response=turn.response(
            status="failed", output=[], error={"code": "server_error", "message": error.message},
        ))
    except Exception as error:
        record_failure()
        logger.error("Responses stream failed (%s)", type(error).__name__)
        yield events.event("response.failed", response=turn.response(
            status="failed", output=[], error={"code": "server_error", "message": "Internal server error"},
        ))


async def _body(request: Request) -> ResponsesRequest:
    try:
        raw = await request.json()
    except (ValueError, UnicodeError):
        raise invalid_request("Тело запроса должно содержать JSON.") from None
    offer_client_json(raw)
    try:
        return ResponsesRequest.model_validate(raw)
    except ValidationError as error:
        location = error.errors()[0]["loc"]
        param = location[0] if location and location[0] in ResponsesRequest.model_fields else None
        raise invalid_request("Некорректный запрос Responses.", param) from None


@router.post("/v1/responses")
async def create_response(request: Request):
    settings = get_settings()
    identifier = request_id(request)
    if not check_gateway_api_key(request.headers.get("authorization"), settings):
        return error_response("Invalid or missing API key", "authentication_error", 401)
    resources = AsyncExitStack()
    disconnect = ClientDisconnectMonitor()
    try:
        body = await _body(request)
        client = get_client(request)
        if client.public is None:
            return error_response("Маршрут доступен только в Public.", "not_found_error", 404)
        state = getattr(request.app.state, "agent_continuations", None)
        if state is None or state.public is not client.public:
            raise AgentStorageError("SQLite was not initialized by the HTTP lifespan")
        step = None
        async with disconnect.prepare(request.receive, resources, stream=body.stream):
            replay = start_turn_replay(request, "responses", body)
            turn = await ResponsesTurn.prepare(body, request.headers, settings.PUBLIC_MODEL_ID, state, replay=replay)
            if turn.frozen is None:
                try:
                    if turn.rebase or turn.transfer_id:
                        assert turn.source_group is not None
                        resources.enter_context(state.lock_anthropic_session(
                            "responses-transfer:" + turn.source_group.id, client_name="Responses",
                        ))
                        resources.enter_context(state.public.use_response_transfer(turn.source_group.id))
                        if turn.rebase:
                            transfer = turn.transfer()
                            await transfer_response_results(state, turn, identifier, transfer)
                            turn.activate_transfer(transfer)
                    text_config = (body.model_extra or {}).get("text")
                    output_format = text_config.get("format") if isinstance(text_config, dict) else None
                    title = None if body.previous_response_id else await native_title(
                        request, turn.history, turn.instructions, tools=bool(turn.tools), output_format=output_format,
                    )
                    if title is None:
                        if replay is not None:
                            replay.note_results(turn.history)
                        step = await resources.enter_async_context(open_agent_step(
                            request, client, protocol="responses", model=turn.model, messages=turn.history,
                            tools=turn.tools, choice=turn.choice, max_tokens=body.max_output_tokens,
                            zcode=turn.origin, responses=turn, disconnect=disconnect,
                        ))
                    else:
                        step = text_reply_step(
                            "responses", turn.model, *title, turn.render(None).text, identifier=turn.id,
                            max_tokens=body.max_output_tokens,
                        )

                        async def finish_title(parent, text, context_tokens, replay_text):
                            saved = turn.finish(step, parent, [], None, set())
                            if saved is not None:
                                await complete_state_change(state.store.save_response(saved))

                        step.complete_turn = finish_title
                except ApiError as error:
                    if error.status_code == 409:
                        turn.frozen = await turn.replay(state)
                    if turn.frozen is None:
                        saved = await replay.recover(error) if replay is not None else None
                        if saved is None:
                            raise
                        step = restored_step("responses", saved)
                        turn.id = step.id
                        turn.finish(step, None, step.calls, None, set())
                if step is not None and not body.stream:
                    await step.collect()
        if disconnect.disconnected:
            return Response(status_code=204)
        conversation = step.conversation_id if step is not None else turn.frozen.conversation_id
        if not await state.store.conversation_available(conversation):
            raise ApiError("Беседа удалена.", 404, {"upstream_error_type": "resource_not_found"})
        if turn.frozen is not None:
            record_conversation(conversation)
            trace_step("routing", decision="saved_reply")
            if replay is not None:
                replay.delivery = (conversation, turn.frozen.body["id"])
        headers = {"x-request-id": identifier, "X-1C-Conversation-Id": f"public:{conversation}"}
        if body.stream:
            source = await resources.enter_async_context(aclosing(_stream(turn, step)))
            return UpstreamStreamingResponse(
                source, resources=resources, disconnect=disconnect, media_type="text/event-stream",
                headers={**headers, "Cache-Control": "no-cache"},
            )
        output = turn.frozen.body if turn.frozen is not None else turn.output
        if output is None:
            raise AgentStorageError("ответ Responses не зафиксирован")
        return JSONResponse(output, headers=headers)
    except ApiError as error:
        response = openai_agent_error(error)
        response.headers["x-request-id"] = identifier
        return response
    except Exception as error:
        logger.error("Responses request failed request_id=%s (%s)", identifier, type(error).__name__)
        return error_response("Internal server error", "internal_error", 500)
    finally:
        await resources.aclose()
