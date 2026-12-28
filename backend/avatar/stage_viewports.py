"""Arbitrate local and remote views and synchronize the Unity window under its send lock."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Literal, Optional, Protocol, cast

from backend.avatar.stage_frames import StageFrames, StreamSubscribers
from backend.avatar.stage_protocol import ACTIVITY_STATES, compute_locked_16_9_viewport

WindowMode = Literal["embedded", "sleep", "desktop_pet"]
_VALID_WINDOW_MODES: frozenset[str] = frozenset({"embedded", "sleep", "desktop_pet"})
_ACTIVITY_PRIORITY = {"hidden": 0, "background": 1, "foreground": 2}


@dataclass
class StreamView:
    activity: str = "foreground"
    height: int = 1080
    quality: str = "hd60"
    pending_viewport: Optional[tuple[int, str]] = None


class _PlayerTransport(Protocol):
    _closed: bool
    _player_capabilities: list[str]

    def _get_send_lock(self) -> asyncio.Lock: ...
    def _is_running(self) -> bool: ...
    async def _send_locked(self, payload: dict[str, Any]) -> bool: ...


class StageViewports:
    """Own window modes, per-viewer preferences, and negotiated render geometry."""

    def __init__(self, player: _PlayerTransport, frames: StageFrames) -> None:
        self._transport = player
        self._frames = frames
        self._subscribers = StreamSubscribers()
        self._mode: WindowMode = "sleep"
        self._resume_mode: WindowMode = "sleep"
        self._resume_spout = False
        self._activity = "foreground"
        self._tray_sleep = False
        self._tts_yield = False
        self._fps_limit = 60
        self._quality = "hd60"
        self._viewport = compute_locked_16_9_viewport(1080)
        self._sent_viewport: Optional[dict[str, int]] = None
        self._failed_viewport: Optional[dict[str, int]] = None
        self._viewport_task: Optional[asyncio.Task] = None
        self._spout_enabled = False
        self._views: dict[object, StreamView] = {}

    def record_window_mode(self, outbound: dict[str, Any]) -> None:
        """Apply a validated command, including direct send_command calls."""
        mode = str(outbound.get("mode") or "")
        if mode in _VALID_WINDOW_MODES:
            self._mode = cast(WindowMode, mode)
        if "spout_enabled" in outbound:
            self._spout_enabled = bool(outbound["spout_enabled"])

    def reset_negotiation(self) -> None:
        self._sent_viewport = None
        self._failed_viewport = None

    def take_pending_task(self) -> Optional[asyncio.Task]:
        task, self._viewport_task = self._viewport_task, None
        return task

    def needs_sync(self) -> bool:
        return self._subscribers.total > 0 or self._mode != "sleep" or self._spout_enabled

    def stats(self) -> dict[str, Any]:
        return {
            "mode": self._mode,
            "spout_enabled": self._spout_enabled,
            "subscribers": self._subscribers.total,
            "viewport": self._effective_viewport(),
            "quality_preset": self._quality,
            "activity": "hidden" if self._tray_sleep else self._activity,
        }

    async def _send_mode_locked(self, mode: WindowMode, spout_enabled: bool) -> None:
        await self._transport._send_locked({
            "type": "window_mode", "mode": mode, "spout_enabled": spout_enabled,
        })

    async def sync_window_mode(self) -> None:
        """Re-apply active Sleep Gate window mode and Spout flag under _send_lock."""
        async with self._transport._get_send_lock():
            if self._transport._closed:
                return
            target_mode: WindowMode
            if self._tray_sleep or self._activity == "hidden":
                target_mode = "sleep"
            elif self._mode != "sleep":
                target_mode = self._mode
            elif self._subscribers.total > 0:
                target_mode = "embedded"
            else:
                target_mode = "sleep"
            if target_mode != "sleep":
                await self._send_viewport_locked()
            if target_mode != "sleep" or self._spout_enabled or self._tray_sleep or self._activity == "hidden":
                await self._send_mode_locked(target_mode, self._spout_enabled)

    async def set_window_mode(self, mode: WindowMode, spout_enabled: bool = False) -> None:
        """Switch Unity player between embedded, sleep, and desktop_pet modes."""
        if mode not in _VALID_WINDOW_MODES:
            raise ValueError(f"Unsupported window mode: {mode!r}")
        async with self._transport._get_send_lock():
            self._resume_mode = mode
            self._resume_spout = bool(spout_enabled)
            if self._tray_sleep or self._activity == "hidden":
                mode, spout_enabled = "sleep", False
            elif mode != "sleep":
                await self._send_viewport_locked()
            await self._send_mode_locked(mode, bool(spout_enabled))

    async def subscribe_stream(self, owner=None, *, remote: bool = False, remote_hd: bool = False) -> None:
        """Increment stream subscriber count and wake Unity from sleep on first viewer."""
        async with self._transport._get_send_lock():
            new_owner = owner is not None and owner not in self._views
            previous_view = self._viewport, self._quality, self._activity
            previous_resume = self._resume_mode, self._resume_spout
            previous_mode = self._mode, self._spout_enabled
            self._subscribers.add(remote, remote_hd)
            try:
                if owner is not None:
                    self._views.setdefault(owner, StreamView())
                    await self._merge_views_locked()
                elif remote:
                    await self._merge_views_locked()
                if self._resume_mode == "sleep":
                    self._resume_mode = "embedded"
                if (
                    self._subscribers.total == 1 and self._mode != "desktop_pet"
                    and not self._tray_sleep and self._activity != "hidden"
                ):
                    await self._send_viewport_locked()
                    await self._send_mode_locked("embedded", self._spout_enabled)
            except BaseException:
                # The caller cannot unsubscribe until subscribe_stream returns.
                self._subscribers.remove(remote, remote_hd)
                if new_owner:
                    self._views.pop(owner, None)
                self._viewport, self._quality, self._activity = previous_view
                self._resume_mode, self._resume_spout = previous_resume
                self._mode, self._spout_enabled = previous_mode
                self.reset_negotiation()
                raise

    async def set_remote_stream_hd(self, hd: bool) -> None:
        """Adjust remote HD subscriber count when a remote viewer toggles QOI vs WebP."""
        async with self._transport._get_send_lock():
            self._subscribers.set_remote_hd(hd)
            if self._subscribers.remote > 0:
                await self._merge_views_locked()

    async def unsubscribe_stream(self, owner=None, *, remote: bool = False, remote_hd: bool = False) -> None:
        """Decrement stream subscriber count and put Unity to sleep when last viewer leaves."""
        async with self._transport._get_send_lock():
            self._subscribers.remove(remote, remote_hd)
            if self._views.pop(owner, None) is not None:
                await self._merge_views_locked()
            elif remote:
                if self._views or self._subscribers.remote > 0:
                    await self._merge_views_locked()
                else:
                    self._viewport = compute_locked_16_9_viewport(1080, "hd60")
                    self._quality = "hd60"
            if self._subscribers.total == 0 and self._resume_mode == "embedded":
                self._resume_mode = "sleep"
            if self._subscribers.total == 0 and self._mode != "desktop_pet":
                await self._send_mode_locked("sleep", self._spout_enabled)

    def _effective_viewport(self) -> dict[str, int]:
        viewport = self._viewport.copy()
        viewport["fps"] = min(viewport["fps"], self._fps_limit)
        if self._activity == "background":
            viewport["fps"] = min(int(viewport.get("fps", 60)), 15 if self._quality == "eco30" else 24)
        if self._tts_yield:
            viewport["fps"] = min(int(viewport.get("fps", 60)), 12)
        return viewport

    async def set_fps_limit_locked(self, fps: int) -> None:
        self._fps_limit = fps
        if self._mode != "sleep":
            await self._send_viewport_locked()

    async def set_tts_yield(self, active: bool) -> None:
        """语音合成期间临时降低 Unity 舞台帧率以让出 GPU 算力，开口或结束后立即恢复。"""
        want = bool(active)
        async with self._transport._get_send_lock():
            if self._tts_yield == want:
                return
            self._tts_yield = want
            if self._transport._is_running() and self._mode != "sleep" and not self._transport._closed:
                await self._send_viewport_locked()

    def matches_viewport(self, qoi: bytes) -> bool:
        if self._sent_viewport is None or "set_viewport" not in self._transport._player_capabilities:
            return True  # Fixed-size players predate negotiation.
        return (
            qoi[:4] == b"qoif"
            and int.from_bytes(qoi[4:8], "big") == self._sent_viewport["width"]
            and int.from_bytes(qoi[8:12], "big") == self._sent_viewport["height"]
        )

    async def _send_viewport_locked(self) -> None:
        viewport = self._effective_viewport()
        if self._failed_viewport != viewport:
            self._failed_viewport = None
        if viewport != self._sent_viewport and await self._transport._send_locked({"type": "set_viewport", **viewport}):
            self._sent_viewport = viewport
            if self._frames.latest.qoi and not self.matches_viewport(self._frames.latest.qoi):
                self._frames.discard_image()

    async def viewport_error(self, event: dict) -> None:
        """Try once with the retained target. Keep the desired geometry eligible for a later resize."""
        async with self._transport._get_send_lock():
            sent = self._sent_viewport
            if not sent or any(event.get(k, sent[k]) != sent[k] for k in ("width", "height", "fps", "msaa")):
                return  # Late response for an obsolete negotiation.
            self._sent_viewport = None
            if self._mode == "sleep" or self._failed_viewport is not None:
                return
            self._failed_viewport = sent
            fallback = compute_locked_16_9_viewport(720, "eco30")
            old = event.get("retained")
            if isinstance(old, dict) and all(type(old.get(k)) is int and 0 < old[k] <= 4096
                                             for k in ("width", "height", "msaa")):
                fallback.update({k: old[k] for k in ("width", "height", "msaa")})
                fallback["fps"] = sent["fps"]
            else:
                fallback["fps"] = min(sent["fps"], fallback["fps"])
            if await self._transport._send_locked({"type": "set_viewport", **fallback}):
                self._sent_viewport = fallback

    async def _flush_viewport(self) -> None:
        # Collapse a burst of OS resize events into the latest geometry in one frame interval.
        await asyncio.sleep(1 / 60)
        async with self._transport._get_send_lock():
            if self._mode != "sleep" and not self._transport._closed:
                await self._send_viewport_locked()

    async def forget_view(self, owner):
        async with self._transport._get_send_lock():
            if self._views.pop(owner, None) is not None:
                await self._merge_views_locked()

    async def _merge_views_locked(self) -> None:
        view = max(
            self._views.values(),
            key=lambda item: (_ACTIVITY_PRIORITY[item.activity], item.height),
            default=None,
        )
        # Remote viewers can wake a hidden stage but never override a visible local view.
        if self._subscribers.remote and (view is None or view.activity == "hidden"):
            view = StreamView() if self._subscribers.remote_hd else StreamView(height=432, quality="eco30")
        if view is not None:
            viewport = compute_locked_16_9_viewport(view.height, view.quality)
            await self._set_view_locked(viewport, view.quality, view.activity)

    async def _set_view_locked(self, viewport: dict[str, int], quality: str, activity: Optional[str]) -> None:
        self._viewport, self._quality = viewport, quality
        if activity is not None and activity != self._activity:
            await self._apply_activity_locked(activity)
        if self._transport._is_running() and (self._viewport_task is None or self._viewport_task.done()):
            self._viewport_task = asyncio.create_task(self._flush_viewport())

    async def set_viewport(self, display_height: int, quality_preset: str = "hd60", activity=None, *, owner=None):
        viewport = compute_locked_16_9_viewport(display_height, quality_preset)
        if activity is not None and activity not in ACTIVITY_STATES:
            raise ValueError("Unsupported activity")
        async with self._transport._get_send_lock():
            if owner is None:
                await self._set_view_locked(viewport, quality_preset, activity)
                return
            view = self._views.setdefault(owner, StreamView())
            if view.activity == "hidden":
                view.pending_viewport = display_height, quality_preset
                return  # Only a new activity_state may revive a hidden owner.
            view.height, view.quality = display_height, quality_preset
            if activity:
                view.activity = activity
            await self._merge_views_locked()

    async def _apply_activity_locked(self, activity: str) -> None:
        self._activity = activity
        if self._tray_sleep or activity == "hidden":
            if self._mode != "sleep":
                self._resume_mode = self._mode
                self._resume_spout = self._spout_enabled
                await self._send_mode_locked("sleep", False)
        elif self._subscribers.total or self._resume_mode != "sleep" or self._mode != "sleep":
            await self._send_viewport_locked()
            if self._mode == "sleep":
                await self._send_mode_locked(self._resume_mode, self._resume_spout)

    async def set_activity_state(self, activity, *, owner=None):
        if activity not in ACTIVITY_STATES:
            raise ValueError("Unsupported activity")
        async with self._transport._get_send_lock():
            if owner is None:
                await self._apply_activity_locked(activity)
            else:
                view = self._views.setdefault(owner, StreamView())
                if activity != "hidden" and view.pending_viewport is not None:
                    view.height, view.quality = view.pending_viewport
                    view.pending_viewport = None
                view.activity = activity
                await self._merge_views_locked()

    async def sleep(self):
        async with self._transport._get_send_lock():
            self._tray_sleep = True
            await self._apply_activity_locked(self._activity)

    async def wake(self):
        async with self._transport._get_send_lock():
            self._tray_sleep = False
            self.reset_negotiation()
            await self._apply_activity_locked(self._activity if self._views else "foreground")
