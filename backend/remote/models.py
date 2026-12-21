# -*- coding: utf-8 -*-
"""Data models and default settings for remote device pairing and access control."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Mapping, Optional

PermissionLevel = Literal["chat_only", "full_control"]

DEFAULT_REMOTE_SETTINGS: Dict[str, Any] = {
    "enabled": False,
    "port": 18791,
    "prevent_sleep": False,
    "easytier_enabled": False,
    "easytier_peers": [
        "tcp://et1.fuis.top:11010",
        "tcp://easytier.weiai.org.cn:11010",
        "tcp://183.230.36.171:11010",
    ],
    "easytier_virtual_ip": "10.144.144.1/24",
    "stage_remote_fps": 24,
    "stage_remote_max_width": 540,
    "stage_remote_quality": 68,
}


def normalize_permission(value: Any) -> PermissionLevel:
    return "full_control" if value == "full_control" else "chat_only"


@dataclass
class RemoteDevice:
    """Paired remote mobile device metadata (stores SHA-256 token hash only)."""

    id: str
    name: str
    platform: str
    permission: PermissionLevel
    token_hash: str
    created_at: float
    last_seen_at: float

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "platform": self.platform,
            "permission": self.permission,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
        }

    def to_storage_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "platform": self.platform,
            "permission": self.permission,
            "token_hash": self.token_hash,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Optional["RemoteDevice"]:
        if not isinstance(data, Mapping):
            return None
        dev_id = str(data.get("id") or "").strip()
        token_hash = str(data.get("token_hash") or "").strip().lower()
        if not dev_id or len(token_hash) != 64:
            return None
        try:
            created_at = float(data.get("created_at") or 0.0)
            last_seen_at = float(data.get("last_seen_at") or created_at)
        except (TypeError, ValueError):
            return None
        return cls(
            id=dev_id,
            name=str(data.get("name") or "").strip() or "远程设备",
            platform=str(data.get("platform") or "").strip() or "unknown",
            permission=normalize_permission(data.get("permission")),
            token_hash=token_hash,
            created_at=created_at,
            last_seen_at=last_seen_at,
        )


@dataclass
class PairingTicket:
    """Short-lived single-use pairing ticket for QR / 6-digit LAN pairing."""

    pair_code: str
    pair_secret: str
    created_at: float
    expires_at: float
    used: bool = False
    failed_attempts: int = 0
    locked: bool = False

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "pair_code": self.pair_code,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "used": self.used,
            "locked": self.locked,
        }


@dataclass
class RemoteSettings:
    """Typed container matching DEFAULT_REMOTE_SETTINGS."""

    enabled: bool = False
    port: int = 18791
    prevent_sleep: bool = False
    easytier_enabled: bool = False
    easytier_peers: List[str] = field(default_factory=lambda: ["tcp://public.easytier.top:11010"])
    easytier_virtual_ip: str = "10.144.144.1/24"
    stage_remote_fps: int = 18
    stage_remote_max_width: int = 540
    stage_remote_quality: int = 72
