# -*- coding: utf-8 -*-
"""YousaStage semantic expression protocol, dual-root outfit loader, and WS event validation."""

from __future__ import annotations

import base64
import copy
import io
import json
import math
import secrets
import struct
import threading
from pathlib import Path
from typing import Any, Optional, Sequence

from PIL import Image

try:
    import qoi as _native_qoi
except ImportError:  # pragma: no cover - optional C acceleration
    _native_qoi = None

from backend.avatar.warudo_performance import EXPRESSIONS
from backend.core.character_pack import list_character_packs

UNITY_STAGE_ADAPTER = "unity_stage"
_default_pack = next((pack for pack in list_character_packs() if pack.is_default_pack), None)
DEFAULT_STAGE_OUTFIT_ID = _default_pack.default_stage_outfit_id if _default_pack else ""
DEFAULT_M1_OUTFIT_ID = _default_pack.reference_stage_outfit_id if _default_pack else ""
MAX_CLIENT_EVENT_BYTES = 4096
MAX_VRM_UPLOAD_BYTES = 120 * 1024 * 1024

_GLB_MAGIC = 0x46546C67
_GLB_JSON_CHUNK = 0x4E4F534A
_GLB_BIN_CHUNK = 0x004E4942
_MAX_QOI_PIXELS = 16_000_000
_MAX_THUMB_SOURCE_PIXELS = 64_000_000

_ALLOWED_CAMERA_PRESETS = frozenset({"stream_bust", "bust", "full"})
_ALLOWED_PHYSICS_MODES = frozenset({"full", "lite", "off"})
_OVERRIDE_FLOAT_BOUNDS: dict[str, tuple[float, float]] = {
    "offset_x_pct": (-35.0, 35.0),
    "offset_y_pct": (-25.0, 25.0),
    "zoom_scale": (0.65, 1.60),
    "light_intensity": (0.50, 1.50),
    "physics_stiffness": (0.20, 2.00),
}

OUTFIT_OVERRIDE_WHITELIST: frozenset[str] = frozenset(
    {
        "camera_preset",
        "offset_x_pct",
        "offset_y_pct",
        "zoom_scale",
        "light_intensity",
        "physics_mode",
        "physics_stiffness",
    }
)
UNITY_TUNING_WHITELIST: frozenset[str] = frozenset(
    {
        "camera_preset",
        "zoom_scale",
        "light_intensity",
        "physics_mode",
        "physics_stiffness",
    }
)
DEFAULT_OUTFIT_TUNING: dict[str, Any] = {
    "camera_preset": "stream_bust",
    "offset_x_pct": 22.0,
    "offset_y_pct": 0.0,
    "zoom_scale": 1.0,
    "light_intensity": 1.0,
    "physics_mode": "full",
    "physics_stiffness": 1.0,
}

_OVERRIDES_LOCK = threading.RLock()

QUALITY_PRESETS = ("hd60", "eco30", "uhd2k")
_VIEWPORT_LIMITS = {"hd60": (1080, 60), "eco30": (720, 30), "uhd2k": (1440, 60)}
ACTIVITY_STATES = ("foreground", "background", "hidden")


def compute_locked_16_9_viewport(display_height_px: int, quality_preset: str = "hd60") -> dict[str, int]:
    if type(display_height_px) is not int or display_height_px <= 0:
        raise ValueError("display_height must be a positive integer")
    if quality_preset not in QUALITY_PRESETS:
        raise ValueError("Unsupported quality preset")
    limit, fps = _VIEWPORT_LIMITS[quality_preset]
    # Exact 16:9 with both dimensions divisible by eight requires 128 x 72 steps.
    steps = max(7, (min(display_height_px, limit) + 36) // 72)
    height = steps * 72
    return {"width": steps * 128, "height": height, "fps": fps,
            "msaa": 8 if quality_preset == "hd60" and height <= 720 else 4}

STAGE_ACTIONS = ("greet", "happy", "think", "shy", "surprise")

ALLOWED_CLIENT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "playback",
        "stop",
        "presence",
        "interaction",
        "stage_action",
        "pointer_3d",
        "load_outfit",
        "set_tuning",
        "set_viewport",
        "activity_state",
        "window_mode",
        "hide",
    }
)

SEMANTIC_EXPRESSIONS: tuple[str, ...] = (
    "a",
    "i",
    "u",
    "e",
    "o",
    "blink",
    "joy_eyes",
    "nagomi",
    "brow_up",
    "brow_down",
    "nikori",
    "komaru",
    "angry",
    "brow_pinch",
    "corner_up",
    "corner_down",
    "mouth_closed",
)

LEGACY_TO_SEMANTIC: dict[str, str] = dict(zip(EXPRESSIONS, SEMANTIC_EXPRESSIONS))
assert len(SEMANTIC_EXPRESSIONS) == 17
assert len(LEGACY_TO_SEMANTIC) == 17
assert len(set(LEGACY_TO_SEMANTIC.values())) == 17

_REQUIRED_OUTFIT_KEYS = ("id", "name", "format", "asset_file")


def face_vector_to_semantic(face: Sequence[float]) -> dict[str, float]:
    """Convert a 17-channel Warudo expression vector into semantic channel weights."""
    if len(face) != len(SEMANTIC_EXPRESSIONS):
        raise ValueError(
            f"Expected {len(SEMANTIC_EXPRESSIONS)} expression channels, got {len(face)}"
        )
    return {key: float(value) for key, value in zip(SEMANTIC_EXPRESSIONS, face)}


def _atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON payload atomically via sibling temp file replacement."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _extract_override_patch(override_entry: Any) -> dict[str, Any]:
    """Normalize flat or nested {'tuning': ...} per-outfit override dict."""
    if not isinstance(override_entry, dict):
        return {}
    if "tuning" in override_entry:
        nested = override_entry["tuning"]
        return dict(nested) if isinstance(nested, dict) else {}
    return dict(override_entry)


def sanitize_outfit_override(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate and clamp a 7-key per-outfit tuning patch against Spec §5.5 rules."""
    if not isinstance(patch, dict):
        raise ValueError("Outfit override payload must be a JSON object")

    cleaned: dict[str, Any] = {}
    for key, val in patch.items():
        if not isinstance(key, str) or key not in OUTFIT_OVERRIDE_WHITELIST:
            raise ValueError(f"Unsupported outfit override key: {key!r}")

        if key == "camera_preset":
            if not isinstance(val, str):
                raise ValueError("camera_preset must be a string")
            norm = val.strip().lower()
            if norm not in _ALLOWED_CAMERA_PRESETS:
                raise ValueError(f"Unsupported camera_preset: {val!r}")
            cleaned[key] = norm
        elif key == "physics_mode":
            if not isinstance(val, str):
                raise ValueError("physics_mode must be a string")
            norm = val.strip().lower()
            if norm not in _ALLOWED_PHYSICS_MODES:
                raise ValueError(f"Unsupported physics_mode: {val!r}")
            cleaned[key] = norm
        else:
            lo, hi = _OVERRIDE_FLOAT_BOUNDS[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"{key} must be a finite number")
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"{key} must be finite")
            cleaned[key] = round(max(lo, min(hi, fval)), 4)

    return cleaned


def patch_outfit_override(
    overrides_file: Path,
    outfit_id: str,
    patch: dict[str, Any],
    legacy_file: Optional[Path] = None,
) -> dict[str, Any]:
    """Atomically validate and merge a 7-key override patch for one outfit."""
    oid = str(outfit_id or "").strip()
    if not oid:
        raise ValueError("outfit_id must be non-empty")
    cleaned = sanitize_outfit_override(patch)

    with _OVERRIDES_LOCK:
        data = _load_overrides_map(overrides_file)
        existing = _extract_override_patch(data.get(oid, _load_overrides_map(legacy_file).get(oid)))
        merged = {**existing, **cleaned}
        if merged:
            data[oid] = merged
            _atomic_write_json(overrides_file, data)
        return dict(merged)


def delete_outfit_override(overrides_file: Path, outfit_id: str, legacy_file: Optional[Path] = None) -> bool:
    """Atomically remove one outfit entry from outfit_overrides.json."""
    oid = str(outfit_id or "").strip()
    if not oid:
        return False

    with _OVERRIDES_LOCK:
        data = _load_overrides_map(overrides_file)
        if oid in _load_overrides_map(legacy_file):
            data[oid] = {}  # An explicit reset shadows the flat legacy entry.
            _atomic_write_json(overrides_file, data)
            return True
        if oid not in data:
            return False
        del data[oid]
        _atomic_write_json(overrides_file, data)
        return True


def resolve_default_outfit_id(outfits: Sequence[dict[str, Any]]) -> str:
    """Pick the declared default, then its reference outfit, then the first available outfit."""
    ids = [str(item.get("id") or "").strip() for item in outfits if isinstance(item, dict)]
    if DEFAULT_STAGE_OUTFIT_ID in ids:
        return DEFAULT_STAGE_OUTFIT_ID
    if DEFAULT_M1_OUTFIT_ID in ids:
        return DEFAULT_M1_OUTFIT_ID
    for oid in ids:
        if oid:
            return oid
    return DEFAULT_M1_OUTFIT_ID


def crop_thumbnail_rgba_256(
    rgba_img: Image.Image,
    size: int = 256,
    top_pad_ratio: float = 0.08,
) -> Image.Image:
    """Crop an opaque embedded thumbnail or transparent QOI capture into a 256x256 RGBA image."""
    if size <= 0:
        raise ValueError(f"size must be positive, got {size}")

    rgba = rgba_img if rgba_img.mode == "RGBA" else rgba_img.convert("RGBA")
    w, h = rgba.size
    if w <= 0 or h <= 0:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))

    alpha_min, alpha_max = rgba.getchannel("A").getextrema()
    if alpha_max <= 16:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))

    # Opaque embedded VRM thumbnails: center-crop to square and resize without adding transparent borders.
    if alpha_min > 16:
        side = min(w, h)
        left = (w - side) // 2
        upper = (h - side) // 2
        square = rgba if (w == h) else rgba.crop((left, upper, left + side, upper + side))
        if square.size != (size, size):
            return square.resize((size, size), Image.Resampling.LANCZOS)
        return square.copy()

    # Transparent stage capture: head-and-shoulders framing using alpha > 16 foreground bounds.
    bbox = rgba.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    if bbox is None:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))

    x0, y0, x1, y1 = bbox
    cx = (x0 + x1) / 2.0
    raw_side = max((x1 - x0) * 1.18, (y1 - y0) * 0.62)
    min_dim = float(min(w, h))
    side_f = max(min(240.0, min_dim), min(raw_side, min_dim))
    top = y0 - side_f * top_pad_ratio

    side_px = max(1, int(round(side_f)))
    left = int(round(cx - side_f / 2.0))
    upper = int(round(top))
    right = left + side_px
    lower = upper + side_px

    canvas = Image.new("RGBA", (side_px, side_px), (0, 0, 0, 0))
    ix0, iy0 = max(0, left), max(0, upper)
    ix1, iy1 = min(w, right), min(h, lower)
    if ix1 > ix0 and iy1 > iy0:
        patch = rgba.crop((ix0, iy0, ix1, iy1))
        canvas.paste(patch, (ix0 - left, iy0 - upper))

    if side_px == size:
        return canvas
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def extract_cropped_thumbnail_png(image_bytes: bytes, size: int = 256) -> Optional[bytes]:
    """Decode embedded thumbnail image bytes and encode a cropped 256x256 RGBA PNG."""
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            if img.width <= 0 or img.height <= 0 or img.width * img.height > _MAX_THUMB_SOURCE_PIXELS:
                return None
            cropped = crop_thumbnail_rgba_256(img, size=size)
        out = io.BytesIO()
        cropped.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        return None


def decode_qoi_rgba(data: bytes) -> Image.Image:
    """Decode a QOI RGBA binary frame into a Pillow RGBA Image (native C when available)."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 22 or bytes(data[:4]) != b"qoif":
        raise ValueError("Invalid QOI header")
    w = int.from_bytes(data[4:8], "big")
    h = int.from_bytes(data[8:12], "big")
    channels = data[12]
    if w <= 0 or h <= 0 or w * h > _MAX_QOI_PIXELS or channels not in (3, 4):
        raise ValueError(f"Unsupported QOI dimensions/channels: {w}x{h}x{channels}")

    if _native_qoi is not None:
        try:
            arr = _native_qoi.decode(bytes(data))
            if arr.ndim == 3 and arr.shape[0] == h and arr.shape[1] == w:
                if arr.shape[2] == 4:
                    return Image.fromarray(arr, mode="RGBA")
                if arr.shape[2] == 3:
                    return Image.fromarray(arr, mode="RGB").convert("RGBA")
        except Exception:
            pass

    total = w * h
    out = bytearray(total * 4)
    index = [[0, 0, 0, 0] for _ in range(64)]
    r = g = b = 0
    a = 255
    pos = 14
    end = len(data) - 8
    px = 0

    while px < total and pos < end:
        b1 = data[pos]
        pos += 1
        if b1 == 0xFE:
            if pos + 3 > end:
                break
            r, g, b = data[pos], data[pos + 1], data[pos + 2]
            pos += 3
        elif b1 == 0xFF:
            if pos + 4 > end:
                break
            r, g, b, a = data[pos], data[pos + 1], data[pos + 2], data[pos + 3]
            pos += 4
        else:
            tag = b1 & 0xC0
            if tag == 0x00:
                r, g, b, a = index[b1 & 0x3F]
            elif tag == 0x40:
                r = (r + ((b1 >> 4) & 0x03) - 2) & 0xFF
                g = (g + ((b1 >> 2) & 0x03) - 2) & 0xFF
                b = (b + (b1 & 0x03) - 2) & 0xFF
            elif tag == 0x80:
                if pos >= end:
                    break
                vg = (b1 & 0x3F) - 32
                b2 = data[pos]
                pos += 1
                r = (r + vg - 8 + ((b2 >> 4) & 0x0F)) & 0xFF
                g = (g + vg) & 0xFF
                b = (b + vg - 8 + (b2 & 0x0F)) & 0xFF
            else:
                run = (b1 & 0x3F) + 1
                for _ in range(run):
                    if px >= total:
                        break
                    off = px * 4
                    out[off] = r
                    out[off + 1] = g
                    out[off + 2] = b
                    out[off + 3] = a
                    px += 1
                continue

        idx = (r * 3 + g * 5 + b * 7 + a * 11) & 63
        index[idx] = [r, g, b, a]
        off = px * 4
        out[off] = r
        out[off + 1] = g
        out[off + 2] = b
        out[off + 3] = a
        px += 1

    return Image.frombytes("RGBA", (w, h), bytes(out))


def _extract_gltf_image_bytes(
    gltf: dict[str, Any],
    bin_chunk: Optional[memoryview],
    image_index: Any,
) -> Optional[bytes]:
    """Extract embedded PNG/JPEG bytes referenced by a glTF image index via bufferView or data URI."""
    if isinstance(image_index, bool) or not isinstance(image_index, int):
        return None
    images = gltf.get("images")
    if not isinstance(images, list) or not (0 <= image_index < len(images)):
        return None
    img_obj = images[image_index]
    if not isinstance(img_obj, dict):
        return None

    bv_idx = img_obj.get("bufferView")
    if not isinstance(bv_idx, bool) and isinstance(bv_idx, int):
        buffer_views = gltf.get("bufferViews")
        if bin_chunk is None or not isinstance(buffer_views, list) or not (0 <= bv_idx < len(buffer_views)):
            return None
        bv = buffer_views[bv_idx]
        if not isinstance(bv, dict) or bv.get("buffer", 0) != 0:
            return None
        byte_offset = bv.get("byteOffset", 0)
        byte_length = bv.get("byteLength")
        if (
            isinstance(byte_offset, bool)
            or not isinstance(byte_offset, int)
            or isinstance(byte_length, bool)
            or not isinstance(byte_length, int)
            or byte_offset < 0
            or byte_length <= 0
            or byte_offset + byte_length > len(bin_chunk)
        ):
            return None
        return bytes(bin_chunk[byte_offset : byte_offset + byte_length])

    uri = img_obj.get("uri")
    if isinstance(uri, str) and uri.startswith("data:") and "," in uri:
        header, payload = uri.split(",", 1)
        if ";base64" not in header.lower():
            return None
        try:
            return base64.b64decode(payload, validate=True)
        except Exception:
            return None

    return None


def parse_vrm_glb_metadata(raw: bytes) -> dict[str, Any]:
    """Validate GLB magic/chunks and extract VRM 0.x / 1.0 title and optional embedded thumbnail."""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ValueError("VRM payload must be bytes")
    view = memoryview(raw)
    if len(view) < 20:
        raise ValueError("文件过小，不是合法的 GLB/VRM 文件")

    magic, version, total_length = struct.unpack_from("<III", view, 0)
    if magic != _GLB_MAGIC:
        raise ValueError("非法文件头：不是标准 GLB (glTF) 格式")
    if version != 2:
        raise ValueError(f"不支持的 GLB 版本: {version}")
    if total_length < 20 or total_length > len(view):
        raise ValueError("GLB 文件长度损坏或已截断")

    chunk0_len, chunk0_type = struct.unpack_from("<II", view, 12)
    if chunk0_type != _GLB_JSON_CHUNK or chunk0_len == 0 or 20 + chunk0_len > total_length:
        raise ValueError("缺少合法的 GLB JSON Chunk")

    try:
        json_text = bytes(view[20 : 20 + chunk0_len]).decode("utf-8").rstrip("\x00 \t\r\n")
        gltf = json.loads(json_text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("GLB JSON Chunk 解析失败") from exc
    if not isinstance(gltf, dict):
        raise ValueError("GLB JSON 根节点必须为对象")

    bin_chunk: Optional[memoryview] = None
    offset = 20 + chunk0_len
    while offset + 8 <= total_length:
        c_len, c_type = struct.unpack_from("<II", view, offset)
        if offset + 8 + c_len > total_length:
            raise ValueError("GLB BIN Chunk 已截断")
        if c_type == _GLB_BIN_CHUNK and bin_chunk is None:
            bin_chunk = view[offset + 8 : offset + 8 + c_len]
        offset += 8 + c_len

    extensions = gltf.get("extensions")
    if not isinstance(extensions, dict):
        raise ValueError("该 GLB 文件不包含 VRM 0.x 或 VRM 1.0 扩展头")

    vrm1_ext = extensions.get("VRMC_vrm")
    vrm0_ext = extensions.get("VRM")
    if isinstance(vrm1_ext, dict):
        spec = "vrm1"
        vrm_version = "1.0"
        meta = vrm1_ext.get("meta") if isinstance(vrm1_ext.get("meta"), dict) else {}
        title = str(meta.get("name") or "").strip()
        thumb_img_idx = meta.get("thumbnailImage")
    elif isinstance(vrm0_ext, dict):
        spec = "vrm0"
        vrm_version = "0.x"
        meta = vrm0_ext.get("meta") if isinstance(vrm0_ext.get("meta"), dict) else {}
        title = str(meta.get("title") or "").strip()
        thumb_img_idx = None
        tex_idx = meta.get("texture")
        textures = gltf.get("textures")
        if (
            not isinstance(tex_idx, bool)
            and isinstance(tex_idx, int)
            and isinstance(textures, list)
            and 0 <= tex_idx < len(textures)
            and isinstance(textures[tex_idx], dict)
        ):
            thumb_img_idx = textures[tex_idx].get("source")
    else:
        raise ValueError("该 GLB 文件不包含 VRM 0.x (VRM) 或 VRM 1.0 (VRMC_vrm) 扩展头")

    thumb_bytes = _extract_gltf_image_bytes(gltf, bin_chunk, thumb_img_idx)
    return {
        "spec": spec,
        "vrm_version": vrm_version,
        "title": title,
        "thumbnail_bytes": thumb_bytes,
    }


def _load_outfit_manifest(outfit_dir: Path, source: str) -> Optional[dict[str, Any]]:
    """Read and validate one outfit folder manifest without mutating on-disk JSON."""
    manifest_path = outfit_dir / "outfit.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None

    for key in _REQUIRED_OUTFIT_KEYS:
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip():
            return None

    asset_file = raw["asset_file"].strip()
    if Path(asset_file).is_absolute():
        return None

    resolved_dir = outfit_dir.resolve()
    resolved_asset = (resolved_dir / asset_file).resolve()
    try:
        resolved_asset.relative_to(resolved_dir)
    except ValueError:
        return None
    if not resolved_asset.is_file():
        return None

    entry = copy.deepcopy(raw)
    oid = raw["id"].strip()
    entry["id"] = oid
    entry["name"] = raw["name"].strip()
    entry["series"] = str(raw.get("series") or "").strip()
    entry["format"] = raw["format"].strip()
    entry["body_type"] = str(raw.get("body_type") or "standard").strip() or "standard"
    entry["default_stance"] = str(raw.get("default_stance") or "seated").strip() or "seated"
    entry["asset_file"] = asset_file
    entry["asset_path"] = str(resolved_asset)
    entry["outfit_dir"] = str(resolved_dir)
    entry["source"] = source
    entry["thumb_url"] = f"/api/stage/outfits/{oid}/thumb" if (resolved_dir / "thumb.png").is_file() else ""
    entry["has_override"] = False

    raw_tuning = dict(raw["tuning"]) if isinstance(raw.get("tuning"), dict) else {}
    default_tuning = {**DEFAULT_OUTFIT_TUNING, **raw_tuning}
    for key, default_val in DEFAULT_OUTFIT_TUNING.items():
        if default_tuning.get(key) is None:
            default_tuning[key] = default_val
    entry["default_tuning"] = default_tuning
    entry["tuning"] = copy.deepcopy(default_tuning)
    return entry


def _load_overrides_map(overrides_file: Path) -> dict[str, Any]:
    """Load per-outfit tuning overrides; return empty dict if missing or corrupted."""
    if not overrides_file or not overrides_file.is_file():
        return {}
    try:
        with _OVERRIDES_LOCK:
            parsed = json.loads(overrides_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _outfit_sort_key(entry: dict[str, Any], preferred: str, reference: str) -> tuple[int, str, str]:
    """List the preferred outfit first and the reference outfit last."""
    oid = entry["id"]
    if oid == preferred:
        return (0, "", oid)
    if oid == reference:
        return (3, "", oid)
    if entry.get("source") == "builtin":
        return (1, str(entry.get("series") or ""), oid)
    return (2, str(entry.get("series") or ""), oid)


def load_merged_outfits(
    builtin_dir: Path,
    user_dir: Path,
    overrides_file: Path,
    *,
    legacy_user_dir: Optional[Path] = None,
    legacy_overrides: Optional[Path] = None,
    preferred_id: Optional[str] = None,
    reference_id: str = DEFAULT_M1_OUTFIT_ID,
) -> list[dict[str, Any]]:
    """Merge read-only built-in outfits with writable user outfits and tuning overrides."""
    merged_by_id: dict[str, dict[str, Any]] = {}

    for root_dir, source in ((builtin_dir, "builtin"), (legacy_user_dir, "user"), (user_dir, "user")):
        if not root_dir or not root_dir.is_dir():
            continue
        for sub in sorted((p for p in root_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
            if sub.resolve().parent != root_dir.resolve() or sub.is_symlink():
                continue
            entry = _load_outfit_manifest(sub, source)
            if entry is not None:
                merged_by_id[entry["id"]] = entry

    overrides = _load_overrides_map(legacy_overrides) if legacy_overrides else {}
    overrides.update(_load_overrides_map(overrides_file))
    for outfit_id, entry in merged_by_id.items():
        patch = _extract_override_patch(overrides.get(outfit_id))
        if patch:
            entry["tuning"] = {**entry["default_tuning"], **copy.deepcopy(patch)}
            entry["has_override"] = True

    preferred = DEFAULT_STAGE_OUTFIT_ID if preferred_id is None else preferred_id
    ordered = sorted(merged_by_id.values(), key=lambda item: _outfit_sort_key(item, preferred, reference_id))
    ids = [item["id"] for item in ordered]
    recommended_id = (resolve_default_outfit_id(ordered) if preferred_id is None
                      else preferred_id if preferred_id in ids else next(iter(ids), ""))
    for item in ordered:
        item["is_reference"] = item["id"] == reference_id
        item["recommended"] = bool(ordered and item["id"] == recommended_id)
    return ordered


def validate_client_event(raw: str) -> dict[str, Any]:
    """Validate and parse an inbound stage WebSocket client JSON event."""
    if not isinstance(raw, str):
        raise ValueError("Client event payload must be a string")
    if len(raw) > MAX_CLIENT_EVENT_BYTES or len(raw.encode("utf-8")) > MAX_CLIENT_EVENT_BYTES:
        raise ValueError(f"Client event payload exceeds {MAX_CLIENT_EVENT_BYTES} bytes")

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ValueError("Client event payload is not valid JSON") from exc

    if not isinstance(payload, dict):
        raise ValueError("Client event payload must be a JSON object")

    event_type = payload.get("type")
    if not isinstance(event_type, str) or event_type not in ALLOWED_CLIENT_EVENT_TYPES:
        raise ValueError(f"Unsupported client event type: {event_type!r}")

    if event_type == "stage_action":
        if payload.keys() != {"type", "action"} or payload.get("action") not in STAGE_ACTIONS:
            raise ValueError("Invalid stage action")
    elif event_type == "set_viewport":
        if payload.keys() - {"type", "display_height", "quality_preset", "activity"}:
            raise ValueError("Unexpected viewport field")
        compute_locked_16_9_viewport(payload.get("display_height"), payload.get("quality_preset", "hd60"))
        if "activity" in payload and payload["activity"] not in ACTIVITY_STATES:
            raise ValueError("Unsupported activity")
    elif event_type == "activity_state":
        if payload.keys() != {"type", "activity"} or payload["activity"] not in ACTIVITY_STATES:
            raise ValueError("Invalid activity_state")
    return payload
