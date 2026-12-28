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


def bind_song_activity(rt: AppRuntime, state) -> None:
    rt.vocal_separator = state.vocal_separator
    rt.song_installer = getattr(state, "song_installer", None)
    rt.lyrics_installer = getattr(state, "lyrics_installer", None)


def _song_work_pending(rt: AppRuntime) -> bool:
    # Avoid get_status(), which starts workers and filters by character. A
    # contended lock can itself mean that the worker is publishing a result.
    separator = getattr(rt, "vocal_separator", None)
    if separator is not None:
        if not separator._lock.acquire(blocking=False):
            return True
        try:
            if (separator._active is not None or separator._queue or separator._tts_paused
                    or getattr(separator, "_resume_pending", False)
                    or (separator._process is not None and separator._process.poll() is None)
                    or (separator._thread is not None and separator._thread.is_alive())):
                return True
        finally:
            separator._lock.release()
    runtimes = set()
    for name in ("song_installer", "lyrics_installer"):
        installer = getattr(rt, name, None)
        if installer is not None:
            if not installer._lock.acquire(blocking=False):
                return True
            try:
                if installer._process is not None and installer._process.poll() is None:
                    return True
                runtimes.add(installer.runtime)
            finally:
                installer._lock.release()
    if runtimes:
        # The command-line installers share the same nonblocking installation lock.
        from tools.songs.prepare_demucs import installation_in_progress
        try:
            return any(installation_in_progress(runtime) for runtime in runtimes)
        except OSError:
            return True
    return False


def is_idle(rt: AppRuntime) -> bool:
    """Check all sessions, including work that outlives the final streamed token."""
    return not (
        rt.shutting_down or rt.db.maintenance.restoring or getattr(rt, "tts_paused_for_songs", False)
        or _song_work_pending(rt)
        or rt.turns_pending or rt.guard.has_producers
        or rt.tts_loading or rt.tts_switch_lock.locked() or rt.asr_lock.locked()
        or any(p.busy for p in (rt.pipeline, rt.retiring_pipeline) if p is not None)
        or rt.playback_presence.busy or rt.sleep_scheduler.busy or rt.memory.summarizing
        or (rt.indexing is not None and not rt.indexing.done())
    )
