"""Read activity on the owning event loop without opening the database."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.services.runtime import AppRuntime


class PlaybackPresence:
    """One lease per player. A tab can disappear without sending a final stop."""

    def __init__(self) -> None:
        self._players: dict[tuple[str, str], tuple[int, float, bool]] = {}
        self._overflow_until = 0.0

    def report(self, device: str, client: str, sequence: int, active: bool) -> None:
        now = time.monotonic()
        self._players = {key: row for key, row in self._players.items() if row[1] > now}
        key = (device, client)
        prior = self._players.get(key)
        if prior and sequence <= prior[0]:
            return
        # Browsers can throttle a background timer to once a minute.
        expires = now + 75
        if not prior and len(self._players) >= 128:
            if active:
                self._overflow_until = expires
            return
        # Keep stop sequence numbers too, so late heartbeats cannot undo them.
        self._players[key] = (sequence, expires, active)

    @property
    def busy(self) -> bool:
        now = time.monotonic()
        return now < self._overflow_until or any(
            active and expires > now for _, expires, active in self._players.values()
        )


def is_idle(rt: AppRuntime) -> bool:
    """Check all sessions, including work that outlives the final streamed token."""
    return not (
        rt.shutting_down or rt.db.maintenance.restoring
        or rt.turns_pending or rt.guard.has_producers
        or rt.tts_loading or rt.tts_switch_lock.locked() or rt.asr_lock.locked()
        or any(p.busy for p in (rt.pipeline, rt.retiring_pipeline) if p is not None)
        or rt.playback_presence.busy or rt.sleep_scheduler.busy or rt.memory.summarizing
        or (rt.indexing is not None and not rt.indexing.done())
    )
