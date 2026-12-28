# -*- coding: utf-8 -*-
"""Unified coordinator for remote listener, EasyTier tunnel, keep-awake power lock, and LAN discovery."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core.local_data import LocalDataError
from backend.core.logging_setup import get_logger
from backend.core.security import redact_text
from backend.remote.auth import RemoteAuthStore
from backend.remote.easytier import EasyTierController
from backend.remote.models import DEFAULT_REMOTE_SETTINGS
from backend.remote.power import PowerKeepAwake
from backend.remote.proactive import ProactiveScheduler, RemoteNotificationBroker
from backend.remote.server import RemoteListenerHost

_LOGGER = get_logger("remote.manager")


def _ip_priority(ip_str: str) -> Tuple[int, str]:
    addr = ipaddress.IPv4Address(ip_str)
    if ip_str.startswith("192.168."):
        return (0, ip_str)
    if ip_str.startswith("10."):
        return (1, ip_str)
    if addr in ipaddress.IPv4Network("172.16.0.0/12"):
        return (2, ip_str)
    return (3, ip_str)


def _is_usable_lan_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast)


class RemoteManager:
    """Reconciles desired remote_settings across listener, EasyTier, and Windows keep-awake."""

    def __init__(
        self,
        app: Any,
        auth_store: RemoteAuthStore,
        runtime_dir: Path,
        data_dir: Path,
        *,
        power: Optional[PowerKeepAwake] = None,
        easytier: Optional[EasyTierController] = None,
        listener: Optional[RemoteListenerHost] = None,
        notifications: Optional[RemoteNotificationBroker] = None,
        proactive: Optional[ProactiveScheduler] = None,
    ) -> None:
        self.app = app
        self.auth_store = auth_store
        self.runtime_dir = Path(runtime_dir)
        self.data_dir = Path(data_dir)
        self.power = power if power is not None else PowerKeepAwake()
        self.easytier = easytier if easytier is not None else EasyTierController(self.runtime_dir, self.data_dir)
        self.listener = listener if listener is not None else RemoteListenerHost(app)
        self.notifications = notifications if notifications is not None else RemoteNotificationBroker()
        self.proactive = (
            proactive
            if proactive is not None
            else ProactiveScheduler(
                lambda: getattr(getattr(self.app, "state", None), "rt", None),
                self.notifications,
                lambda: bool(self._enabled and self.listener.running),
            )
        )
        if getattr(self.app, "state", None) is not None and getattr(self.app.state, "remote_notifications", None) is None:
            self.app.state.remote_notifications = self.notifications

        self._apply_lock = asyncio.Lock()
        self._enabled = False
        self._listener_error = ""
        self._active_et_spec: Optional[Tuple[str, str, str, Tuple[str, ...], int]] = None

    def list_lan_ips(self) -> List[str]:
        """Discover local non-loopback, non-link-local IPv4 addresses prioritizing private LAN subnets."""
        candidates: List[str] = []

        for probe in (("8.8.8.8", 80), ("10.255.255.255", 1), ("192.168.0.1", 1)):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.connect(probe)
                    ip = str(sock.getsockname()[0])
                    if _is_usable_lan_ipv4(ip) and ip not in candidates:
                        candidates.append(ip)
            except OSError:
                continue

        try:
            infos = socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET)
            for info in infos:
                ip = str(info[4][0])
                if _is_usable_lan_ipv4(ip) and ip not in candidates:
                    candidates.append(ip)
        except OSError:
            pass

        primary = candidates[0] if candidates else ""
        ordered = sorted(candidates, key=lambda ip: (_ip_priority(ip)[0], 0 if ip == primary else 1, ip))
        return ordered

    def _merge_settings(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        merged = dict(DEFAULT_REMOTE_SETTINGS)
        raw = cfg.get("remote_settings") if isinstance(cfg, dict) else None
        if isinstance(raw, dict):
            merged.update(raw)
        return merged

    def tunnel_ready(self, identity: Dict[str, str], virtual_ip: str, peers: List[str], port: int) -> bool:
        """The only route in a tunnel-only QR must still match the running process."""
        spec = (identity["network_name"], identity["network_secret"], virtual_ip, tuple(peers), port)
        status = self.easytier.status()
        return bool(self._active_et_spec == spec and status.get("running")
                    and status.get("binary_available") and not status.get("error"))

    async def apply_config(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Reconcile desired remote_settings against the listener, EasyTier, and PowerKeepAwake."""
        async with self._apply_lock:
            rs = self._merge_settings(cfg)
            enabled = bool(rs.get("enabled", False))
            self._enabled = enabled

            if not enabled:
                self.notifications.disconnect_all()
                await self.listener.stop()
                await asyncio.to_thread(self.easytier.stop)
                await asyncio.to_thread(self.power.release)
                self._active_et_spec = None
                self._listener_error = ""
                return await asyncio.to_thread(self.status)

            try:
                port = int(rs.get("port", DEFAULT_REMOTE_SETTINGS["port"]))
            except (TypeError, ValueError):
                port = -1
            if not (1 <= port <= 65535):
                self.notifications.disconnect_all()
                await self.listener.stop()
                await asyncio.to_thread(self.easytier.stop)
                await asyncio.to_thread(self.power.release)
                self._active_et_spec = None
                self._listener_error = "远程端口配置无效，请填写 1–65535 之间的端口"
                return await asyncio.to_thread(self.status)

            if self.listener.running and self.listener.bound_host == "0.0.0.0" and self.listener.bound_port == port:
                self._listener_error = ""
            else:
                if self.listener.running:
                    # Rebinding stops the old server, whose SSE handlers wait on these queues.
                    self.notifications.disconnect_all()
                try:
                    await self.listener.start("0.0.0.0", port)
                    self._listener_error = ""
                except (OSError, RuntimeError, ValueError) as exc:
                    self._listener_error = f"远程端口 {port} 启动失败（可能被其他程序占用）：{exc}"
                    _LOGGER.warning("%s", redact_text(self._listener_error))

            if not self.listener.running:
                if not self._listener_error:
                    self._listener_error = self.listener.last_error or f"远程端口 {port} 未处于监听状态"
                await asyncio.to_thread(self.easytier.stop)
                await asyncio.to_thread(self.power.release)
                self._active_et_spec = None
                return await asyncio.to_thread(self.status)

            easytier_enabled = bool(rs.get("easytier_enabled", False))
            if easytier_enabled:
                identity = await asyncio.to_thread(self.auth_store.ensure_easytier_identity)
                peers = [str(p).strip() for p in (rs.get("easytier_peers") or []) if str(p).strip()]
                virtual_ip = str(rs.get("easytier_virtual_ip") or DEFAULT_REMOTE_SETTINGS["easytier_virtual_ip"]).strip()
                desired_spec = (identity["network_name"], identity["network_secret"], virtual_ip, tuple(peers), port)
                et_status = await asyncio.to_thread(self.easytier.status)
                if not (et_status["running"] and self._active_et_spec == desired_spec):
                    await asyncio.to_thread(
                        self.easytier.start,
                        network_name=identity["network_name"],
                        network_secret=identity["network_secret"],
                        virtual_ip=virtual_ip,
                        peers=peers,
                        remote_port=port,
                    )
                    self._active_et_spec = desired_spec
            else:
                await asyncio.to_thread(self.easytier.stop)
                self._active_et_spec = None

            if bool(rs.get("prevent_sleep", False)):
                if not self.power.active:
                    await asyncio.to_thread(self.power.acquire)
            else:
                await asyncio.to_thread(self.power.release)

            self.notifications.bind_loop(asyncio.get_running_loop())
            return await asyncio.to_thread(self.status)

    async def auto_resume_on_startup(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Auto-start remote services on boot when enabled, never blocking local startup on errors."""
        rs = self._merge_settings(cfg)
        if os.environ.get("YTAVERN_DISABLE_REMOTE") == "1" or not rs.get("enabled", False):
            self._enabled = False
            return await asyncio.to_thread(self.status, include_lan=False)

        try:
            return await self.apply_config(cfg)
        except Exception as exc:
            _LOGGER.warning("启动时自动恢复远程访问失败（已降级继续启动本机酒馆）: %s", redact_text(repr(exc)))
            if not self._listener_error:
                self._listener_error = f"远程访问自动恢复失败：{exc}"
            return await asyncio.to_thread(self.status)

    def record_local_activity(self, now: Optional[float] = None) -> None:
        self.proactive.record_local_activity(now)

    def is_proactive_managed(self) -> bool:
        return self.proactive.is_managing()

    def connection_status(self) -> Dict[str, Any]:
        """Tray and health polling need no LAN address or tunnel diagnostics."""
        warning = ""
        try:
            count = len(self.auth_store.list_devices())
        except LocalDataError as exc:
            # /api/health consumes an integer. Distinguish unavailable from no devices.
            count, warning = -1, str(exc)
        return {
            "enabled": self._enabled,
            "listener_running": self.listener.running,
            "listener_port": self.listener.bound_port,
            "device_count": count,
            "device_warning": warning,
            "proactive_backend_managed": self.proactive.is_managing(),
        }

    def status(self, *, include_lan: bool = True) -> Dict[str, Any]:
        return {
            **self.connection_status(),
            "listener_host": self.listener.bound_host,
            "listener_error": self._listener_error or self.listener.last_error,
            "easytier": self.easytier.status(),
            "power_keep_awake": self.power.active,
            "lan_ips": self.list_lan_ips() if include_lan else [],
        }

    async def close(self) -> None:
        async with self._apply_lock:
            self.notifications.disconnect_all()
            await self.listener.stop()
            await asyncio.to_thread(self.easytier.stop)
            await asyncio.to_thread(self.power.close)
            self._active_et_spec = None
            self._enabled = False
            self._listener_error = ""
