"""HTTP response ownership while a Public request is connected."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress

import anyio
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse
from starlette.types import Message, Receive, Scope, Send


async def close_stream_resources(resources: AsyncExitStack) -> None:
    with anyio.CancelScope(shield=True):
        await resources.aclose()


class ClientDisconnectMonitor:
    def __init__(self) -> None:
        self.disconnected = False
        self._operation: anyio.CancelScope | None = None

    def disconnect(self) -> None:
        self.disconnected = True
        if self._operation is not None:
            self._operation.cancel()

    async def _listen(self, receive: Receive) -> None:
        try:
            while (await receive())["type"] != "http.disconnect":
                pass
        except Exception:
            self.disconnect()
            raise
        self.disconnect()

    @asynccontextmanager
    async def watch(self, receive: Receive) -> AsyncIterator[None]:
        # The request body has already been read. This task owns receive until
        # it is joined, including when control is passed to a streaming response.
        with anyio.CancelScope() as scope:
            self._operation = scope
            if self.disconnected:
                scope.cancel()
            listener = asyncio.create_task(self._listen(receive))
            try:
                yield
            finally:
                self._operation = None
                listener.cancel()
                with anyio.CancelScope(shield=True), suppress(asyncio.CancelledError):
                    await listener

    @asynccontextmanager
    async def prepare(
        self, receive: Receive, resources: AsyncExitStack, *, stream: bool,
    ) -> AsyncIterator[None]:
        async with self.watch(receive):
            prepared = False
            try:
                yield
                prepared = True
            except asyncio.CancelledError:
                self.disconnected = True
                raise
            finally:
                if not stream or not prepared:
                    await resources.aclose()


class UpstreamStreamingResponse(StreamingResponse):
    def __init__(
        self, content, *, resources: AsyncExitStack, disconnect: ClientDisconnectMonitor | None = None, **kwargs,
    ):
        super().__init__(content, **kwargs)
        self._resources = resources.pop_all()
        self._disconnect = disconnect

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._disconnect is None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                await close_stream_resources(self._resources)
            return

        disconnect = self._disconnect

        async def send_event(message: Message) -> None:
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                # ASGI can report http.disconnect after the final body message.
                # Complete network reconciliation while the listener can still
                # distinguish a disconnect from normal response completion.
                await self._resources.aclose()
            await anyio.lowlevel.checkpoint_if_cancelled()
            try:
                await send(message)
            except OSError as error:
                disconnect.disconnect()
                raise ClientDisconnect() from error

        async with disconnect.watch(receive):
            try:
                await self.stream_response(send_event)
            except asyncio.CancelledError:
                disconnect.disconnected = True
                raise
            finally:
                await self._resources.aclose()
        if self.background is not None:
            await self.background()
