# -*- coding: utf-8 -*-
"""Unit tests for dual-root stage paths, semantic expression protocol, and portable outfit manifests."""

from __future__ import annotations

import base64
import io
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

APP_ROOT = Path(__file__).resolve().parents[2]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from backend.avatar.warudo_performance import EXPRESSIONS
from backend.avatar.stage_protocol import (
    DEFAULT_M1_OUTFIT_ID,
    DEFAULT_OUTFIT_TUNING,
    DEFAULT_STAGE_OUTFIT_ID,
    LEGACY_TO_SEMANTIC,
    MAX_VRM_UPLOAD_BYTES,
    OUTFIT_OVERRIDE_WHITELIST,
    SEMANTIC_EXPRESSIONS,
    UNITY_STAGE_ADAPTER,
    crop_thumbnail_rgba_256,
    delete_outfit_override,
    face_vector_to_semantic,
    load_merged_outfits,
    parse_vrm_glb_metadata,
    patch_outfit_override,
    resolve_default_outfit_id,
    sanitize_outfit_override,
    validate_client_event,
)
from backend.core import paths
from backend.core.character_pack import list_character_packs


def _build_test_glb(gltf_obj: dict, bin_chunk: bytes = b"") -> bytes:
    """Pack a minimal glTF 2.0 GLB binary from a JSON dict and optional BIN payload."""
    json_bytes = json.dumps(gltf_obj, ensure_ascii=False).encode("utf-8")
    while len(json_bytes) % 4 != 0:
        json_bytes += b" "

    bin_padded = bytes(bin_chunk)
    while len(bin_padded) % 4 != 0:
        bin_padded += b"\x00"

    total_len = 12 + 8 + len(json_bytes)
    if bin_padded:
        total_len += 8 + len(bin_padded)

    parts = [
        struct.pack("<III", 0x46546C67, 2, total_len),
        struct.pack("<II", len(json_bytes), 0x4E4F534A),
        json_bytes,
    ]
    if bin_padded:
        parts.extend([struct.pack("<II", len(bin_padded), 0x004E4942), bin_padded])
    return b"".join(parts)


def _make_png_bytes(size: tuple[int, int], color: tuple[int, int, int, int], mode: str = "RGBA") -> bytes:
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestStageProtocol(unittest.TestCase):
    def test_legacy_to_semantic_is_17_channel_bijection(self) -> None:
        self.assertEqual(UNITY_STAGE_ADAPTER, "unity_stage")
        self.assertEqual(len(SEMANTIC_EXPRESSIONS), 17)
        self.assertEqual(len(EXPRESSIONS), 17)
        self.assertEqual(len(set(SEMANTIC_EXPRESSIONS)), 17)
        self.assertEqual(set(LEGACY_TO_SEMANTIC.keys()), set(EXPRESSIONS))
        self.assertEqual(set(LEGACY_TO_SEMANTIC.values()), set(SEMANTIC_EXPRESSIONS))
        for legacy, semantic in zip(EXPRESSIONS, SEMANTIC_EXPRESSIONS):
            self.assertEqual(LEGACY_TO_SEMANTIC[legacy], semantic)

        vec = [0.5] + [0.0] * 16
        mapped = face_vector_to_semantic(vec)
        self.assertEqual(len(mapped), 17)
        self.assertAlmostEqual(mapped["a"], 0.5)
        self.assertAlmostEqual(mapped["mouth_closed"], 0.0)

        with self.assertRaises(ValueError):
            face_vector_to_semantic([0.0] * 16)

    def test_dual_root_merge_and_override_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builtin_dir = root / "data" / "stage" / "outfits"
            user_dir = root / "user_data" / "stage" / "outfits"
            overrides_file = root / "user_data" / "stage" / "outfit_overrides.json"

            b_pink = builtin_dir / "sample_reference"
            b_other = builtin_dir / "other_outfit"
            u_pink = user_dir / "sample_reference"
            for d in (b_pink, b_other, u_pink):
                d.mkdir(parents=True, exist_ok=True)

            builtin_pink_payload = {
                "id": "sample_reference",
                "name": "Builtin Pink",
                "format": "vrm",
                "asset_file": "model.vrm",
                "tuning": {"fov": 28.0, "zoom_scale": 1.0},
            }
            (b_pink / "outfit.json").write_text(json.dumps(builtin_pink_payload), encoding="utf-8")
            (b_pink / "model.vrm").write_bytes(b"vrm-builtin")

            (b_other / "outfit.json").write_text(
                json.dumps(
                    {
                        "id": "other_outfit",
                        "name": "Other Outfit",
                        "format": "vrm",
                        "asset_file": "other.vrm",
                        "tuning": {"fov": 30.0, "zoom_scale": 1.1},
                    }
                ),
                encoding="utf-8",
            )
            (b_other / "other.vrm").write_bytes(b"vrm-other")

            (u_pink / "outfit.json").write_text(
                json.dumps(
                    {
                        "id": "sample_reference",
                        "name": "User Pink Override",
                        "format": "vrm",
                        "asset_file": "user_model.vrm",
                        "tuning": {"fov": 28.0, "zoom_scale": 1.0, "offset_x_pct": 10.0},
                    }
                ),
                encoding="utf-8",
            )
            (u_pink / "user_model.vrm").write_bytes(b"vrm-user")

            overrides_file.parent.mkdir(parents=True, exist_ok=True)
            overrides_file.write_text(
                json.dumps(
                    {
                        "sample_reference": {"zoom_scale": 1.25},
                        "other_outfit": {"tuning": {"fov": 26.0}},
                    }
                ),
                encoding="utf-8",
            )

            merged = load_merged_outfits(builtin_dir, user_dir, overrides_file)
            by_id = {item["id"]: item for item in merged}

            self.assertEqual(set(by_id.keys()), {"sample_reference", "other_outfit"})
            self.assertEqual(by_id["sample_reference"]["name"], "User Pink Override")
            self.assertEqual(Path(by_id["sample_reference"]["asset_path"]), (u_pink / "user_model.vrm").resolve())
            self.assertAlmostEqual(by_id["sample_reference"]["tuning"]["zoom_scale"], 1.25)
            self.assertAlmostEqual(by_id["sample_reference"]["tuning"]["offset_x_pct"], 10.0)
            self.assertAlmostEqual(by_id["other_outfit"]["tuning"]["fov"], 26.0)
            self.assertAlmostEqual(by_id["other_outfit"]["tuning"]["zoom_scale"], 1.1)

            # Built-in outfit.json on disk must remain untouched.
            on_disk = json.loads((b_pink / "outfit.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk, builtin_pink_payload)

    def test_corrupted_overrides_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builtin_dir = root / "data" / "stage" / "outfits"
            user_dir = root / "user_data" / "stage" / "outfits"
            overrides_file = root / "user_data" / "stage" / "outfit_overrides.json"

            b_pink = builtin_dir / "sample_reference"
            b_pink.mkdir(parents=True, exist_ok=True)
            (b_pink / "outfit.json").write_text(
                json.dumps(
                    {
                        "id": "sample_reference",
                        "name": "Builtin Pink",
                        "format": "vrm",
                        "asset_file": "model.vrm",
                        "tuning": {"fov": 28.0, "brightness": 0.96},
                    }
                ),
                encoding="utf-8",
            )
            (b_pink / "model.vrm").write_bytes(b"vrm")

            overrides_file.parent.mkdir(parents=True, exist_ok=True)
            overrides_file.write_text("{corrupted json!!!", encoding="utf-8")

            merged = load_merged_outfits(builtin_dir, user_dir, overrides_file)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0]["id"], "sample_reference")
            self.assertAlmostEqual(merged[0]["tuning"]["fov"], 28.0)
            self.assertAlmostEqual(merged[0]["tuning"]["brightness"], 0.96)

    def test_chinese_and_space_paths_resolve_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "酒馆便携版 空格 测试"
            builtin_dir = base / "data" / "stage" / "outfits"
            user_dir = base / "user_data" / "stage" / "outfits"
            overrides_file = base / "user_data" / "stage" / "outfit_overrides.json"

            outfit_dir = builtin_dir / "sample_reference"
            outfit_dir.mkdir(parents=True, exist_ok=True)
            (outfit_dir / "outfit.json").write_text(
                json.dumps(
                    {
                        "id": "sample_reference",
                        "name": "粉色首装 测试",
                        "format": "vrm",
                        "asset_file": "model.vrm",
                        "tuning": {"fov": 28.0},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (outfit_dir / "model.vrm").write_bytes(b"vrm-utf8")

            merged = load_merged_outfits(builtin_dir, user_dir, overrides_file)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0]["name"], "粉色首装 测试")
            resolved_asset = Path(merged[0]["asset_path"])
            self.assertEqual(resolved_asset, (outfit_dir / "model.vrm").resolve())
            self.assertTrue(resolved_asset.is_file())

    def test_default_outfits_match_the_installed_pack_declaration(self) -> None:
        pack = next((item for item in list_character_packs() if item.is_default_pack), None)
        self.assertEqual(DEFAULT_M1_OUTFIT_ID, pack.reference_stage_outfit_id if pack else "")
        self.assertEqual(DEFAULT_STAGE_OUTFIT_ID, pack.default_stage_outfit_id if pack else "")

    def test_validate_client_event_contract(self) -> None:
        allowed = (
            "playback",
            "stop",
            "presence",
            "interaction",
            "pointer_3d",
            "load_outfit",
            "set_tuning",
            "window_mode",
            "hide",
        )
        for ev_type in allowed:
            parsed = validate_client_event(json.dumps({"type": ev_type, "value": 1}))
            self.assertEqual(parsed["type"], ev_type)

        with self.assertRaises(ValueError):
            validate_client_event(json.dumps({"type": "unknown_cmd"}))
        with self.assertRaises(ValueError):
            validate_client_event(json.dumps(["not", "a", "dict"]))
        with self.assertRaises(ValueError):
            validate_client_event("{" + (" " * 4096) + "}")
        with self.assertRaises(ValueError):
            validate_client_event("{invalid json")

    def test_asset_file_traversal_rejected_and_player_resolver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builtin_dir = root / "data" / "stage" / "outfits"
            user_dir = root / "user_data" / "stage" / "outfits"
            bad_dir = builtin_dir / "bad_outfit"
            bad_dir.mkdir(parents=True, exist_ok=True)
            (bad_dir / "outfit.json").write_text(
                json.dumps(
                    {
                        "id": "bad_outfit",
                        "name": "Escape",
                        "format": "vrm",
                        "asset_file": "../outside.vrm",
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(load_merged_outfits(builtin_dir, user_dir, root / "missing.json"), [])

            # Check resolve_stage_player_exe without env and with env override.
            fake_app = root / "app"
            default_exe = fake_app / ".runtime" / "stage_player" / "YousaStage.exe"
            with patch.dict(os.environ, {"YTAVERN_STAGE_PLAYER": ""}, clear=False):
                self.assertIsNone(paths.resolve_stage_player_exe(fake_app))
                default_exe.parent.mkdir(parents=True, exist_ok=True)
                default_exe.write_bytes(b"exe")
                self.assertEqual(paths.resolve_stage_player_exe(fake_app), default_exe.resolve())

            override_exe = root / "custom" / "CustomStage.exe"
            override_exe.parent.mkdir(parents=True, exist_ok=True)
            override_exe.write_bytes(b"custom")
            with patch.dict(os.environ, {"YTAVERN_STAGE_PLAYER": str(override_exe)}, clear=False):
                self.assertEqual(paths.resolve_stage_player_exe(fake_app), override_exe.resolve())

    def test_utf8_bom_nested_asset_and_missing_user_asset_does_not_shadow_builtin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builtin_dir = root / "data" / "stage" / "outfits"
            user_dir = root / "user_data" / "stage" / "outfits"
            overrides_file = root / "user_data" / "stage" / "outfit_overrides.json"

            b_pink = builtin_dir / "sample_reference"
            (b_pink / "nested").mkdir(parents=True, exist_ok=True)
            (b_pink / "nested" / "model.vrm").write_bytes(b"builtin-nested-vrm")
            (b_pink / "outfit.json").write_bytes(
                b"\xef\xbb\xbf"
                + json.dumps(
                    {
                        "id": "sample_reference",
                        "name": "Builtin Nested BOM",
                        "format": "vrm",
                        "asset_file": "nested/model.vrm",
                        "tuning": {"fov": 28.0},
                    }
                ).encode("utf-8")
            )

            # Broken user outfit with matching id but missing asset file must NOT shadow built-in.
            u_pink = user_dir / "sample_reference"
            u_pink.mkdir(parents=True, exist_ok=True)
            (u_pink / "outfit.json").write_text(
                json.dumps(
                    {
                        "id": "sample_reference",
                        "name": "Broken User Shadow",
                        "format": "vrm",
                        "asset_file": "missing.vrm",
                    }
                ),
                encoding="utf-8",
            )

            overrides_file.parent.mkdir(parents=True, exist_ok=True)
            overrides_file.write_bytes(
                b"\xef\xbb\xbf" + json.dumps({"sample_reference": {"zoom_scale": 1.4}}).encode("utf-8")
            )

            merged = load_merged_outfits(builtin_dir, user_dir, overrides_file)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0]["source"], "builtin")
            self.assertEqual(merged[0]["name"], "Builtin Nested BOM")
            self.assertEqual(Path(merged[0]["asset_path"]), (b_pink / "nested" / "model.vrm").resolve())
            self.assertAlmostEqual(merged[0]["tuning"]["zoom_scale"], 1.4)

            # Oversized string triggers pre-encode guard cleanly.
            with self.assertRaises(ValueError):
                validate_client_event("a" * 4097)

    def test_outfit_overrides_whitelist_atomic_patch_and_reset(self) -> None:
        self.assertEqual(MAX_VRM_UPLOAD_BYTES, 120 * 1024 * 1024)
        self.assertEqual(
            OUTFIT_OVERRIDE_WHITELIST,
            frozenset(
                {
                    "camera_preset",
                    "offset_x_pct",
                    "offset_y_pct",
                    "zoom_scale",
                    "light_intensity",
                    "physics_mode",
                    "physics_stiffness",
                }
            ),
        )
        self.assertEqual(set(DEFAULT_OUTFIT_TUNING.keys()), set(OUTFIT_OVERRIDE_WHITELIST))

        # Unknown keys, NaN/Inf, booleans, and invalid enums raise ValueError.
        for bad_patch in (
            {"cam_pos": [0.0, 1.0, 1.0]},
            {"brightness": 0.96},
            {"zoom_scale": float("nan")},
            {"light_intensity": float("inf")},
            {"offset_x_pct": True},
            {"camera_preset": "cinematic"},
            {"physics_mode": "ultra"},
        ):
            with self.assertRaises(ValueError):
                sanitize_outfit_override(bad_patch)

        # Out-of-bounds valid 7 keys clamp cleanly to Spec §5.5 limits.
        clamped = sanitize_outfit_override(
            {
                "camera_preset": "FULL",
                "offset_x_pct": -99.0,
                "offset_y_pct": 80.0,
                "zoom_scale": 3.0,
                "light_intensity": 0.1,
                "physics_mode": "Lite",
                "physics_stiffness": 9.9,
            }
        )
        self.assertEqual(
            clamped,
            {
                "camera_preset": "full",
                "offset_x_pct": -35.0,
                "offset_y_pct": 25.0,
                "zoom_scale": 1.6,
                "light_intensity": 0.5,
                "physics_mode": "lite",
                "physics_stiffness": 2.0,
            },
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builtin_dir = root / "data" / "stage" / "outfits"
            user_dir = root / "user_data" / "stage" / "outfits"
            overrides_file = root / "user_data" / "stage" / "outfit_overrides.json"

            b_m1 = builtin_dir / "sample_reference"
            b_m1.mkdir(parents=True, exist_ok=True)
            # Omit light_intensity and physics_mode like real read-only M1 outfit.json.
            (b_m1 / "outfit.json").write_text(
                json.dumps(
                    {
                        "id": "sample_reference",
                        "name": "M1 Pink",
                        "format": "vrm",
                        "asset_file": "model.vrm",
                        "tuning": {"fov": 28.0, "zoom_scale": 1.0},
                    }
                ),
                encoding="utf-8",
            )
            (b_m1 / "model.vrm").write_bytes(b"m1-vrm")

            merged_init = load_merged_outfits(builtin_dir, user_dir, overrides_file)
            self.assertEqual(len(merged_init), 1)
            self.assertFalse(merged_init[0]["has_override"])
            for k, v in DEFAULT_OUTFIT_TUNING.items():
                self.assertEqual(merged_init[0]["default_tuning"][k], v)
                self.assertEqual(merged_init[0]["tuning"][k], v)

            patch_outfit_override(overrides_file, "sample_reference", {"zoom_scale": 1.35, "physics_mode": "off"})
            patch_outfit_override(overrides_file, "sample_reference", {"offset_x_pct": 14.5})
            merged_patched = load_merged_outfits(builtin_dir, user_dir, overrides_file)
            self.assertTrue(merged_patched[0]["has_override"])
            self.assertAlmostEqual(merged_patched[0]["tuning"]["zoom_scale"], 1.35)
            self.assertEqual(merged_patched[0]["tuning"]["physics_mode"], "off")
            self.assertAlmostEqual(merged_patched[0]["tuning"]["offset_x_pct"], 14.5)
            # Factory default_tuning remains untouched.
            self.assertAlmostEqual(merged_patched[0]["default_tuning"]["zoom_scale"], 1.0)
            self.assertEqual(merged_patched[0]["default_tuning"]["physics_mode"], "full")

            self.assertTrue(delete_outfit_override(overrides_file, "sample_reference"))
            self.assertFalse(delete_outfit_override(overrides_file, "sample_reference"))
            merged_reset = load_merged_outfits(builtin_dir, user_dir, overrides_file)
            self.assertFalse(merged_reset[0]["has_override"])
            self.assertEqual(merged_reset[0]["tuning"], merged_reset[0]["default_tuning"])

    def test_parse_vrm_glb_metadata_vrm0_vrm1_and_invalid(self) -> None:
        png_vrm0 = _make_png_bytes((64, 96), (255, 180, 200, 255), mode="RGBA")
        vrm0_glb = _build_test_glb(
            {
                "asset": {"version": "2.0"},
                "extensionsUsed": ["VRM"],
                "extensions": {
                    "VRM": {
                        "meta": {
                            "title": "Test VRM Zero",
                            "texture": 0,
                        }
                    }
                },
                "textures": [{"source": 0}],
                "images": [{"bufferView": 0, "mimeType": "image/png"}],
                "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(png_vrm0)}],
                "buffers": [{"byteLength": len(png_vrm0)}],
            },
            bin_chunk=png_vrm0,
        )
        meta0 = parse_vrm_glb_metadata(vrm0_glb)
        self.assertEqual(meta0["spec"], "vrm0")
        self.assertEqual(meta0["vrm_version"], "0.x")
        self.assertEqual(meta0["title"], "Test VRM Zero")
        self.assertEqual(meta0["thumbnail_bytes"], png_vrm0)

        png_vrm1 = _make_png_bytes((48, 48), (160, 210, 255, 255), mode="RGBA")
        data_uri = "data:image/png;base64," + base64.b64encode(png_vrm1).decode("ascii")
        vrm1_glb = _build_test_glb(
            {
                "asset": {"version": "2.0"},
                "extensionsUsed": ["VRMC_vrm"],
                "extensions": {
                    "VRMC_vrm": {
                        "specVersion": "1.0",
                        "meta": {
                            "name": "Test VRM One",
                            "thumbnailImage": 0,
                        },
                    }
                },
                "images": [{"uri": data_uri}],
            }
        )
        meta1 = parse_vrm_glb_metadata(vrm1_glb)
        self.assertEqual(meta1["spec"], "vrm1")
        self.assertEqual(meta1["vrm_version"], "1.0")
        self.assertEqual(meta1["title"], "Test VRM One")
        self.assertEqual(meta1["thumbnail_bytes"], png_vrm1)

        plain_glb = _build_test_glb({"asset": {"version": "2.0"}, "scenes": [{"nodes": []}]})
        with self.assertRaises(ValueError):
            parse_vrm_glb_metadata(plain_glb)

        for bad_bytes in (b"", b"NOT_GLTF_HEADER", b"glTF\x02\x00\x00\x00"):
            with self.assertRaises(ValueError):
                parse_vrm_glb_metadata(bad_bytes)

    def test_outfits_sorting_recommended_and_resolve_default_outfit_id(self) -> None:
        with patch.multiple("backend.avatar.stage_protocol", DEFAULT_STAGE_OUTFIT_ID="preferred",
                            DEFAULT_M1_OUTFIT_ID="reference"), tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(resolve_default_outfit_id([{"id": "reference"}, {"id": "preferred"}]), "preferred")
            self.assertEqual(resolve_default_outfit_id([{"id": "other"}, {"id": "reference"}]), "reference")
            self.assertEqual(resolve_default_outfit_id([{"id": "custom_one"}]), "custom_one")
            self.assertEqual(resolve_default_outfit_id([]), "reference")
            root = Path(tmp)
            builtin = root / "outfits"
            for outfit_id in ("reference", "custom_one", "preferred"):
                directory = builtin / outfit_id
                directory.mkdir(parents=True)
                manifest = {"id": outfit_id, "name": outfit_id, "format": "vrm", "asset_file": "model.vrm"}
                (directory / "outfit.json").write_text(json.dumps(manifest), encoding="utf-8")
                (directory / "model.vrm").write_bytes(_build_test_glb(
                    {"asset": {"version": "2.0"}, "extensions": {"VRM": {"meta": {"title": outfit_id}}}}
                ))
            outfits = load_merged_outfits(builtin, root / "user", root / "overrides.json", reference_id="reference")
        self.assertEqual([item["id"] for item in outfits], ["preferred", "custom_one", "reference"])
        self.assertEqual([item["recommended"] for item in outfits], [True, False, False])
        self.assertTrue(outfits[-1]["is_reference"])
        self.assertEqual(set(outfits[-1]["default_tuning"]) & OUTFIT_OVERRIDE_WHITELIST, OUTFIT_OVERRIDE_WHITELIST)

    def test_crop_thumbnail_rgba_256_opaque_and_transparent(self) -> None:
        # Transparent capture: preserves 8% headroom and transparent padding.
        trans = Image.new("RGBA", (640, 480), (0, 0, 0, 0))
        ImageDraw.Draw(trans).rectangle([240, 40, 399, 439], fill=(240, 170, 190, 255))
        cropped_trans = crop_thumbnail_rgba_256(trans, size=256, top_pad_ratio=0.08)
        self.assertEqual(cropped_trans.size, (256, 256))
        self.assertEqual(cropped_trans.mode, "RGBA")
        self.assertEqual(cropped_trans.getpixel((0, 0)), (0, 0, 0, 0))
        bbox = cropped_trans.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
        self.assertIsNotNone(bbox)
        self.assertGreaterEqual(bbox[1], 17)
        self.assertLessEqual(bbox[1], 24)

        # Opaque embedded VRM portrait: center-crops square without transparent top border.
        opaque = Image.new("RGB", (300, 500), (200, 150, 170))
        cropped_opaque = crop_thumbnail_rgba_256(opaque, size=256)
        self.assertEqual(cropped_opaque.size, (256, 256))
        self.assertEqual(cropped_opaque.mode, "RGBA")
        self.assertEqual(cropped_opaque.getpixel((128, 0)), (200, 150, 170, 255))
        self.assertEqual(cropped_opaque.getpixel((0, 255)), (200, 150, 170, 255))


if __name__ == "__main__":
    unittest.main()
