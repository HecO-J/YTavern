"""Deterministic stage samples plus headless tests of the actual C# filters and queue."""
import random
import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from backend.avatar.song_mouth import SongMouthReader, _motion_markers
from backend.avatar.stage_director import StageDirector
from backend.avatar.stage_math import CLOSED_FACE, REST_ANGLES
from backend.avatar.stage_performance import StagePerformance
from backend.avatar.unity_stage_process import UnityStageProcess


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "stage/unity_player/Assets/Scripts"


def sample(scenario, energy=.8, vocal=.8):
    performer = StagePerformance(random.Random(4))
    state = "idle" if scenario in ("idle", "typing") else "speaking"
    if state == "speaking":
        performer.speech("test", "default_warm", "", 0, 120)
    if scenario == "sing":
        performer.set_singing_mode("sing_full")
        performer.set_sing_music(dict(beat_s=.5, energy=energy, vocal_act=vocal))
    frames = []
    for i in range(1800):
        performer.position = i / 30
        _, bones = performer.pose(state, i / 30, 1 / 30, CLOSED_FACE, REST_ANGLES, False, scenario == "typing")
        frames.append(bones)
    return np.asarray(frames)


class StageLivelinessTests(unittest.TestCase):
    def test_minute_of_coordinated_eyes_and_sway(self):
        for scenario in ("idle", "typing", "sing", "speech"):
            with self.subTest(scenario=scenario):
                bones = sample(scenario)
                np.testing.assert_array_equal(bones[:, 4], bones[:, 5])
                self.assertLessEqual(abs(bones[:, 4, 0]).max(), 8.5)
                self.assertLessEqual(abs(bones[:, 4, 2]).max(), 7)
                active = np.linalg.norm(bones[:, 4], axis=1) > .05
                self.assertGreater(active.mean(), .22)
                self.assertLess(active.mean(), .75)
                self.assertTrue(active.reshape(6, -1).any(axis=1).all())
                if scenario == "typing":
                    self.assertGreater(bones[:, 4, 2].max(), 1.4)
                    self.assertGreater(np.mean(abs(bones[:, 4, 2]) < .2), .7)
                if scenario == "sing":
                    chest = bones[:, 3, 1]
                    self.assertLess(abs(np.corrcoef(chest[:-60], chest[60:])[0, 1]), .4)
                    self.assertGreater(abs(bones[:, 6, 1] - bones[:, 7, 1]).mean(), .08)
                    self.assertLess(abs(chest).max(), 1.8)
                    self.assertLess(abs(bones[:, 2, 1]).max(), 1.0)
                    quiet = sample("sing", .12, .08)
                    self.assertLess(quiet[:, 3, 1].std(), .3 * chest.std())

    def test_clock_hold_seek_switch_and_touch_priority(self):
        p = StagePerformance(random.Random(4))
        p.speech("one", "default_warm", "", 0, 120)
        p.set_singing_mode("sing_full")
        p.set_sing_music(dict(beat_s=.5, energy=.85, vocal_act=.8, phrase_accent=.5))
        poses, cues = [], []
        for i in range(240):
            if i == 180:
                p.speech("two", "default_warm", "", 6, 120)
            p.position = i / 30 if i < 90 else 3 if i < 120 else 57.3 + i / 30
            _, bones = p.pose("speaking", i / 30, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
            poses.append(bones)
            cues.append(p.singing_cue)
        self.assertEqual(cues[90], cues[119])
        self.assertNotEqual(cues[119]["phase"], cues[120]["phase"])
        self.assertEqual(cues[180]["intensity"], 0)
        self.assertLess(abs(np.diff(np.array(poses)[:, 3, 1])).max(), .45)
        self.assertTrue(p.interact("pet", .4, .2, .2, 8))
        p.pose("speaking", 8, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
        self.assertIsNone(p.singing_cue)

    def test_director_sends_singing_and_reduced_motion(self):
        director = StageDirector(Path("."), lambda frame: None, extra_audio_resolver=lambda name: None)
        clip = "song:sample:abc:vocal"
        with patch.object(director, "_start"), patch("backend.avatar.stage_director.time.monotonic", return_value=10):
            director.presence("viewer", "idle", reduced=True)
            director.update("viewer", clip, 1, performance_mode="sing_soft")
            director._song_mouth.ready[clip] = (np.zeros((150, 5)), 200, {"vocal_act": np.ones(150)})
            frame = director._build_next_frame(10, 1 / 30)
            self.assertTrue(frame["reduced_motion"])
            self.assertEqual(frame["singing_cue"]["mode"], "sing_soft")
            self.assertIsNone(frame["gesture_cue"])
            director.stop("viewer")
            self.assertIsNone(director._build_next_frame(10.1, 1 / 30)["singing_cue"])

    def test_vocal_offset_moves_only_stem_markers(self):
        reader = SongMouthReader(lambda _: None)
        vocal = np.zeros(240)
        vocal[45:90] = .95
        vocal[130:180] = .32
        music = _motion_markers(dict(beat_s=.5, energy=np.tile(np.linspace(0, 1, 15), 16), vocal_act=vocal), 30)
        for key in ("breath", "release", "quiet", "phrase_accent", "swell", "beat_confidence"):
            self.assertGreater(music[key].max(), .3, key)
        self.assertEqual(music["phrase_id"].max(), 2)
        self.assertLess(music["energy_base"].std(), music["energy"].std())
        for offset in (300, -300):
            reader.ready["clip"] = (np.repeat(vocal[:, None], 5, axis=1), offset, music)
            for t in (0., 1.4, 1.65, 3.1, 4.5, 7.95):
                aligned = reader.music_at("clip", t)
                direct = reader.music_at("clip", t, apply_offset=False)
                shifted = reader.music_at("clip", t + offset / 1000, apply_offset=False)
                self.assertEqual(aligned["vocal_act"], reader.frame("clip", t)[0])
                for key in ("phrase_accent", "breath", "release", "quiet", "phrase_id"):
                    self.assertEqual(aligned[key], shifted[key])
                for key in ("beat_s", "energy", "energy_base", "swell", "beat_confidence"):
                    self.assertEqual(aligned[key], direct[key])

    def test_thinking_variants_wait_for_listening_and_shift_over_time(self):
        p = StagePerformance(random.Random(12))
        signatures = []
        for start in (1, 12, 23):
            p.listen(start)
            for tick in range(300):
                now = start + tick / 30
                _, bones = p.pose("thinking", now, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
                if tick < 18:
                    self.assertIsNone(p.gesture_cue(now))
                if tick == 36:
                    signatures.append(tuple(round(v, 1) for v in bones[0]))
                if tick == 240:
                    self.assertGreater(abs(bones[0][1]), .15)
            self.assertIsNone(p.gesture_cue(now))
        self.assertEqual(len(set(signatures)), 3)

    def test_short_tts_segments_do_not_restart_the_same_action(self):
        p = StagePerformance(random.Random(13))
        for segment in range(3):
            start = segment * .9
            p.speech(str(segment), "bright_smile", "amused", start, .86)
            for step in range(26):
                p.position = step / 30
                now = start + p.position
                p.pose("speaking", now, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
                cue = p.gesture_cue(now)
                if segment == 1 and step == 0:
                    self.assertGreater(cue["phase"], .5)
                if segment == 2:
                    self.assertIsNone(cue)
            p.end_speech(now, .86)

    def test_emotion_crossfade_and_afterglow(self):
        p = StagePerformance(random.Random(42))
        p.set_expression_profile(SimpleNamespace(
            idle_baseline={}, emotion_to_expression={}, expressions={
                "a": {"joy_eyes": .6, "blush": .45}, "b": {"komaru": .6, "blush": .15},
            }))
        samples = []
        for i in range(105):
            if i in (0, 30, 48):
                p.speech(str(i), "", "", i / 30, 2, "b" if i == 30 else "a")
            if i == 72:
                p.end_speech(i / 30)
            p.pose("speaking" if i < 72 else "idle", i / 30, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
            samples.append([p._overlay.get(k, 0) for k in ("joy_eyes", "komaru", "blush")])
        self.assertLess(abs(np.diff(samples, axis=0)).max(), .11)
        self.assertGreater(samples[73][0], .55)
        self.assertGreater(samples[44][1], .55)
        self.assertEqual(samples[-1], [0, 0, 0])

    def test_payload_extensions_are_optional_and_nonmutating(self):
        # The public framework ships without the installed wardrobe.
        manifest = {"id": "sample", "format": "vrm", "asset_path": "model.vrm",
                    "recommended": True, "morph_map": {"blink": [["authored", 1.0]]}}
        original = dict(manifest["morph_map"])
        stage = UnityStageProcess(preferred_id=manifest["id"])
        with patch.object(stage, "list_outfits", return_value=[manifest]):
            mapping = stage._build_load_outfit_payload(manifest["id"])["morph_map"]
            self.assertEqual(manifest["morph_map"], original)
            self.assertEqual({mapping[k][0][0] for k in mapping.keys() - original.keys()},
                             {"瞳縦潰れ", "高光下移", "瞳大", "瞳小", "瞳細", "ウィンク２", "ｳｨﾝｸ２右"})
            manifest["morph_map"]["iris_squash"] = [["custom", .7]]
            self.assertEqual(stage._build_load_outfit_payload(manifest["id"])["morph_map"]["iris_squash"],
                             [["custom", .7]])


@unittest.skipUnless(shutil.which("powershell.exe"), "Windows player C# runtime required")
class UnityHeadlessTests(unittest.TestCase):
    def run_csharp(self, body):
        # Compile the actual dependency-free classes, without a Unity process or a mirrored Python model.
        source = (SCRIPTS / "Rig/SemanticExpressionDriver.cs").read_text(encoding="utf8")
        eye = source[source.index("internal sealed class EyeDynamics"):source.index("    /// <summary>")]
        queue = (SCRIPTS / "Net/StageCommandQueue.cs").read_text(encoding="utf8")
        program = ("using System;\n" + queue + "\n" + eye +
                   "\npublic class Probe { public static void Run() {" + body + "} }")
        run = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference='Stop'; Add-Type -TypeDefinition ([Console]::In.ReadToEnd()); [Probe]::Run()"],
            input=program, text=True, capture_output=True, timeout=30, errors="replace")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_blink_peak_squash_highlight_and_rebound_at_render_rates(self):
        self.run_csharp("""
        foreach (int fps in new int[] {60, 90, 120, 144}) {
            var eye = new EyeDynamics();
            float squash = 0, highlight = 0, rebound = 0, dip = 0;
            for (int i = 0; i < 2 * fps; ++i) {
                int sample = i * 30 / fps;
                float blink = sample == 12 ? .93f : sample == 11 || sample == 13 ? .55f : 0f;
                eye.Step(1f / fps, blink, .5f, .4f, .6f, 1f, 1f);
                if (eye.Small < 0 || eye.Small > .025f || eye.Lid > eye.Blink ||
                    eye.Squash > .12f || eye.Highlight > .05f || eye.Large > .04f)
                    throw new Exception("unsafe eye weights");
                if (eye.Blink + (eye.Smile + eye.Relax) * eye.SoftCloseScale(eye.Relax) > 1.00001f)
                    throw new Exception("eyelid travel exceeded");
                if (blink == .93f && eye.Blink < .92f) throw new Exception("lost peak");
                squash = Math.Max(squash, eye.Squash);
                highlight = Math.Max(highlight, eye.Highlight);
                dip = Math.Max(dip, eye.Dip);
                if (sample > 13) rebound = Math.Max(rebound, eye.Large);
            }
            if (squash < .06f || highlight < .02f || rebound < .015f || dip < .3f || dip > .7f ||
                eye.Large > .0001f || eye.Squash > .0001f) throw new Exception("blink coupling");
        }
        """)

    def test_coalesced_blink_peak_is_consumed_once(self):
        self.run_csharp("""
        foreach (int fps in new int[] {12, 15, 24}) {
            var q = new YousaStage.Net.StageCommandQueue<int>();
            q.Reset(1);
            q.TryEnqueue(1, "pose", 1, 32, .55f);
            q.TryEnqueue(1, "set_pose", 2, 32, .93f);
            q.TryEnqueue(1, "pose_frame", 3, 32, .55f);
            int frame;
            float peak;
            if (!q.TryDequeue(1, out frame, out peak) || frame != 3) throw new Exception("latest pose");
            var eye = new EyeDynamics();
            eye.Step(1f / fps, peak, 0, 0, 0, 0, 1);
            if (eye.Blink != .93f) throw new Exception("lost peak");
            q.TryEnqueue(1, "pose", 4, 32);
            if (!q.TryDequeue(1, out frame, out peak) || peak != 0) throw new Exception("stale peak");
        }
        """)

    def test_generation_fifo_capacity_and_coalescing(self):
        self.run_csharp("""
        var q = new YousaStage.Net.StageCommandQueue<int>();
        int command;
        float peak;
        q.Reset(1);
        q.TryEnqueue(1, "load_outfit", 1, 32);
        q.Reset(2);
        if (q.TryEnqueue(1, "pose", 2, 32) || q.TryDequeue(2, out command, out peak)) throw new Exception("stale");
        q.TryEnqueue(2, "load_outfit", 3, 32);
        q.TryEnqueue(2, "set_pose", 4, 32);
        q.TryEnqueue(2, "set_viewport", 5, 32);
        q.TryEnqueue(2, "camera_preset", 6, 32);
        for (int i=0; i<5000; i++) {
            if (!q.TryEnqueue(2, "pointer_3d", i, 2048)) throw new Exception("flood");
        }
        q.TryEnqueue(2, "pose_frame", 7, 32);
        q.TryEnqueue(2, "viewport", 8, 32);
        q.TryEnqueue(2, "ack", 9, 32);
        if (q.TryDequeue(1, out command, out peak)) throw new Exception("obsolete reader");
        foreach (int expected in new int[] {3, 6, 4999, 7, 8, 9})
            if (!q.TryDequeue(2, out command, out peak) || command != expected) throw new Exception("order");
        if (q.TryDequeue(2, out command, out peak)) throw new Exception("extra");
        for (int i=0; i<128; i++)
            if (!q.TryEnqueue(2, "ack", i, 32)) throw new Exception("dropped");
        if (q.TryEnqueue(2, "ack", 129, 32)) throw new Exception("capacity");
        foreach (string slot in new string[] {"pose", "viewport", "pointer_3d"})
            if (!q.TryEnqueue(2, slot, 200, 4194304)) throw new Exception("slot capacity");
        for (int i=0; i<128; i++)
            if (!q.TryDequeue(2, out command, out peak) || command != i) throw new Exception("lost control");
        for (int i=0; i<2; i++)
            if (!q.TryEnqueue(2, "ack", i, 4194304)) throw new Exception("shared byte budget");
        if (q.TryEnqueue(2, "ack", 3, 1)) throw new Exception("byte capacity");
        q.Reset(0);
        if (q.TryEnqueue(0, "pose", 9, 32)) throw new Exception("disconnected");
        """)
