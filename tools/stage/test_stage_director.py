# -*- coding: utf-8 -*-
"""Unit tests for the engine-agnostic StageDirector performance brain."""

from __future__ import annotations

import asyncio
import math
import random
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from urllib.parse import quote

APP_ROOT = Path(__file__).resolve().parents[2]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from backend.avatar.stage_director import StageDirector
from backend.avatar.stage_protocol import SEMANTIC_EXPRESSIONS
from backend.avatar.stage_math import CLOSED_FACE, POSE_BONES, REST_ANGLES
from backend.avatar.stage_performance import StagePerformance
from backend.avatar.warudo_performance import BANNED_MORPHS, EXPRESSIONS, SpeechProsody


def _write_test_wav(path: Path, *, freq_hz: float = 390.0, rate: int = 16000) -> None:
    """Create a 3-second WAV with 1s voiced tone followed by 2s digital silence."""
    samples = [
        round(7500 * math.sin(2 * math.pi * freq_hz * i / rate)) if i < rate else 0
        for i in range(rate * 3)
    ]
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, rate, 0, "NONE", ""))
        out.writeframes(struct.pack("<%dh" % len(samples), *samples))


class TestStageDirector(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.wav_path = self.directory / "声音 试听.wav"
        _write_test_wav(self.wav_path, freq_hz=390.0)
        self.url = "/api/audio/" + quote(self.wav_path.name)
        self.frames: list[dict] = []
        self.director: StageDirector | None = None

    async def asyncTearDown(self) -> None:
        if self.director is not None:
            await self.director.close()
        self.temp.cleanup()

    def _make_sync_director(self, **kwargs) -> StageDirector:
        self.director = StageDirector(self.directory, self.frames.append, **kwargs)
        return self.director

    def test_repeated_clocks_and_successive_phrase_endings(self) -> None:
        def sequence(reduced=False, repeat_clock=False):
            performance = StagePerformance(random.Random(27))
            samples = []
            for index in range(16):
                now = 3.0 * index
                clip = f"part-{index}.wav"
                performance.speech(clip, "default_warm", "", now, 2.0)
                for tick in range(60):
                    position = tick / 30.0
                    if repeat_clock:
                        performance.speech(clip, "default_warm", "", now + position, 2.0)
                    performance.position = position
                    _, bones = performance.pose("speaking", now + position, 1 / 30, CLOSED_FACE, REST_ANGLES, reduced)
                samples.append((bones[0][0], bones[0][1], bones[0][2] + 2.3, bones[4][0], bones[6][1]))
                performance.end_speech(now + 2, 2.0)
            return samples

        samples = sequence()
        self.assertEqual(samples, sequence(repeat_clock=True))
        # Some tails hold still, others use the gaze, pitch or a shoulder.
        strongest = [max(map(abs, sample)) for sample in samples]
        self.assertLess(min(strongest), 0.3)
        for axis in (1, 2, 3, 4):
            self.assertGreater(max(abs(s[axis]) for s in samples), 1.0)
        tilted = [abs(s[1]) > 1 for s in samples]
        self.assertFalse(any(a and b for a, b in zip(tilted, tilted[1:])))
        for normal, reduced in zip(samples, sequence(reduced=True)):
            for a, b in zip(normal, reduced):
                self.assertAlmostEqual(b, a * 0.44, places=5)

    def test_voiced_accent_leads_with_eyes_then_head_and_chest(self) -> None:
        def sample(accents):
            performance = StagePerformance(random.Random(2))
            performance.speech("turn.wav", "default_warm", "", 0.0, 4.0)
            performance.prosody = SpeechProsody(None, 4.0, ((0.0, 4.0),), accents)
            frames = []
            for tick in range(97):
                performance.position = tick / 30
                _, bones = performance.pose("speaking", tick / 30, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
                frames.append((bones[4][0], bones[0][0], bones[3][0]))
            return frames

        voiced = sample((1.50,))
        quiet = sample(())
        late = sample((2.40,))
        self.assertGreater(abs(voiced[33][0]), 1.0)
        self.assertLess(abs(voiced[33][1]), 0.1)
        self.assertGreater(abs(voiced[50][1]), 3.0)
        self.assertGreater(abs(voiced[50][2]), 1.0)
        self.assertGreater(voiced[50][1] * voiced[50][2], 0.0)
        self.assertAlmostEqual(quiet[50][1], 0.0)
        self.assertAlmostEqual(late[50][1], 0.0)
        self.assertGreater(abs(late[77][1]), 3.0)
        for settled, baseline in zip(voiced[96], quiet[96]):
            self.assertAlmostEqual(settled, baseline, delta=0.05)

    async def test_emits_semantic_pose_frame_with_8_bones_and_17_weights(self) -> None:
        director = self._make_sync_director()
        owner = object()
        self.assertTrue(director.presence(owner, "idle"))

        for _ in range(30):
            if self.frames:
                break
            await asyncio.sleep(0.02)

        self.assertTrue(self.frames)
        frame = self.frames[-1]
        self.assertEqual(frame["type"], "pose_frame")
        self.assertIsInstance(frame["t"], float)
        self.assertEqual(frame["state"], "idle")
        self.assertEqual(frame["material_cues"], {})

        self.assertEqual(set(frame["bones"].keys()), set(POSE_BONES))
        self.assertEqual(len(frame["bones"]), 8)
        for bone_name, angles in frame["bones"].items():
            self.assertEqual(len(angles), 3, f"Bone {bone_name} should have 3 angles")
            self.assertTrue(all(isinstance(v, float) for v in angles))

        weights = frame["semantic_weights"]
        expected_keys = set(SEMANTIC_EXPRESSIONS) | {"mouth_wide", "mouth_wa"}
        self.assertEqual(set(weights.keys()), expected_keys)
        self.assertEqual(len(weights), 19)
        self.assertTrue(set(weights.keys()).isdisjoint(set(EXPRESSIONS)))
        self.assertTrue(set(weights.keys()).isdisjoint(BANNED_MORPHS))

    async def test_audio_clock_drives_mouth_and_resets_on_stop(self) -> None:
        director = self._make_sync_director()
        owner = object()
        self.assertTrue(director.update(owner, self.url, 0.2, 0.15))

        for _ in range(75):
            await asyncio.sleep(0.04)
            director.update(owner, self.url, 0.30, 0.15)
            if (
                director.stats()["analysed_clips"] >= 1
                and self.frames
                and sum(self.frames[-1]["semantic_weights"][k] for k in ("a", "i", "e", "mouth_wide", "mouth_wa")) > 0.15
            ):
                break

        self.assertGreaterEqual(director.stats()["analysed_clips"], 1)
        self.assertTrue(self.frames)
        speaking_frame = self.frames[-1]
        self.assertEqual(speaking_frame["state"], "speaking")
        self.assertGreater(
            sum(speaking_frame["semantic_weights"][k] for k in ("a", "i", "e", "mouth_wide", "mouth_wa")),
            0.15,
        )
        self.assertEqual(speaking_frame["semantic_weights"]["mouth_closed"], 0.0)

        director.stop(owner)
        await asyncio.sleep(0.05)

        self.assertFalse(director.stats()["active"])
        last_weights = self.frames[-1]["semantic_weights"]
        for vowel in ("a", "i", "u", "e", "o", "mouth_wide", "mouth_wa"):
            self.assertEqual(last_weights[vowel], 0.0)

    async def test_touch_interaction_returns_outcome_and_fatigue(self) -> None:
        director = self._make_sync_director()
        owner = object()
        self.assertTrue(director.presence(owner, "idle"))

        outcome = director.interact_with_outcome(
            owner, "pet", 0.0, 0.2, 0.0, zone="head", phase="tap"
        )
        self.assertTrue(outcome.accepted)
        self.assertEqual(outcome.kind, "pet")
        self.assertEqual(outcome.zone, "head")
        self.assertEqual(outcome.phase, "tap")

        stats = director.stats()
        self.assertEqual(stats["pets"], 1)
        self.assertGreater(stats["fatigue"], 0.0)

        # Immediate tap within cooldown is rejected.
        rejected = director.interact_with_outcome(
            owner, "pet", 0.0, 0.2, 0.0, zone="head", phase="tap"
        )
        self.assertFalse(rejected.accepted)

    async def test_has_active_viewers_tracks_visible_and_disconnect(self) -> None:
        director = self._make_sync_director()
        owner = object()

        self.assertFalse(director.has_active_viewers())

        self.assertTrue(director.presence(owner, "idle", surface="chat", visible=True))
        self.assertTrue(director.has_active_viewers())

        director.hide(owner)
        self.assertFalse(director.has_active_viewers())

        # Background thinking in a hidden chat tab does not count as an active visible viewer.
        self.assertTrue(director.presence(owner, "thinking", surface="chat", visible=False))
        self.assertFalse(director.has_active_viewers())

        self.assertTrue(director.presence(owner, "idle", surface="avatar", visible=True))
        self.assertTrue(director.has_active_viewers())

        director.disconnect(owner)
        self.assertFalse(director.has_active_viewers())

    async def test_async_on_frame_callback_receives_pose_frames(self) -> None:
        received: list[dict] = []

        async def on_frame(frame: dict) -> None:
            await asyncio.sleep(0)
            received.append(frame)

        self.director = StageDirector(self.directory, on_frame)
        owner = object()
        self.assertTrue(self.director.presence(owner, "thinking", surface="chat", visible=True))

        for _ in range(30):
            if received:
                break
            await asyncio.sleep(0.02)

        self.assertTrue(received)
        self.assertEqual(received[-1]["type"], "pose_frame")
        self.assertEqual(received[-1]["state"], "thinking")
        self.assertEqual(set(received[-1]["bones"].keys()), set(POSE_BONES))
        self.assertEqual(set(received[-1]["semantic_weights"].keys()), set(SEMANTIC_EXPRESSIONS) | {"mouth_wide", "mouth_wa"})

    async def test_stop_with_active_viewer_keeps_loop_running_and_resets_vowels(self) -> None:
        director = self._make_sync_director(lead_ms=-50.0)
        self.assertEqual(director._lead, 0.0)
        viewer_owner = object()
        speaker_owner = object()
        self.assertTrue(director.presence(viewer_owner, "idle", surface="avatar", visible=True))
        self.assertTrue(director.update(speaker_owner, self.url, 0.2, 0.15))

        for _ in range(75):
            await asyncio.sleep(0.04)
            director.update(speaker_owner, self.url, 0.30, 0.15)
            if (
                director.stats()["analysed_clips"] >= 1
                and self.frames
                and sum(self.frames[-1]["semantic_weights"][k] for k in ("a", "i", "e", "mouth_wide", "mouth_wa")) > 0.15
            ):
                break

        self.assertGreater(
            sum(self.frames[-1]["semantic_weights"][k] for k in ("a", "i", "e", "mouth_wide", "mouth_wa")),
            0.15,
        )
        count_before_stop = len(self.frames)

        director.stop(speaker_owner)
        await asyncio.sleep(0.08)

        self.assertTrue(director.has_active_viewers())
        self.assertTrue(director.stats()["performing"])
        self.assertFalse(director.stats()["active"])
        self.assertGreater(len(self.frames), count_before_stop)
        latest = self.frames[-1]
        self.assertEqual(latest["state"], "idle")
        for vowel in ("a", "i", "u", "e", "o", "mouth_wide", "mouth_wa"):
            self.assertEqual(latest["semantic_weights"][vowel], 0.0)

    async def test_async_close_awaits_loop_and_handles_custom_awaitable_reset(self) -> None:
        class _CustomAwaitable:
            def __init__(self, frame: dict, sink: list[dict]) -> None:
                self._frame = frame
                self._sink = sink

            def __await__(self):
                async def _deliver() -> None:
                    await asyncio.sleep(0)
                    self._sink.append(self._frame)

                return _deliver().__await__()

        received: list[dict] = []

        def on_frame(frame: dict):
            return _CustomAwaitable(frame, received)

        director = StageDirector(self.directory, on_frame)
        self.director = director
        speaker = object()
        self.assertTrue(director.update(speaker, self.url, 0.2, 0.15))

        for _ in range(30):
            if received:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(received)

        # Calling stop() synchronously triggers _emit_reset_frame() with a custom Awaitable.
        director.stop(speaker)
        await director.close()
        self.director = None

        self.assertFalse(director.stats()["performing"])
        self.assertEqual(received[-1]["state"], "idle")
        self.assertTrue(all(v == 0.0 for v in received[-1]["semantic_weights"].values()))

        # Calling close() directly while an async loop is actively running awaits loop cancellation before reset.
        close_received: list[dict] = []

        async def slow_on_frame(frame: dict) -> None:
            await asyncio.sleep(0.01)
            close_received.append(frame)

        director2 = StageDirector(self.directory, slow_on_frame)
        self.director = director2
        self.assertTrue(director2.presence(object(), "thinking", surface="chat", visible=True))
        for _ in range(30):
            if close_received:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(close_received)

        await director2.close()
        self.director = None
        count_after_close = len(close_received)
        await asyncio.sleep(0.05)
        self.assertEqual(len(close_received), count_after_close)
        self.assertEqual(close_received[-1]["state"], "idle")
        self.assertTrue(all(v == 0.0 for v in close_received[-1]["semantic_weights"].values()))

    async def test_reentrant_close_inside_on_frame_emits_at_most_one_reset_and_disconnect_syncs_typing(self) -> None:
        events: list[dict] = []
        director_holder: list[StageDirector] = []

        async def reentrant_on_frame(frame: dict) -> None:
            events.append(frame)
            if frame["state"] == "speaking":
                await director_holder[0].close()

        director = StageDirector(self.directory, reentrant_on_frame)
        director_holder.append(director)
        self.director = director
        speaker = object()
        self.assertTrue(director.update(speaker, self.url, 0.2, 0.25))

        for _ in range(40):
            if any(f["state"] == "speaking" for f in events):
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)

        reset_frames = [f for f in events if f["state"] == "idle"]
        self.assertEqual(len(reset_frames), 1, f"Expected exactly 1 reset frame on reentrant close, got {len(reset_frames)}")
        self.assertFalse(director.stats()["performing"])
        self.assertFalse(director.stats()["active"])
        self.director = None

        # disconnect() must clear background thinking and sync typing state cleanly.
        typing_frames: list[dict] = []
        director2 = StageDirector(self.directory, typing_frames.append)
        self.director = director2
        typer = object()
        self.assertTrue(director2.presence(typer, "idle", surface="chat", visible=True, typing=True))
        self.assertTrue(director2.presence(typer, "thinking", surface="chat", visible=False, typing=True))
        director2.disconnect(typer)
        self.assertEqual(director2.stats()["background_thinking"], 0)
        self.assertFalse(director2._performance._typing)


if __name__ == "__main__":
    unittest.main()
