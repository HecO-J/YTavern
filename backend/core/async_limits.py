"""Async timeout contexts for the supported 3.10–3.12 desktop interpreters."""
from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from threading import Event
from typing import Callable

if sys.version_info >= (3, 11):
    from asyncio import timeout, timeout_at
else:
    from anyio import fail_after

    @asynccontextmanager
    async def timeout(delay: float):
        # AnyIO is already used by FastAPI and HTTPX. Its timeout raises the
        # built-in TimeoutError, unlike asyncio.wait_for on Python 3.10.
        with fail_after(delay):
            yield

    def timeout_at(deadline: float):
        return timeout(deadline - asyncio.get_running_loop().time())


@asynccontextmanager
async def disconnect_event(request, *, on_disconnect: Callable[[], None] | None = None):
    """Signal a synchronous worker on disconnect. Use after consuming the request body."""
    cancel = Event()

    async def watch():
        while not cancel.is_set():
            message = await request.receive()
            if message["type"] == "http.disconnect":
                cancel.set()
                if on_disconnect is not None:
                    on_disconnect()
                return

    watcher = asyncio.create_task(watch())
    try:
        yield cancel
    finally:
        cancel.set()
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
