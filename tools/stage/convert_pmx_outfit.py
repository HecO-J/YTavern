# -*- coding: utf-8 -*-
"""Reusable PMX -> .yousapack (lilToon 1.10.3 LZ4 AssetBundle) converter for YousaStage."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
from PIL import Image

STAGE_DIR = Path(__file__).resolve().parent
if str(STAGE_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE_DIR))
from livestream_tex_prep import apply_layer2_texture_prep, compute_skin_calibration
from pmx_archive import decode_zip_name

ROOT = STAGE_DIR.parents[1]
UNITY_PROJECT = ROOT / "stage" / "unity_player"
BLENDER_EXE = ROOT / ".runtime" / "stage" / "blender-4.5.16-windows-x64" / "blender.exe"
MMD_SOURCE = ROOT / ".runtime" / "stage" / "blender_mmd_tools-4.5.14"
ADDON_LIBS = ROOT / ".runtime" / "stage" / "addon-libs"
BLENDER_SCRIPT = Path(__file__).resolve().with_name("blender_pmx_to_fbx.py")

SEMANTIC_MORPH_PRIORITIES: dict[str, list[list[tuple[str, float]]]] = {
    "a": [[("あ", 1.0)], [("あ1", 1.0)]],
    "i": [[("い", 1.0)], [("口横広げ", 0.75)], [("え", 0.45)]],
    "u": [[("う", 1.0)]],
    "e": [[("え", 1.0)]],
    "o": [[("お", 1.0)]],
    "blink": [[("まばたき", 1.0)], [("ウィンク", 1.0), ("ウィンク右", 1.0)]],
    "joy_eyes": [[("笑い", 1.0)], [("にこり", 0.9)]],
    "nagomi": [[("なごみ", 1.0)], [("笑い", 0.7)]],
    "brow_up": [[("上", 1.0)], [("真面目", 0.5)]],
    "brow_down": [[("下", 1.0)], [("怒り", 0.5)]],
    "nikori": [[("にこり", 1.0)], [("笑い", 0.5)]],
    "komaru": [[("困る", 1.0)], [("真面目", 0.5)]],
    "angry": [[("怒り", 1.0)], [("怒", 0.8)]],
    "brow_pinch": [[("眉頭", 1.0)], [("困る", 0.45)]],
    "corner_up": [[("口角上げ", 1.0)], [("にっこり", 0.55)], [("にやり", 0.45)], [("にこり", 0.45)]],
    "corner_down": [[("口角下げ", 1.0)], [("困る", 0.5)]],
    "mouth_closed": [[("ん", 1.0)]],
    "eye_open": [[("びっくり", 1.0)], [("見開き", 1.0)]],
    "star_eyes": [[("星目", 1.0)], [("★", 1.0)]],
    "heart_eyes": [[("はぁと", 1.0)], [("爱心", 1.0)], [("♥", 1.0)]],
    "blush": [[("照れ", 1.0)], [("赤面", 1.0)]],
    "sweat": [[("汗", 1.0)]],
    "dark_aura": [[("黑化", 1.0)], [("黒化", 1.0)], [("青ざめ", 1.0)]],
    "deadpan": [[("じと目", 1.0)], [("ジト目", 1.0)]],
}

HUMANOID_BONE_CANDIDATES: dict[str, list[str]] = {
    "Hips": ["腰", "センター"],
    "Spine": ["上半身"],
    "Chest": ["上半身2"],
    "Neck": ["首"],
    "Head": ["頭"],
    "LeftEye": ["左目"],
    "RightEye": ["右目"],
    "LeftShoulder": ["左肩"],
    "LeftUpperArm": ["左腕"],
    "LeftLowerArm": ["左ひじ"],
    "LeftHand": ["左手首"],
    "LeftUpperLeg": ["左足D", "左足"],
    "LeftLowerLeg": ["左ひざD", "左ひざ"],
    "LeftFoot": ["左足首D", "左足首"],
    "LeftToes": ["左足先EX", "左つま先"],
    "RightShoulder": ["右肩"],
    "RightUpperArm": ["右腕"],
    "RightLowerArm": ["右ひじ"],
    "RightHand": ["右手首"],
    "RightUpperLeg": ["右足D", "右足"],
    "RightLowerLeg": ["右ひざD", "右ひざ"],
    "RightFoot": ["右足首D", "右足首"],
    "RightToes": ["右足先EX", "右つま先"],
    "LeftThumbProximal": ["左親指０"],
    "LeftThumbIntermediate": ["左親指１"],
    "LeftThumbDistal": ["左親指２"],
    "LeftIndexProximal": ["左人指１"],
    "LeftIndexIntermediate": ["左人指２"],
    "LeftIndexDistal": ["左人指３"],
    "LeftMiddleProximal": ["左中指１"],
    "LeftMiddleIntermediate": ["左中指２"],
    "LeftMiddleDistal": ["左中指３"],
    "LeftRingProximal": ["左薬指１"],
    "LeftRingIntermediate": ["左薬指２"],
    "LeftRingDistal": ["左薬指３"],
    "LeftLittleProximal": ["左小指１"],
    "LeftLittleIntermediate": ["左小指２"],
    "LeftLittleDistal": ["左小指３"],
    "RightThumbProximal": ["右親指０"],
    "RightThumbIntermediate": ["右親指１"],
    "RightThumbDistal": ["右親指２"],
    "RightIndexProximal": ["右人指１"],
    "RightIndexIntermediate": ["右人指２"],
    "RightIndexDistal": ["右人指３"],
    "RightMiddleProximal": ["右中指１"],
    "RightMiddleIntermediate": ["右中指２"],
    "RightMiddleDistal": ["右中指３"],
    "RightRingProximal": ["右薬指１"],
    "RightRingIntermediate": ["右薬指２"],
    "RightRingDistal": ["右薬指３"],
    "RightLittleProximal": ["右小指１"],
    "RightLittleIntermediate": ["右小指２"],
    "RightLittleDistal": ["右小指３"],
}

LIVESTREAM_DEFAULT_TUNING: dict[str, Any] = {
    "camera_preset": "stream_bust",
    "cam_eye_offset": [0.0, -0.052, 1.045],
    "offset_x_pct": 22.0,
    "offset_y_pct": 0.0,
    "zoom_scale": 1.0,
    "fov": 28.0,
    "cam_rot": [0.0, 180.0, 0.0],
    "head_pitch_bias": -0.6,
    "motion_scale": 0.68,
    "arm_outward": 0.34,
    "hair_fluff": 1.0,
    "key_light_intensity": 0.80,
    "key_light_color": [1.0, 0.992, 0.995],
    "key_light_rot": [10.0, 224.0, 0.0],
    "shadow_strength": 0.58,
    "fill_light_intensity": 0.0,
    "fill_light_color": [1.0, 0.915, 0.910],
    "fill_light_rot": [6.0, 172.0, 0.0],
    "rim_light_intensity": 0.0,
    "rim_light_color": [1.0, 0.95, 0.99],
    "rim_light_rot": [-15.0, 35.0, 0.0],
    "ambient_sky": [0.82, 0.85, 0.93],
    "ambient_equator": [0.80, 0.82, 0.88],
    "ambient_ground": [0.75, 0.76, 0.80],
    "ambient_intensity": 0.72,
    "warm_tint": [1.0, 1.0, 1.0],
    "brightness": 0.95,
    "bloom_intensity": 0.09,
    "bloom_threshold": 0.84,
    "bloom_knee": 0.26,
    "diffusion_intensity": 0.05,
    "diffusion_threshold": 0.80,
    "diffusion_knee": 0.30,
    "tone_shoulder": 0.40,
    "silhouette_width": 0.0,
    "silhouette_strength": 0.0,
    "silhouette_tint": [0.54, 0.43, 0.56],
    "idle_smile": 0.72,
    "idle_brow_up": 0.24,
    "idle_eye_open": 0.45,
    "physics_mode": "full",
    "physics_stiffness": 1.0,
}


SKIN_EXCLUDED_KEYWORDS = (
    "饰", "飾", "带", "帯", "环", "環", "袜", "襪", "鞋", "靴", "套", "结", "結", "扣", "链", "鏈", "链子"
)


def classify_material_role(
    name: str,
    base_tex: str,
    sphere_mode: str,
    diffuse_a: float,
    uv_luma: float,
    is_hidden: bool,
    is_semi_transparent: bool,
    sphere_texture: str = "",
    uv_alpha_p50: float = 1.0,
) -> str:
    """Classify a PMX material into a general livestream shading preset without per-UV hacks."""
    low = name.lower().strip()
    tex_low = base_tex.lower().replace("\\", "/")

    if is_hidden or low.endswith(("-hide", "--hide", "-隐", "隠")) or "hide" in low:
        return "hidden"

    if any(k in name for k in ("附加表情", "眼表情", "表情材质", "泪", "涙", "汗", "黑线", "脸黑", "青ざめ")):
        return "face_overlay"

    if "高光" in name:
        return "eye_highlight"

    if "睫" in name or "眉" in name:
        return "brow_lash"

    if "眼白" in name or "白目" in name:
        return "sclera"

    if (
        low in ("眼", "眼睛", "瞳", "眼-虹", "虹膜")
        or (name.startswith(("眼", "瞳")) and not any(k in name for k in ("眼白", "眼高光", "眼表情")))
    ):
        if uv_alpha_p50 < 0.15:
            if any(k in name for k in ("高光", "虹")) or sphere_mode == "add":
                return "eye_highlight"
            return "face_overlay"
        return "iris"

    if any(k in name for k in ("舌", "牙", "歯", "口腔", "口内")):
        return "mouth"

    is_hair_name = any(k in name for k in ("发", "髪", "呆毛", "辫", "髪辫", "耳髪"))
    is_accessory_name = any(k in name for k in ("发夹", "髪饰", "发饰", "帽子", "头饰", "头花", "虎头"))
    if (
        any(k in name for k in ("头", "頭", "脸", "顔", "face", "后脑", "後脳"))
        and not is_hair_name
        and not is_accessory_name
    ) or ("face" in tex_low or "头无阴影" in tex_low):
        if low in ("后脑", "後脳", "头", "頭", "头 左侧", "头 右侧", "脸", "脸1", "face", "face+", "頭1", "頭2", "頭2+"):
            return "hair" if uv_luma < 85.0 else "face"
        if "后脑" not in low and not is_hair_name:
            return "hair" if uv_luma < 85.0 else "face"

    if not any(k in name for k in SKIN_EXCLUDED_KEYWORDS) and (
        any(low.startswith(p) for p in ("body", "arm", "体", "臂", "指", "腿", "脚", "nail", "指甲", "脚背"))
        or ("body" in tex_low and "briefs" not in low)
    ):
        return "skin"

    if any(k in name for k in ("刘海", "前发", "前髪")):
        return "hair_bangs"

    if is_hair_name and not any(k in name for k in ("夹", "饰", "結", "结", "带")):
        return "hair"

    if "帽檐" in name or ("帽" in name and is_semi_transparent):
        return "visor"

    if (sphere_mode == "multiply" and bool(sphere_texture.strip())) or any(
        k in low for k in ("金属", "metal", "扣", "夹", "环", "星", "珠", "链", "badge", "button")
    ):
        return "metal_gem"

    if is_semi_transparent:
        return "cloth_transparent"

    if uv_luma >= 225.0:
        return "cloth_light"

    return "cloth_accent"


def compute_idle_smile_for_morph_map(morph_map: dict[str, list[list[Any]]]) -> float:
    """Calibrate default idle_smile strength based on the resolved corner_up blendshape source."""
    targets = morph_map.get("corner_up") or []
    if not targets or not isinstance(targets[0], (list, tuple)) or not targets[0]:
        return 0.0
    primary = str(targets[0][0])
    if primary == "口角上げ":
        return 0.72
    if primary in ("にっこり", "にやり"):
        return 0.38
    return 0.0


def generate_morph_map(vertex_morphs: list[str]) -> dict[str, list[list[Any]]]:
    available = set(vertex_morphs)
    result: dict[str, list[list[Any]]] = {}
    for channel, candidates in SEMANTIC_MORPH_PRIORITIES.items():
        for option in candidates:
            if all(shape_name in available for shape_name, _ in option):
                result[channel] = [[shape_name, weight] for shape_name, weight in option]
                break
    return result


_HUMANOID_PARENT_ROLES: dict[str, str] = {
    "LeftLowerLeg": "LeftUpperLeg",
    "LeftFoot": "LeftLowerLeg",
    "LeftToes": "LeftFoot",
    "RightLowerLeg": "RightUpperLeg",
    "RightFoot": "RightLowerLeg",
    "RightToes": "RightFoot",
}


def _is_bone_descendant(
    child_name: str,
    ancestor_name: str,
    idx_by_name: dict[str, int],
    parent_by_idx: list[int],
) -> bool:
    """Return True if child_name has ancestor_name in its parent chain."""
    cur = idx_by_name.get(child_name, -1)
    target = idx_by_name.get(ancestor_name, -1)
    if cur < 0 or target < 0:
        return False
    visited: set[int] = set()
    while 0 <= cur < len(parent_by_idx) and cur not in visited:
        visited.add(cur)
        parent = parent_by_idx[cur]
        if parent == target:
            return True
        cur = parent
    return False


def map_humanoid_bones(
    bone_names: list[str],
    bones: Optional[list[dict[str, Any]]] = None,
) -> dict[str, str]:
    available = set(bone_names)
    idx_by_name: dict[str, int] = {}
    parent_by_idx: list[int] = []
    if bones is not None:
        idx_by_name = {b["name"]: i for i, b in enumerate(bones) if "name" in b}
        parent_by_idx = [int(b.get("parent", -1)) for b in bones]

    mapping: dict[str, str] = {}
    for unity_role, candidates in HUMANOID_BONE_CANDIDATES.items():
        parent_role = _HUMANOID_PARENT_ROLES.get(unity_role)
        parent_bone = mapping.get(parent_role) if parent_role else None
        for cand in candidates:
            if cand not in available:
                continue
            if (
                bones is not None
                and parent_bone is not None
                and not _is_bone_descendant(cand, parent_bone, idx_by_name, parent_by_idx)
            ):
                continue
            mapping[unity_role] = cand
            break
    return mapping


_SKIRT_CHAIN_KWS = ("裙", "スカート", "skirt", "裾", "マント", "披风", "下摆", "衣摆", "尾")
_SLEEVE_CHAIN_KWS = ("袖", "sleeve", "そで")
_ARM_ANCESTORS = frozenset({"LeftUpperArm", "RightUpperArm", "LeftLowerArm", "RightLowerArm", "LeftHand", "RightHand"})
_RIBBON_CHAIN_KWS = (
    "丝带", "飘带", "蝴蝶结", "领带", "领结", "リボン", "ネクタイ",
    "tie", "ribbon", "bow", "绳", "穗", "链", "铃", "饰", "挂", "耳坠", "帽带",
)
_HAIR_CHAIN_KWS = ("发", "髪", "毛", "辫", "twin", "hair", "前髪", "横髪", "後髪", "呆毛")
_LOWER_ANCESTORS = frozenset({"Hips", "LeftUpperLeg", "RightUpperLeg"})


def _classify_spring_chain_group(bone_name: str, ancestor: str) -> str:
    low = bone_name.lower()
    # q_* is standard Chinese MMD skirt-ring shorthand (e.g. q_0_0 on high-waisted Spine skirts).
    # Some bob hairstyles were rigged with a skirt-ring generator. A ring
    # attached to the head needs head collisions even when named スカート.
    if ancestor != "Head" and (low.startswith("q_") or any(k in low for k in _SKIRT_CHAIN_KWS)):
        return "skirt"
    if any(k in low for k in _SLEEVE_CHAIN_KWS) or ancestor in _ARM_ANCESTORS:
        return "sleeve"
    if any(k in low for k in _RIBBON_CHAIN_KWS):
        return "ribbon"
    if any(k in low for k in _HAIR_CHAIN_KWS) or ancestor == "Head":
        return "hair"
    if ancestor in _LOWER_ANCESTORS:
        return "skirt"
    if ancestor in ("Spine", "Chest", "Neck"):
        return "ribbon"
    return "ribbon"


def extract_spring_chains(
    bones: list[dict[str, Any]],
    rigid_bodies: list[dict[str, Any]],
    human_bones: dict[str, str],
) -> dict[str, list[dict[str, Any]]]:
    """Extract grouped dynamic spring-bone root chains from PMX bones and rigid bodies."""
    groups: dict[str, list[dict[str, Any]]] = {"hair": [], "ribbon": [], "sleeve": [], "skirt": []}
    if not bones or not rigid_bodies:
        return groups

    human_by_name = {bname: role for role, bname in human_bones.items()}
    dyn_set = {
        int(rb["bone"])
        for rb in rigid_bodies
        if int(rb.get("mode", 0)) != 0
        and 0 <= int(rb.get("bone", -1)) < len(bones)
        and bones[int(rb["bone"])]["name"] not in human_by_name
    }
    if not dyn_set:
        return groups

    children: dict[int, list[int]] = {i: [] for i in range(len(bones))}
    for i, bone in enumerate(bones):
        parent = int(bone.get("parent", -1))
        if 0 <= parent < len(bones):
            children[parent].append(i)

    def _bone_dist_m(a_idx: int, b_idx: int) -> float:
        pa = bones[a_idx].get("pos") or [0.0, 0.0, 0.0]
        pb = bones[b_idx].get("pos") or [0.0, 0.0, 0.0]
        dx = float(pa[0]) - float(pb[0])
        dy = float(pa[1]) - float(pb[1])
        dz = float(pa[2]) - float(pb[2])
        return (dx * dx + dy * dy + dz * dz) ** 0.5 * 0.08

    def _dfs_chain(idx: int, visited: set[int]) -> tuple[int, float]:
        visited.add(idx)
        dyn_kids = [c for c in children[idx] if c in dyn_set and c not in visited]
        if not dyn_kids:
            tip_span = max((_bone_dist_m(idx, c) for c in children[idx]), default=0.0)
            return 1, tip_span
        total_nodes = 1
        max_span = 0.0
        for child_idx in dyn_kids:
            sub_len, sub_span = _dfs_chain(child_idx, visited)
            total_nodes += sub_len
            max_span = max(max_span, _bone_dist_m(idx, child_idx) + sub_span)
        return total_nodes, max_span

    def _nearest_human_ancestor(start_parent: int) -> str:
        cur = start_parent
        seen: set[int] = set()
        while 0 <= cur < len(bones) and cur not in seen:
            seen.add(cur)
            bname = bones[cur]["name"]
            if bname in human_by_name:
                return human_by_name[bname]
            cur = int(bones[cur].get("parent", -1))
        return ""

    roots = [i for i in sorted(dyn_set) if int(bones[i].get("parent", -1)) not in dyn_set]
    for root_idx in roots:
        r_name = bones[root_idx]["name"]
        chain_length, span_m = _dfs_chain(root_idx, set())
        if chain_length == 1 and span_m < 0.025 and (
            any(k in r_name for k in ("鞋", "靴", "足先")) or not children[root_idx]
        ):
            continue
        ancestor = _nearest_human_ancestor(int(bones[root_idx].get("parent", -1)))
        group = _classify_spring_chain_group(r_name, ancestor)
        groups[group].append(
            {
                "root_bone": r_name,
                "chain_length": chain_length,
                "span_m": round(span_m, 4),
                "ancestor": ancestor,
            }
        )
    return groups


def analyze_toon_ramp(toon_path: Optional[Path]) -> Optional[dict[str, Any]]:
    if toon_path is None or not toon_path.is_file():
        return None
    try:
        arr = np.array(Image.open(toon_path).convert("RGB"))
    except Exception:
        return None
    h, w, _ = arr.shape
    row_means = arr.mean(axis=(1, 2))
    # Toon ramps typically transition from light top row to shadow bottom row.
    shadow_rgb = [int(round(v)) for v in arr[-1, :, :].mean(axis=0)]
    luma = row_means / 255.0
    lo, hi = float(luma.min()), float(luma.max())
    if hi - lo < 0.02:
        return {"shadow_rgb": shadow_rgb, "border": 0.45, "blur": 0.08}
    norm = (luma - lo) / (hi - lo)
    mid_idx = float(np.interp(0.5, norm[::-1], np.arange(h)[::-1])) if norm[0] >= norm[-1] else float(np.interp(0.5, norm, np.arange(h)))
    border = float(np.clip(mid_idx / max(h - 1, 1), 0.15, 0.85))
    return {"shadow_rgb": shadow_rgb, "border": round(border, 3), "blur": 0.06}


_ARM_HELPERS = {
    side + suffix
    for side in ("左", "右")
    for suffix in ("肩P", "肩", "肩C", "腕W", "肩W", "腕捩", "腕捩1", "腕捩2",
                   "腕捩3", "手捩", "手捩1", "手捩2", "手捩3")
}


def extract_arm_rig(bones: list[dict[str, Any]]) -> dict[str, Any]:
    """Describe the supported PMX arm constraints without treating helper bones as Humanoid slots."""
    def name(index: int) -> Optional[str]:
        return bones[index]["name"] if 0 <= index < len(bones) else None

    def offset(start: int, end: int) -> list[float]:
        return [b - a for a, b in zip(bones[start]["pos"], bones[end]["pos"])]

    guides = []
    helpers = []
    for index, bone in enumerate(bones):
        bone_name = bone["name"]
        if bone_name in _ARM_HELPERS:
            helper = {"bone": bone_name, "parent": name(bone["parent"])}
            for field in ("fixed_axis", "local_axes"):
                if field in bone:
                    helper[field] = bone[field]
            if "append_rotation" in bone:
                source, factor = bone["append_rotation"]
                if name(source):
                    helper["append_rotation"] = {"source": name(source), "factor": factor}
            helpers.append(helper)

        if "ik" not in bone:
            continue
        tip, links = bone["ik"]
        if len(links) != 1 or links[0][1] or not name(tip):
            continue
        link = links[0][0]
        link_name = name(link)
        if link_name not in ("左肩W", "右肩W", "左腕W", "右腕W"):
            continue
        if bones[tip]["parent"] != link:
            continue
        guides.append({
            "bone": link_name, "tip": name(tip), "goal": bone_name,
            "bind_tip_offset_pmx": offset(link, tip),
            "bind_goal_offset_pmx": offset(link, index),
        })
    return {"version": 1, "guides": guides, "helpers": helpers} if guides else {}


def parse_pmx_and_build_manifest(pmx_path: Path) -> dict[str, Any]:
    data = pmx_path.read_bytes()
    r = io.BytesIO(data)
    if r.read(4) != b"PMX ":
        raise ValueError(f"Not a PMX file: {pmx_path}")
    version = struct.unpack("<f", r.read(4))[0]
    gcnt = struct.unpack("<B", r.read(1))[0]
    g = struct.unpack(f"<{gcnt}B", r.read(gcnt))
    enc = "utf-16-le" if g[0] == 0 else "utf-8"
    add_uv, v_sz, t_sz, m_sz, b_sz, mo_sz, rb_sz = g[1:8]

    def rstr() -> str:
        n = struct.unpack("<i", r.read(4))[0]
        return r.read(n).decode(enc, errors="replace")

    def ridx(sz: int, unsigned: bool = False) -> int:
        fmt = {1: "<B" if unsigned else "<b", 2: "<H" if unsigned else "<h", 4: "<I" if unsigned else "<i"}[sz]
        return struct.unpack(fmt, r.read(sz))[0]

    name_jp, name_en, comment_jp, comment_en = rstr(), rstr(), rstr(), rstr()

    vcnt = struct.unpack("<i", r.read(4))[0]
    uvs = np.zeros((vcnt, 2), dtype=np.float32)
    pos = np.zeros((vcnt, 3), dtype=np.float32)
    for i in range(vcnt):
        px, py, pz, _, _, _, u, v = struct.unpack("<8f", r.read(32))
        pos[i] = (px, py, pz)
        uvs[i] = (u, v)
        if add_uv:
            r.read(add_uv * 16)
        wt = struct.unpack("<B", r.read(1))[0]
        if wt == 0:
            r.read(b_sz)
        elif wt == 1:
            r.read(b_sz * 2 + 4)
        elif wt == 2:
            r.read(b_sz * 4 + 16)
        elif wt == 3:
            r.read(b_sz * 2 + 4 + 36)
        elif wt == 4:
            r.read(b_sz * 4 + 16)
        r.read(4)

    fcnt = struct.unpack("<i", r.read(4))[0]
    ffmt = {1: "<B", 2: "<H", 4: "<I"}[v_sz]
    faces = np.frombuffer(r.read(fcnt * v_sz), dtype=ffmt)

    tcnt = struct.unpack("<i", r.read(4))[0]
    textures = [rstr().replace("\\", "/") for _ in range(tcnt)]
    tex_cache: dict[str, np.ndarray] = {}
    pmx_dir = pmx_path.parent
    for rel in textures:
        fp = (pmx_dir / rel)
        if fp.is_file():
            try:
                tex_cache[rel] = np.array(Image.open(fp).convert("RGBA"))
            except Exception:
                pass

    mcnt = struct.unpack("<i", r.read(4))[0]
    f_off = 0
    materials: list[dict[str, Any]] = []
    uv_samples: dict[str, np.ndarray] = {}
    for _ in range(mcnt):
        mn, mne = rstr(), rstr()
        diff = [round(x, 4) for x in struct.unpack("<4f", r.read(16))]
        spec = [round(x, 4) for x in struct.unpack("<3f", r.read(12))]
        spec_pow = round(struct.unpack("<f", r.read(4))[0], 3)
        amb = [round(x, 4) for x in struct.unpack("<3f", r.read(12))]
        flags = struct.unpack("<B", r.read(1))[0]
        edge_col = [round(x, 4) for x in struct.unpack("<4f", r.read(16))]
        edge_sz = round(struct.unpack("<f", r.read(4))[0], 4)
        ti = ridx(t_sz)
        si = ridx(t_sz)
        sm = struct.unpack("<B", r.read(1))[0]
        tf = struct.unpack("<B", r.read(1))[0]
        tooni = struct.unpack("<B", r.read(1))[0] if tf == 1 else ridx(t_sz)
        rstr()
        fnum = struct.unpack("<i", r.read(4))[0]

        v_idx = np.unique(faces[f_off : f_off + fnum]) if fnum > 0 else np.empty((0,), dtype=np.int64)
        f_off += fnum

        base_tex = textures[ti] if 0 <= ti < len(textures) else ""
        sphere_tex = textures[si] if 0 <= si < len(textures) else ""
        sphere_mode = {0: "off", 1: "multiply", 2: "add", 3: "subtex"}.get(sm, "off")
        toon_tex = "" if tf == 1 else (textures[tooni] if 0 <= tooni < len(textures) else "")

        uv_rgba_med = [255.0, 255.0, 255.0, 255.0]
        uv_alpha_min = 255.0
        uv_alpha_p50 = 255.0
        uv_luma = 255.0
        if base_tex in tex_cache and len(v_idx) > 0:
            img = tex_cache[base_tex]
            h, w = img.shape[:2]
            iu = np.clip((uvs[v_idx, 0] % 1.0 * (w - 1)).astype(int), 0, w - 1)
            iv = np.clip((uvs[v_idx, 1] % 1.0 * (h - 1)).astype(int), 0, h - 1)
            pxs = img[iv, iu]
            uv_samples[mn] = pxs
            uv_rgba_med = [round(float(x), 1) for x in np.median(pxs, axis=0)]
            uv_alpha_min = float(pxs[:, 3].min())
            uv_alpha_p50 = float(np.median(pxs[:, 3]))
            uv_luma = float(0.2126 * uv_rgba_med[0] + 0.7152 * uv_rgba_med[1] + 0.0722 * uv_rgba_med[2])

        diffuse_a = float(diff[3])
        is_hidden = diffuse_a <= 0.001 or mn.lower().endswith(("-hide", "--hide", "-隐", "隠"))
        alpha_norm_p50 = uv_alpha_p50 / 255.0
        is_semi_transparent = (not is_hidden) and (
            (0.01 < diffuse_a < 0.92) or (0.12 <= alpha_norm_p50 <= 0.82)
        )
        is_cutout = (not is_hidden) and (not is_semi_transparent) and (uv_alpha_min < 128.0)

        role = classify_material_role(
            name=mn,
            base_tex=base_tex,
            sphere_mode=sphere_mode,
            diffuse_a=diffuse_a,
            uv_luma=uv_luma,
            is_hidden=is_hidden,
            is_semi_transparent=is_semi_transparent,
            sphere_texture=sphere_tex,
            uv_alpha_p50=alpha_norm_p50,
        )

        toon_info = analyze_toon_ramp(pmx_dir / toon_tex) if toon_tex else None
        materials.append(
            {
                "name": mn,
                "name_en": mne,
                "role": role,
                "triangles": fnum // 3,
                "diffuse": diff,
                "specular": spec,
                "specular_power": spec_pow,
                "ambient": amb,
                "double_sided": bool(flags & 1),
                "cast_shadow": bool(flags & 4),
                "receive_shadow": bool(flags & 8),
                "outline_enabled": bool(flags & 16),
                "outline_color": edge_col,
                "outline_size": edge_sz,
                "base_texture": base_tex,
                "sphere_texture": sphere_tex,
                "sphere_mode": sphere_mode,
                "toon_texture": toon_tex,
                "toon_ramp": toon_info,
                "uv_luma": round(uv_luma, 2),
                "uv_rgba_median": uv_rgba_med,
                "uv_alpha_min": round(uv_alpha_min / 255.0, 3),
                "uv_alpha_p50": round(alpha_norm_p50, 3),
                "is_hidden": is_hidden,
                "is_semi_transparent": is_semi_transparent,
                "is_cutout": is_cutout,
            }
        )

    bcnt = struct.unpack("<i", r.read(4))[0]
    bone_names: list[str] = []
    bones: list[dict[str, Any]] = []
    for _ in range(bcnt):
        bn, _ = rstr(), rstr()
        bone_names.append(bn)
        bx, by, bz = struct.unpack("<3f", r.read(12))
        parent_idx = ridx(b_sz)
        bone = {"name": bn, "parent": parent_idx, "pos": [bx, by, bz]}
        bones.append(bone)
        r.read(4)
        bf = struct.unpack("<H", r.read(2))[0]
        if bf & 0x0001:
            ridx(b_sz)
        else:
            r.read(12)
        if (bf & 0x0100) or (bf & 0x0200):
            source = ridx(b_sz)
            factor = struct.unpack("<f", r.read(4))[0]
            if bf & 0x0100:
                bone["append_rotation"] = (source, factor)
        if bf & 0x0400:
            bone["fixed_axis"] = list(struct.unpack("<3f", r.read(12)))
        if bf & 0x0800:
            bone["local_axes"] = list(struct.unpack("<6f", r.read(24)))
        if bf & 0x2000:
            r.read(4)
        if bf & 0x0020:
            target = ridx(b_sz)
            r.read(8)
            lk = struct.unpack("<i", r.read(4))[0]
            links = []
            for _ in range(lk):
                link = ridx(b_sz)
                limited = bool(struct.unpack("<B", r.read(1))[0])
                links.append((link, limited))
                if limited:
                    r.read(24)
            bone["ik"] = (target, links)

    mocnt = struct.unpack("<i", r.read(4))[0]
    vertex_morphs: list[str] = []
    material_morphs: list[str] = []
    for _ in range(mocnt):
        mon, _ = rstr(), rstr()
        _, mtype = struct.unpack("<BB", r.read(2))
        ocnt = struct.unpack("<i", r.read(4))[0]
        if mtype == 1:
            vertex_morphs.append(mon)
        elif mtype == 8:
            material_morphs.append(mon)
        for _ in range(ocnt):
            if mtype == 0:
                ridx(mo_sz)
                r.read(4)
            elif mtype == 1:
                ridx(v_sz, True)
                r.read(12)
            elif mtype == 2:
                ridx(b_sz)
                r.read(28)
            elif mtype in (3, 4, 5, 6, 7):
                ridx(v_sz, True)
                r.read(16)
            elif mtype == 8:
                ridx(m_sz)
                r.read(1 + 16 + 12 + 4 + 12 + 16 + 4 + 16 + 16 + 16)
            elif mtype == 9:
                ridx(mo_sz)
                r.read(4)
            elif mtype == 10:
                ridx(rb_sz)
                r.read(1 + 24)

    # Display Frames section (skip cleanly before RigidBody section).
    if len(data) - r.tell() >= 4:
        dfcnt = struct.unpack("<i", r.read(4))[0]
        for _ in range(dfcnt):
            rstr()
            rstr()
            r.read(1)
            elem_cnt = struct.unpack("<i", r.read(4))[0]
            for _ in range(elem_cnt):
                elem_type = struct.unpack("<B", r.read(1))[0]
                ridx(b_sz if elem_type == 0 else mo_sz)

    rigid_bodies: list[dict[str, Any]] = []
    if len(data) - r.tell() >= 4:
        rbcnt = struct.unpack("<i", r.read(4))[0]
        for _ in range(rbcnt):
            rb_name, _ = rstr(), rstr()
            rb_bone = ridx(b_sz)
            r.read(1 + 2 + 1 + 12 + 12 + 12 + 4 * 5)
            physics_mode = struct.unpack("<B", r.read(1))[0]
            rigid_bodies.append({"name": rb_name, "bone": rb_bone, "mode": physics_mode})

    height_m = float((pos[:, 1].max() - pos[:, 1].min()) * 0.08) if len(pos) > 0 else 1.53
    human_bones = map_humanoid_bones(bone_names, bones=bones)
    morph_map = generate_morph_map(vertex_morphs)
    skin_calibration = compute_skin_calibration(materials, tex_cache, uv_samples=uv_samples)
    spring_chains = extract_spring_chains(bones, rigid_bodies, human_bones)

    return {
        "pmx_version": round(version, 2),
        "model_name": name_jp,
        "height_m": round(height_m, 4),
        "vertex_count": vcnt,
        "triangle_count": fcnt // 3,
        "textures": textures,
        "materials": materials,
        "skin_calibration": skin_calibration,
        "human_bones": human_bones,
        "pmx_arm_rig": extract_arm_rig(bones),
        "spring_chains": spring_chains,
        "vertex_morphs": vertex_morphs,
        "material_morphs": material_morphs,
        "morph_map": morph_map,
    }


def _select_pmx(names: Iterable[str], target: str, source: Path) -> str:
    requested = PureWindowsPath(target)
    if requested.anchor or ".." in requested.parts or requested.suffix.casefold() != ".pmx":
        raise ValueError("--pmx must be a PMX filename or a relative path inside the source")
    wanted = requested.as_posix().casefold()
    exact = []
    nested = []
    for name in names:
        relative = PureWindowsPath(name).as_posix().casefold()
        if relative == wanted:
            exact.append(name)
        elif relative.endswith("/" + wanted):
            nested.append(name)
    matches = exact or nested
    if not matches:
        raise FileNotFoundError(f"PMX '{target}' not found in {source}")
    if len(matches) > 1:
        options = ", ".join(sorted(matches))
        raise ValueError(f"Multiple PMX files match '{target}'. Specify a relative path with --pmx: {options}")
    return matches[0]


def stage_source_pmx(source: Path, pmx_target: str, work_dir: Path) -> Path:
    if source.is_dir():
        names = (p.relative_to(source).as_posix() for p in source.rglob("*")
                 if p.suffix.casefold() == ".pmx" and p.is_file())
        direct = source / _select_pmx(names, pmx_target, source)
        if not direct.resolve().is_relative_to(source.resolve()):
            raise ValueError("Selected PMX file points outside the source directory")
        dst = work_dir / "source"
        shutil.copytree(direct.parent, dst, dirs_exist_ok=True)
        return dst / direct.name

    if not zipfile.is_zipfile(source):
        raise ValueError(f"Expected directory or .zip source: {source}")

    with zipfile.ZipFile(source) as zf:
        entries = [(PurePosixPath(decode_zip_name(info).replace("\\", "/")).as_posix(), info) for info in zf.infolist()]
        pmx_rel = _select_pmx((name for name, info in entries if not info.is_dir()), pmx_target, source)
        pmx_parent = str(Path(pmx_rel).parent).replace("\\", "/")
        prefix = "" if pmx_parent in ("", ".") else pmx_parent + "/"

        dst = work_dir / "source"
        dst.mkdir(parents=True, exist_ok=True)
        for dec, info in entries:
            if info.is_dir():
                continue
            if prefix and not dec.casefold().startswith(prefix.casefold()):
                continue
            rel = dec[len(prefix):] if prefix else dec
            out_path = (dst / rel).resolve()
            out_path.relative_to(dst.resolve())
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src_f, out_path.open("wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
        return dst / Path(pmx_rel).name


def copy_referenced_assets(manifest: dict[str, Any], pmx_dir: Path, staging_dir: Path) -> None:
    rels: set[str] = set()
    for mat in manifest["materials"]:
        for key in ("base_texture", "sphere_texture", "toon_texture"):
            rel = mat.get(key)
            if rel:
                rels.add(rel.replace("\\", "/"))

    for rel in sorted(rels):
        src = (pmx_dir / rel).resolve()
        if not src.is_file():
            continue
        dst = (staging_dir / rel).resolve()
        dst.relative_to(staging_dir.resolve())
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def resolve_unity_exe(explicit: Optional[Path]) -> Path:
    if explicit and explicit.is_file():
        return explicit.resolve()
    saved = ROOT / ".runtime" / "stage" / "unity6_path.txt"
    if saved.is_file():
        cand = Path(saved.read_text(encoding="utf-8").strip())
        if cand.is_file():
            return cand
    default = Path(r"C:\Program Files\Unity\Hub\Editor\6000.0.85f2\Editor\Unity.exe")
    if default.is_file():
        return default
    raise FileNotFoundError("Unity 6 Editor not found; pass --unity or populate .runtime/stage/unity6_path.txt")


def build_outfit_json(
    outfit_id: str,
    display_name: str,
    series: str,
    body_type: str,
    default_stance: str,
    arm_scale: float,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    """Assemble outfit.json payload with adaptive idle_smile and physics defaults."""
    tuning = dict(LIVESTREAM_DEFAULT_TUNING)
    tuning["idle_smile"] = compute_idle_smile_for_morph_map(manifest["morph_map"])
    tuning.update(manifest.get("outfit_tuning", {}))
    if manifest.get("pmx_arm_rig") and tuning.get("arm_pose"):
        tuning["pmx_arm_rig"] = manifest["pmx_arm_rig"]
    if body_type == "chibi":
        tuning["camera_preset"] = "stream_bust"

    return {
        "id": outfit_id,
        "name": display_name,
        "series": series,
        "format": "yousapack",
        "body_type": body_type,
        "default_stance": default_stance,
        "arm_scale": arm_scale,
        "asset_file": "model.yousapack",
        "morph_map": manifest["morph_map"],
        "tuning": tuning,
    }


@contextmanager
def _conversion_lock(project: Optional[Path] = None):
    """Unity's AssetDatabase and bundle assignments are shared by the entire project."""
    runtime = project if project is not None and project != UNITY_PROJECT.resolve() else ROOT / ".runtime" / "stage"
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "pmx-conversion.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Another PMX conversion is using this Unity project. Retry when it finishes.") from exc
        yield  # Closing the handle releases the lock, including after process termination.


@contextmanager
def _unity_staging(outfit_id: str, keep: bool, project: Optional[Path] = None):
    """Allocate only new AssetDatabase paths. Older kept builds may contain hand edits."""
    root = (project or UNITY_PROJECT).resolve() / "Assets" / "_StageBuild"
    if root.resolve() != root:
        raise ValueError("Unity asset staging must be a regular directory inside the project")
    root.mkdir(parents=True, exist_ok=True)
    folder = root / outfit_id
    if keep and not os.path.lexists(str(folder) + ".meta"):
        try:
            folder.mkdir()
        except FileExistsError:
            folder = Path(tempfile.mkdtemp(prefix=outfit_id + "-", dir=root))
    else:
        folder = Path(tempfile.mkdtemp(prefix=outfit_id + "-", dir=root))
    original = folder.stat()
    if keep:
        print(f"Keeping Unity staging at {folder}", file=sys.stderr)
    try:
        yield folder
    finally:
        if not keep and folder.exists():
            if folder.resolve().parent != root or not os.path.samestat(original, folder.lstat()):
                raise RuntimeError(f"Unity staging directory was replaced during conversion: {folder}")
            shutil.rmtree(folder)
            Path(str(folder) + ".meta").unlink(missing_ok=True)


def _publish_outputs(pairs: list[tuple[Path, Path]]) -> None:
    """Replace completed files on their destination volume and restore prior files on failure."""
    with ExitStack() as work:
        prepared = []
        directories = {}
        for source, target in pairs:
            if target.resolve() != target or (target.exists() and not target.is_file()):
                raise ValueError(f"Conversion output must be an ordinary file: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.parent not in directories:
                directories[target.parent] = Path(work.enter_context(
                    tempfile.TemporaryDirectory(prefix=".pmx-publish-", dir=target.parent)))
            temp = directories[target.parent]
            incoming = temp / target.name
            shutil.copy2(source, incoming)
            backup = None
            if target.exists():
                backup = temp / ("previous-" + target.name)
                shutil.copy2(target, backup)
            prepared.append((incoming, target, backup))
        published = []
        try:
            for incoming, target, backup in prepared:
                incoming.replace(target)
                published.append((target, backup))
        except BaseException:
            for target, backup in reversed(published):
                if backup is None:
                    target.unlink()
                else:
                    backup.replace(target)
            raise


def _profile_file(root: Path, name: str) -> Path:
    path = (root / name).resolve(strict=True)
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError(f"Appearance profile asset outside its directory: {name}")
    return path


def _apply_source_adjustment(pmx: Path, root: Path, edit: dict[str, str]) -> None:
    # Only the temporary source copy reaches this function. Offsets belong to one exact PMX revision.
    data = bytearray(pmx.read_bytes())
    if hashlib.sha256(data).hexdigest() != edit["source_sha256"]:
        raise ValueError(f"Appearance adjustment requires a different revision of {pmx.name}")
    with np.load(_profile_file(root, edit["file"]), allow_pickle=False) as delta:
        offsets, values = delta["offsets"], delta["values"]
        if (offsets.ndim != 1 or not offsets.size or offsets.dtype.kind not in "iu"
                or values.dtype != np.uint8 or offsets.shape != values.shape
                or offsets[0] < 0 or offsets[-1] >= len(data) or np.any(offsets[1:] <= offsets[:-1])):
            raise ValueError("Invalid PMX adjustment")
        np.frombuffer(data, dtype=np.uint8)[offsets] = values
    if hashlib.sha256(data).hexdigest() != edit["result_sha256"]:
        raise ValueError(f"Appearance adjustment checksum failed for {pmx.name}")
    pmx.write_bytes(data)


def _stage_material_styles(profile: dict, binding: dict, root: Path, staging: Path) -> dict:
    styles = {name: profile["styles"][name] for name in binding}
    files = {v["path"] if isinstance(v, dict) else v for style in styles.values()
             for v in style.get("textures", {}).values()}
    if files:
        directory = staging / "LookDev"
        directory.mkdir()
        for name in files:
            if Path(name).name != name:
                raise ValueError(f"Expected a texture filename in the appearance profile: {name}")
            shutil.copyfile(_profile_file(root, name), directory / (name + ".bytes"))
    return {"styles": styles, "materials": binding}


def convert_outfit(
    source: Path,
    pmx_name: str,
    outfit_id: str,
    display_name: str,
    series: str,
    out_dir: Path,
    body_type: str = "standard",
    default_stance: str = "seated",
    arm_scale: float = 1.0,
    unity_exe: Optional[Path] = None,
    keep_staging: bool = False,
    look_profile: Optional[Path] = None,
    unity_project: Optional[Path] = None,
    reports_dir: Optional[Path] = None,
) -> dict[str, Any]:
    if (not outfit_id or outfit_id.startswith(".") or outfit_id.endswith((".", " "))
            or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in outfit_id)
            or PureWindowsPath(outfit_id).is_reserved()):
        raise ValueError("Outfit ID must be one valid Windows filename component")
    out_dir = out_dir.resolve()
    unity = resolve_unity_exe(unity_exe)

    if not BLENDER_EXE.is_file():
        raise FileNotFoundError(f"Blender 4.5.16 not found at {BLENDER_EXE}")

    project = (unity_project or UNITY_PROJECT).resolve()
    reports = (reports_dir or ROOT / ".runtime" / "stage").resolve()
    reports.mkdir(parents=True, exist_ok=True)
    with _conversion_lock(project), tempfile.TemporaryDirectory(
        prefix=f"pmx-{outfit_id}-", dir=reports if reports_dir else None,
    ) as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        pmx_path = stage_source_pmx(source.resolve(), pmx_name, tmp_root)
        profile = {}
        appearance = {}
        if look_profile is not None:
            profile = json.loads(look_profile.read_text(encoding="utf-8"))
            appearance = profile["outfits"][outfit_id]
            if "source_edit" in appearance:
                _apply_source_adjustment(pmx_path, look_profile.parent, appearance["source_edit"])
        manifest = parse_pmx_and_build_manifest(pmx_path)
        if appearance:
            manifest["outfit_tuning"] = {**profile["tuning"], **appearance.get("tuning", {})}

        fbx_path = tmp_root / "fbx" / "model.fbx"
        fbx_report_path = tmp_root / "fbx" / "fbx_report.json"

        env = os.environ.copy()
        for var in ("BLENDER_USER_CONFIG", "BLENDER_USER_SCRIPTS", "BLENDER_USER_EXTENSIONS", "BLENDER_USER_DATAFILES"):
            env[var] = str(tmp_root / var)
        env["PYTHONUTF8"] = "1"

        blender_cmd = [
            str(BLENDER_EXE),
            "--background",
            "--factory-startup",
            "--python-exit-code",
            "4",
            "--python",
            str(BLENDER_SCRIPT),
            "--",
            "--pmx",
            str(pmx_path),
            "--out-fbx",
            str(fbx_path),
            "--out-report",
            str(fbx_report_path),
            "--addon-source",
            str(MMD_SOURCE),
            "--addon-libraries",
            str(ADDON_LIBS),
        ]
        res_bl = subprocess.run(blender_cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        if res_bl.returncode != 0 or not fbx_path.is_file():
            raise RuntimeError(f"Blender PMX->FBX failed ({res_bl.returncode}):\n{res_bl.stdout[-2000:]}\n{res_bl.stderr[-1500:]}")

        bundle_out = tmp_root / "model.yousapack"
        audit_out = tmp_root / "audit.json"
        unity_log = reports / f"build_{outfit_id}.log"
        with _unity_staging(outfit_id, keep_staging, project) as unity_abs_dir:
            unity_rel_dir = unity_abs_dir.relative_to(project)
            shutil.copy2(fbx_path, unity_abs_dir / "model.fbx")
            copy_referenced_assets(manifest, pmx_path.parent, unity_abs_dir)
            manifest["layer2_prep"] = apply_layer2_texture_prep(manifest, unity_abs_dir)
            if appearance:
                manifest["appearance"] = _stage_material_styles(
                    profile, appearance["materials"], look_profile.parent, unity_abs_dir)
            (unity_abs_dir / "pmx_manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

            unity_cmd = [
                str(unity),
                "-batchmode",
                "-nographics",
                "-quit",
                "-projectPath",
                str(project),
                "-logFile",
                str(unity_log),
                "-executeMethod",
                "YousaStage.Editor.YousaPackBuilder.BuildFromCommandLine",
                "--",
                "-outfitId",
                outfit_id,
                "-assetDir",
                unity_rel_dir.as_posix(),
                "-outBundle",
                str(bundle_out),
                "-outAudit",
                str(audit_out),
            ]
            res_u = subprocess.run(unity_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
            if res_u.returncode != 0 or not bundle_out.is_file() or not bundle_out.stat().st_size or not audit_out.is_file():
                tail = unity_log.read_text(encoding="utf-8", errors="replace")[-3000:] if unity_log.is_file() else ""
                raise RuntimeError(f"Unity YousaPack build failed ({res_u.returncode}). Log tail:\n{tail}")

        audit = json.loads(audit_out.read_text(encoding="utf-8-sig"))
        outfit_json = build_outfit_json(outfit_id, display_name, series, body_type, default_stance, arm_scale, manifest)
        outfit_file = tmp_root / "outfit.json"
        outfit_file.write_text(json.dumps(outfit_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _publish_outputs([(bundle_out, out_dir / "model.yousapack"), (outfit_file, out_dir / "outfit.json"),
                          (audit_out, unity_log.with_name(f"audit_{outfit_id}.json"))])
        bundle_bytes = bundle_out.stat().st_size
    return {
        "outfit_dir": str(out_dir),
        "bundle_bytes": bundle_bytes,
        "staging_dir": str(unity_abs_dir) if keep_staging else None,
        "manifest_summary": {
            "model_name": manifest["model_name"],
            "height_m": manifest["height_m"],
            "materials": len(manifest["materials"]),
            "vertex_morphs": len(manifest["vertex_morphs"]),
            "human_bones": len(manifest["human_bones"]),
        },
        "unity_audit": audit,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--pmx", type=str, required=True)
    parser.add_argument("--outfit-id", type=str, required=True)
    parser.add_argument("--name", type=str, required=True)
    parser.add_argument("--series", type=str, default="custom")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--body-type", choices=("standard", "chibi"), default="standard")
    parser.add_argument("--default-stance", choices=("seated", "standing"), default="seated")
    parser.add_argument("--arm-scale", type=float, default=1.0)
    parser.add_argument("--unity", type=Path)
    parser.add_argument("--keep-staging", action="store_true", help="Keep this build's Unity assets and print their directory.")
    parser.add_argument("--look-profile", type=Path, help="Apply this outfit's saved material and model adjustments.")
    args = parser.parse_args()

    result = convert_outfit(
        source=args.source,
        pmx_name=args.pmx,
        outfit_id=args.outfit_id,
        display_name=args.name,
        series=args.series,
        out_dir=args.out_dir,
        body_type=args.body_type,
        default_stance=args.default_stance,
        arm_scale=args.arm_scale,
        unity_exe=args.unity,
        keep_staging=args.keep_staging,
        look_profile=args.look_profile,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
