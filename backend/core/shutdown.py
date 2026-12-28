"""LIFO resource ownership and exception observation for the server lifespan."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
import threading

_LOG = logging.getLogger("ytavern.shutdown")
Cleanup = Callable[[], Awaitable[object]]


@dataclass(frozen=True)
class _Step:
    name: str
    cleanup: Cleanup
    timeout: float | None
    escalate: Cleanup | None


def _fault(phase: str, name: str, error: BaseException) -> None:
    # Worker exceptions may contain credentials, transcripts or absolute paths.
    kind = type(error).__name__
    _LOG.error("%s failed resource=%s error=%s", phase, name, kind,
               extra={"phase": phase, "resource": name, "error_type": kind})


async def run_blocking(callback: Callable[[], object]) -> object:
    """A wedged external join must not wedge asyncio's default-executor shutdown."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def complete(value, error):
        if not done.done():
            if error is None:
                done.set_result(value)
            else:
                done.set_exception(error)

    def worker():
        try:
            result = callback()
        except Exception as exc:
            args = (None, exc)
        else:
            args = (result, None)
        try:
            loop.call_soon_threadsafe(complete, *args)
        except RuntimeError:
            if not loop.is_closed():
                raise

    threading.Thread(target=worker, name="ytavern-cleanup", daemon=True).start()
    return await done


class ShutdownRegistry:
    """Register immediately after acquisition, including during partial startup."""

    def __init__(self):
        self._steps: list[_Step] = []
        self._tasks: set[asyncio.Future] = set()
        self._closing: asyncio.Task | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()

    def register(self, name: str, cleanup: Cleanup, *, timeout: float | None = 10,
                 escalate: Cleanup | None = None) -> None:
        self._steps.append(_Step(name, cleanup, timeout, escalate))

    def register_thread(self, name: str, callback: Callable[[], object], *, timeout: float = 10,
                        escalate: Cleanup | None = None) -> None:
        self.register(name, lambda: run_blocking(callback), timeout=timeout, escalate=escalate)

    def track(self, name: str, task: asyncio.Future):
        """Observe at completion, even if the owner drops its reference before shutdown."""
        def finished(done):
            self._tasks.discard(done)
            if not done.cancelled() and (error := done.exception()) is not None:
                _fault("background", name, error)

        self._tasks.add(task)
        task.add_done_callback(finished)
        return task

    def spawn(self, name, coro, *, cancel=True, timeout=10, escalate=None):
        task = self.track(name, asyncio.create_task(coro, name=name))

        async def finish():
            if cancel:
                task.cancel()
            # track reports errors once. Do not leak cancellation into the registry.
            await asyncio.gather(task, return_exceptions=True)

        self.register(name, finish, timeout=timeout, escalate=escalate)
        return task

    async def _run(self, step: _Step) -> None:
        async def invoke():
            await step.cleanup()

        task = asyncio.create_task(invoke(), name=f"close-{step.name}")
        try:
            # wait_for can block indefinitely if a worker ignores cancellation.
            done, _ = await asyncio.wait({task}, timeout=step.timeout)
            if done:
                task.result()
                return
            task.cancel()
            self.track(step.name, task)
            _fault("timeout", step.name, TimeoutError())
        except (Exception, asyncio.CancelledError) as exc:
            _fault("shutdown", step.name, exc)
        if step.escalate is not None:
            await self._run(_Step(step.name + ".escalate", step.escalate, 2, None))

    async def _drain(self) -> None:
        while self._steps:
            await self._run(self._steps.pop())

    async def close(self) -> None:
        # A cancelled lifespan must still wait for ongoing commits. Concurrent
        # callers share one drain so dependency order remains strictly LIFO.
        if self._closing is None:
            self._closing = asyncio.create_task(self._drain())
        cancelled = None
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError as exc:
                cancelled = exc
        self._closing.result()
        if cancelled is not None:
            raise cancelled
