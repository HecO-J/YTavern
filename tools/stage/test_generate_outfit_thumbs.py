# -*- coding: utf-8 -*-
"""Unit tests for head-and-shoulders 256x256 transparent thumbnail cropping."""

from __future__ import annotations

import sys
import ast
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

STAGE_DIR = Path(__file__).resolve().parent
if str(STAGE_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE_DIR))

from generate_outfit_thumbs import crop_head_shoulders_thumb


class TestCropHeadShouldersThumb(unittest.TestCase):
    def test_discovery_uses_the_selected_directory(self) -> None:
        from generate_outfit_thumbs import discover_outfit_ids
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("plain", "costume", "no_manifest"):
                (root / name).mkdir()
            for name in ("plain", "costume"):
                (root / name / "outfit.json").write_text("{}", encoding="utf-8")
            self.assertEqual(discover_outfit_ids(root), ["costume", "plain"])

    def test_capture_has_no_private_catalog_dependency(self) -> None:
        tree = ast.parse((STAGE_DIR / "generate_outfit_thumbs.py").read_text(encoding="utf-8-sig"))
        imports = {part.module for part in ast.walk(tree) if isinstance(part, ast.ImportFrom)}
        self.assertFalse(imports & {"batch_convert_outfits", "verify_plan15_visual"})

    def test_output_is_exact_256x256_rgba(self) -> None:
        img = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rectangle([500, 100, 780, 660], fill=(240, 180, 190, 255))

        thumb = crop_head_shoulders_thumb(img)
        self.assertEqual(thumb.size, (256, 256))
        self.assertEqual(thumb.mode, "RGBA")

    def test_centering_and_8pct_headroom(self) -> None:
        img = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Off-center subject: x in [700, 900) (cx=800, w=200), y in [80, 680) (h=600).
        # side = max(200*1.18=236, 600*0.62=372) = 372, top = 80 - 372*0.08 = 50.24
        draw.rectangle([700, 80, 899, 679], fill=(220, 130, 150, 255))

        thumb = crop_head_shoulders_thumb(img)
        bbox = thumb.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
        self.assertIsNotNone(bbox)
        tx0, ty0, tx1, _ = bbox  # type: ignore[misc]

        # Headroom ~ 8% of 256 = 20.5px
        self.assertGreaterEqual(ty0, 17)
        self.assertLessEqual(ty0, 24)
        # Horizontally centered around 128
        tcx = (tx0 + tx1) / 2.0
        self.assertAlmostEqual(tcx, 128.0, delta=3.0)

    def test_out_of_bounds_top_and_side_transparent_padding(self) -> None:
        img = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Subject touches top edge (y0=0) and left edge (x0=10).
        draw.rectangle([10, 0, 309, 599], fill=(180, 200, 240, 255))

        thumb = crop_head_shoulders_thumb(img)
        self.assertEqual(thumb.size, (256, 256))
        # Top padding rows must remain completely transparent (0, 0, 0, 0).
        for y in range(0, 15):
            for x in range(0, 256, 16):
                self.assertEqual(thumb.getpixel((x, y)), (0, 0, 0, 0))
        # Left out-of-bounds strip must also remain transparent.
        for y in range(25, 256, 16):
            self.assertEqual(thumb.getpixel((0, y)), (0, 0, 0, 0))

        bbox = thumb.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
        self.assertIsNotNone(bbox)
        _, ty0, _, _ = bbox  # type: ignore[misc]
        self.assertGreaterEqual(ty0, 17)
        self.assertLessEqual(ty0, 24)

    def test_tall_subject_and_max_clamp_to_min_dim(self) -> None:
        img = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Huge subject spanning full height 720 and width 700 -> side clamps to min(1280, 720) = 720.
        draw.rectangle([290, 0, 989, 719], fill=(100, 180, 220, 255))

        thumb = crop_head_shoulders_thumb(img)
        bbox = thumb.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
        self.assertIsNotNone(bbox)
        tx0, ty0, tx1, _ = bbox  # type: ignore[misc]
        # Width 700 inside side 720 => spans ~ 248px centered at 128
        self.assertGreaterEqual(tx1 - tx0, 240)
        self.assertLessEqual(tx1 - tx0, 256)
        self.assertGreaterEqual(ty0, 17)
        self.assertLessEqual(ty0, 24)

    def test_wide_chibi_subject_uses_width_ratio(self) -> None:
        img = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Wide chibi head: width=400, height=380 -> 400*1.18=472 > 380*0.62=235.6.
        draw.rectangle([440, 100, 839, 479], fill=(255, 200, 120, 255))

        thumb = crop_head_shoulders_thumb(img)
        bbox = thumb.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
        self.assertIsNotNone(bbox)
        tx0, ty0, tx1, _ = bbox  # type: ignore[misc]
        # Expected width ~ 256 / 1.18 = 216.9px, leaving clean margin on both left and right.
        self.assertGreater(tx0, 14)
        self.assertLess(tx1, 242)
        self.assertAlmostEqual(tx1 - tx0, 256.0 / 1.18, delta=4.0)
        self.assertGreaterEqual(ty0, 17)
        self.assertLessEqual(ty0, 24)

    def test_small_subject_clamps_to_min_240(self) -> None:
        img = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Small 80x100 subject -> raw_side = max(94.4, 62) = 94.4 -> clamped to 240.
        draw.rectangle([600, 200, 679, 299], fill=(200, 100, 160, 255))

        thumb = crop_head_shoulders_thumb(img)
        bbox = thumb.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
        self.assertIsNotNone(bbox)
        tx0, _, tx1, _ = bbox  # type: ignore[misc]
        # 80 / 240 * 256 = 85.3px wide
        self.assertAlmostEqual(tx1 - tx0, 85.3, delta=4.0)

    def test_blank_and_low_alpha_only_return_blank_rgba(self) -> None:
        blank = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        out1 = crop_head_shoulders_thumb(blank)
        self.assertEqual(out1.size, (256, 256))
        self.assertEqual(out1.mode, "RGBA")
        self.assertIsNone(out1.getbbox())

        faint = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        ImageDraw.Draw(faint).rectangle([100, 100, 300, 300], fill=(255, 255, 255, 16))
        out2 = crop_head_shoulders_thumb(faint)
        self.assertEqual(out2.size, (256, 256))
        self.assertIsNone(out2.getbbox())

    def test_low_alpha_fringe_ignored_for_bbox(self) -> None:
        img = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Faint alpha=12 noise far to the left should not shift centering away from main body.
        draw.rectangle([20, 20, 60, 60], fill=(255, 255, 255, 12))
        draw.rectangle([700, 100, 900, 650], fill=(230, 170, 180, 255))

        thumb = crop_head_shoulders_thumb(img)
        bbox = thumb.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
        self.assertIsNotNone(bbox)
        tx0, ty0, tx1, _ = bbox  # type: ignore[misc]
        self.assertAlmostEqual((tx0 + tx1) / 2.0, 128.0, delta=3.0)
        self.assertGreaterEqual(ty0, 17)
        self.assertLessEqual(ty0, 24)


if __name__ == "__main__":
    unittest.main()
