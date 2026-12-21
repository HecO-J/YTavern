# -*- coding: utf-8 -*-
"""Unit tests for pure helpers in tools/stage/lookdev_hot_tune.py."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

STAGE_DIR = Path(__file__).resolve().parent
if str(STAGE_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE_DIR))

from lookdev_hot_tune import (  # noqa: E402
    _stop_existing_session,
    build_comparison_image,
    build_load_outfit_cmd,
    build_sweep_contact_sheet,
    compute_image_roi_stats,
    crop_foreground_framed,
    crop_reference_character,
    load_patch_payload,
    load_session_info,
    parse_crop_box,
    parse_rgb_color,
    remove_session_info,
    save_session_info,
)
from backend.core.character_pack import CharacterPack


class LookDevHotTuneTests(unittest.TestCase):
    def test_stop_ignores_reused_pids_and_contacts_only_the_matching_bridge(self) -> None:
        saved = {"http_port": 12345, "bridge_pid": 31, "unity_pid": 32}
        for reported, expected_stop in (({"bridge_pid": 47, "unity_pid": 48}, False), (saved, True)):
            call = Mock(side_effect=[reported, {"ok": True}])
            with patch("lookdev_hot_tune.load_session_info", return_value=saved), \
                 patch("lookdev_hot_tune.remove_session_info"), patch("lookdev_hot_tune._http_call", call), \
                 patch("lookdev_hot_tune.is_pid_running", return_value=False):
                self.assertEqual(_stop_existing_session()["stopped"], expected_stop)
            methods = [c.args[1] for c in call.call_args_list]
            self.assertEqual(methods, ["GET", "POST"] if expected_stop else ["GET"])

    def test_parse_helpers_and_patch_loading(self) -> None:
        self.assertEqual(parse_rgb_color("236, 214, 200"), (236, 214, 200))
        self.assertEqual(parse_crop_box("0.5, 0.05, 0.95, 0.99"), (0.5, 0.05, 0.95, 0.99))
        with self.assertRaises(ValueError):
            parse_rgb_color("255,255")
        with self.assertRaises(ValueError):
            parse_crop_box("0.8, 0.0, 0.5, 1.0")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "patch.json"
            p.write_text(json.dumps({"tuning": {"brightness": 1.02}}), encoding="utf-8")
            self.assertEqual(load_patch_payload(patch_file=p), {"tuning": {"brightness": 1.02}})
        self.assertEqual(load_patch_payload(patch_json='{"reset_materials": true}'), {"reset_materials": True})
        self.assertEqual(load_patch_payload(), {})

    def test_reference_and_foreground_cropping_and_stats(self) -> None:
        wide_ref = Image.new("RGB", (1920, 1080), (40, 40, 48))
        ref_draw = ImageDraw.Draw(wide_ref)
        ref_draw.rectangle([1200, 160, 1650, 980], fill=(240, 210, 195))
        cropped_ref = crop_reference_character(wide_ref)
        self.assertLess(cropped_ref.width, wide_ref.width)
        self.assertAlmostEqual(cropped_ref.width / 1920, 0.46, delta=0.02)

        portrait = Image.new("RGB", (600, 800), (100, 90, 95))
        self.assertEqual(crop_reference_character(portrait).size, (600, 800))

        rgba = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        d = ImageDraw.Draw(rgba)
        # Hair dark block + face warm bright block inside alpha region.
        d.rectangle([520, 110, 760, 260], fill=(38, 28, 30, 255))
        d.rectangle([540, 261, 740, 420], fill=(248, 214, 196, 255))

        framed = crop_foreground_framed(rgba, (236, 214, 200), target_aspect=0.8)
        self.assertGreater(framed.height, 250)
        self.assertGreater(framed.width, 200)

        stats = compute_image_roi_stats(rgba.convert("RGB"), alpha_mask=rgba.getchannel("A"))
        self.assertIsNotNone(stats["overall"])
        self.assertIsNotNone(stats["hair_dark_band"])
        self.assertIsNotNone(stats["face_bright_band"])
        self.assertLess(stats["hair_dark_band"]["mean_luma"], 50.0)
        self.assertGreater(stats["face_bright_band"]["mean_luma"], 200.0)

    def test_comparison_and_sweep_sheet_composition(self) -> None:
        left = Image.new("RGB", (400, 500), (220, 180, 175))
        right = Image.new("RGB", (400, 500), (210, 170, 165))
        cmp_img = build_comparison_image(left, right, label_left="Render 粉猫", label_right="优先级最高.png", panel_height=360)
        self.assertEqual(cmp_img.mode, "RGB")
        self.assertGreater(cmp_img.width, 550)
        self.assertGreater(cmp_img.height, 390)

        sheet = build_sweep_contact_sheet([("Base 基准", left), ("Warm 暖光", right)], cols=2, tile_w=240)
        self.assertEqual(sheet.mode, "RGB")
        self.assertGreater(sheet.width, 480)
        self.assertGreater(sheet.height, 300)

    def test_session_roundtrip_and_build_load_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "lookdev_session.json"
            self.assertIsNone(load_session_info(sf))
            save_session_info({"http_port": 51234, "bridge_pid": 999}, sf)
            self.assertEqual(load_session_info(sf)["http_port"], 51234)
            remove_session_info(sf)
            self.assertIsNone(load_session_info(sf))

            outfit = Path(tmp) / "outfits" / "unpacked-directory"
            outfit.mkdir(parents=True)
            asset = outfit / "model.yousapack"
            asset.write_bytes(b"fixture")
            (outfit / "outfit.json").write_text(
                json.dumps({"id": "sample", "format": "yousapack", "asset_file": asset.name}),
                encoding="utf-8",
            )
            cmd = build_load_outfit_cmd("sample", outfits_dir=outfit.parent)
            self.assertEqual(Path(cmd["path"]), asset.resolve())
            self.assertEqual(build_load_outfit_cmd("", outfits_dir=outfit.parent), cmd)
            self.assertEqual(build_load_outfit_cmd(outfit.name, outfits_dir=outfit.parent), cmd)
        self.assertEqual(cmd["type"], "load_outfit")
        self.assertEqual(cmd["outfit_id"], "sample")
        self.assertEqual(cmd["format"], "yousapack")

    def test_active_pack_uses_runtime_outfit_order_and_saved_tuning(self) -> None:
        def install_outfit(directory: Path) -> Path:
            directory.mkdir(parents=True)
            asset = directory / "model.vrm"
            asset.write_bytes(b"fixture")
            (directory / "outfit.json").write_text(json.dumps({
                "id": "same", "name": "Sample", "format": "vrm", "asset_file": asset.name,
                "tuning": {"physics_mode": "lite"},
            }), encoding="utf-8")
            return asset

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "profile" / "stage"
            uploads = stage / "outfits"
            pack = CharacterPack(id="studio", source="builtin", pack_root=root / "characters" / "studio",
                                 legacy_data_fallback=True, default_stage_outfit_id="not-installed")
            builtin = install_outfit(pack.pack_root / "stage" / "outfits" / "same")
            legacy = install_outfit(uploads / "same")
            (stage / "outfit_overrides.json").write_text(
                json.dumps({"same": {"tuning": {"light_intensity": 0.8}}}), encoding="utf-8")
            with patch("lookdev_hot_tune.resolve_active_character_pack", return_value=pack) as active, \
                 patch("lookdev_hot_tune.load_user_config", return_value={}), \
                 patch("lookdev_hot_tune.USER_STAGE_DIR", stage), \
                 patch("lookdev_hot_tune.USER_STAGE_OUTFITS_DIR", uploads):
                cmd = build_load_outfit_cmd("same")
                self.assertEqual(Path(cmd["path"]), legacy)
                self.assertEqual(cmd["outfit_tuning"]["light_intensity"], 0.8)
                self.assertEqual(build_load_outfit_cmd(""), cmd)

                active.return_value = replace(pack, legacy_data_fallback=False)
                cmd = build_load_outfit_cmd("")
                self.assertEqual(Path(cmd["path"]), builtin)
                self.assertEqual(cmd["outfit_tuning"]["light_intensity"], 1.0)
                with self.assertRaises(FileNotFoundError):
                    build_load_outfit_cmd("unknown")

                active.return_value = pack
                scoped = install_outfit(uploads / pack.id / "different-folder")
                overrides = stage / pack.id / "outfit_overrides.json"
                overrides.parent.mkdir(parents=True)
                overrides.write_text(json.dumps({"same": {"light_intensity": 1.2}}), encoding="utf-8")
                cmd = build_load_outfit_cmd("same")
                self.assertEqual(Path(cmd["path"]), scoped)
                self.assertEqual(cmd["outfit_tuning"]["light_intensity"], 1.2)
                self.assertEqual(cmd["outfit_tuning"]["physics_mode"], "lite")


if __name__ == "__main__":
    unittest.main()
