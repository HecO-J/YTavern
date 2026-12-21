# -*- coding: utf-8 -*-
"""Loopback WebSocket control/QOI stream relay and status endpoints for YousaStage."""

from __future__ import annotations

import asyncio
from email.parser import BytesParser
from email.policy import default as default_email_policy
import io
import json
import math
from pathlib import Path
import re
import secrets
import shutil
import time
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from PIL import Image

try:
    from websockets.exceptions import ConnectionClosed
except ImportError:  # Uvicorn can also run with its wsproto backend.
    ConnectionClosed = WebSocketDisconnect

from backend.avatar.stage_protocol import (
    DEFAULT_OUTFIT_TUNING,
    DEFAULT_STAGE_OUTFIT_ID,
    MAX_CLIENT_EVENT_BYTES,
    MAX_VRM_UPLOAD_BYTES,
    UNITY_TUNING_WHITELIST,
    decode_qoi_rgba,
    delete_outfit_override,
    extract_cropped_thumbnail_png,
    load_merged_outfits,
    parse_vrm_glb_metadata,
    patch_outfit_override,
    resolve_default_outfit_id,
    sanitize_outfit_override,
    validate_client_event,
)
from backend.core.config_manager import _CONFIG_LOCK, load_user_config, save_user_config
from backend.core.security import read_bounded_body
from backend.core.paths import (
    BUILTIN_STAGE_OUTFITS_DIR,
    STAGE_OVERRIDES_FILE,
    USER_STAGE_OUTFITS_DIR,
)

router = APIRouter(prefix="/api/stage", tags=["stage"])

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ALLOWED_CLIENT_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testclient"})
_ALLOWED_WINDOW_MODES = frozenset({"embedded", "sleep", "desktop_pet"})
_ALLOWED_POINTER_PHASES = frozenset({"hover", "tap", "start", "hold", "end"})
_WS_EXTRA_SCALAR_TUNING_KEYS = frozenset({
    "brightness",
    "fov",
    "cam_fov",
    "idle_smile",
    "idle_brow_up",
    "idle_eye_open",
    "idle_eye_relax",
    "head_pitch_bias",
    "motion_scale",
})
_WS_EXTRA_VEC3_TUNING_KEYS = frozenset({"cam_pos", "cam_look"})
_MULTIPART_ENVELOPE_ALLOWANCE = 256 * 1024


def _sanitize_ws_tuning_payload(raw: dict[str, Any]) -> dict[str, Any]:
    json.dumps(raw, allow_nan=False)
    override_part = {k: v for k, v in raw.items() if k in UNITY_TUNING_WHITELIST}
    cleaned = sanitize_outfit_override(override_part) if override_part else {}
    for key, value in raw.items():
        if key in UNITY_TUNING_WHITELIST:
            continue
        if key in _WS_EXTRA_SCALAR_TUNING_KEYS:
            if not _is_finite_number(value):
                raise ValueError(f"Invalid scalar tuning value for {key}")
            cleaned[key] = float(value)
        elif key in _WS_EXTRA_VEC3_TUNING_KEYS:
            if not isinstance(value, list) or len(value) != 3 or not all(_is_finite_number(x) for x in value):
                raise ValueError(f"Invalid vec3 tuning value for {key}")
            cleaned[key] = [float(x) for x in value]
    return cleaned


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def _is_allowed_loopback_request(client: Any, headers: Mapping[str, str]) -> bool:
    """Enforce loopback-only access and exact Origin/Host matching for stage HTTP and WS."""
    if client is not None and client.host not in _ALLOWED_CLIENT_HOSTS:
        return False
    host = headers.get("host", "")
    if not host or any(ch.isspace() for ch in host):
        return False
    try:
        parsed_host = urlsplit("//" + host)
        _ = parsed_host.port
    except ValueError:
        return False
    if (
        parsed_host.username is not None
        or parsed_host.password is not None
        or parsed_host.path
        or parsed_host.query
        or parsed_host.fragment
        or parsed_host.hostname not in _LOOPBACK_HOSTS
    ):
        return False

    origin = headers.get("origin")
    if origin is not None:
        try:
            parsed_origin = urlsplit(origin)
        except ValueError:
            return False
        if (
            parsed_origin.scheme not in ("http", "https")
            or parsed_origin.username is not None
            or parsed_origin.password is not None
            or parsed_origin.netloc.lower() != host.lower()
        ):
            return False
    return True


def _is_allowed_ws_client(socket: WebSocket) -> bool:
    if socket.scope.get("tavern_remote_listener"):
        return socket.scope.get("tavern_remote_device") is not None
    return _is_allowed_loopback_request(socket.client, socket.headers)


def _is_allowed_http_client(request: Request) -> bool:
    return _is_allowed_loopback_request(request.client, request.headers)


def _require_loopback_http(request: Request, *, require_peer: bool = False) -> None:
    if request.scope.get("tavern_remote_listener"):
        if request.scope.get("tavern_remote_device") is not None:
            return
        raise HTTPException(status_code=403, detail="请先扫码或输入配对码连接本机酒馆")
    if (require_peer and (not request.client or request.client.host not in _LOOPBACK_HOSTS)
            or not _is_allowed_http_client(request)):
        raise HTTPException(status_code=403, detail="仅允许本地回环访问")


def encode_qoi_to_remote_webp(qoi_bytes: bytes, max_width: int = 540, quality: int = 72) -> bytes:
    """Decode a QOI RGBA frame, downscale proportionally if wider than max_width, and encode as lossy RGBA WebP."""
    img = decode_qoi_rgba(qoi_bytes)
    try:
        if img.mode != "RGBA":
            converted = img.convert("RGBA")
            img.close()
            img = converted
        target_max_width = max(1, int(max_width))
        target_quality = max(1, min(100, int(quality)))
        if img.width > target_max_width:
            scaled_height = max(1, int(round(img.height * (target_max_width / img.width))))
            resized = img.resize((target_max_width, scaled_height), Image.Resampling.BILINEAR)
            img.close()
            img = resized
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=target_quality, method=0)
        return buf.getvalue()
    finally:
        img.close()


def _bounded_int(raw_val: Any, default: int, lo: int, hi: int) -> int:
    try:
        val = int(default if isinstance(raw_val, bool) else raw_val)
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))


def _parse_stream_mode(
    raw: str,
    current_format: str,
    current_max_width: int,
    current_fps: int,
    current_quality: int,
) -> tuple[str, int, int, int]:
    payload_text = raw[len("stream_mode:"):].strip()
    try:
        data = json.loads(payload_text, parse_constant=_reject_non_finite_json)
    except ValueError as exc:
        raise ValueError("Invalid stream_mode JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("stream_mode payload must be a JSON object")
    unknown = set(data.keys()) - {"format", "max_width", "fps", "quality"}
    if unknown:
        raise ValueError(f"Unsupported stream_mode fields: {sorted(unknown)}")

    fmt = current_format
    if "format" in data:
        raw_fmt = data["format"]
        if not isinstance(raw_fmt, str) or raw_fmt not in ("webp", "qoi"):
            raise ValueError("Unsupported stream_mode format")
        fmt = raw_fmt

    max_width = current_max_width
    if "max_width" in data:
        val = data["max_width"]
        if isinstance(val, bool) or not isinstance(val, int) or not (240 <= val <= 1280):
            raise ValueError("stream_mode max_width must be between 240 and 1280")
        max_width = val

    fps = current_fps
    if "fps" in data:
        val = data["fps"]
        if isinstance(val, bool) or not isinstance(val, int) or not (5 <= val <= 30):
            raise ValueError("stream_mode fps must be between 5 and 30")
        fps = val

    quality = current_quality
    if "quality" in data:
        val = data["quality"]
        if isinstance(val, bool) or not isinstance(val, int) or not (40 <= val <= 95):
            raise ValueError("stream_mode quality must be between 40 and 95")
        quality = val

    return fmt, max_width, fps, quality


def _stage_paths(request: Request) -> tuple[Any, Path, Path, Path]:
    proc = getattr(request.app.state, "unity_stage", None)
    if (
        proc is not None
        and hasattr(proc, "builtin_outfits_dir")
        and hasattr(proc, "user_outfits_dir")
        and hasattr(proc, "overrides_file")
    ):
        return proc, proc.builtin_outfits_dir, proc.user_outfits_dir, proc.overrides_file
    return proc, BUILTIN_STAGE_OUTFITS_DIR, USER_STAGE_OUTFITS_DIR, STAGE_OVERRIDES_FILE


def _list_outfits(proc: Any, builtin_dir: Path, user_dir: Path, overrides_file: Path) -> list[dict[str, Any]]:
    if proc is not None and hasattr(proc, "list_outfits"):
        return proc.list_outfits()
    return load_merged_outfits(builtin_dir, user_dir, overrides_file)


def _outfit_edit_paths(request: Request) -> tuple[Any, Path, Path, Path]:
    pack_id = request.query_params.get("pack")
    if pack_id is not None and pack_id != request.app.state.rt.active_pack.id:
        raise HTTPException(409, "角色已切换，请刷新后再试。")
    return _stage_paths(request)


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {token}")


def _sanitize_vrm_filename(raw_filename: str) -> tuple[str, str]:
    basename = (raw_filename or "").replace("\\", "/").split("/")[-1].strip()
    parsed = Path(basename)
    if not basename or parsed.suffix.lower() != ".vrm":
        raise HTTPException(status_code=400, detail="仅支持上传 .vrm 格式模型文件")
    stem = parsed.stem.strip()
    slug = re.sub(r"[^a-z0-9_-]+", "_", stem.lower()).strip("_-")[:32].strip("_-") or "model"
    return stem or slug, slug


async def _read_bounded_request_bytes(request: Request, limit_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > limit_bytes:
                raise HTTPException(status_code=413, detail="VRM 文件超过 120 MiB 上限")
        except ValueError:
            pass

    chunks: list[bytes] = []
    bytes_read = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        bytes_read += len(chunk)
        if bytes_read > limit_bytes:
            raise HTTPException(status_code=413, detail="VRM 文件超过 120 MiB 上限")
        chunks.append(chunk)
    return b"".join(chunks)


async def _extract_vrm_upload(request: Request, filename: str) -> tuple[str, bytes]:
    content_type = request.headers.get("content-type", "")
    is_multipart = content_type.lower().startswith("multipart/form-data")
    if is_multipart:
        raw_body = await _read_bounded_request_bytes(
            request,
            MAX_VRM_UPLOAD_BYTES + _MULTIPART_ENVELOPE_ALLOWANCE,
        )
        header_prefix = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
            "latin-1",
            errors="ignore",
        )
        msg = BytesParser(policy=default_email_policy).parsebytes(header_prefix + raw_body)
        if not msg.is_multipart():
            raise HTTPException(status_code=400, detail="无效的 multipart 上传内容")

        chosen_part = None
        for part in msg.iter_parts():
            if part.get_param("name", header="content-disposition") == "file":
                chosen_part = part
                break
            if chosen_part is None and part.get_filename():
                chosen_part = part
        if chosen_part is None:
            raise HTTPException(status_code=400, detail="上传表单中缺少 file 字段")
        if chosen_part.is_multipart():
            raise HTTPException(status_code=400, detail="不支持嵌套 multipart 文件字段")

        effective_name = chosen_part.get_filename() or filename
        vrm_bytes = chosen_part.get_payload(decode=True)
        if vrm_bytes is None:
            raw_content = chosen_part.get_content()
            vrm_bytes = raw_content.encode("utf-8") if isinstance(raw_content, str) else bytes(raw_content or b"")
        if len(vrm_bytes) > MAX_VRM_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="VRM 文件超过 120 MiB 上限")
        return effective_name, vrm_bytes

    _sanitize_vrm_filename(filename)
    vrm_bytes = await _read_bounded_request_bytes(request, MAX_VRM_UPLOAD_BYTES)
    return filename, vrm_bytes


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    """Return Unity stage player status and StageDirector telemetry without lazy-starting."""
    _require_loopback_http(request)
    proc = request.app.state.unity_stage
    director = request.app.state.stage_director
    pstats = proc.stats()
    return {
        "available": bool(pstats.get("available")),
        "running": bool(pstats.get("running")),
        "mode": str(pstats.get("mode", "sleep")),
        "active_outfit_id": str(pstats.get("active_outfit_id") or ""),
        "player_stats": pstats,
        "director": director.stats(),
    }


@router.post("/sleep")
async def sleep_stage(request: Request, payload: Optional[dict] = None) -> dict:
    _require_loopback_http(request, require_peer=True)
    proc = request.app.state.unity_stage
    payload = {} if payload is None else payload
    sleep = payload.get("sleep", True)
    if type(sleep) is not bool or payload.keys() - {"sleep"}:
        raise HTTPException(400, "sleep 必须为布尔值")
    if sleep:
        await proc.sleep()
    else:
        await proc.wake()
    return proc.stats()


@router.post("/restart")
async def restart_stage(request: Request) -> dict:
    _require_loopback_http(request, require_peer=True)
    proc = request.app.state.unity_stage
    if not await proc.restart():
        raise HTTPException(503, proc.stats()["error"] or "舞台未就绪")
    return proc.stats()


async def _apply_viewport_event(proc, event, owner):
    if event["type"] == "set_viewport":
        await proc.set_viewport(event["display_height"], event.get("quality_preset", "hd60"), event.get("activity"), owner=owner)
    elif event["type"] == "activity_state":
        await proc.set_activity_state(event["activity"], owner=owner)
    else:
        raise ValueError("Unsupported stream event")


@router.get("/outfits")
async def outfits(request: Request) -> dict[str, Any]:
    """Return merged built-in and user outfits with per-outfit overrides applied."""
    _require_loopback_http(request)
    proc, builtin_dir, user_dir, overrides_file = _stage_paths(request)
    merged = _list_outfits(proc, builtin_dir, user_dir, overrides_file)
    return {"outfits": merged}


@router.get("/outfits/{outfit_id}/thumb")
async def outfit_thumb(request: Request, outfit_id: str) -> Response:
    """Serve an outfit's 256x256 PNG thumbnail from its verified directory."""
    _require_loopback_http(request)
    if "pack" in request.query_params and request.query_params["pack"] != request.app.state.rt.active_pack.id:
        raise HTTPException(status_code=404, detail="角色已切换")
    proc, builtin_dir, user_dir, overrides_file = _stage_paths(request)
    merged = _list_outfits(proc, builtin_dir, user_dir, overrides_file)
    target = next((o for o in merged if o["id"] == outfit_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="未找到指定服装")

    outfit_dir = Path(target["outfit_dir"]).resolve()
    thumb_path = (outfit_dir / "thumb.png").resolve()
    try:
        thumb_path.relative_to(outfit_dir)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="缩略图不存在") from exc
    if not thumb_path.is_file():
        raise HTTPException(status_code=404, detail="缩略图不存在")

    return Response(
        content=thumb_path.read_bytes(),
        media_type="image/png",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/outfits/upload")
async def upload_outfit(request: Request, filename: str = "") -> dict[str, Any]:
    """Validate and install a VRM 0.x / 1.0 model into user_data/stage/outfits/."""
    _require_loopback_http(request)
    effective_filename, vrm_bytes = await _extract_vrm_upload(request, filename)
    stem, slug = _sanitize_vrm_filename(effective_filename)
    if not vrm_bytes:
        raise HTTPException(status_code=400, detail="上传的 VRM 文件为空")

    try:
        meta = parse_vrm_glb_metadata(vrm_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    proc, builtin_dir, user_dir, overrides_file = _stage_paths(request)
    user_dir.mkdir(parents=True, exist_ok=True)
    resolved_user_root = user_dir.resolve()
    existing_ids = {o["id"] for o in _list_outfits(proc, builtin_dir, user_dir, overrides_file)}

    outfit_id = ""
    outfit_dir: Optional[Path] = None
    for _ in range(16):
        cand_id = f"user_{slug}_{secrets.token_hex(2)}"
        cand_dir = (resolved_user_root / cand_id).resolve()
        try:
            cand_dir.relative_to(resolved_user_root)
        except ValueError:
            continue
        if cand_id not in existing_ids and cand_dir != resolved_user_root and not cand_dir.exists():
            outfit_id = cand_id
            outfit_dir = cand_dir
            break
    if not outfit_id or outfit_dir is None:
        raise HTTPException(status_code=500, detail="无法分配唯一的服装目录")

    display_name = (meta.get("title") or stem or outfit_id)[:64].strip() or outfit_id
    manifest = {
        "id": outfit_id,
        "name": display_name,
        "series": "custom",
        "format": "vrm",
        "vrm_version": meta["vrm_version"],
        "body_type": "standard",
        "default_stance": "seated",
        "arm_scale": 1.0,
        "asset_file": "model.vrm",
        "morph_map": {},
        "tuning": dict(DEFAULT_OUTFIT_TUNING),
    }

    outfit_dir.mkdir(parents=True, exist_ok=False)
    try:
        (outfit_dir / "model.vrm").write_bytes(vrm_bytes)
        thumb_bytes = meta.get("thumbnail_bytes")
        if thumb_bytes:
            cropped_png = extract_cropped_thumbnail_png(thumb_bytes, size=256)
            if cropped_png:
                (outfit_dir / "thumb.png").write_bytes(cropped_png)
        (outfit_dir / "outfit.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(outfit_dir, ignore_errors=True)
        raise

    created = next(
        (o for o in _list_outfits(proc, builtin_dir, user_dir, overrides_file) if o["id"] == outfit_id),
        None,
    )
    if created is None:
        raise HTTPException(status_code=500, detail="服装写入后读取失败")
    return {"outfit": created}


@router.delete("/outfits/{outfit_id}")
async def delete_outfit(request: Request, outfit_id: str) -> dict[str, Any]:
    """Delete a user-uploaded outfit, clean overrides, and fall back if currently active."""
    _require_loopback_http(request)
    proc, builtin_dir, user_dir, overrides_file = _stage_paths(request)
    merged = _list_outfits(proc, builtin_dir, user_dir, overrides_file)
    target = next((o for o in merged if o["id"] == outfit_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="未找到指定服装")
    if target.get("source") != "user":
        raise HTTPException(status_code=400, detail="内置服装不允许删除")

    outfit_dir = Path(target["outfit_dir"]).resolve()
    allowed_parents = {user_dir.resolve()}
    legacy_dir = getattr(proc, "legacy_user_dir", None)
    if legacy_dir and outfit_dir.parent == legacy_dir.resolve():
        # A flat outfit directory may also contain scoped outfits for a pack of the same name.
        if outfit_dir == user_dir.resolve() or any(outfit_dir.glob("*/outfit.json")):
            raise HTTPException(status_code=409, detail="服装目录也包含角色数据，无法删除")
        allowed_parents.add(legacy_dir.resolve())
    if outfit_dir.parent not in allowed_parents:
        raise HTTPException(status_code=400, detail="非法服装目录路径")

    shutil.rmtree(outfit_dir)
    delete_outfit_override(overrides_file, outfit_id, getattr(proc, "legacy_overrides", None))
    if proc is not None and hasattr(proc, "clear_thumb_cache"):
        proc.clear_thumb_cache(outfit_id)

    remaining = _list_outfits(proc, builtin_dir, user_dir, overrides_file)
    fallback_id = proc.default_outfit_id(remaining) if proc else resolve_default_outfit_id(remaining)

    was_proc_active = proc is not None and getattr(proc, "active_outfit_id", "") == outfit_id
    if was_proc_active:
        sent = False
        if fallback_id and getattr(proc, "is_running", False):
            sent = await proc.send_command({"type": "load_outfit", "outfit_id": fallback_id})
        if not sent and hasattr(proc, "set_active_outfit_id"):
            proc.set_active_outfit_id(fallback_id)

    with _CONFIG_LOCK:
        cfg = load_user_config()
        ts = cfg.get("theme_settings")
        if isinstance(ts, dict) and ts.get("unity_manifest_id") == outfit_id:
            ts["unity_manifest_id"] = fallback_id
            if ts.get("avatar_adapter_id") != "live2d_web" and ts.get("avatar_manifest_id") == outfit_id:
                ts["avatar_manifest_id"] = fallback_id
            save_user_config(cfg)

    current_active = (
        fallback_id
        if was_proc_active
        else (getattr(proc, "active_outfit_id", "") or fallback_id)
    )
    return {
        "ok": True,
        "deleted_id": outfit_id,
        "active_outfit_id": current_active,
    }


@router.patch("/outfits/{outfit_id}/overrides")
async def patch_outfit_overrides(request: Request, outfit_id: str) -> dict[str, Any]:
    """Validate and persist 7-key per-outfit overrides, pushing live Unity fields if active."""
    _require_loopback_http(request)
    raw_body = await read_bounded_body(request, 256 * 1024, "覆盖参数体积过大")
    try:
        payload = json.loads(raw_body.decode("utf-8"), parse_constant=_reject_non_finite_json)
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"无效的覆盖参数 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="覆盖参数必须为 JSON 对象")

    proc, builtin_dir, user_dir, overrides_file = _outfit_edit_paths(request)
    merged = _list_outfits(proc, builtin_dir, user_dir, overrides_file)
    if not any(o["id"] == outfit_id for o in merged):
        raise HTTPException(status_code=404, detail="未找到指定服装")

    try:
        cleaned = sanitize_outfit_override(payload)
        patch_outfit_override(overrides_file, outfit_id, cleaned, getattr(proc, "legacy_overrides", None))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    updated = next(
        o for o in _list_outfits(proc, builtin_dir, user_dir, overrides_file) if o["id"] == outfit_id
    )
    if (
        proc is not None
        and getattr(proc, "is_running", False)
        and getattr(proc, "active_outfit_id", "") == outfit_id
    ):
        unity_patch = {
            k: updated["tuning"][k]
            for k in cleaned
            if k in UNITY_TUNING_WHITELIST and k in updated.get("tuning", {})
        }
        if unity_patch:
            await proc.send_command({"type": "set_tuning", **unity_patch})
    return {"outfit": updated}


@router.delete("/outfits/{outfit_id}/overrides")
async def reset_outfit_overrides(request: Request, outfit_id: str) -> dict[str, Any]:
    """Reset one outfit's overrides to factory defaults and push live defaults if active."""
    _require_loopback_http(request)
    proc, builtin_dir, user_dir, overrides_file = _outfit_edit_paths(request)
    merged = _list_outfits(proc, builtin_dir, user_dir, overrides_file)
    if not any(o["id"] == outfit_id for o in merged):
        raise HTTPException(status_code=404, detail="未找到指定服装")

    delete_outfit_override(overrides_file, outfit_id, getattr(proc, "legacy_overrides", None))
    updated = next(
        o for o in _list_outfits(proc, builtin_dir, user_dir, overrides_file) if o["id"] == outfit_id
    )
    if (
        proc is not None
        and getattr(proc, "is_running", False)
        and getattr(proc, "active_outfit_id", "") == outfit_id
    ):
        defaults = updated.get("default_tuning", {})
        unity_reset = {
            k: defaults[k]
            for k in UNITY_TUNING_WHITELIST
            if k in defaults
        }
        if unity_reset:
            await proc.send_command({"type": "set_tuning", **unity_reset})
    return {"outfit": updated}


@router.websocket("/ws")
async def stage_ws(socket: WebSocket) -> None:
    """Bridge browser performance events and stage commands to StageDirector & UnityStageProcess."""
    if not _is_allowed_ws_client(socket):
        await socket.close(code=1008)
        return
    await socket.accept()
    proc = socket.app.state.unity_stage
    director = socket.app.state.stage_director
    is_remote = bool(socket.scope.get("tavern_remote_listener"))
    owner = object()
    view_owner = None if is_remote else owner
    try:
        while True:
            raw = await socket.receive_text()
            if len(raw.encode("utf-8")) > MAX_CLIENT_EVENT_BYTES:
                await socket.close(code=1009)
                break
            event = validate_client_event(raw)
            ev_type = event["type"]

            if ev_type == "playback":
                director.update(
                    owner,
                    event.get("clip"),
                    event.get("time"),
                    event.get("rms", 0),
                    event.get("emotion", ""),
                    event.get("intent", ""),
                    event.get("duration"),
                    performance_mode=event.get("performance_mode", "speech"),
                    expression=event.get("expression", ""),
                )
            elif ev_type == "stop":
                director.stop(owner)
            elif ev_type == "presence":
                visible = event.get("visible", True)
                accepted = director.presence(
                    owner,
                    event.get("state"),
                    event.get("surface", "chat"),
                    event.get("reducedMotion", False),
                    visible,
                    event.get("typing", False),
                )
                if accepted and visible:
                    await proc.ensure_started()
            elif ev_type == "hide":
                director.hide(owner)
            elif ev_type == "stage_action":
                if director.trigger_action(owner, event["action"]):
                    await proc.send_command(event)
            elif ev_type == "interaction":
                outcome = director.interact_with_outcome(
                    owner,
                    event.get("kind"),
                    event.get("x"),
                    event.get("y"),
                    event.get("distance", 0.0),
                    event.get("zone", "head"),
                    event.get("phase", "tap"),
                )
                if outcome.phase in ("tap", "start", "end") or (
                    outcome.accepted and outcome.kind == "miffed"
                ):
                    await socket.send_json(
                        {
                            "type": "reaction",
                            "accepted": outcome.accepted,
                            "kind": outcome.kind,
                            "zone": outcome.zone,
                            "phase": outcome.phase,
                        }
                    )
            elif ev_type == "pointer_3d":
                nx = event.get("nx", 0.0)
                ny = event.get("ny", 0.0)
                phase = event.get("phase", "hover")
                active = event.get("active", False)
                if (
                    not _is_finite_number(nx)
                    or not _is_finite_number(ny)
                    or not (-1.0 <= float(nx) <= 1.0 and -1.0 <= float(ny) <= 1.0)
                    or not isinstance(phase, str)
                    or phase not in _ALLOWED_POINTER_PHASES
                    or not isinstance(active, bool)
                ):
                    raise ValueError("Invalid pointer_3d payload")
                await proc.send_command(
                    {
                        "type": "pointer_3d",
                        "nx": float(nx),
                        "ny": float(ny),
                        "phase": phase,
                        "active": active,
                    }
                )
            elif ev_type == "load_outfit":
                default_id = (
                    proc.default_outfit_id(proc.list_outfits())
                    if hasattr(proc, "default_outfit_id")
                    else ""
                )
                outfit_id = str(event.get("outfit_id") or default_id).strip() or default_id
                await proc.ensure_started()
                await proc.send_command({"type": "load_outfit", "outfit_id": outfit_id})
            elif ev_type in ("set_viewport", "activity_state"):
                if not is_remote:
                    await _apply_viewport_event(proc, event, owner)
            elif ev_type == "set_tuning":
                tuning_payload = _sanitize_ws_tuning_payload(
                    {k: v for k, v in event.items() if k != "type"}
                )
                if tuning_payload:
                    await proc.ensure_started()
                    await proc.send_command({"type": "set_tuning", **tuning_payload})
            elif ev_type == "window_mode":
                mode = str(event.get("mode", "embedded"))
                if mode not in _ALLOWED_WINDOW_MODES:
                    raise ValueError(f"Unsupported window_mode: {mode!r}")
                spout_enabled = bool(event.get("spout_enabled", False))
                if mode != "sleep":
                    await proc.ensure_started()
                await proc.set_window_mode(mode, spout_enabled=spout_enabled)  # type: ignore[arg-type]
    except (WebSocketDisconnect, ConnectionClosed, OSError):
        pass
    except (ValueError, TypeError, KeyError):
        try:
            await socket.close(code=1003)
        except Exception:
            pass
    finally:
        director.disconnect(owner)
        if view_owner is not None:
            await proc.forget_view(view_owner)


@router.websocket("/stream")
async def stage_stream(socket: WebSocket) -> None:
    """Pull one frame, or negotiate credit-based latest-frame push on the same connection."""
    if not _is_allowed_ws_client(socket):
        await socket.close(code=1008)
        return
    await socket.accept()
    proc = socket.app.state.unity_stage
    is_remote = bool(socket.scope.get("tavern_remote_listener"))
    rs = load_user_config().get("remote_settings")
    if not isinstance(rs, dict):
        rs = {}
    stream_format = "webp" if is_remote else "qoi"
    max_width = _bounded_int(rs.get("stage_remote_max_width"), 540, 240, 1280)
    fps = _bounded_int(rs.get("stage_remote_fps"), 24, 5, 30)
    quality = _bounded_int(rs.get("stage_remote_quality"), 68, 40, 95)

    sequence = 0
    owner = object()
    view_owner = None if is_remote else owner
    viewing = False
    viewing_remote_hd = False
    credit = False
    last_webp_sent = 0.0
    changed = asyncio.Event()
    sender = None

    async def send_frame(frame):
        nonlocal sequence, last_webp_sent
        sequence = frame.sequence
        if frame.qoi:
            if stream_format == "webp":
                try:
                    payload = await asyncio.to_thread(
                        encode_qoi_to_remote_webp,
                        frame.qoi,
                        max_width,
                        quality,
                    )
                except ValueError:
                    await socket.send_json({"error": "舞台画面编码失败"})
                    return
                last_webp_sent = time.monotonic()
                await socket.send_bytes(payload)
            else:
                await socket.send_bytes(frame.qoi)
        else:
            await socket.send_json({"error": frame.error or "正在等待 Unity 舞台画面。"})

    async def push():
        nonlocal credit
        try:
            while True:
                await changed.wait()
                changed.clear()
                frame = proc.push_frame_after(sequence, credit=credit)
                if frame is not None:
                    if not frame.error and stream_format == "webp" and last_webp_sent > 0.0:
                        min_interval = 1.0 / max(1, fps)
                        remaining = (last_webp_sent + min_interval) - time.monotonic()
                        if remaining > 0.0:
                            await asyncio.sleep(remaining)
                            changed.clear()
                            if stream_format == "webp":
                                latest = proc.push_frame_after(sequence, credit=credit)
                                if latest is not None:
                                    frame = latest
                    # An error invalidates an in-flight decode and can precede a newer picture.
                    credit = bool(frame.error)
                    await send_frame(frame)
                    if credit:
                        changed.set()
        except (WebSocketDisconnect, ConnectionClosed, OSError):
            return

    async def stop_push():
        nonlocal sender
        if sender is not None:
            proc.unwatch_push(changed)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            sender = None

    try:
        while True:
            raw = await socket.receive_text()
            if raw in ("frame", "stream_push"):
                if not viewing:
                    if not await proc.ensure_started():
                        err = proc.stats().get("error") or "舞台播放器未就绪。"
                        await socket.send_json({"error": err})
                        continue
                    viewing_remote_hd = bool(is_remote and stream_format == "qoi")
                    await proc.subscribe_stream(view_owner, remote=is_remote, remote_hd=viewing_remote_hd)
                    viewing = True
                if raw == "stream_push":
                    if sender is None:
                        credit = True
                        proc.watch_push(changed)
                        sender = asyncio.create_task(push())
                else:
                    await stop_push()
                    await send_frame(await proc.next_frame(sequence))
                continue
            if raw == "stream_ack":
                if sender is not None:
                    credit = True
                    changed.set()
                continue
            if raw == "hide":
                await stop_push()
                if viewing:
                    await proc.unsubscribe_stream(view_owner, remote=is_remote, remote_hd=viewing_remote_hd)
                    viewing = False
                    viewing_remote_hd = False
                continue
            if len(raw.encode("utf-8")) > MAX_CLIENT_EVENT_BYTES:
                await socket.close(code=1009)
                break
            if raw.startswith("stream_mode:"):
                parsed_fmt, parsed_w, parsed_fps, parsed_q = _parse_stream_mode(
                    raw, stream_format, max_width, fps, quality
                )
                if is_remote:
                    stream_format, max_width, fps, quality = parsed_fmt, parsed_w, parsed_fps, parsed_q
                    want_hd = stream_format == "qoi"
                    if viewing and want_hd != viewing_remote_hd:
                        viewing_remote_hd = want_hd
                        await proc.set_remote_stream_hd(want_hd)
                continue
            event = validate_client_event(raw)
            if not is_remote:
                await _apply_viewport_event(proc, event, owner)
    except (WebSocketDisconnect, ConnectionClosed, OSError):
        pass
    except (ValueError, TypeError, KeyError):
        try:
            await socket.close(code=1003)
        except Exception:
            pass
    finally:
        await stop_push()
        if viewing:
            await proc.unsubscribe_stream(view_owner, remote=is_remote, remote_hd=viewing_remote_hd)
        elif view_owner is not None:
            await proc.forget_view(view_owner)
