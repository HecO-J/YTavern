"""Read VRM metadata and discover safe, self-contained outfit manifests."""

from __future__ import annotations

import base64
import copy
import json
import math
import re
import struct
from pathlib import Path
from typing import Any, Optional

_GLB_MAGIC = 0x46546C67
_GLB_JSON_CHUNK = 0x4E4F534A
_GLB_BIN_CHUNK = 0x004E4942
_REQUIRED_OUTFIT_KEYS = ("id", "name", "format", "asset_file")
_LOCAL_PATH = re.compile(
    r"[a-z]:\\|[a-z]:/(?!/)|\\\\|(?<!:)//|file:/|(?<![\w:/])/[^\s/]|/(?:users|home)/",
    re.IGNORECASE,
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


def public_outfit_scalar(value: Any) -> bool:
    """Reject the entire field if even part of its text discloses a local path."""
    if isinstance(value, str):
        return not _LOCAL_PATH.search(value) and not re.search(r"[\ud800-\udfff]", value)
    if isinstance(value, (int, float)):
        try:
            return math.isfinite(value)
        except OverflowError:
            return False
    return False


def public_outfit_tuning(raw: Any) -> dict[str, Any]:
    # stage_protocol imports the VRM reader. Reuse its enum and numeric rules
    # here only when projecting the catalog, preserving private Unity tuning.
    from backend.avatar.stage_protocol import OUTFIT_OVERRIDE_WHITELIST, sanitize_outfit_override

    result = {}
    if isinstance(raw, dict):
        for key in OUTFIT_OVERRIDE_WHITELIST.intersection(raw):
            try:
                result.update(sanitize_outfit_override({key: raw[key]}))
            except (ValueError, OverflowError):
                continue
    return result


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
    if "/" in oid or "\\" in oid or not public_outfit_scalar(oid):
        return None
    # Both the wardrobe and the avatar catalog expose these manifest fields.
    for key in ("name", "series", "description", "version", "vrm_version", "vram_budget_mb",
                "format", "body_type", "default_stance"):
        if key in entry and not public_outfit_scalar(entry[key]):
            del entry[key]
    if "format" not in entry:
        return None
    entry["id"] = oid
    entry["name"] = entry.get("name", oid).strip()
    entry["series"] = str(entry.get("series") or "").strip()
    entry["format"] = entry["format"].strip()
    entry["body_type"] = str(entry.get("body_type") or "standard").strip() or "standard"
    entry["default_stance"] = str(entry.get("default_stance") or "seated").strip() or "seated"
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


def discover_outfits(
    builtin_dir: Path,
    user_dir: Path,
    legacy_user_dir: Optional[Path],
    *,
    preferred: str,
    reference: str,
) -> list[dict[str, Any]]:
    """Prefer current user manifests over legacy and built-in entries sharing an ID."""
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

    return sorted(merged_by_id.values(), key=lambda item: _outfit_sort_key(item, preferred, reference))
