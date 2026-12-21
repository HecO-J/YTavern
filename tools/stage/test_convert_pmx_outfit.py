# -*- coding: utf-8 -*-
"""Unit tests for PMX parsing, UV-alpha role classification, and semantic morph fallback generation."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

STAGE_DIR = Path(__file__).resolve().parent
if str(STAGE_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE_DIR))

from convert_pmx_outfit import (
    LIVESTREAM_DEFAULT_TUNING,
    build_outfit_json,
    classify_material_role,
    compute_idle_smile_for_morph_map,
    copy_referenced_assets,
    extract_spring_chains,
    generate_morph_map,
    map_humanoid_bones,
    main as convert_main,
    parse_pmx_and_build_manifest,
)
from livestream_tex_prep import (
    apply_layer2_texture_prep,
    compute_skin_calibration,
    soften_shiying_body,
    soften_shiying_face,
    soften_shiying_hair,
)

from pmx_test_fixture import registered_texture_hashes, stage_fixture
from pmx_archive import decode_zip_name
import convert_pmx_outfit as converter


class PmxArmRigTests(unittest.TestCase):
    def test_reads_arm_ik_axes_and_append_rotation_for_opted_in_outfit(self):
        from pmx_test_fixture import _write_model
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_model(root, "arm_helpers")
            manifest = parse_pmx_and_build_manifest(root / "model.pmx")
        rig = manifest["pmx_arm_rig"]
        self.assertEqual(rig["guides"], [{
            "bone": "左腕W", "tip": "左腕W先", "goal": "左腕WＩＫ",
            "bind_tip_offset_pmx": [0, -2, 0], "bind_goal_offset_pmx": [0, -2, 0],
        }])
        helpers = {row["bone"]: row for row in rig["helpers"]}
        self.assertEqual(helpers["左肩C"]["append_rotation"], {"source": "左肩P", "factor": -1})
        self.assertEqual(helpers["左手捩"]["fixed_axis"], [0, -1, 0])
        self.assertEqual(helpers["左手捩"]["local_axes"], [0, -1, 0, 0, 0, 1])
        self.assertEqual(helpers["左手捩2"]["append_rotation"], {"source": "左手捩", "factor": .5})
        args = ("fixture", "Fixture", "test", "standard", "seated", 1, manifest)
        self.assertNotIn("pmx_arm_rig", build_outfit_json(*args)["tuning"])
        manifest["outfit_tuning"] = {"arm_pose": {"seated_forearm": [.13, .45, .72]}}
        self.assertEqual(build_outfit_json(*args)["tuning"]["pmx_arm_rig"], rig)


class PmxSourceSelectionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        directory, archive = self.root / "wardrobe", self.root / "wardrobe.zip"
        files = {"summer/model.pmx": b"summer", "winter/model.pmx": b"winter", "winter/solo.pmx": b"unique"}
        with zipfile.ZipFile(archive, "w") as zipped:
            for name, data in files.items():
                file = directory / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
                zipped.writestr(name, data)
        self.sources = [directory, archive]

    def select(self, source, name):
        with tempfile.TemporaryDirectory(dir=self.root) as dest:
            return converter.stage_source_pmx(source, name, Path(dest)).read_bytes()

    def test_explicit_relative_path_selects_the_requested_variant(self):
        for source in self.sources:
            with self.subTest(source=source.name):
                self.assertEqual(self.select(source, r"winter\model.pmx"), b"winter")

    def test_collection_zip_accepts_current_directory_prefix_and_nested_selection(self):
        archive = self.root / "collection.zip"
        with zipfile.ZipFile(archive, "w") as package:
            for season in ("summer", "winter"):
                package.writestr("./wardrobe/" + season + "/model.pmx", season.encode("ascii"))
        self.assertEqual(self.select(archive, "winter/model.pmx"), b"winter")

    def test_ambiguous_filename_lists_the_matching_relative_paths(self):
        for source in self.sources:
            with self.subTest(source=source.name):
                with self.assertRaises(ValueError) as failed:
                    self.select(source, "model.pmx")
                self.assertIn("summer/model.pmx", str(failed.exception))
                self.assertIn("winter/model.pmx", str(failed.exception))

    def test_unique_filename_still_finds_a_nested_model(self):
        for source in self.sources:
            with self.subTest(source=source.name):
                self.assertEqual(self.select(source, "solo.pmx"), b"unique")


class ConverterWorkAreaTests(unittest.TestCase):
    """Run the normal conversion entry point with disposable project files and fake editors."""

    def setUp(self):
        self.context = ExitStack()
        self.addCleanup(self.context.close)
        self.root = Path(self.context.enter_context(tempfile.TemporaryDirectory()))
        self.project = self.root / "project"
        self.staging = self.project / "Assets/_StageBuild"
        self.staging.mkdir(parents=True)
        self.blender = self.root / "blender.exe"
        self.editor = self.root / "editor.exe"
        for exe in (self.blender, self.editor):
            exe.touch()
        source = self.root / "source"
        source.mkdir()
        (source / "model.pmx").write_bytes(b"test model")
        self.output = self.root / "wardrobe/coat"
        self.args = dict(source=source, pmx_name="model.pmx", outfit_id="coat", display_name="Coat",
                         series="custom", out_dir=self.output, unity_exe=self.editor)
        manifest = dict(materials=[], vertex_morphs=[], human_bones={}, morph_map={}, model_name="Coat", height_m=1.5)
        for key, value in (("ROOT", self.root), ("UNITY_PROJECT", self.project), ("BLENDER_EXE", self.blender)):
            self.context.enter_context(patch.object(converter, key, value))
        self.context.enter_context(patch.object(converter, "parse_pmx_and_build_manifest", return_value=manifest))
        self.context.enter_context(patch.object(converter, "apply_layer2_texture_prep", return_value={}))
        self.context.enter_context(patch.object(converter.subprocess, "run", side_effect=self.build))
        self.editor_hook = None
        self.editor_error = False
        self.folders = []

    def build(self, args, **kwargs):
        if args[0] == str(self.blender):
            fbx = Path(args[args.index("--out-fbx") + 1])
            fbx.parent.mkdir(parents=True, exist_ok=True)
            fbx.write_bytes(b"FBX fixture")
            return subprocess.CompletedProcess(args, 0, "", "")
        self.assertEqual(args[0], str(self.editor))
        folder = self.project / args[args.index("-assetDir") + 1]
        self.assertEqual(folder.parent, self.staging)
        self.assertTrue((folder / "model.fbx").is_file())
        self.folders.append(folder)
        Path(str(folder) + ".meta").write_text("unity metadata", encoding="utf-8")
        Path(args[args.index("-outBundle") + 1]).write_bytes(b"built bundle")
        Path(args[args.index("-outAudit") + 1]).write_text('{"built":true}', encoding="utf-8")
        if self.editor_hook:
            hook, self.editor_hook = self.editor_hook, None
            hook()
        return subprocess.CompletedProcess(args, int(self.editor_error), "", "fixture failure")

    def test_appearance_applies_to_the_staged_copy_and_rejects_a_different_source(self):
        source = self.args["source"] / "model.pmx"
        old = source.read_bytes()
        new = b"T" + old[1:]
        np.savez(self.root / "edit.npz", offsets=np.array([0]), values=np.array([new[0]], dtype=np.uint8))
        (self.root / "light.png").write_bytes(b"fixture pixels")
        style = {"textures": {"_MainTex": "light.png"}}
        profile = self.root / "profile.json"
        profile.write_text(json.dumps({
            "tuning": {"brightness": 0.98}, "styles": {"cloth": style, "unused": {}},
            "outfits": {"coat": {"materials": {"cloth": ["Collar"]}, "source_edit": {
                "file": "edit.npz", "source_sha256": hashlib.sha256(old).hexdigest(),
                "result_sha256": hashlib.sha256(new).hexdigest()}}}
        }), encoding="utf-8")
        def check_stage():
            folder = self.folders[-1]
            appearance = json.loads((folder / "pmx_manifest.json").read_text("utf-8"))["appearance"]
            self.assertEqual(appearance, {"styles": {"cloth": style}, "materials": {"cloth": ["Collar"]}})
            self.assertEqual((folder / "LookDev/light.png.bytes").read_bytes(), b"fixture pixels")
        self.editor_hook = check_stage
        converter.convert_outfit(**self.args, look_profile=profile)
        self.assertEqual(source.read_bytes(), old)
        self.assertEqual(json.loads((self.output / "outfit.json").read_text("utf-8"))["tuning"]["brightness"], 0.98)
        source.write_bytes(b"different mesh")
        with self.assertRaisesRegex(ValueError, "different revision"):
            converter.convert_outfit(**self.args, look_profile=profile)
        self.assertEqual(len(self.folders), 1)
        self.assertEqual((self.output / "model.yousapack").read_bytes(), b"built bundle")

    def test_kept_and_preexisting_project_assets_survive_repeated_conversions(self):
        previous = self.staging / "coat"
        previous.mkdir()
        local = previous / "creator-notes.txt"
        local.write_text("keep my work", encoding="utf-8")
        meta = self.staging / "coat.meta"
        meta.write_bytes(b"previous guid")
        first = converter.convert_outfit(**self.args, keep_staging=True)
        second = converter.convert_outfit(**self.args, keep_staging=True)
        ordinary = converter.convert_outfit(**self.args)
        self.assertEqual(local.read_text(encoding="utf-8"), "keep my work")
        self.assertEqual(meta.read_bytes(), b"previous guid")
        kept = [Path(r["staging_dir"]) for r in (first, second)]
        self.assertEqual(kept, self.folders[:2])
        self.assertEqual(len(set(self.folders)), 3)
        for folder in kept:
            self.assertTrue((folder / "model.fbx").is_file())
            self.assertTrue(Path(str(folder) + ".meta").is_file())
        self.assertFalse(self.folders[-1].exists())
        self.assertFalse(Path(str(self.folders[-1]) + ".meta").exists())
        self.assertTrue(ordinary["unity_audit"]["built"])

    def test_failure_keeps_previous_wardrobe_and_audit(self):
        self.output.mkdir(parents=True)
        audit = self.root / ".runtime/stage/audit_coat.json"
        audit.parent.mkdir(parents=True)
        files = {self.output / "model.yousapack": b"old model", self.output / "outfit.json": b'{"old":true}',
                 audit: b'{"old":true}'}
        for path, data in files.items():
            path.write_bytes(data)
        self.editor_error = True
        with self.assertRaises(RuntimeError):
            converter.convert_outfit(**self.args)
        self.assertEqual({p: p.read_bytes() for p in files}, files)
        self.assertFalse(self.folders[-1].exists())
        self.editor_error = False
        result = converter.convert_outfit(**self.args)
        self.assertEqual(result["bundle_bytes"], len(b"built bundle"))
        self.assertEqual(json.loads(audit.read_bytes()), {"built": True})

    def test_failed_publication_rolls_back_already_replaced_files(self):
        converter.convert_outfit(**self.args)
        bundle = self.output / "model.yousapack"
        outfit = self.output / "outfit.json"
        audit = self.root / ".runtime/stage/audit_coat.json"
        originals = {bundle: b"earlier bundle", outfit: b'{"old_outfit":true}', audit: b'{"old_run":true}'}
        for file, value in originals.items():
            file.write_bytes(value)
        replace = Path.replace

        def locked_metadata(source, target):
            if target == outfit:
                raise PermissionError("outfit is temporarily open")
            return replace(source, target)

        with patch.object(Path, "replace", locked_metadata), self.assertRaises(PermissionError):
            converter.convert_outfit(**self.args)
        self.assertEqual({p: p.read_bytes() for p in originals}, originals)
        self.assertEqual(list(self.output.glob(".pmx-publish-*")), [])

    def test_concurrent_conversion_refuses_without_disturbing_running_editor(self):
        def while_open():
            with self.assertRaisesRegex(RuntimeError, "conversion"):
                converter.convert_outfit(**self.args)
            self.assertTrue((self.folders[0] / "model.fbx").exists())
        self.editor_hook = while_open
        converter.convert_outfit(**self.args)
        self.assertEqual(len(self.folders), 1)

    def test_invalid_id_is_rejected_before_writing_or_calling_tools(self):
        for bad in ("", "wardrobe/coat", "coat?", "NUL"):
            with self.subTest(outfit_id=bad), self.assertRaises(ValueError):
                converter.convert_outfit(**{**self.args, "outfit_id": bad})
            self.assertFalse(self.output.exists())
            self.assertEqual(self.folders, [])


class ConvertPmxOutfitTests(unittest.TestCase):
    def test_zip_member_name_encoding_priority(self) -> None:
        # An unflagged filename may have two different valid interpretations.
        raw = "中.pmx".encode("utf-8")
        member = zipfile.ZipInfo(raw.decode("cp437"))
        self.assertEqual(decode_zip_name(member), "中.pmx")
        self.assertEqual(decode_zip_name(member, ("gbk", "shift_jis", "utf-8")), raw.decode("shift_jis"))

        for encoding, original in (("gbk", "粉色.pmx"), ("shift_jis", "ｱ.pmx")):
            member = zipfile.ZipInfo(original.encode(encoding).decode("cp437"))
            self.assertEqual(decode_zip_name(member), original)

        utf8_member = zipfile.ZipInfo("初音.pmx")
        utf8_member.flag_bits = 0x800
        self.assertEqual(decode_zip_name(utf8_member), "初音.pmx")

    def test_cli_uses_custom_series_and_accepts_an_explicit_series(self) -> None:
        command = ["convert_pmx_outfit.py", "--source", ".", "--pmx", "sample.pmx",
                   "--outfit-id", "sample", "--name", "Sample", "--out-dir", "outfits"]
        for options, expected in (([], "custom"), (["--series", "stage"], "stage")):
            with (
                self.subTest(series=expected), patch.object(sys, "argv", command + options),
                patch("convert_pmx_outfit.convert_outfit", return_value={}) as convert,
                redirect_stdout(StringIO()),
            ):
                convert_main()
                self.assertEqual(convert.call_args.kwargs["series"], expected)

    def test_role_classifier_distinguishes_visor_hat_bangs_and_cloth(self) -> None:
        self.assertEqual(
            classify_material_role("arm-hide", "tex/body noshadow.png", "add", 0.0, 220.0, True, False),
            "hidden",
        )
        self.assertEqual(
            classify_material_role("帽檐", "tex/UV1.png", "add", 1.0, 129.0, False, True),
            "visor",
        )
        self.assertEqual(
            classify_material_role("帽", "tex/UV1.png", "add", 1.0, 190.0, False, False),
            "cloth_accent",
        )
        self.assertEqual(
            classify_material_role("上衣", "tex/UV1.png", "add", 1.0, 250.0, False, False),
            "cloth_light",
        )
        self.assertEqual(
            classify_material_role("刘海", "tex/h2.png", "add", 1.0, 42.0, False, False),
            "hair_bangs",
        )
        self.assertEqual(
            classify_material_role("头 左侧", "tex/face.png", "add", 1.0, 215.0, False, False),
            "face",
        )
        self.assertEqual(
            classify_material_role("睫眉", "tex/other.png", "add", 1.0, 60.0, False, False),
            "brow_lash",
        )
        self.assertEqual(
            classify_material_role("鞋 金属", "tex/UV1.png", "multiply", 1.0, 180.0, False, False),
            "metal_gem",
        )

    def test_semantic_morph_map_fallback_for_missing_brow_pinch_and_corner_up(self) -> None:
        # Simulates an outfit missing 眉頭 and 口角上げ
        morphs = ["あ", "い", "う", "え", "お", "ん", "まばたき", "笑い", "なごみ", "にこり", "困る", "怒り", "上", "下", "口角下げ"]
        mmap = generate_morph_map(morphs)
        self.assertEqual(mmap["a"], [["あ", 1.0]])
        self.assertEqual(mmap["brow_pinch"], [["困る", 0.45]])
        self.assertEqual(mmap["corner_up"], [["にこり", 0.45]])

    def test_parse_layered_pmx_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pmx_path = stage_fixture("layered", Path(tmp))
            manifest = parse_pmx_and_build_manifest(pmx_path)

        self.assertEqual(len(manifest["materials"]), 61)
        by_name = {m["name"]: m for m in manifest["materials"]}
        self.assertTrue(by_name["arm-hide"]["is_hidden"])
        self.assertTrue(by_name["body--hide"]["is_hidden"])
        self.assertTrue(by_name["帽檐"]["is_semi_transparent"])
        self.assertEqual(by_name["帽檐"]["role"], "visor")
        self.assertFalse(by_name["帽"]["is_semi_transparent"])
        self.assertEqual(by_name["帽"]["role"], "cloth_accent")
        self.assertEqual(by_name["刘海"]["role"], "hair_bangs")
        self.assertEqual(by_name["睫眉"]["role"], "brow_lash")
        self.assertEqual(by_name["上衣"]["role"], "cloth_light")
        self.assertEqual(len(manifest["vertex_morphs"]), 64)
        self.assertEqual(len(manifest["morph_map"]), 24)
        for ch in ("star_eyes", "heart_eyes", "blush", "sweat", "dark_aura", "deadpan"):
            self.assertIn(ch, manifest["morph_map"])
        self.assertEqual(manifest["morph_map"]["eye_open"], [["びっくり", 1.0]])
        self.assertIn("Head", manifest["human_bones"])
        self.assertIn("Hips", manifest["human_bones"])

    def test_livestream_default_tuning_uses_eye_relative_single_key_and_idle_micro_expressions(self) -> None:
        self.assertNotIn("cam_pos", LIVESTREAM_DEFAULT_TUNING)
        self.assertIn("cam_eye_offset", LIVESTREAM_DEFAULT_TUNING)
        self.assertEqual(LIVESTREAM_DEFAULT_TUNING["fill_light_intensity"], 0.0)
        self.assertEqual(LIVESTREAM_DEFAULT_TUNING["rim_light_intensity"], 0.0)
        self.assertGreater(LIVESTREAM_DEFAULT_TUNING["idle_brow_up"], 0.0)
        self.assertGreaterEqual(LIVESTREAM_DEFAULT_TUNING["idle_smile"], 0.45)
        self.assertGreaterEqual(LIVESTREAM_DEFAULT_TUNING["shadow_strength"], 0.40)
        self.assertGreaterEqual(LIVESTREAM_DEFAULT_TUNING["idle_eye_open"], 0.35)
        self.assertGreater(LIVESTREAM_DEFAULT_TUNING["arm_outward"], 0.25)
        self.assertGreater(LIVESTREAM_DEFAULT_TUNING["hair_fluff"], 0.0)
        self.assertGreaterEqual(LIVESTREAM_DEFAULT_TUNING["diffusion_threshold"], 0.75)
        self.assertEqual(LIVESTREAM_DEFAULT_TUNING["silhouette_width"], 0.0)
        self.assertEqual(LIVESTREAM_DEFAULT_TUNING["silhouette_strength"], 0.0)
        self.assertEqual(len(LIVESTREAM_DEFAULT_TUNING["silhouette_tint"]), 3)
        self.assertEqual(LIVESTREAM_DEFAULT_TUNING["warm_tint"], [1.0, 1.0, 1.0])
        self.assertGreaterEqual(LIVESTREAM_DEFAULT_TUNING["ambient_sky"][2], LIVESTREAM_DEFAULT_TUNING["ambient_sky"][1])
        self.assertGreaterEqual(LIVESTREAM_DEFAULT_TUNING["ambient_sky"][1], LIVESTREAM_DEFAULT_TUNING["ambient_sky"][0])

    def test_soften_shiying_face_lifts_lower_eyelid_line_without_touching_scalp_hair(self) -> None:
        arr = np.full((100, 100, 4), [252, 207, 190, 255], dtype=np.uint8)
        # Right-half face ROI: y in [28..96], x in [54..100]
        arr[60, 75] = [99, 50, 52, 255]   # painted lower-eyelid dark crease (r-g = 49)
        arr[40, 80] = [42, 28, 32, 255]   # dark scalp hair (r-g = 14)
        out = np.array(soften_shiying_face(Image.fromarray(arr, mode="RGBA")))
        self.assertGreater(int(out[60, 75, 0]), 120)
        self.assertGreater(int(out[60, 75, 1]), 70)
        self.assertEqual(out[40, 80].tolist(), [42, 28, 32, 255])

    def test_soften_shiying_body_smooths_collarbone_crease_toward_skin_median(self) -> None:
        arr = np.full((100, 100, 4), [255, 228, 211, 255], dtype=np.uint8)
        # Upper-left chest/collarbone ROI: y in [2..32], x in [2..38]
        arr[15, 20] = [235, 195, 185, 255]
        out = np.array(soften_shiying_body(Image.fromarray(arr, mode="RGBA")))
        self.assertGreater(int(out[15, 20, 0]), 245)
        self.assertGreater(int(out[15, 20, 1]), 212)

    def test_soften_shiying_hair_compresses_glare_and_noise_while_preserving_swatch_and_alpha(self) -> None:
        arr = np.full((100, 100, 4), [42, 26, 28, 240], dtype=np.uint8)
        arr[40:55, 40:55] = [245, 210, 220, 240]  # bright root glare blob
        arr[20:30, 60:65] = [10, 180, 195, 240]   # cyan streak noise
        arr[95:, :8] = [220, 175, 190, 250]       # protected bottom-left swatch
        out = np.array(soften_shiying_hair(Image.fromarray(arr, mode="RGBA")))
        self.assertTrue(np.array_equal(out[:, :, 3], arr[:, :, 3]))
        self.assertTrue(np.array_equal(out[95:, :8], arr[95:, :8]))
        self.assertLess(int(out[48, 48, 0]), 110)
        self.assertLess(int(out[25, 62, 1]), int(out[25, 62, 0]) + 10)

    def test_skin_calibration_normalizes_face_body_offset(self) -> None:
        face_arr = np.full((32, 32, 4), [252, 207, 190, 255], dtype=np.uint8)
        body_arr = np.full((32, 32, 4), [255, 228, 211, 255], dtype=np.uint8)
        mats = [
            {"role": "face", "base_texture": "tex/face.png"},
            {"role": "skin", "base_texture": "tex/body noshadow.png"},
        ]
        cal = compute_skin_calibration(mats, {"tex/face.png": face_arr, "tex/body noshadow.png": body_arr})
        self.assertEqual(cal["face_med_rgb"], [252.0, 207.0, 190.0])
        self.assertEqual(cal["skin_med_rgb"], [255.0, 228.0, 211.0])
        self.assertGreaterEqual(cal["face_tint"][1], 0.98)
        self.assertLessEqual(cal["face_tint"][1], 1.06)
        self.assertLess(cal["skin_tint"][1], cal["face_tint"][1])
        for v in cal["face_tint"] + cal["skin_tint"]:
            self.assertGreaterEqual(v, 0.86)
            self.assertLessEqual(v, 1.12)

    def test_layer2_skips_unknown_md5_without_modifying_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            tex_dir = tdir / "tex"
            tex_dir.mkdir(parents=True, exist_ok=True)
            img = Image.new("RGBA", (32, 32), (240, 200, 190, 255))
            p = tex_dir / "custom_face.png"
            img.save(p)
            before = p.read_bytes()
            manifest = {"materials": [{"role": "face", "base_texture": "tex/custom_face.png"}]}
            report = apply_layer2_texture_prep(manifest, tdir)
            self.assertFalse(report["layer2_triggered"])
            self.assertEqual(report["applied"], [])
            self.assertEqual(len(report["skipped_unknown_md5"]), 1)
            self.assertEqual(p.read_bytes(), before)

    def test_layer2_softens_registered_textures_in_staging_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pmx_path = stage_fixture("layered", tmp_path)
            manifest = parse_pmx_and_build_manifest(pmx_path)
            staging = tmp_path / "staging"
            staging.mkdir(parents=True, exist_ok=True)
            copy_referenced_assets(manifest, pmx_path.parent, staging)

            face_orig = np.array(Image.open(pmx_path.parent / "tex/face.png").convert("RGBA"))
            source_bytes = (pmx_path.parent / "tex/face.png").read_bytes()
            with registered_texture_hashes(pmx_path.parent):
                report = apply_layer2_texture_prep(manifest, staging)
            self.assertEqual((pmx_path.parent / "tex/face.png").read_bytes(), source_bytes)
            self.assertTrue(report["layer2_triggered"])
            applied_tex = {item["texture"] for item in report["applied"]}
            self.assertEqual(applied_tex, {"tex/face.png", "tex/2.png", "tex/body noshadow.png", "tex/h2.png"})

            face_staged = np.array(Image.open(staging / "tex/face.png").convert("RGBA"))
            # Left-half emoji overlays must remain pixel-identical.
            left_end = int(0.50 * face_orig.shape[1])
            self.assertTrue(np.array_equal(face_orig[:, :left_end], face_staged[:, :left_end]))
            self.assertFalse(np.array_equal(face_orig[:, left_end:], face_staged[:, left_end:]))

    def test_manifest_persists_uv_luma_and_skin_calibration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pmx_path = stage_fixture("layered", Path(tmp))
            manifest = parse_pmx_and_build_manifest(pmx_path)
        by_name = {m["name"]: m for m in manifest["materials"]}
        self.assertIn("uv_luma", by_name["刘海"])
        self.assertLess(by_name["刘海"]["uv_luma"], 85.0)
        self.assertGreaterEqual(by_name["上衣"]["uv_luma"], 225.0)
        self.assertIn("skin_calibration", manifest)
        self.assertEqual(len(manifest["skin_calibration"]["face_tint"]), 3)

    def test_role_classifier_plan2_four_fixes(self) -> None:
        # 1. multiply with empty sphere_texture must NOT become metal_gem
        self.assertEqual(
            classify_material_role("外套", "tex/cloth.png", "multiply", 1.0, 140.0, False, False, sphere_texture="", uv_alpha_p50=1.0),
            "cloth_accent",
        )
        self.assertEqual(
            classify_material_role("饰品", "tex/cloth.png", "multiply", 1.0, 140.0, False, False, sphere_texture="spa/metal.spa", uv_alpha_p50=1.0),
            "metal_gem",
        )
        # 2. transparent eye overlay (uv_alpha_p50 < 0.15) must NOT become iris
        self.assertEqual(
            classify_material_role("眼-虹", "tex/other.png", "add", 1.0, 40.0, False, False, sphere_texture="spa/h.spa", uv_alpha_p50=0.0),
            "eye_highlight",
        )
        self.assertEqual(
            classify_material_role("眼1", "tex/other.png", "off", 1.0, 30.0, False, False, sphere_texture="", uv_alpha_p50=0.0),
            "face_overlay",
        )
        # 3. accessory keywords excluded from skin
        self.assertEqual(
            classify_material_role("腿饰", "tex/UV1.png", "off", 1.0, 160.0, False, False, sphere_texture="", uv_alpha_p50=1.0),
            "cloth_accent",
        )
        # 4. dark head scalp (uv_luma < 85.0) routed to hair instead of face
        self.assertEqual(
            classify_material_role("頭1", "tex/hair.png", "off", 1.0, 48.8, False, False, sphere_texture="", uv_alpha_p50=1.0),
            "hair",
        )
        self.assertEqual(
            classify_material_role("face+", "tex/face.png", "off", 1.0, 31.3, False, False, sphere_texture="", uv_alpha_p50=1.0),
            "hair",
        )
        # 5. dark scalp named 后脑 using non-face texture (e.g. tex/h1.png on shiying_v2 / seagull) routed to hair
        self.assertEqual(
            classify_material_role("后脑", "tex/h1.png", "off", 1.0, 19.28, False, False, sphere_texture="", uv_alpha_p50=1.0),
            "hair",
        )

    def test_semantic_morphs_and_adaptive_idle_smile(self) -> None:
        smile_morphs = ["あ", "い", "う", "え", "お", "ん", "まばたき", "笑い", "にっこり", "にこり", "星目", "照れ"]
        mmap = generate_morph_map(smile_morphs)
        self.assertEqual(mmap["corner_up"], [["にっこり", 0.55]])
        self.assertEqual(mmap["star_eyes"], [["星目", 1.0]])
        self.assertEqual(mmap["blush"], [["照れ", 1.0]])
        self.assertAlmostEqual(compute_idle_smile_for_morph_map(mmap), 0.38)
        chibi_morphs = ["あ", "う", "え", "お", "口横広げ", "にやり"]
        cm = generate_morph_map(chibi_morphs)
        self.assertEqual(cm["i"], [["口横広げ", 0.75]])
        self.assertAlmostEqual(compute_idle_smile_for_morph_map(cm), 0.38)
        self.assertAlmostEqual(compute_idle_smile_for_morph_map({"corner_up": [["口角上げ", 1.0]]}), 0.72)
        self.assertAlmostEqual(compute_idle_smile_for_morph_map({"corner_up": [["にこり", 0.45]]}), 0.0)
        self.assertAlmostEqual(compute_idle_smile_for_morph_map({}), 0.0)
        self.assertEqual(LIVESTREAM_DEFAULT_TUNING["physics_mode"], "full")
        self.assertEqual(LIVESTREAM_DEFAULT_TUNING["physics_stiffness"], 1.0)

    def test_skin_calibration_uses_uv_pixels_and_locks_shared_atlas(self) -> None:
        # Atlas mostly blue clothing with a small warm skin patch sampled by face/skin UVs
        atlas = np.full((64, 64, 4), [40, 80, 200, 255], dtype=np.uint8)
        atlas[0:16, 0:16] = [248, 206, 190, 255]
        face_px = np.tile(np.array([[248, 206, 190, 255]], dtype=np.uint8), (80, 1))
        skin_px = np.tile(np.array([[255, 224, 208, 255]], dtype=np.uint8), (80, 1))
        mats = [
            {"name": "face", "role": "face", "base_texture": "atlas.png"},
            {"name": "body", "role": "skin", "base_texture": "atlas.png"},
        ]
        cal = compute_skin_calibration(mats, {"atlas.png": atlas}, uv_samples={"face": face_px, "body": skin_px})
        self.assertEqual(cal["face_med_rgb"], [248.0, 206.0, 190.0])
        self.assertEqual(cal["skin_tint"], cal["face_tint"])  # shared atlas lock

    def test_skin_calibration_uv_falls_back_to_texture_when_below_64_samples(self) -> None:
        face_arr = np.full((32, 32, 4), [250, 210, 194, 255], dtype=np.uint8)
        body_arr = np.full((32, 32, 4), [255, 226, 210, 255], dtype=np.uint8)
        tiny_uv = np.tile(np.array([[230, 190, 175, 255]], dtype=np.uint8), (30, 1))
        mats = [
            {"name": "face", "role": "face", "base_texture": "tex/face.png"},
            {"name": "body", "role": "skin", "base_texture": "tex/body.png"},
        ]
        cal = compute_skin_calibration(
            mats,
            {"tex/face.png": face_arr, "tex/body.png": body_arr},
            uv_samples={"face": tiny_uv, "body": tiny_uv},
        )
        self.assertEqual(cal["face_med_rgb"], [250.0, 210.0, 194.0])
        self.assertEqual(cal["skin_med_rgb"], [255.0, 226.0, 210.0])

    def test_extract_spring_chains_groups_and_filters_noise(self) -> None:
        bones = [
            {"name": "腰", "parent": -1, "pos": [0.0, 10.0, 0.0]},
            {"name": "頭", "parent": 0, "pos": [0.0, 16.0, 0.0]},
            {"name": "左髪1", "parent": 1, "pos": [-1.0, 15.0, 0.0]},
            {"name": "左髪2", "parent": 2, "pos": [-1.0, 13.0, 0.0]},
            {"name": "スカート前1", "parent": 0, "pos": [0.0, 9.0, -1.0]},
            {"name": "スカート前2", "parent": 4, "pos": [0.0, 6.0, -1.2]},
            {"name": "靴ノイズ", "parent": 0, "pos": [0.0, 0.5, 0.0]},  # single tiny node < 0.025m
            {"name": "スカート_0_2", "parent": 1, "pos": [0.5, 16.1, 0.0]},
            {"name": "スカート_1_2", "parent": 7, "pos": [0.6, 14.0, 0.0]},
        ]
        rbs = [
            {"bone": 2, "mode": 1}, {"bone": 3, "mode": 1},
            {"bone": 4, "mode": 1}, {"bone": 5, "mode": 1},
            {"bone": 6, "mode": 1}, {"bone": 7, "mode": 1}, {"bone": 8, "mode": 1},
        ]
        chains = extract_spring_chains(bones, rbs, {"Hips": "腰", "Head": "頭"})
        self.assertCountEqual([c["root_bone"] for c in chains["hair"]], ["左髪1", "スカート_0_2"])
        self.assertEqual([c["root_bone"] for c in chains["skirt"]], ["スカート前1"])
        strand = next(c for c in chains["hair"] if c["root_bone"] == "左髪1")
        self.assertEqual(strand["chain_length"], 2)
        self.assertEqual(strand["ancestor"], "Head")
        self.assertAlmostEqual(strand["span_m"], 0.16, places=4)
        all_roots = [c["root_bone"] for grp in chains.values() for c in grp]
        self.assertNotIn("靴ノイズ", all_roots)

    def test_extract_spring_chains_routes_spine_q_prefix_to_skirt(self) -> None:
        bones = [
            {"name": "腰", "parent": -1, "pos": [0.0, 10.0, 0.0]},
            {"name": "上半身", "parent": 0, "pos": [0.0, 11.0, 0.0]},
            {"name": "q_0_0", "parent": 1, "pos": [0.0, 10.5, -1.0]},
            {"name": "q_1_0", "parent": 2, "pos": [0.0, 7.5, -1.2]},
        ]
        rbs = [{"bone": 2, "mode": 1}, {"bone": 3, "mode": 1}]
        chains = extract_spring_chains(bones, rbs, {"Hips": "腰", "Spine": "上半身"})
        self.assertEqual([c["root_bone"] for c in chains["skirt"]], ["q_0_0"])
        self.assertEqual(chains["ribbon"], [])

    def test_build_outfit_json_sets_physics_defaults_and_adaptive_idle_smile(self) -> None:
        chibi_manifest = {"morph_map": generate_morph_map(["あ", "う", "え", "お", "口横広げ", "にやり"])}
        out_chibi = build_outfit_json(
            outfit_id="demo_chibi",
            display_name="Q 版示例",
            series="chibi",
            body_type="chibi",
            default_stance="seated",
            arm_scale=0.55,
            manifest=chibi_manifest,
        )
        self.assertEqual(out_chibi["tuning"]["physics_mode"], "full")
        self.assertEqual(out_chibi["tuning"]["physics_stiffness"], 1.0)
        self.assertAlmostEqual(out_chibi["tuning"]["idle_smile"], 0.38)
        self.assertEqual(out_chibi["tuning"]["camera_preset"], "stream_bust")

        standard_manifest = {"morph_map": generate_morph_map(["あ", "口角上げ"])}
        out_standard = build_outfit_json(
            outfit_id="demo_standard",
            display_name="常规示例",
            series="custom",
            body_type="standard",
            default_stance="seated",
            arm_scale=1.0,
            manifest=standard_manifest,
        )
        self.assertAlmostEqual(out_standard["tuning"]["idle_smile"], 0.72)

    def test_layered_pmx_spring_chains_and_dark_scalp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pmx_path = stage_fixture("layered", Path(tmp))
            manifest = parse_pmx_and_build_manifest(pmx_path)
        by_name = {m["name"]: m for m in manifest["materials"]}
        self.assertEqual(by_name["后脑"]["role"], "hair")
        sc = manifest["spring_chains"]
        self.assertEqual(set(sc.keys()), {"hair", "ribbon", "sleeve", "skirt"})
        total_roots = sum(len(v) for v in sc.values())
        self.assertGreaterEqual(total_roots, 30)
        self.assertGreater(len(sc["hair"]), 0)
        self.assertGreater(len(sc["skirt"]) + len(sc["ribbon"]), 0)

    def test_accessory_pmx_roles_and_spring_chains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pmx_path = stage_fixture("accessories", Path(tmp))
            manifest = parse_pmx_and_build_manifest(pmx_path)
        by_name = {m["name"]: m for m in manifest["materials"]}
        self.assertNotEqual(by_name["眼1"]["role"], "iris")
        self.assertNotEqual(by_name["腿饰"]["role"], "skin")
        self.assertEqual(by_name["頭1"]["role"], "hair")
        sc = manifest["spring_chains"]
        self.assertGreater(len(sc["hair"]), 0)
        self.assertGreater(len(sc["sleeve"]), 0)
        self.assertGreater(len(sc["skirt"]), 0)

    def test_cloth_pmx_zero_cloth_metal_gem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pmx_path = stage_fixture("cloth", Path(tmp))
            manifest = parse_pmx_and_build_manifest(pmx_path)
        by_name = {m["name"]: m for m in manifest["materials"]}
        cloth_names = [
            "袜", "鞋", "髪饰", "衣裙-脖饰", "衣裙-上", "衣裙-下", "衣裙-下结", "衣裙-下带",
            "上衣-袖", "上衣-上", "上衣-上领", "上衣-下", "上衣-下领", "上衣-下带", "上衣-下边",
        ]
        for cname in cloth_names:
            self.assertNotEqual(by_name[cname]["role"], "metal_gem", msg=f"{cname} misclassified as metal_gem")
        self.assertEqual(by_name["頭"]["role"], "hair")
        self.assertGreater(sum(len(v) for v in manifest["spring_chains"].values()), 20)

    def test_map_humanoid_bones_skips_non_descendant_toes_for_dbone_legs(self) -> None:
        bones = [
            {"name": "下半身", "parent": -1, "pos": [0.0, 1.0, 0.0]},
            {"name": "左足", "parent": 0, "pos": [0.1, 0.9, 0.0]},
            {"name": "左ひざ", "parent": 1, "pos": [0.1, 0.5, 0.0]},
            {"name": "左足首", "parent": 2, "pos": [0.1, 0.1, 0.0]},
            {"name": "左つま先", "parent": 3, "pos": [0.1, 0.0, -0.1]},
            {"name": "左足D", "parent": 0, "pos": [0.1, 0.9, 0.0]},
            {"name": "左ひざD", "parent": 5, "pos": [0.1, 0.5, 0.0]},
            {"name": "左足首D", "parent": 6, "pos": [0.1, 0.1, 0.0]},
        ]
        mapping = map_humanoid_bones([b["name"] for b in bones], bones=bones)
        self.assertEqual(mapping["LeftUpperLeg"], "左足D")
        self.assertEqual(mapping["LeftLowerLeg"], "左ひざD")
        self.assertEqual(mapping["LeftFoot"], "左足首D")
        self.assertNotIn("LeftToes", mapping)

    def test_shared_atlas_pmx_skin_morphs_and_feet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pmx_path = stage_fixture("shared_atlas", Path(tmp))
            manifest = parse_pmx_and_build_manifest(pmx_path)
        cal = manifest["skin_calibration"]
        self.assertEqual(cal["skin_tint"], cal["face_tint"])
        self.assertEqual(manifest["morph_map"]["i"], [["口横広げ", 0.75]])
        self.assertEqual(manifest["morph_map"]["corner_up"], [["にっこり", 0.55]])
        self.assertAlmostEqual(compute_idle_smile_for_morph_map(manifest["morph_map"]), 0.38)
        self.assertGreater(sum(len(v) for v in manifest["spring_chains"].values()), 20)
        self.assertEqual(manifest["human_bones"]["LeftFoot"], "左足首D")
        self.assertNotIn("LeftToes", manifest["human_bones"])
        self.assertEqual(manifest["human_bones"]["RightFoot"], "右足首D")
        self.assertNotIn("RightToes", manifest["human_bones"])


if __name__ == "__main__":
    unittest.main()
