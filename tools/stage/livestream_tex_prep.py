# -*- coding: utf-8 -*-
"""Layer 1 skin anchor calibration and Layer 2 石英式同源 parametric texture prep."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Optional

import numpy as np
from PIL import Image, ImageFilter

TARGET_SKIN_BASE_SRGB = (254.0, 214.0, 198.0)

SHIYING_FACE_MD5_PREFIXES = frozenset({"dd3f0dda", "2676a877", "03621708"})
SHIYING_IRIS_MD5_PREFIXES = frozenset({"5a2eeddd", "82e4682b"})
SHIYING_BODY_MD5_PREFIXES = frozenset({"29699506", "1e3fcf94", "8588458a"})
SHIYING_HAIR_MD5_PREFIXES = frozenset({"aa77e8f8"})


def compute_file_md5_prefix(path: Path, length: int = 8) -> str:
    """Return lowercase hexadecimal MD5 prefix of a file."""
    digest = hashlib.md5(path.read_bytes()).hexdigest()
    return digest[:length].lower()


def _measure_skin_median_from_flat(pxs: np.ndarray, min_samples: int) -> Optional[list[float]]:
    """Measure median RGB of warm opaque skin pixels from an (N, >=4) array."""
    if pxs is None or getattr(pxs, "ndim", 0) != 2 or pxs.shape[1] < 4 or pxs.shape[0] == 0:
        return None
    r = pxs[:, 0]
    g = pxs[:, 1]
    b = pxs[:, 2]
    a = pxs[:, 3]
    mask = (
        (a > 200)
        & (r > 180)
        & (g > 130)
        & (b > 110)
        & (r >= g)
        & ~((r > 250) & (g > 250) & (b > 250))
    )
    if int(mask.sum()) < min_samples:
        return None
    med = np.median(pxs[mask][:, :3], axis=0)
    return [round(float(x), 2) for x in med]


def measure_skin_median_rgb(img_rgba: np.ndarray) -> Optional[list[float]]:
    """Measure median RGB of warm opaque skin pixels, excluding near-white canvas."""
    if img_rgba is None or getattr(img_rgba, "ndim", 0) != 3 or img_rgba.shape[2] < 4:
        return None
    return _measure_skin_median_from_flat(img_rgba.reshape(-1, img_rgba.shape[2]), min_samples=100)


def measure_skin_median_rgb_pixels(pxs: np.ndarray) -> Optional[list[float]]:
    """Measure median RGB of warm opaque skin pixels from UV-sampled (N, 4) pixels."""
    return _measure_skin_median_from_flat(pxs, min_samples=64)


def _compute_tint_for_median(med_rgb: Optional[list[float]]) -> list[float]:
    if not med_rgb or len(med_rgb) < 3:
        return [1.0, 1.0, 1.0]
    tint: list[float] = []
    for c in range(3):
        ratio = TARGET_SKIN_BASE_SRGB[c] / max(float(med_rgb[c]), 1.0)
        tint.append(round(float(np.clip(ratio, 0.86, 1.12)), 4))
    return tint


def _norm_tex_rel(rel: str) -> str:
    return rel.replace("\\", "/").strip().lower()


def _pick_role_entry(
    materials: list[dict[str, Any]],
    tex_cache: dict[str, np.ndarray],
    role: str,
    prefer_substring: str = "",
) -> tuple[str, Optional[np.ndarray]]:
    fallback_rel = ""
    fallback_img: Optional[np.ndarray] = None
    for mat in materials:
        if mat.get("role") != role:
            continue
        rel = mat.get("base_texture") or ""
        if rel not in tex_cache:
            continue
        if prefer_substring and prefer_substring in rel.lower():
            return _norm_tex_rel(rel), tex_cache[rel]
        if fallback_img is None:
            fallback_rel = _norm_tex_rel(rel)
            fallback_img = tex_cache[rel]
    return fallback_rel, fallback_img


def _pick_role_texture(
    materials: list[dict[str, Any]],
    tex_cache: dict[str, np.ndarray],
    role: str,
    prefer_substring: str = "",
) -> Optional[np.ndarray]:
    _, img = _pick_role_entry(materials, tex_cache, role, prefer_substring=prefer_substring)
    return img


def _measure_role_uv_skin(
    materials: list[dict[str, Any]],
    uv_samples: Optional[dict[str, np.ndarray]],
    role: str,
    prefer_substring: str = "",
) -> tuple[str, Optional[list[float]]]:
    if not uv_samples:
        return "", None
    chunks: list[np.ndarray] = []
    preferred_rel = ""
    fallback_rel = ""
    for mat in materials:
        if mat.get("role") != role:
            continue
        mname = mat.get("name") or ""
        pxs = uv_samples.get(mname)
        if pxs is None or getattr(pxs, "ndim", 0) != 2 or pxs.shape[0] == 0 or pxs.shape[1] < 4:
            continue
        chunks.append(pxs[:, :4])
        rel = _norm_tex_rel(mat.get("base_texture") or "")
        if rel:
            if prefer_substring and prefer_substring in rel:
                if not preferred_rel:
                    preferred_rel = rel
            elif not fallback_rel:
                fallback_rel = rel
    if not chunks:
        return "", None
    combined = chunks[0] if len(chunks) == 1 else np.concatenate(chunks, axis=0)
    med = measure_skin_median_rgb_pixels(combined)
    if med is None:
        return "", None
    return preferred_rel or fallback_rel, med


def _resolve_role_skin(
    materials: list[dict[str, Any]],
    tex_cache: dict[str, np.ndarray],
    uv_samples: Optional[dict[str, np.ndarray]],
    role: str,
    prefer_substring: str = "",
) -> tuple[str, Optional[list[float]]]:
    tex, med = _measure_role_uv_skin(materials, uv_samples, role, prefer_substring=prefer_substring)
    if med is None:
        tex, img = _pick_role_entry(materials, tex_cache, role, prefer_substring=prefer_substring)
        med = measure_skin_median_rgb(img) if img is not None else None
    return tex, med


def compute_skin_calibration(
    materials: list[dict[str, Any]],
    tex_cache: dict[str, np.ndarray],
    uv_samples: Optional[dict[str, np.ndarray]] = None,
) -> dict[str, Any]:
    """Compute per-channel face and skin sRGB tint multipliers toward livestream anchor."""
    face_tex, face_med = _resolve_role_skin(materials, tex_cache, uv_samples, "face")
    skin_tex, skin_med = _resolve_role_skin(materials, tex_cache, uv_samples, "skin", prefer_substring="body")

    face_tint = _compute_tint_for_median(face_med)
    skin_tint = _compute_tint_for_median(skin_med)
    if face_tex and skin_tex and face_tex == skin_tex and face_med is not None:
        skin_tint = list(face_tint)

    return {
        "target_base_srgb": list(TARGET_SKIN_BASE_SRGB),
        "face_med_rgb": face_med,
        "skin_med_rgb": skin_med,
        "face_tint": face_tint,
        "skin_tint": skin_tint,
    }


def soften_shiying_face(img: Image.Image) -> Image.Image:
    """Gently soften heavy eye-socket shadow & nose/lip creases and widen baby-pink cheek blush."""
    arr = np.array(img.convert("RGBA")).astype(np.float32)
    h, w, _ = arr.shape

    x0 = int(round(0.54 * w))
    x1 = w
    y0 = int(round(0.28 * h))
    y1 = int(round(0.96 * h))
    roi = arr[y0:y1, x0:x1]
    rh, rw, _ = roi.shape

    r = roi[:, :, 0]
    g = roi[:, :, 1]
    b = roi[:, :, 2]
    a = roi[:, :, 3]
    skin_med = measure_skin_median_rgb(roi.astype(np.uint8)) or [252.0, 207.0, 190.0]
    s_vec = np.array(skin_med, dtype=np.float32) * np.array([0.98, 0.92, 0.91], dtype=np.float32)

    luma = 0.299 * r + 0.587 * g + 0.114 * b
    # Target reddish-brown eyeshadow/lower-eyelid/nose creases while preserving dark scalp hair (r-g <= 18).
    crease_mask = (a > 200.0) & (luma >= 55.0) & (luma <= 228.0) & ((r - g) > 36.0)
    if np.any(crease_mask):
        strength = np.clip((r - g - 36.0) / 35.0, 0.0, 1.0) * 0.45
        for c in range(3):
            chan = roi[:, :, c]
            chan[crease_mask] = chan[crease_mask] * (1.0 - strength[crease_mask]) + s_vec[c] * strength[crease_mask]
            roi[:, :, c] = chan

    # Gentle wide baby-pink cheek blush glaze on clean face skin within x in [0.68W, 0.94W], y in [0.56H, 0.80H].
    yy, xx = np.mgrid[y0:y1, x0:x1]
    dx = (xx - 0.81 * w) / max(0.11 * w, 1.0)
    dy = (yy - 0.68 * h) / max(0.09 * h, 1.0)
    gauss = np.exp(-0.5 * (dx * dx + dy * dy))
    box_mask = (
        (xx >= 0.68 * w)
        & (xx <= 0.94 * w)
        & (yy >= 0.56 * h)
        & (yy <= 0.80 * h)
        & (roi[:, :, 3] > 200.0)
        & ((0.299 * roi[:, :, 0] + 0.587 * roi[:, :, 1] + 0.114 * roi[:, :, 2]) > 195.0)
    )
    blush_alpha = np.where(box_mask, np.clip(gauss * 0.16, 0.0, 0.16), 0.0)
    blush_target = (255.0, 185.0, 182.0)
    for c in range(3):
        roi[:, :, c] = roi[:, :, c] * (1.0 - blush_alpha) + blush_target[c] * blush_alpha

    arr[y0:y1, x0:x1] = np.clip(roi, 0.0, 255.0)
    return Image.fromarray(arr.astype(np.uint8), mode="RGBA")


def soften_shiying_iris(img: Image.Image) -> Image.Image:
    """Lift muddy dark upper iris shadows to translucent violet-plum and warm lower crescent."""
    arr = np.array(img.convert("RGBA")).astype(np.float32)
    rgb = arr[:, :, :3] / 255.0
    a = arr[:, :, 3]
    mean_rgb = rgb.mean(axis=2)
    mask = (a > 128.0) & (mean_rgb < (248.0 / 255.0))
    if not np.any(mask):
        return img.convert("RGBA")

    luma = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    lifted = np.power(np.clip(rgb, 0.0, 1.0), 0.78)
    shadow_weight = np.power(np.clip(1.0 - luma, 0.0, 1.0), 1.8)
    veil = np.array([0.050, 0.022, 0.044], dtype=np.float32)
    lifted = lifted + shadow_weight[:, :, None] * veil[None, None, :]

    for c in range(3):
        chan = rgb[:, :, c]
        chan[mask] = np.clip(lifted[:, :, c][mask], 0.0, 1.0)
        rgb[:, :, c] = chan

    # Boost warm lower golden-coral crescent pixels.
    r255 = rgb[:, :, 0] * 255.0
    g255 = rgb[:, :, 1] * 255.0
    b255 = rgb[:, :, 2] * 255.0
    crescent = mask & (r255 > 155.0) & (g255 > 100.0) & (r255 > b255 + 30.0)
    if np.any(crescent):
        cres_rgb = rgb[crescent] * 1.12
        lum = (0.299 * cres_rgb[:, 0] + 0.587 * cres_rgb[:, 1] + 0.114 * cres_rgb[:, 2])[:, None]
        cres_rgb = lum + (cres_rgb - lum) * 1.08
        rgb[crescent] = np.clip(cres_rgb, 0.0, 1.0)

    arr[:, :, :3] = np.clip(rgb * 255.0, 0.0, 255.0)
    return Image.fromarray(arr.astype(np.uint8), mode="RGBA")


def soften_shiying_body(img: Image.Image) -> Image.Image:
    """Soften painted collarbone/torso crease contrast so clavicles blend smoothly into skin."""
    arr = np.array(img.convert("RGBA")).astype(np.float32)
    h, w, _ = arr.shape
    x0 = int(round(0.02 * w))
    x1 = int(round(0.38 * w))
    y0 = int(round(0.02 * h))
    y1 = int(round(0.32 * h))
    roi = arr[y0:y1, x0:x1]

    b_med = measure_skin_median_rgb(arr.astype(np.uint8)) or [255.0, 228.0, 211.0]
    r = roi[:, :, 0]
    g = roi[:, :, 1]
    b = roi[:, :, 2]
    a = roi[:, :, 3]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    crease = (a > 200.0) & (luma < 238.0) & (r > 185.0) & ((r - b) > 20.0)
    if np.any(crease):
        for c in range(3):
            chan = roi[:, :, c]
            chan[crease] = chan[crease] * 0.35 + float(b_med[c]) * 0.65
            roi[:, :, c] = chan
        arr[y0:y1, x0:x1] = np.clip(roi, 0.0, 255.0)
    return Image.fromarray(arr.astype(np.uint8), mode="RGBA")


def soften_shiying_hair(img: Image.Image) -> Image.Image:
    """Smooth high-contrast brush grooves, cyan tip spikes, and pink root glare blobs into clean 2D cocoa."""
    rgba = np.array(img.convert("RGBA"), dtype=np.float32)
    h, w, _ = rgba.shape
    orig_alpha = rgba[:, :, 3].copy()
    swatch_x = max(1, int(round(0.08 * w)))
    swatch_y = max(0, int(round(0.92 * h)))
    orig_swatch = rgba[swatch_y:, :swatch_x, :].copy()

    despiked = rgba[:, :, :3].copy()
    r = despiked[:, :, 0]
    despiked[:, :, 1] = np.minimum(despiked[:, :, 1], r * 0.72)
    despiked[:, :, 2] = np.minimum(despiked[:, :, 2], r * 0.78)

    despiked_img = Image.fromarray(np.clip(despiked, 0.0, 255.0).astype(np.uint8), mode="RGB")
    smooth = np.array(despiked_img.filter(ImageFilter.GaussianBlur(radius=14)), dtype=np.float32)
    blended = 0.90 * smooth + 0.10 * despiked

    anchor = np.array([48.0, 29.0, 30.0], dtype=np.float32)
    compressed = anchor[None, None, :] + (blended - anchor[None, None, :]) * 0.30

    out = rgba.copy()
    out[:, :, :3] = np.clip(compressed, 0.0, 255.0)
    out[:, :, 3] = orig_alpha
    out[swatch_y:, :swatch_x, :] = orig_swatch
    return Image.fromarray(out.astype(np.uint8), mode="RGBA")


def apply_layer2_texture_prep(manifest: dict[str, Any], staging_dir: Path) -> dict[str, Any]:
    """Run MD5-gated 石英式同源 texture softening strictly on staged files in staging_dir."""
    role_priority = {
        "face": soften_shiying_face,
        "iris": soften_shiying_iris,
        "skin": soften_shiying_body,
        "hair": soften_shiying_hair,
        "hair_bangs": soften_shiying_hair,
    }
    md5_sets = {
        "face": SHIYING_FACE_MD5_PREFIXES,
        "iris": SHIYING_IRIS_MD5_PREFIXES,
        "skin": SHIYING_BODY_MD5_PREFIXES,
        "hair": SHIYING_HAIR_MD5_PREFIXES,
        "hair_bangs": SHIYING_HAIR_MD5_PREFIXES,
    }
    action_names = {
        "face": "soften_shiying_face",
        "iris": "soften_shiying_iris",
        "skin": "soften_shiying_body",
        "hair": "soften_shiying_hair",
        "hair_bangs": "soften_shiying_hair",
    }

    priority_order = list(role_priority.keys())
    roles_by_path: dict[str, set[str]] = {}
    for mat in manifest.get("materials", []):
        role = mat.get("role", "")
        rel = (mat.get("base_texture") or "").replace("\\", "/")
        if not rel or role not in role_priority:
            continue
        roles_by_path.setdefault(rel, set()).add(role)

    applied: list[dict[str, str]] = []
    skipped_unknown_md5: list[dict[str, str]] = []
    staging_root = staging_dir.resolve()

    for rel, role_set in sorted(roles_by_path.items()):
        staged_path = (staging_root / rel).resolve()
        try:
            staged_path.relative_to(staging_root)
        except ValueError:
            continue
        if not staged_path.is_file():
            continue

        ordered_roles = [r for r in priority_order if r in role_set]
        md5_prefix = compute_file_md5_prefix(staged_path)
        role = next((r for r in ordered_roles if md5_prefix in md5_sets[r]), None)
        if role is None:
            skipped_unknown_md5.append({"texture": rel, "role": ordered_roles[0], "md5_prefix": md5_prefix})
            continue

        with Image.open(staged_path) as im:
            processed = role_priority[role](im)
        processed.save(staged_path)
        applied.append(
            {
                "texture": rel,
                "role": role,
                "md5_prefix": md5_prefix,
                "action": action_names[role],
            }
        )

    return {
        "layer2_triggered": len(applied) > 0,
        "applied": applied,
        "skipped_unknown_md5": skipped_unknown_md5,
    }
