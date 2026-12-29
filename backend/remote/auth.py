# -*- coding: utf-8 -*-
"""Remote device store, one-time pairing tickets, EasyTier identity, and dual-tier ASGI guard."""
from __future__ import annotations

import asyncio
import hashlib
import json
import posixpath
import re
import secrets
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from backend.core.local_data import LocalDataError, read_document, write_document
from backend.core.model_selection import ModelLabelFilter
from backend.core.paths import REMOTE_DEVICES_FILE, SECRETS_FILE
from backend.core.security import edit_secrets, load_secrets
from backend.remote.models import PairingTicket, PermissionLevel, RemoteDevice

REMOTE_TOKEN_COOKIE = "tavern_remote_token"

RouteTier = Literal["public", "chat_only", "full_control", "local_only"]

_MAX_FAILED_ATTEMPTS = 5
_COOLDOWN_SECONDS = 60.0
_LAST_SEEN_THROTTLE_SECONDS = 60.0
_MAX_CONFIG_PATCH_BYTES = 1024 * 1024

_CHAT_ONLY_CONFIG_KEYS = frozenset({
    "active_preset_id",
    "active_character_id",
    "expected_character_id",
    "theme_settings",
    "active_theme_id",
    "voice_settings",
    "live_voice_settings",
    "singing_settings",
    "bgm_settings",
    "quick_replies",
    "stream_enabled",
    "tts_enabled",
    "auto_play_tts",
})
_DISALLOWED_VOICE_KEYS = frozenset({"tts_engine", "gsv_root", "cosyvoice_runtime_dir"})
_VOICE_PATH_SUFFIXES = ("_root", "_dir", "_path", "_exe")

_OUTFIT_THUMB_RE = re.compile(r"^/api/stage/outfits/[^/]+/thumb$")
_SONG_CUE_RE = re.compile(r"^/api/songs/[^/]+/(?:cue|relay)$")
_SONG_READ_RE = re.compile(r"^/api/songs/[^/]+/(?:lyrics|vocal-mouth|audio/[^/]+)$")
_PRESET_READ_RE = re.compile(r"^/api/presets/[^/]+(?:/export_st)?$")
_PLUGIN_IMAGE_RE = re.compile(r"^/api/plugins/[^/]+/images/[^/]+$")


class PairingError(ValueError):
    """Error raised when a pairing attempt fails validation."""

    status_code = 400


class PairingRateLimitError(PairingError):
    """Error raised when pairing is locked or cooling down due to repeated failures."""

    status_code = 429


class _PayloadTooLargeError(Exception):
    pass


class DeviceNotFoundError(KeyError):
    """Error raised when a referenced remote device ID does not exist."""

    def __str__(self) -> str:
        return self.args[0] if self.args else "未找到远程设备"


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


_DEVICE_FILE_ERROR = "远程设备清单无法读取，已保留原文件。请在电脑端检查设备清单或从备份恢复。"


def _stored_device(row: Any) -> RemoteDevice:
    # The permissive wire model coerces missing fields and unknown permissions.
    # Validate the persisted values before any such conversion or last-seen update.
    if (not isinstance(row, dict)
            or any(not isinstance(row.get(key), str) or not row[key].strip()
                   for key in ("id", "name", "platform", "token_hash", "permission"))
            or row["id"] != row["id"].strip() or row.get("device_id", row["id"]) != row["id"]
            or row["permission"] not in ("chat_only", "full_control")
            or not re.fullmatch("[0-9a-f]{64}", row["token_hash"])):
        raise LocalDataError(_DEVICE_FILE_ERROR)
    for key in ("created_at", "last_seen_at"):
        value = row.get(key)
        # Unix seconds through year 9999. Reject booleans and non-finite floats.
        if type(value) not in (int, float) or not 0 < value < 253402300800:
            raise LocalDataError(_DEVICE_FILE_ERROR)
    return RemoteDevice(id=row["id"], name=row["name"], platform=row["platform"],
                        permission=row["permission"], token_hash=row["token_hash"],
                        created_at=row["created_at"], last_seen_at=row["last_seen_at"])


class _RemoteStream:
    """One revocable response, registered atomically with authentication."""

    def __init__(self) -> None:
        self.device_id = ""
        self._loop = asyncio.get_running_loop()
        self._task: asyncio.Task | None = None
        self.revoked = False

    def revoke(self) -> None:
        # Revocation runs on a worker. Stop sending immediately, and wake an
        # idle receiver on the loop so it can release its subscriptions.
        self.revoked = True
        try:
            self._loop.call_soon_threadsafe(self._interrupt)
        except RuntimeError:
            if not self._loop.is_closed():
                raise

    def _interrupt(self):
        if self._task is not None:
            self._task.cancel()

    async def serve(self, app, scope, receive, send):
        socket = scope["type"] == "websocket"
        started = finished = fixed_length = False

        async def guarded_send(message):
            nonlocal started, finished, fixed_length
            if self.revoked:
                raise asyncio.CancelledError
            kind = message["type"]
            if kind == "http.response.start":
                fixed_length = any(k.lower() == b"content-length" for k, _ in message.get("headers", ()))
            if kind in ("websocket.accept", "http.response.start"):
                started = True
            if kind == "websocket.close" or (kind == "http.response.body" and not message.get("more_body")):
                finished = True
            await send(message)

        if not self.revoked:
            self._task = asyncio.create_task(app(scope, receive, guarded_send))
            try:
                await self._task
            except asyncio.CancelledError:
                if not self.revoked:
                    raise
            finally:
                self._task = None
        if self.revoked and not finished:
            try:
                if socket or not started:
                    await _deny_remote(scope["type"], send, 401, "此设备已断开，请重新配对。")
                elif not fixed_length:
                    # A truncated Content-Length response must be closed by the server.
                    # Sending a synthetic final frame would violate HTTP framing.
                    body = (b'data: {"type":"access_revoked"}\n\n'
                            if scope["path"].startswith("/api/events/") else b"")
                    await send({"type": "http.response.body", "body": body, "more_body": False})
            except OSError:
                # The client has already closed its end of the connection.
                pass


class RemoteAuthStore:
    """Thread-safe persistence and verification for paired devices, pairing tickets, and EasyTier credentials."""

    def __init__(
        self,
        devices_path: Path = REMOTE_DEVICES_FILE,
        secrets_path: Path = SECRETS_FILE,
        *,
        cooldown_seconds: float = _COOLDOWN_SECONDS,
        last_seen_throttle_seconds: float = _LAST_SEEN_THROTTLE_SECONDS,
    ) -> None:
        self.devices_path = Path(devices_path)
        self.secrets_path = Path(secrets_path)
        self._cooldown_seconds = float(cooldown_seconds)
        self._last_seen_throttle_seconds = float(last_seen_throttle_seconds)
        self._lock = threading.RLock()
        self._streams: weakref.WeakSet[_RemoteStream] = weakref.WeakSet()
        self._active_ticket: Optional[PairingTicket] = None
        self._source_failures: Dict[str, int] = {}
        self._source_cooldowns: Dict[str, float] = {}

    def _load_devices_unlocked(self) -> tuple[List[RemoteDevice], dict]:
        raw = read_document(self.devices_path, _DEVICE_FILE_ERROR)
        if raw is None:
            return [], {}
        items = raw.get("devices")
        if not isinstance(items, list):
            raise LocalDataError(_DEVICE_FILE_ERROR)
        devices: List[RemoteDevice] = []
        seen_ids, seen_tokens = set(), set()
        for entry in items:
            dev = _stored_device(entry)
            if dev.id in seen_ids or dev.token_hash in seen_tokens:
                raise LocalDataError(_DEVICE_FILE_ERROR)
            seen_ids.add(dev.id)
            seen_tokens.add(dev.token_hash)
            devices.append(dev)
        return devices, raw

    def _save_devices_unlocked(self, devices: List[RemoteDevice], raw: dict) -> None:
        prior = {str(row["id"]).strip(): row for row in raw.get("devices", [])}
        rows = [{**prior.get(d.id, {}), **d.to_storage_dict()} for d in devices]
        write_document(self.devices_path, {"version": 1, **raw, "devices": rows})

    def create_pairing_ticket(self, ttl_seconds: int = 300) -> PairingTicket:
        with self._lock:
            now = time.time()
            ttl = max(0, int(ttl_seconds))
            ticket = PairingTicket(
                pair_code=f"{secrets.randbelow(1_000_000):06d}",
                pair_secret=secrets.token_urlsafe(24),
                created_at=now,
                expires_at=now + ttl,
            )
            self._active_ticket = ticket
            # Explicit local host issuance starts a fresh pairing window cleanly.
            self._source_failures.clear()
            self._source_cooldowns.clear()
            return ticket

    def _record_failure_unlocked(self, source_key: str, now: float) -> None:
        fails = self._source_failures.get(source_key, 0) + 1
        self._source_failures[source_key] = fails
        ticket = self._active_ticket
        if ticket is not None:
            ticket.failed_attempts += 1
            if ticket.failed_attempts >= _MAX_FAILED_ATTEMPTS:
                ticket.locked = True
        if fails >= _MAX_FAILED_ATTEMPTS or (ticket is not None and ticket.locked):
            self._source_cooldowns[source_key] = now + self._cooldown_seconds
            raise PairingRateLimitError("配对码错误次数过多，当前配对已锁定，请在电脑端重新生成")

    def claim_pairing_ticket(
        self,
        pair_code: str,
        pair_secret: str,
        device_name: str,
        platform: str,
        source_key: str = "default",
    ) -> Tuple[RemoteDevice, str]:
        clean_code = str(pair_code or "").strip()
        clean_secret = str(pair_secret or "").strip()
        clean_source = str(source_key or "default").strip() or "default"
        clean_name = str(device_name or "").strip()[:64] or "远程设备"
        clean_platform = str(platform or "").strip()[:32] or "unknown"

        with self._lock:
            now = time.time()
            cooldown_until = self._source_cooldowns.get(clean_source, 0.0)
            if now < cooldown_until:
                raise PairingRateLimitError("配对尝试过于频繁，请稍后再试或在电脑端重新生成")

            ticket = self._active_ticket
            if ticket is None:
                self._record_failure_unlocked(clean_source, now)
                raise PairingError("当前没有有效的配对码，请在电脑端生成后再试")

            if ticket.locked:
                self._source_cooldowns[clean_source] = now + self._cooldown_seconds
                raise PairingRateLimitError("当前配对码已锁定，请在电脑端重新生成")

            if ticket.used:
                raise PairingError("该配对码已使用，请在电脑端重新生成")

            if now >= ticket.expires_at:
                raise PairingError("配对码已过期，请在电脑端重新生成")

            code_ok = bool(clean_code) and secrets.compare_digest(
                clean_code.encode("utf-8"), ticket.pair_code.encode("utf-8")
            )
            secret_ok = (
                True
                if not clean_secret
                else secrets.compare_digest(
                    clean_secret.encode("utf-8"), ticket.pair_secret.encode("utf-8")
                )
            )
            if not (code_ok and secret_ok):
                self._record_failure_unlocked(clean_source, now)
                raise PairingError("配对码或配对密钥不正确")

            raw_token = secrets.token_urlsafe(32)
            device = RemoteDevice(
                id=f"dev_{uuid.uuid4().hex[:12]}",
                name=clean_name,
                platform=clean_platform,
                permission="chat_only",
                token_hash=_hash_token(raw_token),
                created_at=now,
                last_seen_at=now,
            )
            devices, document = self._load_devices_unlocked()
            devices.append(device)
            self._save_devices_unlocked(devices, document)
            ticket.used = True
            self._source_failures.pop(clean_source, None)
            self._source_cooldowns.pop(clean_source, None)
            return device, raw_token

    def verify_token(self, raw_token: str, *, stream: _RemoteStream | None = None) -> Optional[RemoteDevice]:
        if not isinstance(raw_token, str):
            return None
        token = raw_token.strip()
        if not token:
            return None
        candidate_hash = _hash_token(token)
        with self._lock:
            devices, document = self._load_devices_unlocked()
            matched: Optional[RemoteDevice] = None
            for dev in devices:
                if secrets.compare_digest(candidate_hash, dev.token_hash):
                    matched = dev
            if matched is None:
                return None
            now = time.time()
            if now - matched.last_seen_at >= self._last_seen_throttle_seconds:
                matched.last_seen_at = now
                self._save_devices_unlocked(devices, document)
            if stream is not None:
                stream.device_id = matched.id
                self._streams.add(stream)
            return matched

    def list_devices(self) -> List[RemoteDevice]:
        with self._lock:
            return self._load_devices_unlocked()[0]

    def set_permission(self, device_id: str, permission: PermissionLevel) -> RemoteDevice:
        if permission not in ("chat_only", "full_control"):
            raise ValueError("无效的远程权限档位")
        with self._lock:
            devices, document = self._load_devices_unlocked()
            for dev in devices:
                if dev.id == device_id:
                    dev.permission = permission
                    self._save_devices_unlocked(devices, document)
                    return dev
            raise DeviceNotFoundError(f"未找到远程设备: {device_id}")

    def revoke_device(self, device_id: str) -> bool:
        with self._lock:
            devices, document = self._load_devices_unlocked()
            kept = [dev for dev in devices if dev.id != device_id]
            if len(kept) == len(devices):
                return False
            self._save_devices_unlocked(kept, document)
            for stream in tuple(self._streams):
                if stream.device_id == device_id:
                    stream.revoke()
            return True

    def ensure_easytier_identity(self) -> Dict[str, str]:
        with self._lock, edit_secrets(self.secrets_path) as sec:
            remote_sec = sec["remote"]
            network_name = str(remote_sec.get("network_name") or "").strip()
            network_secret = str(remote_sec.get("network_secret") or "").strip()
            if not network_name:
                network_name = f"tavern-{secrets.token_hex(8)}"
                remote_sec["network_name"] = network_name
            if not network_secret:
                network_secret = secrets.token_urlsafe(24)
                remote_sec["network_secret"] = network_secret
            return {"network_name": network_name, "network_secret": network_secret}


def _normalize_route_path(raw_path: str) -> str:
    path = (raw_path or "/").replace("\\", "/")
    norm = posixpath.normpath(path)
    if not norm.startswith("/"):
        norm = "/" + norm
    while norm.startswith("//"):
        norm = norm[1:]
    if len(norm) > 1:
        norm = norm.rstrip("/")
    return norm


def _has_unsafe_path_chars(raw_path: str) -> bool:
    if not raw_path:
        return False
    if "\\" in raw_path or "\x00" in raw_path:
        return True
    return ".." in raw_path.split("/")


def _is_chat_only_config_keys(body_keys: set[str]) -> bool:
    for key in body_keys:
        if "." in key:
            section, subkey = key.split(".", 1)
            if section not in _CHAT_ONLY_CONFIG_KEYS:
                return False
            if section == "voice_settings":
                low = subkey.lower()
                if low in _DISALLOWED_VOICE_KEYS or low.endswith(_VOICE_PATH_SUFFIXES):
                    return False
        elif key not in _CHAT_ONLY_CONFIG_KEYS:
            return False
    return True


_CAPABILITY_LABELS = {
    "vision": ("supported", "unsupported", "unknown"),
    "thinking": ("optional", "required", "unsupported", "unknown"),
    "cache": ("automatic", "explicit", "none", "unknown"),
    "long_context_mode": ("standard", "native_1m", "gateway_beta"),
}
_CAPABILITY_CHOICES = {
    "supported_modes": ("auto", "native_on", "native_off", "tag_fallback"),
    "supported_efforts": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
}
_TOKEN_LIMITS = ("context_window", "input_token_limit", "output_token_limit")


def _public_limits(row: dict, fields: tuple[str, ...]) -> dict:
    return {k: row[k] for k in fields if type(row.get(k)) is int and 0 < row[k] < 2**53}


def _chat_model_summary(model: dict, labels: ModelLabelFilter) -> dict:
    # Catalogue data is untrusted. Only protocol vocabulary and scalar limits
    # may cross this boundary, never arbitrary dictionaries or vendor strings.
    visible = {"id": model["id"]}
    if labels.allows(model.get("name")):
        visible["name"] = model["name"]
    visible.update({k: model[k] for k in ("enabled", "supports_vision", "vision_override")
                    if type(model.get(k)) is bool})
    visible.update(_public_limits(model, (*_TOKEN_LIMITS, "context_window_override")))
    caps = model.get("capabilities")
    if isinstance(caps, dict):
        safe = _public_limits(caps, _TOKEN_LIMITS)
        for key, values in _CAPABILITY_LABELS.items():
            if caps.get(key) in values:
                safe[key] = caps[key]
        for key, choices in _CAPABILITY_CHOICES.items():
            if isinstance(caps.get(key), list):
                safe[key] = list(dict.fromkeys(v for v in caps[key] if v in choices))
        visible["capabilities"] = safe
    return visible


def remote_settings_view(cfg: dict, *, full_control: bool) -> dict:
    """Apply the same capability boundary to both reads and PATCH responses."""
    # Remote network configuration and installed engine paths are PC-only.
    cfg.pop("remote_settings", None)
    cfg.pop("update_settings", None)
    cfg["voice_settings"] = {
        name: value for name, value in cfg.get("voice_settings", {}).items()
        if not name.lower().endswith(_VOICE_PATH_SUFFIXES)
        and (full_control or _is_chat_only_config_keys({f"voice_settings.{name}"}))
    }
    if full_control:
        return cfg
    view = {key: cfg[key] for key in _CHAT_ONLY_CONFIG_KEYS if key in cfg}
    revision = cfg.get("providers_revision")
    if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{16}", revision):
        view["providers_revision"] = revision
    for key in ("version", "storage_warning"):
        if key in cfg:
            view[key] = cfg[key]
    view["memory_settings"] = {k: v for k, v in cfg.get("memory_settings", {}).items() if k != "summarizer_prompt"}
    view["vision_settings"] = {}
    view["providers"] = []
    # Older saved catalogues may predate the fetch filter. Check both labels and
    # references independently here, including in a PATCH response.
    try:
        stored = load_secrets()
    except LocalDataError as exc:
        view.setdefault("storage_warning", str(exc))
        return view
    labels = ModelLabelFilter(
        entry["api_key"] for group in ("providers", "profiles") for entry in stored[group].values()
        if isinstance(entry.get("api_key"), str)
    )
    for key in ("active_provider_id", "active_model_id", "summarizer_provider_id", "summarizer_model_id"):
        if cfg.get(key) == "" or labels.allows(cfg.get(key)):
            view[key] = cfg[key]
    view["vision_settings"] = {k: v for k, v in cfg.get("vision_settings", {}).items()
                               if k in ("vision_provider_id", "vision_model_id") and (v == "" or labels.allows(v))}
    for provider in cfg.get("providers", []):
        if not labels.allows(provider.get("id")):
            continue
        summary = {"id": provider["id"]}
        summary.update({k: provider[k] for k in ("name", "protocol") if labels.allows(provider.get(k))})
        summary.update({k: provider[k] for k in ("enabled", "requires_key", "catalog_emptied")
                        if type(provider.get(k)) is bool})
        summary["models"] = [_chat_model_summary(model, labels) for model in provider.get("models", [])
                             if labels.allows(model.get("id"))]
        view["providers"].append(summary)
    return view


def classify_remote_route(
    method: str,
    path: str,
    body_keys: Optional[set[str]] = None,
) -> RouteTier:
    """Classify a request into public, chat_only, full_control, or local_only."""
    if _has_unsafe_path_chars(path):
        return "local_only"
    norm = _normalize_route_path(path)
    verb = str(method or "GET").upper()
    is_read = verb in ("GET", "HEAD")

    if not (norm == "/api" or norm.startswith("/api/")):
        return "public" if is_read else "local_only"

    if norm == "/api/remote/ping" and is_read:
        return "public"
    if norm == "/api/remote/pair/claim" and verb == "POST":
        return "public"
    if norm in ("/api/remote/session", "/api/remote/notifications/stream") and is_read:
        return "chat_only"
    if norm == "/api/remote/logout" and verb == "POST":
        return "chat_only"
    if norm == "/api/remote" or norm.startswith("/api/remote/"):
        return "local_only"

    if norm == "/api/system" or norm.startswith("/api/system/"):
        return "local_only"
    if norm == "/api/vision" or norm.startswith("/api/vision/"):
        return "local_only"

    if norm == "/api/config" and verb == "PATCH":
        if body_keys is None:
            return "full_control"
        if any(k.partition(".")[0] in ("remote_settings", "update_settings") for k in body_keys):
            return "local_only"
        return "chat_only" if _is_chat_only_config_keys(body_keys) else "full_control"

    if is_read and norm in (
        "/api/health",
        "/api/about",
        "/api/config",
        "/api/llm/protocols",
        "/api/attachments/capabilities",
    ):
        return "chat_only"

    if norm.startswith("/api/sessions/test/"):
        return "full_control"
    if norm == "/api/memory/v2/backups" or norm.startswith("/api/memory/v2/backups/"):
        return "local_only"
    if norm == "/api/chat/memory-trace":
        return "full_control"
    if norm in ("/api/memory/v2/library", "/api/memory/v2/library/detail", "/api/memory/v2/items/search"):
        return "chat_only" if verb == "POST" else "full_control"
    if norm.startswith("/api/memory/v2/library/"):
        return "full_control"
    if norm.startswith("/api/memory/v2/") and verb == "DELETE":
        return "local_only"
    if norm == "/api/memory/v2" or norm.startswith("/api/memory/v2/"):
        return "chat_only" if is_read else "full_control"
    # Phone chat may append a turn or create a conversation, but must not
    # replace history, change its branches, edit memories or export archives.
    if norm.startswith("/api/exports/") or norm == "/api/character/export":
        return "full_control"
    if norm == "/api/sessions" and verb == "POST":
        return "chat_only"
    if norm == "/api/sessions" or norm.startswith("/api/sessions/"):
        return "chat_only" if is_read and not norm.endswith("/export") else "full_control"
    if norm.startswith("/api/messages/") or norm == "/api/chat/regenerate":
        return "full_control"
    if norm.startswith(("/api/capsules/", "/api/memory/", "/api/global_impressions/", "/api/personas/")) or norm in (
        "/api/global_impressions", "/api/personas"
    ):
        return "chat_only" if is_read else "full_control"
    if (
        (verb == "POST" and norm in ("/api/chat/send", "/api/chat/abort", "/api/chat/upload", "/api/chat/discard-draft-upload",
                                     "/api/chat/inspect", "/api/chat/playback-progress"))
        or norm.startswith("/api/events/")
        or norm in ("/api/voice/synthesize", "/api/voice/asr", "/api/voice/prepare-asr", "/api/voice/playback-presence")
        or (is_read and norm.startswith(("/api/audio/", "/api/uploads/")))
    ):
        return "chat_only"

    if is_read and (norm in ("/api/stage/status", "/api/stage/outfits") or _OUTFIT_THUMB_RE.fullmatch(norm)):
        return "chat_only"
    if verb in ("WS", "GET") and norm in ("/api/stage/ws", "/api/stage/stream"):
        return "chat_only"
    if norm == "/api/stage" or norm.startswith("/api/stage/"):
        return "full_control"

    if norm == "/api/bgm" or norm.startswith("/api/bgm/"):
        return "chat_only"
    if norm == "/api/singing" or norm.startswith("/api/singing/"):
        return "chat_only"
    if verb == "POST" and (norm == "/api/songs/event" or _SONG_CUE_RE.fullmatch(norm)):
        return "chat_only"
    if is_read and (norm in ("/api/songs", "/api/songs/separation_status") or _SONG_READ_RE.fullmatch(norm)):
        return "chat_only"
    if norm == "/api/songs" or norm.startswith("/api/songs/"):
        return "full_control"

    if norm in ("/api/characters", "/api/characters/active"):
        return "chat_only"
    if is_read and (
        norm in (
            "/api/character",
            "/api/world_info",
            "/api/presets",
            "/api/themes",
            "/api/avatars",
            "/api/emotions",
            "/api/soundboard",
        )
        or norm.startswith("/api/character/cover/")
        or _PRESET_READ_RE.fullmatch(norm)
    ):
        return "chat_only"
    if norm.startswith(("/api/character", "/api/world_info", "/api/presets", "/api/themes", "/api/emotions")):
        return "full_control"
    if norm == "/api/voice/engine":
        return "full_control"

    if is_read and _PLUGIN_IMAGE_RE.fullmatch(norm):
        return "chat_only"
    if norm == "/api/plugins" or norm.startswith("/api/plugins/"):
        return "full_control"

    if (
        norm == "/api/providers"
        or norm.startswith("/api/providers/")
        or norm == "/api/profiles"
        or norm.startswith("/api/profiles/")
        or norm == "/api/logs"
        or norm.startswith("/api/logs/")
    ):
        return "full_control"

    return "local_only"


def _extract_headers(scope: Dict[str, Any]) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for raw_key, raw_val in scope.get("headers") or ():
        key = raw_key.decode("latin-1").lower()
        val = raw_val.decode("latin-1")
        if key == "cookie" and key in headers:
            headers[key] = headers[key] + "; " + val
        elif key not in headers:
            headers[key] = val
    return headers


def _extract_remote_token(headers: Dict[str, str]) -> str:
    auth_header = headers.get("authorization", "").strip()
    if auth_header:
        scheme, _, creds = auth_header.partition(" ")
        if scheme.lower() == "bearer" and creds.strip():
            return creds.strip()

    cookie_header = headers.get("cookie", "")
    if cookie_header:
        for part in cookie_header.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name.strip() == REMOTE_TOKEN_COOKIE:
                cleaned = value.strip()
                if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
                    cleaned = cleaned[1:-1]
                if cleaned:
                    return cleaned
    return ""


async def _send_json(send: Any, status: int, data: dict) -> None:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _send_json_error(send: Any, status: int, detail: str) -> None:
    await _send_json(send, status, {"detail": detail})


async def _deny_remote(scope_type: str, send: Any, status: int, detail: str) -> None:
    if scope_type == "http":
        await _send_json_error(send, status, detail)
    else:
        await send({"type": "websocket.close", "code": 1008})


async def _read_bounded_asgi_body(
    receive: Any,
    headers: Dict[str, str],
    max_bytes: int,
) -> Tuple[bytes, List[Dict[str, Any]]]:
    content_length = headers.get("content-length")
    if content_length:
        try:
            parsed_len = int(content_length)
        except ValueError:
            parsed_len = 0
        if parsed_len > max_bytes:
            raise _PayloadTooLargeError()
    buf = bytearray()
    trailing: List[Dict[str, Any]] = []
    while True:
        message = await receive()
        msg_type = message.get("type")
        if msg_type == "http.disconnect":
            trailing.append(message)
            break
        if msg_type != "http.request":
            continue
        chunk = message.get("body", b"")
        if chunk:
            if len(buf) + len(chunk) > max_bytes:
                raise _PayloadTooLargeError()
            buf.extend(chunk)
        if not message.get("more_body", False):
            break
    return bytes(buf), trailing


class RemoteAccessMiddleware:
    """ASGI middleware authenticating and enforcing permission tiers on remote listener traffic."""

    def __init__(self, app: Any, auth_store_getter: Callable[[], Optional[RemoteAuthStore]] | RemoteAuthStore) -> None:
        self.app = app
        self._auth_store_getter = auth_store_getter

    def _get_store(self) -> Optional[RemoteAuthStore]:
        if callable(self._auth_store_getter):
            return self._auth_store_getter()
        return self._auth_store_getter

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket") or not scope.get("tavern_remote_listener"):
            await self.app(scope, receive, send)
            return

        raw_path = str(scope.get("path") or "/")
        method = "WS" if scope_type == "websocket" else str(scope.get("method") or "GET").upper()

        if scope_type == "http" and classify_remote_route(method, raw_path) == "public":
            await self.app(scope, receive, send)
            return

        headers = _extract_headers(scope)
        token = _extract_remote_token(headers)
        store = self._get_store()
        norm = _normalize_route_path(raw_path)
        # FileResponse, range reads and streaming exports can all outlive the
        # device. Logout itself must still return its cookie deletion.
        stream = None if method == "POST" and norm == "/api/remote/logout" else _RemoteStream()
        device = None
        if store is not None and token:
            try:
                device = await asyncio.to_thread(store.verify_token, token, stream=stream)
            except LocalDataError:
                await _deny_remote(scope_type, send, 503, "暂时无法验证此设备，请在电脑端检查远程访问设置。")
                return
        if device is None:
            # The pairing screen can ask for anonymous lock state without
            # executing any authenticated route, even on stale cookies.
            if (method == "GET" and raw_path == "/api/remote/session"
                    and headers.get("x-tavern-check-pairing") == "1"):
                await _send_json(send, 200, {"remote": True, "authenticated": False,
                                             "permission": "chat_only", "device": None})
                return
            await _deny_remote(scope_type, send, 401, "请先扫码或输入配对码连接本机酒馆")
            return

        scope["tavern_remote_device"] = device

        if _has_unsafe_path_chars(raw_path):
            await _deny_remote(scope_type, send, 403, "此操作仅限在电脑本机酒馆执行")
            return

        async def config_patch(scope, receive, send):
            try:
                raw_body, trailing = await _read_bounded_asgi_body(receive, headers, _MAX_CONFIG_PATCH_BYTES)
            except _PayloadTooLargeError:
                await _send_json_error(send, 413, "请求体过大")
                return

            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                await _send_json_error(send, 400, "配置载荷必须为有效 JSON 对象")
                return

            if not isinstance(payload, dict):
                await _send_json_error(send, 400, "配置载荷必须为 JSON 对象")
                return

            body_keys = {str(k) for k in payload.keys()}
            voice_cfg = payload.get("voice_settings")
            if isinstance(voice_cfg, dict):
                for subkey in voice_cfg.keys():
                    body_keys.add(f"voice_settings.{subkey}")

            tier = classify_remote_route(method, raw_path, body_keys)
            if tier == "local_only":
                await _send_json_error(send, 403, "此操作仅限在电脑本机酒馆执行")
                return
            if tier == "full_control" and device.permission != "full_control":
                await _send_json_error(send, 403, "该操作需在电脑端开启「允许完整管理」后才可用")
                return

            replayed = False

            async def replay_receive() -> Dict[str, Any]:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                if trailing:
                    return trailing.pop(0)
                return await receive()

            if not stream.revoked:
                await self.app(scope, replay_receive, send)

        if scope_type == "http" and method == "PATCH" and norm == "/api/config":
            # Registration covers the very first receive, including stalled uploads.
            await stream.serve(config_patch, scope, receive, send)
            return

        tier = classify_remote_route(method, raw_path)
        if tier == "local_only":
            await _deny_remote(scope_type, send, 403, "此操作仅限在电脑本机酒馆执行")
            return

        if tier == "full_control" and device.permission != "full_control":
            await _deny_remote(scope_type, send, 403, "该操作需在电脑端开启「允许完整管理」后才可用")
            return

        if stream is not None:
            # Keep file transfers cancellable between chunks even on servers
            # offering a one-shot file transfer extension.
            if "http.response.pathsend" in scope.get("extensions", {}):
                scope = dict(scope, extensions={k: v for k, v in scope["extensions"].items()
                                               if k != "http.response.pathsend"})
            await stream.serve(self.app, scope, receive, send)
        else:
            await self.app(scope, receive, send)
