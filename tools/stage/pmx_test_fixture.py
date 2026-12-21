"""Small textured PMX 2.0 fixtures built from geometry, bones and pixels in this file."""
from __future__ import annotations

import hashlib
import json
import os
import struct
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

import livestream_tex_prep
from convert_pmx_outfit import stage_source_pmx


def _text(value: str) -> bytes:
    data = value.encode("utf-8")
    return struct.pack("<i", len(data)) + data


def _write_model(directory: Path, variant: str) -> None:
    textures = {
        "tex/face.png": (250, 207, 191, 255),
        "tex/2.png": (70, 122, 145, 255),
        "tex/body noshadow.png": (254, 227, 211, 255),
        "tex/h2.png": (43, 30, 33, 255),
        "tex/cloth.png": (172, 140, 122, 255),
        "tex/white.png": (246, 245, 241, 255),
        "tex/overlay.png": (32, 50, 75, 0),
        "tex/atlas.png": (248, 206, 190, 255),
    }
    (directory / "tex").mkdir(parents=True)
    for name, color in textures.items():
        image = Image.new("RGBA", (64, 64), color)
        if name == "tex/face.png":
            ImageDraw.Draw(image).line((42, 38, 52, 38), fill=(99, 50, 52, 255), width=2)
        image.save(directory / name)

    # Each material references one triangle. Texture, alpha and sphere mode are independent inputs.
    face = "atlas" if variant == "shared_atlas" else "face"
    body = "atlas" if variant == "shared_atlas" else "body noshadow"
    mats = [
        ("arm-hide", body, 0.0), ("body--hide", body, 0.0), ("帽檐", "cloth", 0.55),
        ("帽", "cloth", 1.0), ("刘海", "h2", 1.0), ("睫眉", "h2", 1.0), ("上衣", "white", 1.0),
        ("后脑", "h2", 1.0), ("頭1", "h2", 1.0), ("頭", "h2", 1.0), ("眼1", "overlay", 1.0),
        ("腿饰", "cloth", 1.0), ("眼", "2", 1.0), ("脸", face, 1.0), ("body", body, 1.0),
    ]
    cloth = ("袜", "鞋", "髪饰", "衣裙-脖饰", "衣裙-上", "衣裙-下", "衣裙-下结", "衣裙-下带",
             "上衣-袖", "上衣-上", "上衣-上领", "上衣-下", "上衣-下领", "上衣-下带", "上衣-下边")
    mats.extend((name, "cloth", 1.0) for name in cloth)
    mats.extend((f"panel_{n}", "white", 1.0) for n in range(61 - len(mats)))

    model = bytearray(b"PMX " + struct.pack("<f9B", 2.0, 8, 1, 0, 4, 4, 4, 4, 4, 4))
    model.extend(_text(variant) + _text(variant) + _text("") + _text(""))
    model.extend(struct.pack("<i", 3))
    for x, y, u, v in ((0, 0, .1, .1), (1, 0, .8, .1), (0, 1, .1, .8)):
        # Position, normal, UV, BDEF1 weight with bone index, edge scale.
        model.extend(struct.pack("<8fBif", x, y, 0, 0, 0, 1, u, v, 0, 0, 1))
    model.extend(struct.pack("<i", 3 * len(mats)) + struct.pack("<3I", 0, 1, 2) * len(mats))
    model.extend(struct.pack("<i", len(textures)))
    for name in textures:
        model.extend(_text(name))

    texture_names = list(textures)
    model.extend(struct.pack("<i", len(mats)))
    for name, texture, alpha in mats:
        model.extend(_text(name) + _text(""))
        model.extend(struct.pack("<11fB", 1, 1, 1, alpha, 0, 0, 0, 0, 0, 0, 0, 0))
        index = texture_names.index(f"tex/{texture}.png")
        # Edge RGBA and size, texture and empty sphere indices, multiply, shared toon.
        model.extend(struct.pack("<5fii3B", 0, 0, 0, 0, 0, index, -1, 1, 1, 0))
        model.extend(_text("") + struct.pack("<i", 3))

    bones = [("腰", -1, 10), ("上半身", 0, 12), ("頭", 1, 16), ("左腕", 1, 14)]
    for side in ("左", "右"):
        for suffix in ("", "D"):
            parent = 0
            for name, height in (("足", 9), ("ひざ", 5), ("足首", 1)):
                bones.append((side + name + suffix, parent, height))
                parent = len(bones) - 1
            if not suffix:
                bones.append((side + "つま先", parent, 0))
    dynamics = []
    for label, parent in (("髪", 2), ("袖", 3), ("スカート", 0), ("リボン", 1)):
        for i in range(8):
            first = len(bones)
            bones.extend([(f"{label}_{i}_root", parent, 10), (f"{label}_{i}_tip", first, 7)])
            dynamics.extend([first, first + 1])
    arm_start = len(bones)
    if variant == "arm_helpers":
        bones.extend([
            ("左肩P", 1, 14), ("左肩C", arm_start, 14), ("左腕W", 1, 14),
            ("左腕W先", arm_start + 2, 12), ("左腕WＩＫ", 3, 12),
            ("左手捩", 3, 11), ("左手捩2", 3, 11),
        ])
    model.extend(struct.pack("<i", len(bones)))
    for i, (name, parent, height) in enumerate(bones):
        flags, extra = {
            "左肩C": (0x0100, struct.pack("<if", arm_start, -1)),
            "左腕WＩＫ": (0x0020, struct.pack("<iifiiB", arm_start + 3, 2, 1.0, 1, arm_start + 2, 0)),
            "左手捩": (0x0C00, struct.pack("<9f", 0, -1, 0, 0, -1, 0, 0, 0, 1)),
            "左手捩2": (0x0100, struct.pack("<if", arm_start + 5, .5)),
        }.get(name, (0, b"")) if i >= arm_start else (0, b"")
        model.extend(_text(name) + _text("") + struct.pack("<3fiiH3f", 0, height, 0, parent, 0, flags, 0, 1, 0))
        model.extend(extra)

    names = ["あ", "い", "う", "え", "お", "まばたき", "笑い", "なごみ", "上", "下", "にこり", "困る",
             "怒り", "眉頭", "口角上げ", "口角下げ", "ん", "びっくり", "星目", "はぁと", "照れ", "汗", "黒化", "じと目"]
    if variant == "shared_atlas":
        names[names.index("い")] = "口横広げ"
        names[names.index("口角上げ")] = "にっこり"
    names.extend(f"shape_{i}" for i in range(64 - len(names)))
    model.extend(struct.pack("<i", len(names)))
    for name in names:
        model.extend(_text(name) + _text("") + struct.pack("<BBii3f", 3, 1, 1, 0, 0, .01, 0))
    model.extend(struct.pack("<ii", 0, len(dynamics)))  # No display frames.
    for bone in dynamics:
        model.extend(_text(bones[bone][0]) + _text(""))
        model.extend(struct.pack("<iBHB14fB", bone, 0, 0, 0, *([1.0] * 14), 1))
    model.extend(struct.pack("<i", 0))  # No physics joints.
    (directory / "model.pmx").write_bytes(model)


def stage_fixture(variant: str, work: Path) -> Path:
    """YTAVERN_PMX_TEST_FIXTURES optionally names a JSON file with source and pmx per variant."""
    catalog = os.environ.get("YTAVERN_PMX_TEST_FIXTURES")
    if catalog:
        path = Path(catalog)
        entry = json.loads(path.read_text(encoding="utf-8-sig"))[variant]
        return stage_source_pmx(path.parent / entry["source"], entry["pmx"], work)
    model_dir = work / "fixture" / "モデル"
    _write_model(model_dir, variant)
    if variant == "accessories":
        return stage_source_pmx(model_dir.parent, "model.pmx", work)
    archive = work / "fixture.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for file in sorted(model_dir.rglob("*")):
            if file.is_file():
                bundle.write(file, file.relative_to(model_dir.parent).as_posix())
    return stage_source_pmx(archive, "model.pmx", work)


@contextmanager
def registered_texture_hashes(source: Path):
    """Register independently calculated fixture hashes for the staged-pixel integration test."""
    with ExitStack() as scope:
        if not os.environ.get("YTAVERN_PMX_TEST_FIXTURES"):
            for role, file in (("FACE", "face"), ("IRIS", "2"), ("BODY", "body noshadow"), ("HAIR", "h2")):
                prefix = hashlib.md5((source / "tex" / (file + ".png")).read_bytes()).hexdigest()[:8]
                scope.enter_context(patch.object(livestream_tex_prep, f"SHIYING_{role}_MD5_PREFIXES", {prefix}))
        yield
