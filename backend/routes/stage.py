# -*- coding: utf-8 -*-
"""Loopback WebSocket control/QOI stream relay and status endpoints for YousaStage."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect

try:
    from websockets.exceptions import ConnectionClosed
except ImportError:  # Uvicorn can also run with its wsproto backend.
    ConnectionClosed = WebSocketDisconnect

from backend.avatar.stage_protocol import (
    MAX_CLIENT_EVENT_BYTES,
    MAX_VRM_UPLOAD_BYTES,
    UNITY_TUNING_WHITELIST,
    sanitize_outfit_override,
    validate_client_event,
)
from backend.avatar.vrm_metadata import public_outfit_scalar, public_outfit_tuning
from backend.core.config_manager import _CONFIG_LOCK, load_user_config, save_user_config
from backend.core.security import read_bounded_body
from backend.core.paths import (
    BUILTIN_STAGE_OUTFITS_DIR,
    STAGE_OVERRIDES_FILE,
    USER_STAGE_OUTFITS_DIR,
)

from backend.services.stage_outfit_io import (
    _list_outfits, _sanitize_vrm_filename, edit_overrides, install_vrm, read_thumbnail, remove_outfit,
)
from backend.services.stage_stream import (
    _apply_viewport_event, _finish_shielded, _reject_non_finite_json, encode_qoi_to_remote_webp,
    run_bound_session, run_stream_session,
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
_PUBLIC_OUTFIT_FIELDS = frozenset({
    "id", "name", "series", "format", "body_type", "default_stance", "source", "recommended",
    "is_reference", "has_override", "version", "vrm_version", "vram_budget_mb", "description",
})


def _public_outfit(item: dict) -> dict:
    public = {k: v for k, v in item.items() if k in _PUBLIC_OUTFIT_FIELDS and public_outfit_scalar(v)}
    thumb = f"/api/stage/outfits/{public.get('id')}/thumb"
    public["thumb_url"] = thumb if item.get("thumb_url") == thumb else ""
    for field in ("tuning", "default_tuning"):
        public[field] = public_outfit_tuning(item.get(field))
    return public


async def _outfit_io(request: Request, operation, *args):
    try:
        return await asyncio.to_thread(operation, *args)
    except (HTTPException, OSError, ValueError) as exc:
        if not request.scope.get("tavern_remote_listener"):
            raise
        status_code = exc.status_code if isinstance(exc, HTTPException) else 500
        detail = "角色或衣装已变更，请刷新后再试。" if status_code == 409 else "衣装操作失败，请在本机检查。"
        raise HTTPException(status_code, detail) from exc


def _public_stats(request: Request, proc) -> dict:
    stats = proc.stats()
    if request.scope.get("tavern_remote_listener") and stats.get("error"):
        stats = {**stats, "error": "舞台运行失败，请在本机检查。"}
    return stats


def _sanitize_ws_tuning_payload(raw: dict[str, Any]) -> dict[str, Any]:
    json.dumps(raw, allow_nan=False)
    override_part = {k: v for k, v in raw.items() if k in UNITY_TUNING_WHITELIST}
    cleaned = sanitize_outfit_override(override_part) if override_part else {}
    for key, value in raw.items():
        if key in UNITY_TUNING_WHITELIST:
            continue
        if key == "fps_limit":
            if type(value) is not int or value not in (30, 60):
                raise ValueError("Unsupported fps_limit")
            cleaned[key] = value
        elif key in _WS_EXTRA_SCALAR_TUNING_KEYS:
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


def _outfit_edit_paths(request: Request) -> tuple[Any, Path, Path, Path]:
    ids = request.query_params.getlist("pack") + request.query_params.getlist("character_id")
    if any(pack_id != request.app.state.rt.active_pack.id for pack_id in ids):
        raise HTTPException(409, "角色已切换，请刷新后再试。")
    return _stage_paths(request)


async def _read_bounded_chunks(request: Request, limit_bytes: int) -> list[bytes]:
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
    return chunks


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    """Return Unity stage player status and StageDirector telemetry without lazy-starting."""
    _require_loopback_http(request)
    proc = request.app.state.unity_stage
    director = request.app.state.stage_director
    pstats = _public_stats(request, proc)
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
    return _public_stats(request, proc)


@router.post("/restart")
async def restart_stage(request: Request) -> dict:
    _require_loopback_http(request, require_peer=True)
    proc = request.app.state.unity_stage
    if not await proc.restart():
        raise HTTPException(503, _public_stats(request, proc)["error"] or "舞台未就绪")
    return _public_stats(request, proc)


@router.get("/outfits")
async def outfits(request: Request) -> dict[str, Any]:
    """Return merged built-in and user outfits with per-outfit overrides applied."""
    _require_loopback_http(request)
    merged = await _outfit_io(request, _list_outfits, *_stage_paths(request))
    return {"outfits": [_public_outfit(item) for item in merged]}


@router.get("/outfits/{outfit_id}/thumb")
async def outfit_thumb(request: Request, outfit_id: str) -> Response:
    """Serve an outfit's 256x256 PNG thumbnail from its verified directory."""
    _require_loopback_http(request)
    if "pack" in request.query_params and request.query_params["pack"] != request.app.state.rt.active_pack.id:
        raise HTTPException(status_code=404, detail="角色已切换")
    content = await _outfit_io(request, read_thumbnail, _stage_paths(request), outfit_id)
    return Response(
        content=content,
        media_type="image/png",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/outfits/upload")
async def upload_outfit(request: Request, filename: str = "") -> dict[str, Any]:
    """Validate and install a VRM 0.x / 1.0 model into user_data/stage/outfits/."""
    _require_loopback_http(request)
    content_type = request.headers.get("content-type", "")
    limit = MAX_VRM_UPLOAD_BYTES
    if content_type.lower().startswith("multipart/form-data"):
        limit += _MULTIPART_ENVELOPE_ALLOWANCE
    else:
        _sanitize_vrm_filename(filename)
    paths = _outfit_edit_paths(request)
    chunks = await _read_bounded_chunks(request, limit)
    if paths != _outfit_edit_paths(request):
        raise HTTPException(409, "角色已切换，请刷新后再试。")
    result = await _outfit_io(
        request, install_vrm, paths, content_type, filename, chunks, MAX_VRM_UPLOAD_BYTES,
    )
    return {"outfit": _public_outfit(result["outfit"])}


@router.delete("/outfits/{outfit_id}")
async def delete_outfit(request: Request, outfit_id: str) -> dict[str, Any]:
    """Delete a user-uploaded outfit, clean overrides, and fall back if currently active."""
    _require_loopback_http(request)
    paths = _outfit_edit_paths(request)
    proc = paths[0]

    def check_owner():
        if _outfit_edit_paths(request) != paths:
            raise HTTPException(409, "角色已切换，请刷新后再试。")

    fallback_id = await _outfit_io(request, remove_outfit, paths, outfit_id, check_owner)
    if proc is not None and hasattr(proc, "clear_thumb_cache"):
        proc.clear_thumb_cache(outfit_id)

    was_proc_active = proc is not None and getattr(proc, "active_outfit_id", "") == outfit_id
    if proc is not None and not fallback_id:
        await proc.unload_outfit()
    elif was_proc_active:
        sent = False
        if fallback_id and getattr(proc, "is_running", False):
            sent = await proc.send_command({"type": "load_outfit", "outfit_id": fallback_id})
        if not sent and hasattr(proc, "set_active_outfit_id"):
            proc.set_active_outfit_id(fallback_id)

    if getattr(request.app.state, "unity_stage", None) is proc:
        await _outfit_io(request, _update_deleted_outfit_config, request, proc, outfit_id, fallback_id)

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


def _update_deleted_outfit_config(request: Request, proc, outfit_id: str, fallback_id: str) -> None:
    with _CONFIG_LOCK:
        if getattr(request.app.state, "unity_stage", None) is not proc:
            return
        cfg = load_user_config()
        ts = cfg.get("theme_settings")
        if isinstance(ts, dict) and ts.get("unity_manifest_id") == outfit_id:
            ts["unity_manifest_id"] = fallback_id
            if ts.get("avatar_adapter_id") != "live2d_web" and ts.get("avatar_manifest_id") == outfit_id:
                ts["avatar_manifest_id"] = fallback_id
            save_user_config(cfg)


@router.patch("/outfits/{outfit_id}/overrides")
async def patch_outfit_overrides(request: Request, outfit_id: str) -> dict[str, Any]:
    """Validate and persist 7-key per-outfit overrides, pushing live Unity fields if active."""
    _require_loopback_http(request)
    raw_body = await read_bounded_body(request, 256 * 1024, "覆盖参数体积过大")
    try:
        payload = json.loads(raw_body.decode("utf-8"), parse_constant=_reject_non_finite_json)
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="无效的覆盖参数 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="覆盖参数必须为 JSON 对象")

    paths = _outfit_edit_paths(request)
    proc = paths[0]
    updated, cleaned = await _outfit_io(request, edit_overrides, paths, outfit_id, payload)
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
            await proc.send_command({"type": "set_tuning", "outfit_id": outfit_id, **unity_patch})
    return {"outfit": _public_outfit(updated)}


@router.delete("/outfits/{outfit_id}/overrides")
async def reset_outfit_overrides(request: Request, outfit_id: str) -> dict[str, Any]:
    """Reset one outfit's overrides to factory defaults and push live defaults if active."""
    _require_loopback_http(request)
    paths = _outfit_edit_paths(request)
    proc = paths[0]
    updated, _ = await _outfit_io(request, edit_overrides, paths, outfit_id, None)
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
            await proc.send_command({"type": "set_tuning", "outfit_id": outfit_id, **unity_reset})
    return {"outfit": _public_outfit(updated)}


@router.websocket("/ws")
async def stage_ws(socket: WebSocket) -> None:
    """Bridge browser performance events and stage commands to StageDirector & UnityStageProcess."""
    if not _is_allowed_ws_client(socket):
        await socket.close(code=1008)
        return
    await socket.accept()
    proc = socket.app.state.unity_stage
    await run_bound_session(socket, proc, _control_session(socket, proc))


async def _control_session(socket: WebSocket, proc) -> None:
    director = socket.app.state.stage_director
    is_remote = bool(socket.scope.get("tavern_remote_listener"))
    owner = object()
    view_owner = None if is_remote else owner
    hidden = False
    selected_outfit_id = None
    try:
        while True:
            raw = await socket.receive_text()
            if socket.app.state.unity_stage is not proc:
                return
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
                    vocal_revision=event.get("vocal_revision"),
                    vocal_offset_ms=event.get("vocal_offset_ms"),
                )
            elif ev_type == "stop":
                director.stop(owner)
            elif ev_type == "presence":
                visible = event.get("visible", True)
                hidden = not visible
                if hidden and view_owner is not None:
                    await proc.forget_view(view_owner)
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
                hidden = True
                if view_owner is not None:
                    await proc.forget_view(view_owner)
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
                # None means no selection yet. A rejected selection must not
                # redirect this socket's untagged sliders to the previous rig.
                selected_outfit_id = ""
                default_id = (
                    proc.default_outfit_id(await asyncio.to_thread(proc.list_outfits))
                    if hasattr(proc, "default_outfit_id")
                    else ""
                )
                outfit_id = str(event.get("outfit_id") or default_id).strip() or default_id
                if outfit_id and await proc.ensure_started() and await proc.send_command(
                    {"type": "load_outfit", "outfit_id": outfit_id}
                ):
                    selected_outfit_id = outfit_id
            elif ev_type in ("set_viewport", "activity_state"):
                if ev_type == "activity_state" and event["activity"] != "hidden":
                    hidden = False
                if not is_remote and not hidden:
                    await _apply_viewport_event(proc, event, owner)
            elif ev_type == "set_tuning":
                tuning_payload = _sanitize_ws_tuning_payload(
                    {k: v for k, v in event.items() if k != "type"}
                )
                if tuning_payload:
                    if "outfit_id" in event:
                        if not isinstance(event["outfit_id"], str) or not event["outfit_id"].strip():
                            raise ValueError("Invalid outfit_id")
                        tuning_payload["outfit_id"] = event["outfit_id"].strip()
                    elif selected_outfit_id == "" and tuning_payload.keys() != {"fps_limit"}:
                        continue
                    elif selected_outfit_id:
                        # Legacy clients do not tag slider events. Another control
                        # window may have selected a different outfit since this one.
                        tuning_payload["outfit_id"] = selected_outfit_id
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
            await _finish_shielded(proc.forget_view(view_owner))


@router.websocket("/stream")
async def stage_stream(socket: WebSocket) -> None:
    """Pull one frame, or negotiate credit-based latest-frame push on the same connection."""
    if not _is_allowed_ws_client(socket):
        await socket.close(code=1008)
        return
    await socket.accept()
    await run_stream_session(socket)
