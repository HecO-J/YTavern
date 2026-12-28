# -*- coding: utf-8 -*-
"""Stage protocol, quality presets, outfit tuning and WebSocket event validation."""

from __future__ import annotations

import base64 as base64
import copy
import io as io
import json
import math
import secrets
import struct as struct
import threading
from pathlib import Path
from typing import Any, Optional, Sequence

from PIL import Image as Image

from backend.avatar.qoi_codec import (
    _MAX_QOI_PIXELS as _MAX_QOI_PIXELS,
    decode_qoi_rgba as decode_qoi_rgba,
)
from backend.avatar.stage_thumbnails import (
    _MAX_THUMB_SOURCE_PIXELS as _MAX_THUMB_SOURCE_PIXELS,
    crop_thumbnail_rgba_256 as crop_thumbnail_rgba_256,
    extract_cropped_thumbnail_png as extract_cropped_thumbnail_png,
)
from backend.avatar.vrm_metadata import (
    DEFAULT_OUTFIT_TUNING as DEFAULT_OUTFIT_TUNING,
    _GLB_BIN_CHUNK as _GLB_BIN_CHUNK,
    _GLB_JSON_CHUNK as _GLB_JSON_CHUNK,
    _GLB_MAGIC as _GLB_MAGIC,
    _REQUIRED_OUTFIT_KEYS as _REQUIRED_OUTFIT_KEYS,
    discover_outfits as _discover_outfits,
    parse_vrm_glb_metadata as parse_vrm_glb_metadata,
)
from backend.avatar.warudo_performance import EXPRESSIONS
from backend.core.character_pack import list_character_packs

UNITY_STAGE_ADAPTER = "unity_stage"
_default_pack = next((pack for pack in list_character_packs() if pack.is_default_pack), None)
DEFAULT_STAGE_OUTFIT_ID = _default_pack.default_stage_outfit_id if _default_pack else ""
DEFAULT_M1_OUTFIT_ID = _default_pack.reference_stage_outfit_id if _default_pack else ""
MAX_CLIENT_EVENT_BYTES = 4096
MAX_VRM_UPLOAD_BYTES = 120 * 1024 * 1024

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
    preferred = DEFAULT_STAGE_OUTFIT_ID if preferred_id is None else preferred_id
    ordered = _discover_outfits(
        builtin_dir, user_dir, legacy_user_dir, preferred=preferred, reference=reference_id,
    )
    overrides = _load_overrides_map(legacy_overrides) if legacy_overrides else {}
    overrides.update(_load_overrides_map(overrides_file))
    for entry in ordered:
        patch = _extract_override_patch(overrides.get(entry["id"]))
        if patch:
            entry["tuning"] = {**entry["default_tuning"], **copy.deepcopy(patch)}
            entry["has_override"] = True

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
