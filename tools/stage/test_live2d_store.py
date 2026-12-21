# -*- coding: utf-8 -*-
"""Unit tests for character-neutral web Live2D (.p2lrt) model discovery and safety checks."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from backend.avatar.live2d_store import (
    _interactive_meta,
    LIVE2D_WEB_ADAPTER,
    list_live2d_models,
    resolve_live2d_rig_path,
    resolve_live2d_thumb_path,
)
from backend.core.character_pack import CharacterPack


class TestLive2DStore(unittest.TestCase):
    def test_pose_slots_and_crop_validation(self):
        ui = _interactive_meta({
            "pose_groups": [None, {"name": "sleeves", "entries": ["down", "up"]}],
            "views": [{"name": "ok", "box": [0, 0, 0.5, 0.5]},
                      {"name": "off", "box": [0.8, 0.8, 0.8, 0.8]}],
            "mipmaps": "yes", "speech_spectrum": True,
            "pose_presets": {"casual": {"sleeves": "down", "__proto__": "no"}},
        })
        self.assertEqual(ui["pose_groups"][1]["entries"], ["down", "up"])
        self.assertEqual(ui["pose_groups"][0]["entries"], [])
        self.assertEqual(len(ui["views"]), 1)
        self.assertNotIn("mipmaps", ui)
        self.assertTrue(ui["speech_spectrum"])
        self.assertEqual(ui["pose_presets"]["casual"], {"sleeves": "down"})

    def _make_pack(self, root: Path, user_root: Path, pack_id: str = "demo_char") -> CharacterPack:
        pack_dir = root / "characters" / pack_id
        pack_dir.mkdir(parents=True, exist_ok=True)
        return CharacterPack(
            id=pack_id,
            pack_root=pack_dir,
            source="builtin",
            app_root=root,
            user_data_dir=user_root,
        )

    def test_empty_returns_no_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            user = Path(tmp) / "user"
            pack = self._make_pack(root, user)
            self.assertEqual(list_live2d_models(pack=pack, user_data_dir=user), [])
            self.assertIsNone(resolve_live2d_rig_path("missing", pack=pack, user_data_dir=user))

    def test_pack_selects_close_view_without_reordering_or_overriding_custom_cameras(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp:
            pack = replace(self._make_pack(Path(tmp) / "app", Path(tmp) / "user"),
                           default_live2d_model_id="selected", default_live2d_view="close")
            for name in ("other", "selected"):
                model = pack.pack_root / "live2d" / name
                model.mkdir(parents=True)
                (model / "model.p2lrt").write_bytes(b"example")
                meta = {"recommended": True, "views": [
                    {"name": "full", "box": [0, 0, 1, 1]}, {"name": "close", "box": [.3, 0, .5, .4]}]}
                (model / "live2d.json").write_text(json.dumps(meta))
            selected, other = list_live2d_models(pack)
            self.assertEqual(selected["id"], "selected")
            self.assertEqual(selected["live2d_meta"]["default_view"], "close")
            self.assertEqual(selected["live2d_meta"]["views"][0]["name"], "full")
            self.assertNotIn("default_view", other["live2d_meta"])
            for override, expected in (("full", "full"), ("missing", "close")):
                (model / "live2d.json").write_text(json.dumps(dict(meta, default_view=override)))
                self.assertEqual(list_live2d_models(pack)[0]["live2d_meta"]["default_view"], expected)

    def test_discovers_dir_and_single_file_and_user_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            user = Path(tmp) / "user"
            pack = self._make_pack(root, user)

            # Builtin directory model with live2d.json and thumb
            builtin_dir = pack.pack_root / "live2d" / "sample_rig"
            builtin_dir.mkdir(parents=True, exist_ok=True)
            (builtin_dir / "model.p2lrt").write_bytes(b"P2LRBUILTIN")
            (builtin_dir / "thumb.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (builtin_dir / "live2d.json").write_text(
                json.dumps({
                    "name": "Builtin Sample",
                    "recommended": True,
                    "default_tuning": {"zoom_scale": 1.1, "advanced_physics": True},
                    "emotion_map": {"bright_smile": {"expression": "happy"}},
                }),
                encoding="utf-8",
            )

            # Single-file drop-in model in user_data/live2d/
            shared_dir = user / "live2d"
            shared_dir.mkdir(parents=True, exist_ok=True)
            (shared_dir / "quick_drop.p2lrt").write_bytes(b"P2LRQUICK")

            # Pack-specific user override of sample_rig
            override_dir = user / "characters" / pack.id / "live2d" / "sample_rig"
            override_dir.mkdir(parents=True, exist_ok=True)
            (override_dir / "custom.p2lrt").write_bytes(b"P2LROVERRIDE")
            (override_dir / "live2d.json").write_text(
                json.dumps({"name": "User Override Rig", "rig_file": "custom.p2lrt"}),
                encoding="utf-8",
            )

            items = list_live2d_models(pack=pack, user_data_dir=user)
            by_id = {item["id"]: item for item in items}
            self.assertEqual(set(by_id.keys()), {"sample_rig", "quick_drop"})
            self.assertEqual(by_id["sample_rig"]["adapter_id"], LIVE2D_WEB_ADAPTER)
            self.assertEqual(by_id["sample_rig"]["name"], "User Override Rig")
            self.assertEqual(by_id["sample_rig"]["source"], "user")
            self.assertEqual(by_id["quick_drop"]["format"], "p2lrt")

            rig = resolve_live2d_rig_path("sample_rig", pack=pack, user_data_dir=user)
            self.assertIsNotNone(rig)
            self.assertEqual(rig.read_bytes(), b"P2LROVERRIDE")
            self.assertIsNone(resolve_live2d_thumb_path("quick_drop", pack=pack, user_data_dir=user))

    def test_rejects_path_traversal_and_bad_rig_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            user = Path(tmp) / "user"
            pack = self._make_pack(root, user)

            user.mkdir(parents=True, exist_ok=True)
            escape_file = user / "secret.p2lrt"
            escape_file.write_bytes(b"SECRET")

            bad_dir = user / "live2d" / "bad_rig"
            bad_dir.mkdir(parents=True, exist_ok=True)
            (bad_dir / "live2d.json").write_text(
                json.dumps({"rig_file": "../../secret.p2lrt"}),
                encoding="utf-8",
            )

            self.assertEqual(list_live2d_models(pack=pack, user_data_dir=user), [])
            self.assertIsNone(resolve_live2d_rig_path("../secret", pack=pack, user_data_dir=user))
            self.assertIsNone(resolve_live2d_rig_path("bad_rig", pack=pack, user_data_dir=user))


if __name__ == "__main__":
    unittest.main()
