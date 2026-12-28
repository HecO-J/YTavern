"""Stream membership and latest-frame delivery for Unity push and pull clients."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Callable, Optional


@dataclass(frozen=True)
class StageFrame:
    """Single QOI frame or diagnostic error emitted by YousaStage.exe."""

    sequence: int
    qoi: bytes = b""
    error: str = ""


@dataclass
class StreamSubscribers:
    """Subscription counts updated under the player's send lock."""

    total: int = 0
    remote: int = 0
    remote_hd: int = 0

    def add(self, remote: bool, remote_hd: bool) -> None:
        self.total += 1
        if remote:
            self.remote += 1
            if remote_hd:
                self.set_remote_hd(True)

    def remove(self, remote: bool, remote_hd: bool) -> None:
        self.total = max(0, self.total - 1)
        if remote:
            self.remote = max(0, self.remote - 1)
            if remote_hd:
                self.set_remote_hd(False)

    def set_remote_hd(self, hd: bool) -> None:
        self.remote_hd = max(0, self.remote_hd + (1 if hd else -1))


class StageFrames:
    """Coalesce images, retaining diagnostics even while a push client has no credit."""

    def __init__(self) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._frame_cond: Optional[asyncio.Condition] = None
        self.latest = StageFrame(0)
        self._latest_error = StageFrame(0)
        self._push_listeners: set[asyncio.Event] = set()

    def _get_frame_cond(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._frame_cond is None:
            self._loop = loop
            self._frame_cond = asyncio.Condition()
        return self._frame_cond

    def discard_image(self) -> None:
        """Invalidate stale geometry without advancing the stream sequence."""
        if self.latest.qoi:
            self.latest = StageFrame(self.latest.sequence)

    async def reset(self) -> None:
        """Clear the previous player's image and error, preserving subscriber cursors."""
        async with self._get_frame_cond():
            self.latest = StageFrame(self.latest.sequence)
            self._latest_error = self.latest

    async def publish(self, *, qoi: bytes = b"", error: str = "") -> None:
        cond = self._get_frame_cond()
        async with cond:
            self.latest = StageFrame(
                self.latest.sequence + 1,
                qoi=qoi,
                error=error,
            )
            if error:
                self._latest_error = self.latest
            for listener in self._push_listeners:
                listener.set()
            cond.notify_all()

    def _has_newer_frame(self, after_sequence: int) -> bool:
        return self.latest.sequence > after_sequence and bool(
            self.latest.qoi or self.latest.error
        )

    def watch_push(self, listener: asyncio.Event):
        self._push_listeners.add(listener)
        listener.set()

    def unwatch_push(self, listener: asyncio.Event):
        self._push_listeners.discard(listener)

    def push_frame_after(self, sequence: int, *, credit: bool) -> Optional[StageFrame]:
        if self._latest_error.sequence > sequence and self._latest_error.error:
            return self._latest_error
        if credit and self.latest.sequence > sequence and self.latest.qoi:
            return self.latest
        return None

    async def wait_for_frame(
        self, after_sequence: int, timeout: float, stopped: Callable[[], bool],
    ) -> Optional[StageFrame]:
        cond = self._get_frame_cond()
        async with cond:
            if not stopped() and not self._has_newer_frame(after_sequence):
                try:
                    await asyncio.wait_for(
                        cond.wait_for(lambda: stopped() or self._has_newer_frame(after_sequence)),
                        timeout=max(0.05, float(timeout)),
                    )
                except asyncio.TimeoutError:
                    pass
            return self.latest if self._has_newer_frame(after_sequence) else None
