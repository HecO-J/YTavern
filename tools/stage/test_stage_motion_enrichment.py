"""Close-up motion, viewer ownership and interaction priority."""
import json
import random
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.avatar.stage_director import StageDirector
from backend.avatar.stage_math import CLOSED_FACE, REST_ANGLES
from backend.avatar.stage_performance import StagePerformance
from backend.avatar.stage_protocol import validate_client_event
from backend.avatar.warudo_performance import Reaction, SpeechProsody, WarudoPerformance


ACTIONS = ("greet", "happy", "think", "shy", "surprise")


class StageMotionEnrichmentTests(unittest.TestCase):
    def test_reading_glance_holds_then_releases_or_yields_to_typing(self):
        def sample(reduced=False, type_at=None):
            perf = StagePerformance(random.Random(31))
            poses = []
            for k in range(100):
                now = 100 + k / 30
                if k == 3:
                    perf._glance = Reaction("wander", 0.85, 0.6, 1, now)
                _, angles = perf.pose("idle", now, 1 / 30, CLOSED_FACE, REST_ANGLES,
                                      reduced, typing=type_at is not None and k >= type_at)
                poses.append(angles)
            return poses

        frames = sample()
        self.assertGreater(frames[8][4][0], 4)       # The eyes lead.
        self.assertLess(frames[8][0][0], 0.5)       # The head has barely turned.
        self.assertGreater(frames[44][0][0], 6)     # Continue looking after the eye dart.
        self.assertLess(abs(frames[-1][0][0]), 0.1)
        self.assertLess(sample(type_at=18)[44][0][0], 0.1)
        self.assertAlmostEqual(sample(reduced=True)[44][0][0], frames[44][0][0] * 0.44)

    def test_long_spoken_turn_holds_attention_then_returns_to_camera(self):
        perf = StagePerformance(random.Random(931))
        perf.speech("reading.wav", "default_warm", "", 0, 8.5)
        perf.prosody = SpeechProsody(None, 8.5, ((0, 8.5),), (3.2,))
        perf._gesture, perf._side = "turn", 1
        poses = []
        smiles = []
        for i in range(168):
            perf.position = i / 30
            face, angles = perf.pose("speaking", perf.position, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
            smiles.append(face[1])
            poses.append(angles)
        self.assertGreater(min(poses[i][0][0] for i in range(60, 94)), 6)
        self.assertLess(poses[72][3][0], poses[72][0][0])
        self.assertGreater(poses[119][0][1], 2.0)
        self.assertGreater(smiles[119], smiles[75] + 0.08)
        self.assertLess(abs(poses[-1][0][0]), 0.1)

    def test_stage_action_validation_accepts_known_and_rejects_invalid(self):
        for name in ACTIONS:
            event = {"type": "stage_action", "action": name}
            self.assertEqual(validate_client_event(json.dumps(event)), event)
        for fields in ({"action": "dance"}, {"action": []}, {}, {"action": "greet", "extra": 1},
                       {"action": "你" * 1500}):
            with self.assertRaises(ValueError):
                validate_client_event(json.dumps({"type": "stage_action", **fields}, ensure_ascii=False))

    def test_pose_frame_includes_touch_active_and_gesture_cue(self):
        director = StageDirector(Path("."), lambda frame: None)
        now = time.monotonic()
        with patch.object(director, "_start"):
            director.presence("tab", "thinking")
            self.assertFalse(director.trigger_action("hidden tab", "happy"))
            director._build_next_frame(now, 1 / 30)
            hold = director._build_next_frame(now + 0.45, 1 / 30)
            self.assertIsNone(hold["gesture_cue"])
            self.assertEqual(hold["attention"], "listening")
            frame = director._build_next_frame(now + 0.94, 1 / 30)
            cue = frame["gesture_cue"]
            self.assertEqual(cue["name"], "think")
            self.assertTrue(0 < cue["weight"] <= 1 and 0 < cue["phase"] < 1)
            self.assertFalse(frame["touch_active"])
            self.assertTrue(director.trigger_action("tab", "shy"))
            director.hide("tab")
            director.presence("second", "idle")
            self.assertIsNone(director._build_next_frame(now + 1.1, 1 / 30)["gesture_cue"])

    def test_five_distinct_actions_move_face_head_and_body_then_settle(self):
        signatures = set()
        for name in ACTIONS:
            performer, reference = [StagePerformance(random.Random(22)) for _ in range(2)]
            self.assertTrue(performer.trigger_action(name, 1.0))
            for index in range(69):
                now = 1 + index / 30
                face, bones = performer.pose("idle", now, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
                base_face, base_bones = reference.pose("idle", now, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
                if index == 17:
                    self.assertNotEqual(face, base_face)
                    self.assertNotEqual(bones[0], base_bones[0])
                    self.assertNotEqual(bones[2:4], base_bones[2:4])
                    signatures.add(tuple(round(v, 2) for v in bones[0]))
                self.assertTrue(all(0 <= v <= 1 for v in face))
                self.assertTrue(all(abs(v) <= 12 for joint in bones for v in joint))
            self.assertIsNone(performer.gesture_cue(now))
        self.assertEqual(len(signatures), len(ACTIONS))

    def test_touch_immediately_yields_active_stage_action(self):
        performer = StagePerformance(random.Random(4))
        self.assertTrue(performer.trigger_action("greet", 1.0))
        self.assertGreater(performer.gesture_cue(1.19)["weight"], 0)
        self.assertTrue(performer.interact("pet", 0.2, 0.5, 0.2, 1.2))
        self.assertTrue(performer.is_touch_active())
        self.assertIsNone(performer.gesture_cue(1.2))
        self.assertFalse(performer.trigger_action("happy", 1.21))
        for n in range(110):
            now = 1.2 + n / 30
            performer.pose("idle", now, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
            self.assertIsNone(performer.gesture_cue(now))
        self.assertFalse(performer.is_touch_active())
        self.assertTrue(performer.trigger_action("think", now))

    def test_warudo_readonly_files_untouched(self):
        # The inherited touch must compose exactly the same pose on the contact frame.
        base, stage = WarudoPerformance(random.Random(7)), StagePerformance(random.Random(7))
        for performer in (base, stage):
            self.assertTrue(performer.interact("pet", 0.4, 0.2, 0.2, 1.0))
        for n in range(12):
            args = ("idle", 1 + n / 30, 1 / 30, CLOSED_FACE, REST_ANGLES, False)
            self.assertEqual(stage.pose(*args), base.pose(*args))
