# -*- coding: utf-8 -*-
"""Engine-agnostic performance director emitting semantic pose_frame payloads."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Sequence

from backend.avatar.stage_protocol import face_vector_to_semantic
from backend.avatar.song_mouth import SongMouthReader
from backend.avatar.stage_performance import StagePerformance
from backend.avatar.stage_math import (
    CLOSED_FACE,
    FPS,
    PLAYBACK_TIMEOUT,
    POSE_BONES,
    PRESENCE_TIMEOUT,
    REST_ANGLES,
    Viewer,
    _audio_name,
    _prepare,
)
from backend.avatar.warudo_performance import (
    InteractionOutcome,
    SpeechProsody,
    _normalize_base_angles,
    _normalize_base_face,
)

LOGGER = logging.getLogger(__name__)
FrameCallback = Callable[[dict[str, Any]], Optional[Awaitable[None]]]


def _clamp_unit(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if value < lo else (hi if value > hi else value)


def enhance_mouth_weights(sem: dict[str, float], *, singing: bool = False) -> dict[str, float]:
    """Shape AIUEO into a restrained horizontal crescent mouth while keeping closed rest untouched."""
    out = dict(sem)
    a = float(out.get("a", 0.0))
    i_w = float(out.get("i", 0.0))
    u = float(out.get("u", 0.0))
    e = float(out.get("e", 0.0))
    o = float(out.get("o", 0.0))
    v_sum = a + i_w + u + e + o
    if v_sum <= 0.015:
        out["mouth_wide"] = 0.0
        out["mouth_wa"] = 0.0
        return out

    open_n = _clamp_unit((v_sum - 0.015) / 0.45)
    round_ratio = _clamp_unit((u + 0.75 * o) / max(v_sum, 1e-4))
    wide_factor = 1.0 - 0.64 * round_ratio

    frown = max(float(out.get("angry", 0.0)), float(out.get("komaru", 0.0)), float(out.get("corner_down", 0.0)))
    smile_allow = _clamp_unit(1.0 - frown * 1.4)

    if singing:
        # Flat, clean upper-lip crescent: led by mouth_wa + mouth_wide + soft e/a; avoid heavy 'i' upper-lip dip.
        new_a = _clamp_unit(a * 0.46, 0.0, 0.18)
        new_i = _clamp_unit(i_w * 0.45, 0.0, 0.12)
        new_e = _clamp_unit(e * 0.86 + open_n * 0.06 * wide_factor, 0.0, 0.24)
        new_u = _clamp_unit(u * 0.54, 0.0, 0.20)
        new_o = _clamp_unit(o * 0.50, 0.0, 0.20)
        mouth_wa = _clamp_unit((a * 0.62 + e * 0.36 + i_w * 0.28 + open_n * 0.10) * wide_factor, 0.0, 0.30)
        mouth_wide = _clamp_unit((open_n * 0.38 + i_w * 0.22 + e * 0.18) * wide_factor, 0.0, 0.42)
        vert_cap = 0.34
        corner_lift = 0.10 * open_n * wide_factor * smile_allow
    else:
        # Restrained everyday speaking: crisp horizontal width with flat upper lip (no downward 'i' tooth arch).
        new_a = _clamp_unit(a * 0.36, 0.0, 0.14)
        new_i = _clamp_unit(i_w * 0.42, 0.0, 0.10)
        new_e = _clamp_unit(e * 0.78 + open_n * 0.06 * wide_factor, 0.0, 0.22)
        new_u = _clamp_unit(u * 0.50, 0.0, 0.18)
        new_o = _clamp_unit(o * 0.46, 0.0, 0.16)
        mouth_wa = _clamp_unit((a * 0.56 + e * 0.34 + i_w * 0.24 + open_n * 0.08) * wide_factor, 0.0, 0.24)
        mouth_wide = _clamp_unit((open_n * 0.38 + i_w * 0.20 + e * 0.16) * wide_factor, 0.0, 0.40)
        vert_cap = 0.26
        corner_lift = 0.09 * open_n * wide_factor * smile_allow

    vert = new_a + mouth_wa * 0.92 + new_e * 0.42 + new_o * 0.65
    if vert > vert_cap and vert > 1e-4:
        scale = vert_cap / vert
        new_a *= scale
        mouth_wa *= scale
        new_e *= scale
        new_o *= scale

    out["a"] = round(new_a, 4)
    out["i"] = round(new_i, 4)
    out["u"] = round(new_u, 4)
    out["e"] = round(new_e, 4)
    out["o"] = round(new_o, 4)
    out["mouth_wide"] = round(mouth_wide, 4)
    out["mouth_wa"] = round(mouth_wa, 4)
    out["corner_up"] = round(_clamp_unit(float(out.get("corner_up", 0.0)) + corner_lift, 0.0, 0.55), 4)
    return out


def _build_pose_frame(
    state: str,
    t: float,
    face_17: Sequence[float],
    angles_8: Sequence[Sequence[float]],
) -> dict[str, Any]:
    """Serialize one 8-bone semantic pose_frame dictionary (with horizontal mouth channels zero-initialized)."""
    weights = face_vector_to_semantic(face_17)
    weights["mouth_wide"] = 0.0
    weights["mouth_wa"] = 0.0
    return {
        "type": "pose_frame",
        "t": round(float(t), 4),
        "state": state,
        "bones": {
            name: [float(yaw), float(tilt), float(nod)]
            for name, (yaw, tilt, nod) in zip(POSE_BONES, angles_8)
        },
        "semantic_weights": weights,
        "material_cues": {},
        "touch_active": False,
        "gesture_cue": None,
    }


class StageDirector:
    """Engine-agnostic stage director driving semantic pose frames from audio & presence."""

    def __init__(
        self,
        audio_dir: Path,
        on_frame: FrameCallback,
        *,
        fps: int = 30,
        lead_ms: float = 25.0,
        extra_audio_resolver: Optional[Callable[[str], Optional[Path]]] = None,
    ) -> None:
        if fps <= 0:
            raise ValueError("fps must be positive")
        if not callable(on_frame):
            raise TypeError("on_frame must be callable")
        self._directory = Path(audio_dir).resolve()
        self._on_frame = on_frame
        self._fps = int(fps)
        self._lead = max(0.0, float(lead_ms)) / 1000.0
        self._owner: Any = None
        self._name: Optional[str] = None
        self._loop_task: Optional[asyncio.Task[None]] = None
        self._future: Optional[asyncio.Future[Any]] = None
        self._job_name: Optional[str] = None
        self._requested: Optional[str] = None
        self._track: Any = None
        self._updated = 0.0
        self._position = 0.0
        self._rms = 0.0
        self._drive_started = 0.0
        self._last_mouth = [0.0] * 5
        self._viewers: dict[Any, Viewer] = {}
        self._background_thinking: dict[Any, float] = {}
        self._performance = StagePerformance()
        self._song_mouth = SongMouthReader(extra_audio_resolver) if extra_audio_resolver else None
        self._song_stamp: tuple[str | None, int | None] = (None, None)
        self._interaction_owner: Any = None
        self._interaction_at = 0.0
        self._action_owner: Any = None
        self._pending_reset_tasks: set[asyncio.Future[Any]] = set()
        self._counts: dict[str, int] = dict(
            clocks=0,
            frames=0,
            analysed_clips=0,
            envelope_frames=0,
            open_mouth_frames=0,
            resets=0,
            output_errors=0,
            presence_events=0,
            idle_frames=0,
        )
        self._closed = False

    def set_expression_profile(self, profile, *, idle_strength=1.0):
        self._performance.set_expression_profile(profile, idle_strength=idle_strength)

    def preview_expression(self, expr_id, *, duration_s=4.0, strength=1.0):
        return self._performance.trigger_expression(expr_id, time.monotonic(), duration_s=duration_s, strength=strength)

    def _sync_typing(self, now: Optional[float] = None) -> None:
        viewer = self._viewer()
        typing = (
            self._owner is None
            and not self._background_thinking
            and viewer is not None
            and viewer.state == "idle"
            and any(getattr(v, "typing", False) for v in self._viewers.values())
        )
        self._performance.set_typing(typing, now)

    def presence(
        self,
        owner: Any,
        state: str,
        surface: str = "chat",
        reduced: bool = False,
        visible: bool = True,
        typing: bool = False,
    ) -> bool:
        """Register or refresh one chat/avatar viewer presence heartbeat."""
        if (
            self._closed
            or owner is None
            or state not in ("idle", "thinking")
            or surface not in ("chat", "avatar")
            or type(reduced) is not bool
            or type(visible) is not bool
            or type(typing) is not bool
            or (not visible and surface != "chat")
        ):
            return False
        now = time.monotonic()
        self._expire(now)
        previous = self._viewers.get(owner)
        was_thinking = owner in self._background_thinking or (
            previous is not None and previous.state == "thinking"
        )
        if not visible:
            self.hide(owner)
            if state == "thinking" and (
                owner in self._background_thinking or len(self._background_thinking) < 32
            ):
                self._background_thinking[owner] = now
            else:
                self._background_thinking.pop(owner, None)
        else:
            if owner not in self._viewers and len(self._viewers) >= 32:
                return False
            self._background_thinking.pop(owner, None)
            viewer_state = state if surface == "chat" else "idle"
            self._viewers[owner] = Viewer(
                viewer_state,
                surface,
                reduced,
                now,
                typing if viewer_state == "idle" else False,
            )
            self._start()
        if state == "thinking" and surface == "chat" and not was_thinking:
            for item in self._viewers.values():
                item.typing = False
            self._performance.listen(now)
            self._interaction_owner = None
        self._sync_typing(now)
        self._counts["presence_events"] += 1
        return True

    def trigger_action(self, owner: Any, action: str) -> bool:
        now = time.monotonic()
        self._expire(now)
        if self._closed or owner not in self._viewers or self._owner not in (None, owner):
            return False
        if self._action_owner not in (None, owner) and self._performance.gesture_cue(now):
            return False
        if not self._performance.trigger_action(action, now):
            return False
        self._action_owner = owner
        return True

    def interact_with_outcome(
        self,
        owner: Any,
        kind: str,
        x: float,
        y: float,
        distance: float = 0.0,
        zone: str = "head",
        phase: str = "tap",
    ) -> InteractionOutcome:
        """Validate viewer ownership and forward a touch interaction with its outcome."""
        safe_zone = zone if type(zone) is str else ""
        safe_phase = phase if type(phase) is str else ""
        now = time.monotonic()
        self._expire(now)
        if self._closed or owner not in self._viewers or kind != "pet":
            return InteractionOutcome(False, "", safe_zone, safe_phase)
        if not all(type(v) in (int, float) for v in (x, y, distance)):
            return InteractionOutcome(False, "", safe_zone, safe_phase)
        if not (-1 <= x <= 1 and -1 <= y <= 1 and 0 <= distance <= 1):
            return InteractionOutcome(False, "", safe_zone, safe_phase)
        if type(zone) is not str or type(phase) is not str:
            return InteractionOutcome(False, "", safe_zone, safe_phase)
        if self._interaction_owner not in (None, owner) and now - self._interaction_at < 0.65:
            return InteractionOutcome(False, "", safe_zone, safe_phase)
        outcome = self._performance.interact_outcome(
            kind, x, y, distance, now, zone=zone, phase=phase
        )
        if not outcome.accepted:
            return outcome
        self._interaction_owner, self._interaction_at = owner, now
        if self._performance.is_touch_active():
            self._performance.cancel_action()
            self._action_owner = None
        return outcome

    def interact(
        self,
        owner: Any,
        kind: str,
        x: float,
        y: float,
        distance: float = 0.0,
        zone: str = "head",
        phase: str = "tap",
    ) -> bool:
        """Apply a touch interaction and return whether it was accepted."""
        return self.interact_with_outcome(
            owner, kind, x, y, distance, zone=zone, phase=phase
        ).accepted

    def invalidate_song_mouth(self, character_id: str, song_id: str) -> None:
        """Discard just this song's analysis without interrupting the playback clock."""
        if hasattr(self._song_mouth, "invalidate"):
            self._song_mouth.invalidate(character_id, song_id)

    def update(
        self,
        owner: Any,
        clip: str,
        seconds: float,
        rms: float = 0.0,
        emotion: str = "",
        intent: str = "",
        duration: Optional[float] = None,
        performance_mode: str = "speech",
        expression: str = "",
        vocal_revision: str | None = None,
        vocal_offset_ms: int | None = None,
    ) -> bool:
        """Anchor one WAV clip to the browser's AudioContext playback clock."""
        name = _audio_name(clip)
        if performance_mode in ("sing_full", "sing_soft"):
            if not self._song_mouth or not isinstance(clip, str) or not re.fullmatch(
                r'song:(?!\.{1,2}:)[^/\\:<>"|?*\x00-\x1f]{1,255}:[a-zA-Z0-9_-]{1,80}:(?:vocal|full)', clip
            ):
                return False
            name = clip
        elif performance_mode != "speech":
            return False
        if self._closed or owner is None or name is None:
            return False
        if not all(type(v) in (float, int) for v in (seconds, rms)):
            return False
        if not 0 <= seconds <= 86400 or not 0 <= rms <= 1:
            return False
        now = time.monotonic()
        self._expire(now)
        viewer = self._viewers.get(owner)
        if viewer and viewer.surface == "avatar":
            return False
        if self._owner is not None and self._owner != owner:
            return False
        self._background_thinking.pop(owner, None)
        if viewer is not None:
            viewer.state = "idle"
        if self._owner is None:
            for item in self._viewers.values():
                item.typing = False
        if self._name != name:
            self._track = None
            self._requested = None
            self._name = name
            self._song_stamp = (None, None)
        if name.startswith("song:"):
            revision, offset = self._song_stamp
            if isinstance(vocal_revision, str):
                revision = vocal_revision
            if type(vocal_offset_ms) is int:
                offset = vocal_offset_ms
            if (revision, offset) != self._song_stamp:
                _, character_id, song_id, _ = name.split(":")
                self.invalidate_song_mouth(character_id, song_id)
                self._song_stamp = revision, offset
        self._owner, self._updated, self._position, self._rms = owner, now, float(seconds), float(rms)
        bounded_duration = (
            float(duration)
            if type(duration) in (int, float) and 0 < duration <= 86400
            else None
        )
        self._performance.speech(name, emotion, intent, now, bounded_duration, expression)
        self._performance.set_singing_mode(performance_mode)
        self._sync_typing(now)
        self._counts["clocks"] += 1
        self._start()
        return True

    def has_active_viewers(self) -> bool:
        """Return True if any non-expired visible viewer is currently attached."""
        if self._closed:
            return False
        self._expire(time.monotonic())
        return bool(self._viewers)

    def _start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._drive())

    def _expire(self, now: float) -> None:
        for owner, seen in list(self._background_thinking.items()):
            if now - seen > PRESENCE_TIMEOUT:
                self._background_thinking.pop(owner, None)
        expired = [
            owner for owner, viewer in self._viewers.items() if now - viewer.seen > PRESENCE_TIMEOUT
        ]
        for owner in expired:
            self.hide(owner)
        if self._owner is not None and now - self._updated > PLAYBACK_TIMEOUT:
            self.stop(self._owner)

    def _viewer(self) -> Optional[Viewer]:
        if self._owner in self._viewers:
            return self._viewers[self._owner]
        return max(
            self._viewers.values(),
            key=lambda v: (v.surface == "chat", v.state == "thinking"),
            default=None,
        )

    def _read_track(self) -> None:
        if self._future is not None and self._future.done():
            requested, track = self._job_name, self._future.result()
            self._future = None
            if requested == self._name:
                self._requested = requested
                self._track = track
                if track is not None:
                    self._performance.duration = track[1]
                    timing = track[2]
                    if isinstance(timing, SpeechProsody):
                        self._performance.prosody = timing
                        self._performance.pause = timing.pause
                        self._performance.voiced_end = timing.voiced_end
                    else:
                        self._performance.pause, self._performance.voiced_end = timing
                        self._performance.prosody = SpeechProsody(
                            pause=self._performance.pause,
                            voiced_end=self._performance.voiced_end,
                            phrases=(),
                            accents=(),
                        )
                    self._counts["analysed_clips"] += 1
        if self._future is None and self._requested != self._name:
            self._job_name = self._requested = self._name
            self._future = asyncio.get_running_loop().run_in_executor(
                None, _prepare, self._directory, self._name
            )

    def _speech_frame(self, now: float) -> tuple[tuple[float, ...], tuple[tuple[float, float, float], ...], float]:
        position = self._position + (now - self._updated)
        if self._song_mouth and self._name.startswith("song:"):
            apply_offset = getattr(self._performance, "singing_mode", "sing_full") == "sing_full"
            return self._song_mouth.frame(self._name, position + self._lead, apply_offset=apply_offset), REST_ANGLES, position
        self._read_track()
        if self._track is None:
            self._counts["envelope_frames"] += 1
            opening = min(0.45, max(0.0, (self._rms - 0.009) * 3.5))
            vowels = tuple(opening * ratio for ratio in (0.45, 0.10, 0.10, 0.23, 0.12))
            face = vowels + (0.0,) * 12
            angles = REST_ANGLES
        else:
            rows, duration = self._track[:2]
            ahead = min(position + self._lead, duration)
            raw_face, raw_angles = rows[min(round(ahead * FPS), len(rows) - 1)]
            face = _normalize_base_face(raw_face)
            angles = _normalize_base_angles(raw_angles)
        return face, angles, position

    def _build_next_frame(self, now: float, elapsed: float) -> dict[str, Any]:
        viewer = self._viewer()
        if self._owner is not None:
            face, angles, position = self._speech_frame(now)
            self._performance.position = position
            if self._song_mouth and self._name and self._name.startswith("song:"):
                self._performance.set_sing_music(self._song_mouth.music_at(
                    self._name, position, apply_offset=self._performance.singing_mode == "sing_full"
                ))
            else:
                self._performance.set_sing_music(None)
            state = "speaking"
            typing = False
        else:
            self._performance.set_sing_music(None)
            face, angles, position = CLOSED_FACE, REST_ANGLES, now - self._drive_started
            state = "thinking" if self._background_thinking else viewer.state
            typing = state == "idle" and any(
                getattr(v, "typing", False) for v in self._viewers.values()
            )
            self._counts["idle_frames"] += 1
        face = _normalize_base_face(face)
        angles = _normalize_base_angles(angles)
        self._performance.set_typing(typing, now)
        reduced = any(v.reduced for v in self._viewers.values())
        expressions, pose = self._performance.pose(
            state,
            now,
            elapsed,
            face,
            angles,
            reduced,
        )
        delta = [target - previous for target, previous in zip(face[:5], self._last_mouth)]
        scale = min(1.0, 5.4 * min(elapsed, 0.1) / max(sum(map(abs, delta)), 1e-8))
        self._last_mouth = [v + step * scale for v, step in zip(self._last_mouth, delta)]
        vowel_sum = sum(self._last_mouth)
        expr = list(expressions)
        if vowel_sum > 0.02 or sum(face[:5]) > 0.02:
            expr[11] = 0.0
        self._counts["frames"] += 1
        self._counts["open_mouth_frames"] += int(vowel_sum > 0.035)
        frame = _build_pose_frame(state, position, [*self._last_mouth, *expr], pose)
        frame["semantic_weights"] = enhance_mouth_weights(
            frame["semantic_weights"],
            singing=bool(self._performance.singing_mode),
        )
        frame["material_cues"].update(self._performance.current_material_cues(now))
        frame["touch_active"] = self._performance.is_touch_active()
        cue = self._performance.gesture_cue(now)
        if cue is None:
            self._action_owner = None
        elif reduced:
            cue["weight"] *= 0.30
        frame["gesture_cue"] = cue
        frame["singing_cue"] = self._performance.singing_cue
        frame["reduced_motion"] = reduced
        frame["attention"] = self._performance.attention
        return frame

    async def _emit_frame(self, frame: dict[str, Any]) -> None:
        try:
            res = self._on_frame(frame)
            if inspect.isawaitable(res):
                await res
        except Exception as error:
            self._counts["output_errors"] += 1
            LOGGER.warning("StageDirector frame output error (%s)", type(error).__name__)

    def _on_reset_task_done(self, task: asyncio.Future[Any]) -> None:
        self._pending_reset_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                self._counts["output_errors"] += 1
                LOGGER.warning("StageDirector reset frame error (%s)", type(exc).__name__)

    def _emit_reset_frame(self) -> None:
        reset_frame = _build_pose_frame("idle", self._position, CLOSED_FACE, REST_ANGLES)
        try:
            res = self._on_frame(reset_frame)
            if inspect.isawaitable(res):
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None and loop.is_running():
                    future = asyncio.ensure_future(res, loop=loop)
                    self._pending_reset_tasks.add(future)
                    future.add_done_callback(self._on_reset_task_done)
                elif inspect.iscoroutine(res):
                    res.close()
        except Exception as error:
            self._counts["output_errors"] += 1
            LOGGER.warning("StageDirector reset frame error (%s)", type(error).__name__)

    async def _drive(self) -> None:
        interval = 1.0 / self._fps
        deadline = time.monotonic()
        self._drive_started = deadline
        previous = deadline - interval
        while self._owner is not None or self._viewers:
            now = time.monotonic()
            self._expire(now)
            if self._owner is None and not self._viewers:
                return
            frame = self._build_next_frame(now, now - previous)
            await self._emit_frame(frame)
            previous = now
            deadline += interval
            if deadline <= now:
                deadline = now + interval
            await asyncio.sleep(max(0.0, deadline - time.monotonic()))

    def stop(self, owner: Any) -> None:
        """Release the mouth and pose on playback end, mute, disconnect, or timeout."""
        if owner is None or owner != self._owner:
            return
        self._owner = self._name = self._track = self._requested = None
        self._last_mouth = [0.0] * 5
        now = time.monotonic()
        self._performance.end_speech(now, self._position + now - self._updated)
        self._performance.set_singing_mode(None)
        if self._song_mouth:
            self._song_mouth.clear()
        self._sync_typing(now)
        self._counts["resets"] += 1
        if not self._viewers:
            self._release()

    def hide(self, owner: Any) -> None:
        """Detach one visible viewer while preserving hidden-tab thinking if active."""
        viewer = self._viewers.pop(owner, None)
        now = time.monotonic()
        if (
            viewer
            and viewer.state == "thinking"
            and now - viewer.seen <= PRESENCE_TIMEOUT
            and (owner in self._background_thinking or len(self._background_thinking) < 32)
        ):
            self._background_thinking[owner] = viewer.seen
        if owner is self._action_owner:
            self._action_owner = None
            self._performance.cancel_action()
        if owner is self._interaction_owner:
            self._interaction_owner = None
            self._performance.cancel_interaction()
        self._sync_typing(now)
        if not self._viewers and self._owner is None and self._loop_task is not None:
            self._release()

    def disconnect(self, owner: Any) -> None:
        """Fully disconnect one viewer and release any speech ownership it holds."""
        self.hide(owner)
        self._background_thinking.pop(owner, None)
        self._sync_typing(time.monotonic())
        self.stop(owner)

    def _release(self, *, emit_reset: bool = True) -> None:
        task, self._loop_task = self._loop_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        if task is not None and emit_reset:
            self._emit_reset_frame()
        self._interaction_owner = None
        self._action_owner = None
        self._performance.reset()

    def stats(self) -> dict[str, Any]:
        """Return runtime performance and viewer telemetry."""
        now = time.monotonic()
        viewer = self._viewer()
        return dict(
            self._counts,
            **self._performance.stats(now),
            active=self._owner is not None,
            performing=self._loop_task is not None,
            presence_count=len(self._viewers),
            background_thinking=len(self._background_thinking),
            speaker_surface="chat" if self._owner is not None else "",
            presence_surface=viewer.surface if viewer else "",
            playback_seconds=round(self._position + now - self._updated, 3)
            if self._owner is not None
            else 0.0,
            mouth=round(sum(self._last_mouth), 4),
        )

    async def close(self) -> None:
        """Shut down the director, cancel pending frame loops, and await cleanup."""
        self._closed = True
        self._viewers.clear()
        self._background_thinking.clear()
        loop_task = self._loop_task
        had_loop = loop_task is not None
        if loop_task is not None and loop_task is not asyncio.current_task():
            loop_task.cancel()
            try:
                await loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        self._release(emit_reset=False)
        if self._owner is not None:
            self.stop(self._owner)
        if had_loop:
            reset_frame = _build_pose_frame("idle", self._position, CLOSED_FACE, REST_ANGLES)
            await self._emit_frame(reset_frame)
        if self._future is not None:
            await self._future
            self._future = None
        if self._pending_reset_tasks:
            await asyncio.gather(*list(self._pending_reset_tasks), return_exceptions=True)
            self._pending_reset_tasks.clear()
