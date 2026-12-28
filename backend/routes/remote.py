# -*- coding: utf-8 -*-
"""Remote device pairing, session inspection, and local-only management routes."""
from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.core import paths
from backend.core.config_manager import load_user_config, update_user_config
from backend.core.instance import instance_id
from backend.core.local_data import LocalDataError
from backend.core.security import _is_allowed_local_scope
from backend.remote.auth import (
    REMOTE_TOKEN_COOKIE,
    DeviceNotFoundError,
    PairingError,
    PairingRateLimitError,
    RemoteAuthStore,
)
from backend.remote.manager import RemoteManager, _is_usable_lan_ipv4
from backend.remote.models import DEFAULT_REMOTE_SETTINGS
from backend.remote.proactive import STREAM_CLOSE_SENTINEL, RemoteNotificationBroker


def _find_notification_broker(app) -> Optional[RemoteNotificationBroker]:
    broker = getattr(app.state, "remote_notifications", None)
    if broker is None:
        broker = getattr(getattr(app.state, "remote_manager", None), "notifications", None)
    return broker


@asynccontextmanager
async def _notification_lifespan(app):
    # Song workers belong to app.state and are shared across every character.
    # Bind them once even when the remote listener is disabled.
    rt = getattr(app.state, "rt", None)
    if rt is not None and hasattr(app.state, "vocal_separator"):
        from backend.services.update_activity import bind_song_activity
        bind_song_activity(rt, app.state)
    # Include phones which were already paired when the desktop restarted.
    broker = _find_notification_broker(app)
    store = getattr(app.state, "remote_auth", None)
    if broker is not None and store is not None:
        try:
            for device in await asyncio.to_thread(store.list_devices):
                broker.register_device(device.id)
        except LocalDataError:
            # Unreadable pairing data must not block local startup. Auth fails closed.
            pass
    yield


router = APIRouter(prefix="/api/remote", tags=["remote"], lifespan=_notification_lifespan)

_PAIR_COOKIE_MAX_AGE = 30 * 24 * 60 * 60
_PAIR_TTL_SECONDS = 300


class PairClaimRequest(BaseModel):
    pair_code: str = Field(default="", max_length=32)
    pair_secret: str = Field(default="", max_length=256)
    device_name: Optional[str] = Field(default="手机设备", max_length=64)
    platform: Optional[str] = Field(default="android", max_length=32)


class DevicePermissionRequest(BaseModel):
    permission: str = Field(..., max_length=32)


class LocalPresence(BaseModel):
    window: str = Field(pattern=r"^[a-f0-9]{16}$")
    occupied: bool


def _auth_store(request: Request) -> RemoteAuthStore:
    store = getattr(request.app.state, "remote_auth", None)
    if store is None:
        raise HTTPException(status_code=503, detail="远程认证服务尚未就绪")
    return store


def _remote_manager(request: Request) -> RemoteManager:
    mgr = getattr(request.app.state, "remote_manager", None)
    if mgr is None:
        raise HTTPException(status_code=503, detail="远程管理服务尚未就绪")
    return mgr


def _require_local_only(request: Request) -> None:
    if request.scope.get("tavern_remote_listener") or request.scope.get("tavern_remote_device") is not None:
        raise HTTPException(status_code=403, detail="此操作仅限在电脑本机酒馆执行")
    if not _is_allowed_local_scope(request.scope):
        raise HTTPException(status_code=403, detail="仅允许本机酒馆页面访问")


@router.get("/ping")
def remote_ping(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return {
        "ok": True,
        "instance_id": instance_id(paths.APP_ROOT, paths.USER_DATA_DIR),
        "remote": bool(request.scope.get("tavern_remote_listener")),
    }


@router.post("/pair/claim")
def claim_pairing(payload: PairClaimRequest, request: Request, response: Response) -> Dict[str, Any]:
    store = _auth_store(request)
    source_key = request.client.host if (request.client and request.client.host) else "default"
    try:
        device, raw_token = store.claim_pairing_ticket(
            payload.pair_code,
            payload.pair_secret,
            payload.device_name or "手机设备",
            payload.platform or "android",
            source_key=source_key,
        )
    except PairingRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except PairingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    broker = _find_notification_broker(request.app)
    if broker is not None:
        broker.register_device(device.id)
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        key=REMOTE_TOKEN_COOKIE,
        value=raw_token,
        max_age=_PAIR_COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
    )
    return {"device": device.to_public_dict(), "token": raw_token,
            "instance_id": instance_id(paths.APP_ROOT, paths.USER_DATA_DIR)}


def _disconnect_device_notifications(request: Request, device_id: str) -> None:
    broker = _find_notification_broker(request.app)
    if broker is not None:
        broker.disconnect_device(device_id)


@router.post("/logout")
def remote_logout(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    device = request.scope.get("tavern_remote_device")
    if request.scope.get("tavern_remote_listener") and device is None:
        raise HTTPException(status_code=401, detail="请先扫码或输入配对码连接本机酒馆")
    if device is not None:
        _auth_store(request).revoke_device(device.id)
        _disconnect_device_notifications(request, device.id)
    response.delete_cookie(key=REMOTE_TOKEN_COOKIE, path="/", httponly=True, samesite="lax")
    return {"ok": True}


@router.get("/session")
def remote_session(request: Request, response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    is_remote = bool(request.scope.get("tavern_remote_listener"))
    device = request.scope.get("tavern_remote_device")
    if is_remote:
        if device is None:
            raise HTTPException(status_code=401, detail="请先扫码或输入配对码连接本机酒馆")
        return {
            "remote": True,
            "authenticated": True,
            "permission": device.permission,
            "device": device.to_public_dict(),
        }
    return {
        "remote": False,
        "authenticated": True,
        "permission": "local",
        "device": None,
    }


@router.get("/status")
async def remote_status(request: Request, response: Response) -> Dict[str, Any]:
    _require_local_only(request)
    rm = _remote_manager(request)
    status = await asyncio.to_thread(rm.status)
    cfg = load_user_config()
    response.headers["Cache-Control"] = "no-store"
    return {
        **status,
        "remote_settings": cfg.get("remote_settings", dict(DEFAULT_REMOTE_SETTINGS)),
    }


@router.patch("/settings")
async def patch_remote_settings(
    payload: Dict[str, Any],
    request: Request,
    response: Response,
) -> Dict[str, Any]:
    _require_local_only(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="远程配置载荷必须为 JSON 对象")
    unknown = set(payload.keys()) - set(DEFAULT_REMOTE_SETTINGS.keys())
    if unknown:
        raise HTTPException(status_code=400, detail=f"不支持的远程设置项: {', '.join(sorted(unknown))}")
    if "port" in payload:
        port_val = payload["port"]
        if isinstance(port_val, bool) or not isinstance(port_val, int) or not (1024 <= port_val <= 65535):
            raise HTTPException(status_code=400, detail="远程端口必须在 1024–65535 之间")

    rm = _remote_manager(request)
    try:
        updated_cfg = update_user_config({"remote_settings": dict(payload)})
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"远程配置参数无效: {exc}") from exc
    status = await rm.apply_config(updated_cfg)
    response.headers["Cache-Control"] = "no-store"
    return {"remote_settings": updated_cfg["remote_settings"], "status": status}


@router.post("/pair")
async def create_pairing(request: Request, response: Response) -> Dict[str, Any]:
    _require_local_only(request)
    store = _auth_store(request)
    rm = _remote_manager(request)
    cfg = load_user_config()
    rs = {**DEFAULT_REMOTE_SETTINGS, **(cfg.get("remote_settings") or {})}
    status = await asyncio.to_thread(rm.status)
    remote_port = status["listener_port"]
    if (not rs["enabled"] or not status["enabled"] or not status["listener_running"]
            or not remote_port or remote_port != rs["port"] or status["listener_error"]):
        raise HTTPException(status_code=503, detail=status["listener_error"] or "远程端口尚未成功监听，请先开启远程访问。")
    if status["device_warning"]:
        raise HTTPException(status_code=503, detail=status["device_warning"])
    lan_ips = [ip for ip in status["lan_ips"] if _is_usable_lan_ipv4(ip)]
    tunnel = {"enabled": False}
    if rs["easytier_enabled"]:
        unavailable = "未找到可用的局域网地址，EasyTier 专线尚未就绪。请连接局域网或启动专线后重试。"
        if not lan_ips and not status["easytier"].get("running"):
            raise HTTPException(status_code=503, detail=unavailable)
        identity = await asyncio.to_thread(store.ensure_easytier_identity)
        raw_vip = str(rs.get("easytier_virtual_ip") or DEFAULT_REMOTE_SETTINGS["easytier_virtual_ip"]).strip()
        tunnel = {
            "enabled": True, **identity,
            "virtual_ip": raw_vip.split("/", 1)[0].strip() or "10.144.144.1",
            "peers": [str(p).strip() for p in (rs.get("easytier_peers") or []) if str(p).strip()],
        }
        if not lan_ips and not await asyncio.to_thread(
            rm.tunnel_ready, identity, raw_vip, tunnel["peers"], remote_port
        ):
            raise HTTPException(status_code=503, detail=unavailable)
    elif not lan_ips:
        raise HTTPException(status_code=503, detail="未找到可用的局域网地址，请先连接网络。")
    # Re-check after off-loop discovery and secret access, before issuing a ticket.
    if not rm.listener.running or rm.listener.bound_port != remote_port:
        raise HTTPException(status_code=503, detail="远程监听已改变，请重新配对。")
    ticket = store.create_pairing_ticket(_PAIR_TTL_SECONDS)

    response.headers["Cache-Control"] = "no-store"
    return {
        "status": status,
        "ticket": {
            "pair_code": ticket.pair_code,
            "expires_at": ticket.expires_at,
            "ttl_seconds": _PAIR_TTL_SECONDS,
        },
        "qr_payload": {
            "v": 1,
            "instance_id": instance_id(paths.APP_ROOT, paths.USER_DATA_DIR),
            "host_name": socket.gethostname(),
            "lan_ips": lan_ips,
            "remote_port": remote_port,
            "pair_code": ticket.pair_code,
            "pair_secret": ticket.pair_secret,
            "easytier": tunnel,
        },
    }


@router.get("/devices")
def list_remote_devices(request: Request, response: Response) -> Dict[str, Any]:
    _require_local_only(request)
    response.headers["Cache-Control"] = "no-store"
    return {"devices": [d.to_public_dict() for d in _auth_store(request).list_devices()]}


@router.patch("/devices/{device_id}")
def update_remote_device(
    device_id: str,
    payload: DevicePermissionRequest,
    request: Request,
    response: Response,
) -> Dict[str, Any]:
    _require_local_only(request)
    if payload.permission not in ("chat_only", "full_control"):
        raise HTTPException(status_code=400, detail="无效的远程权限档位")
    try:
        dev = _auth_store(request).set_permission(device_id, payload.permission)  # type: ignore[arg-type]
    except DeviceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return {"device": dev.to_public_dict()}


@router.delete("/devices/{device_id}")
def revoke_remote_device(device_id: str, request: Request, response: Response) -> Dict[str, Any]:
    _require_local_only(request)
    if not _auth_store(request).revoke_device(device_id):
        raise HTTPException(status_code=404, detail=f"未找到远程设备: {device_id}")
    _disconnect_device_notifications(request, device_id)
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@router.get("/notifications/stream")
async def stream_remote_notifications(request: Request) -> StreamingResponse:
    """SSE stream pushing targeted reply summaries and proactive greetings to paired remote devices."""
    is_remote = bool(request.scope.get("tavern_remote_listener"))
    device = request.scope.get("tavern_remote_device")
    if is_remote and device is None:
        raise HTTPException(status_code=401, detail="请先扫码或输入配对码连接本机酒馆")
    device_id = device.id if device is not None else "local"
    after_event_id = (request.headers.get("last-event-id", "").strip()
                      or request.query_params.get("after_event_id", "").strip())
    broker = _find_notification_broker(request.app)
    if broker is None:
        raise HTTPException(status_code=503, detail="远程通知服务尚未就绪")
    rt = getattr(request.app.state, "rt", None)

    def is_paired(dev_id: str) -> bool:
        try:
            return any(d.id == dev_id for d in _auth_store(request).list_devices())
        except LocalDataError:
            return False

    async def event_gen():
        if getattr(rt, "shutting_down", False):
            return
        sub_q = broker.subscribe(device_id, after_event_id, is_paired=is_paired if device is not None else None)
        if sub_q is None:
            return
        try:
            hello = json.dumps({"type": "connected", "device_id": device_id}, ensure_ascii=False)
            yield f"data: {hello}\n\n"
            # Hold at most one bounded replay window on this connection. A
            # character switch does not necessarily reconnect the phone.
            deferred = []
            while not getattr(rt, "shutting_down", False):
                if await request.is_disconnected():
                    break
                try:
                    evt = await asyncio.wait_for(sub_q.get(), timeout=2.0 if deferred else 25.0)
                except asyncio.TimeoutError:
                    evt = None
                if evt is STREAM_CLOSE_SENTINEL:
                    break
                ready, deferred = deferred, []
                if evt is not None:
                    ready.append(evt)
                for item in ready:
                    if item.expired():
                        continue
                    active_id = getattr(getattr(rt, "active_pack", None), "id", None)
                    if item.get("catch_up") and active_id and item["character_id"] != active_id:
                        deferred.append(item)
                        continue
                    payload = json.dumps(item, ensure_ascii=False)
                    yield f"id: {item['event_id']}\ndata: {payload}\n\n"
                    # StreamingResponse resumes the generator only after ASGI send.
                    broker.mark_delivered(device_id, item["event_id"])
                if evt is None:
                    yield ": keepalive\n\n"
        finally:
            broker.unsubscribe(device_id, sub_q)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/local_presence")
def post_local_presence(request: Request, response: Response, body: Optional[LocalPresence] = None) -> Dict[str, Any]:
    _require_local_only(request)
    manager = _remote_manager(request)
    manager.record_local_activity()
    if body:
        manager.proactive.set_window_occupied(body.window, body.occupied)
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}
