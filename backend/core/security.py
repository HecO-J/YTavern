# -*- coding: utf-8 -*-
"""API Key 与 B 站登录态本地隔离读取及日志脱敏工具。"""
from __future__ import annotations

import ipaddress
import json
import math
import re
import threading
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, Tuple
from urllib.parse import parse_qsl, urlsplit

from backend.core.local_data import LocalDataError, SECRETS_UNREADABLE, read_document, write_document
from backend.core.paths import APP_ROOT, SECRETS_FILE, USER_DATA_DIR

if TYPE_CHECKING:
    from starlette.requests import Request

_SECRET_PATTERN = re.compile(r"(?:sk-|gh[pousr]_|github_pat_|AIza)[A-Za-z0-9_-]+")
_COOKIE_KV_PATTERN = re.compile(r"(SESSDATA|bili_jct|DedeUserID__ckMd5|tavern_remote_token)=([^;\s\"']+)", re.IGNORECASE)
_HOME_PATTERN = re.compile(
    r"""(?:[A-Z]:[\\/]+Users[\\/]+|/(?:Users|home)/)(?:\\u[0-9a-f]{4}|[^\\/:"<>\r\n\t])+|%USERPROFILE%""",
    re.IGNORECASE,
)
# Quoted JSON/repr values may contain spaces and escaped quotation marks.
_QUOTED = r"""(?:"(?:\\.|[^"\\\r\n])*(?:"|(?=\r?$))|'(?:\\.|[^'\\\r\n])*(?:'|(?=\r?$)))"""
_FIELD = (r"x-api-key|api[_-]?(?:key|token)|(?:access|refresh|auth|session|device)[_-]?token|token|"
          r"x-tavern-device-token|network[_-]?secret|pair[_-]?(?:code|secret)|"
          r"client[_-]?secret|secret|password|sessionid|sessdata|bili_jct|DedeUserID__ckMd5")
_CREDENTIAL = re.compile(
    r"(\b(?:" + _FIELD + r""")["']?[ \t]*[:=][ \t]*)(""" + _QUOTED + r"""|[^\s,;&}"']+)""", re.I | re.M,
)
_HEADER = re.compile(
    r"""(\b(?:authorization|(?:set-)?cookie)["']?[ \t]*[:=][ \t]*)("""
    + _QUOTED + r"|[^\r\n]+)", re.I | re.M,
)
_ESCAPED_FIELD = re.compile(r'(\b(?:' + _FIELD + r'|authorization|cookie)\\+"[ \t]*:)[^\r\n]*', re.I)
_BEARER = re.compile(r"(\bBearer[ \t]+)[\w.~+/=-]+", re.I)
# Older voice workers logged failed synthesis text. Also omit serialized conversation payloads.
_CHAT_PAYLOAD = re.compile(r"""(\b(?:text|ref_text|prompt|messages|chat_history|content)["']?[ \t]*[:=])[^\r\n]*""", re.I)
_SPOKEN_TEXT = re.compile(r"(\b(?:synthesis|prompt) text[ \t]+)[^\r\n]*", re.I)
_LOG_RECORD = re.compile(r"^\s*(?:\d{4}-\d\d-\d\d[ T]\d\d:|\[?(?:DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL)\b)", re.I)
_APP_PATHS = [(re.compile(re.escape(path.as_posix()).replace("/", r"[\\/]+") + r"(?=[\\/]|$|[\s'\"])", re.I), label)
              for path, label in ((USER_DATA_DIR, "<USER_DATA>"), (APP_ROOT, "<APP_ROOT>")) if path.parent != path]
_SECRETS_LOCK = threading.RLock()
_PRIVATE_SETTING = re.compile(_FIELD + r"|authorization|proxy-authorization|cookie|token[_-]?hash|tavern_remote_token|x-goog-api-key", re.I)


def redact_output_line(line: str, after_transcript: bool) -> tuple[str, bool]:
    spoken = bool(_SPOKEN_TEXT.search(line))
    if after_transcript and not spoken and not _LOG_RECORD.match(line):
        return "", True
    return redact_text(line), spoken


def _mask_value(match: re.Match) -> str:
    value = match[2]
    quote = value[0] if value[0] in "\"'" else ""
    return match[1] + quote + "[REDACTED]" + quote


def load_secrets(path: Path | None = None) -> Dict[str, Any]:
    with _SECRETS_LOCK:
        data = read_document(path or SECRETS_FILE, SECRETS_UNREADABLE) or {}
        data.setdefault("version", 1)
        for group in ("providers", "profiles", "bilibili", "remote"):
            if not isinstance(data.setdefault(group, {}), dict):
                raise LocalDataError(SECRETS_UNREADABLE)
        for group in ("providers", "profiles"):
            if not all(isinstance(item, dict) for item in data[group].values()):
                raise LocalDataError(SECRETS_UNREADABLE)
        return data


def save_secrets(data: Dict[str, Any], path: Path | None = None) -> None:
    with _SECRETS_LOCK:
        write_document(path or SECRETS_FILE, data)


@contextmanager
def edit_secrets(path: Path | None = None):
    """Serialize the entire read/modify/write, including remote identity creation."""
    with _SECRETS_LOCK:
        original = load_secrets(path)
        updated = deepcopy(original)
        yield updated
        if updated != original:
            save_secrets(updated, path)


def url_origin(url: str) -> Tuple[str, str]:
    """Normalize the network destination, including IPv6 and default ports."""
    try:
        raw = str(url or "").strip()
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        port = parsed.port
        if (parsed.scheme not in ("http", "https") or not host or parsed.username is not None
                or "\\" in raw or any(ch.isspace() or ord(ch) < 32 for ch in raw)
                or "%" in parsed.netloc or port == 0):
            return "", ""
        if ":" in host:
            host = "[" + host + "]"
        if port is not None and port != (443 if parsed.scheme == "https" else 80):
            host += f":{port}"
        return parsed.scheme, host
    except ValueError:
        return "", ""


def is_local_model_url(url: str) -> bool:
    return bool(url_origin(url)[0]) and _is_loopback_host(urlsplit(url.strip()).hostname)


def _private_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return url.username is not None or any(
            name.lower() == "key" or _PRIVATE_SETTING.fullmatch(name)
            for name, _ in parse_qsl(url.query, keep_blank_values=True)
        )
    except ValueError:
        return True


def public_settings(value: Any) -> Any:
    """Also protect reads of older preferences written outside the current UI."""
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            if _PRIVATE_SETTING.fullmatch(key) or key in ("has_api_key", "key_hint"):
                continue
            if key in ("base_url", "proxy_url") and isinstance(item, str) and _private_url(item):
                clean[key] = ""
            else:
                clean[key] = public_settings(item)
        return clean
    if isinstance(value, list):
        return [public_settings(item) for item in value]
    return value


def validate_public_settings(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if _PRIVATE_SETTING.fullmatch(key) or (
                    key in ("base_url", "proxy_url") and isinstance(item, str) and _private_url(item)):
                raise ValueError("密钥只能通过模型服务的密钥框保存，请勿放入地址或其他设置。")
            validate_public_settings(item)
    elif isinstance(value, list):
        for item in value:
            validate_public_settings(item)


def validate_connection_options(provider: dict) -> None:
    timeout = provider.get("timeout_s", 90.0)
    try:
        valid = type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("模型超时时间必须是大于零的有限数值。")
    for field in ("extra_body", "extra_headers"):
        if not isinstance(provider.get(field, {}), dict):
            raise ValueError(f"{field} 必须为 JSON 对象。")
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in provider.get("extra_headers", {}).items()):
        raise ValueError("模型附加请求头的名称和值必须为字符串。")


def validate_api_key(key: str) -> None:
    # Validate the original input. strip() would silently swallow CR/LF and tabs.
    if not isinstance(key, str) or not key.isprintable():
        raise ValueError("密钥不能包含换行或控制字符，请检查后重新填写。")
    if "••••" in key or "***" in key:
        raise ValueError("不能将密钥提示保存为密钥，请填写完整密钥或留空以保留原密钥。")


def validate_providers(providers: list[dict]) -> None:
    if not providers:
        raise ValueError("至少保留一个模型渠道。")
    seen = set()
    for provider in providers:
        pid = provider.get("id")
        if (not isinstance(pid, str) or not pid.strip() or pid != pid.strip() or pid in seen
                or "::" in pid or "/" in pid or pid == "deepseek-official"):
            raise ValueError("模型服务标识无效或重复，请检查后保存。")
        seen.add(pid)
        validate_connection_options(provider)
        url = provider.get("base_url", "")
        # An empty endpoint is valid for a newly added custom service with no key.
        if not isinstance(url, str) or (url and not url_origin(url)[0]):
            raise ValueError("请填写以 http 或 https 开头的模型服务地址。")
        models = provider.get("models", [])
        if not isinstance(models, list) or not all(
                isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip() for m in models):
            raise ValueError("请检查模型列表和模型标识。")


def _provider_slots(pid: str):
    yield "providers", pid
    yield "profiles", pid
    if pid == "deepseek":
        yield "profiles", "deepseek-official"


def _remove_key(sec: dict, pid: str) -> None:
    for group, name in _provider_slots(pid):
        sec[group].pop(name, None)


def _store_key(sec: dict, pid: str, key: str, base_url: str | None = None) -> None:
    validate_api_key(key)
    key = key.strip(" ")
    if not key:
        return
    for group, name in _provider_slots(pid):
        entry = {"api_key": key}
        if base_url is not None:
            if not url_origin(base_url)[0]:
                raise ValueError("请先填写有效的模型服务地址。")
            entry["origin"] = "://".join(url_origin(base_url))
        sec[group][name] = entry


def get_profile_api_key(profile_id: str, path: Path | None = None, *, base_url: str | None = None) -> str:
    """An in-flight request may hold a profile from before an address/key change."""
    return _key_for_profile(load_secrets(path), profile_id, path, base_url)


def provider_has_key(provider: dict, secrets: dict) -> bool:
    """Report availability from one config read without exposing or caching credentials."""
    return bool(_key_for_profile(secrets, provider["id"], None, provider.get("base_url", "")))


def _key_for_profile(sec: dict, profile_id: str, path: Path | None, base_url: str | None) -> str:
    for group, name in _provider_slots(profile_id):
        entry = sec[group].get(name, {})
        if not entry.get("api_key"):
            continue
        if base_url is not None:
            origin = url_origin(base_url)
            if not origin[0]:
                return ""
            bound = entry.get("origin")
            if bound is None and (path is None or path == SECRETS_FILE):
                # Legacy credentials predate origin binding. Only trust the currently
                # configured destination, never the first channel as a fallback.
                from backend.core.config_manager import _CONFIG_LOCK, load_user_config
                with _CONFIG_LOCK:
                    cfg = load_user_config()
                    if cfg.get("storage_warning") or load_secrets(path)[group].get(name) != entry:
                        return ""
                    bound = next((p.get("base_url") for p in cfg["providers"] if p["id"] == profile_id), "")
            if bound is not None and url_origin(bound) != origin:
                return ""
        return str(entry["api_key"]).strip()
    return ""


def set_profile_api_key(profile_id: str, api_key: str, path: Path | None = None, *, base_url: str | None = None) -> None:
    with edit_secrets(path) as sec:
        _store_key(sec, profile_id, api_key, base_url)


def delete_profile_api_key(profile_id: str, path: Path | None = None) -> None:
    with edit_secrets(path) as sec:
        _remove_key(sec, profile_id)


@contextmanager
def provider_key_change(previous: list, current: list, supplied: tuple[str, str] | None):
    """Called under the config lock. Bind new keys before making the destination visible."""
    old = {p["id"]: url_origin(p.get("base_url")) for p in previous}
    urls = {p["id"]: p.get("base_url", "") for p in current}
    changed = old.keys() ^ urls.keys()
    changed.update(pid for pid in old.keys() & urls.keys() if old[pid] != url_origin(urls[pid]))
    if not changed and not supplied:
        yield
        return
    with _SECRETS_LOCK:
        original = load_secrets()
        updated = deepcopy(original)
        for pid in changed:
            _remove_key(updated, pid)
        if supplied:
            pid, key = supplied
            _store_key(updated, pid, key, urls[pid])
        if updated != original:
            save_secrets(updated)
        try:
            yield
        except BaseException:
            if updated != original:
                save_secrets(original)
            raise


_SAFE_UPLOAD_URL = re.compile(r"^/api/uploads/[A-Za-z0-9_\u4e00-\u9fff.-]+$")


def is_safe_upload_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    if ".." in url or "\\" in url:
        return False
    return bool(_SAFE_UPLOAD_URL.fullmatch(url))


async def read_bounded_body(
    request: Request,
    max_bytes: int,
    error_detail: str = "请求体过大",
    *,
    status_code: int = 413,
) -> bytes:
    """Stream request body chunks with a strict upper bound before buffering."""
    from fastapi import HTTPException

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(status_code=status_code, detail=error_detail)
        except ValueError:
            pass
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(status_code=status_code, detail=error_detail)
        buf.extend(chunk)
    return bytes(buf)


_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_loopback_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _is_allowed_local_scope(scope: Dict[str, Any]) -> bool:
    client = scope.get("client")
    peer_host = client[0] if isinstance(client, (tuple, list)) and client else None
    is_testclient = peer_host == "testclient"
    if peer_host is not None and not is_testclient and not _is_loopback_host(peer_host):
        return False

    raw_headers = scope.get("headers") or ()
    headers: Dict[str, str] = {}
    for k, v in raw_headers:
        key = k.decode("latin-1").lower()
        if key not in headers:
            headers[key] = v.decode("latin-1")

    host = headers.get("host", "")
    if not host or any(ch.isspace() for ch in host):
        return False
    if not (is_testclient and host == "testserver"):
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
            or not _is_loopback_host(parsed_host.hostname)
        ):
            return False

    scheme = str(scope.get("scheme") or "http").lower()
    expected_scheme = "https" if scheme in ("https", "wss") else "http"
    origin = headers.get("origin")
    if origin is not None:
        try:
            parsed_origin = urlsplit(origin)
            _ = parsed_origin.port
        except ValueError:
            return False
        if (
            parsed_origin.scheme != expected_scheme
            or parsed_origin.username is not None
            or parsed_origin.password is not None
            or parsed_origin.path
            or parsed_origin.query
            or parsed_origin.fragment
            or parsed_origin.netloc != host
        ):
            return False

    if scope.get("type") == "http":
        method = str(scope.get("method") or "GET").upper()
        fetch_site = headers.get("sec-fetch-site")
        if method in _MUTATING_METHODS and fetch_site is not None:
            if fetch_site.strip().lower() not in ("same-origin", "none"):
                return False

    return True


class LocalOriginGuardMiddleware:
    """ASGI middleware enforcing loopback peer/Host and strict same-origin checks."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type in ("http", "websocket") and not scope.get("tavern_remote_listener") and not _is_allowed_local_scope(scope):
            if scope_type == "http":
                body = json.dumps({"detail": "仅允许本机酒馆页面访问"}, ensure_ascii=False).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"application/json; charset=utf-8"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope_type != "http" or not scope.get("path", "").startswith("/api/"):
            await self.app(scope, receive, send)
            return

        async def send_api_response(message):
            if message["type"] == "http.response.start":
                from starlette.datastructures import MutableHeaders

                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                if headers.get("content-type", "").startswith(("application/json", "text/event-stream")):
                    directives = headers.get("cache-control", "")
                    if "no-store" not in directives.lower():
                        headers["Cache-Control"] = f"{directives}, no-store" if directives else "no-store"
            await send(message)

        await self.app(scope, receive, send_api_response)


def contains_private_settings(value: Any) -> bool:
    """Detect provider configuration and saved credentials in structured exports."""
    if isinstance(value, dict):
        return any(key.casefold() == "providers"
                   or (bool(item) and re.fullmatch(_FIELD + r"|authorization|cookie|token[_-]?hash|tavern_remote_token", key, re.I) is not None)
                   or contains_private_settings(item) for key, item in value.items())
    return isinstance(value, list) and any(contains_private_settings(item) for item in value)


def plugin_media_headers(path: Path) -> dict[str, str]:
    if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".svg",
                                   ".wav", ".mp3", ".ogg", ".opus", ".flac", ".m4a", ".json"}:
        from fastapi import HTTPException
        raise HTTPException(404, "素材格式不可用")
    return {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"}


def get_bilibili_cookie(path: Path = SECRETS_FILE) -> str:
    sec = load_secrets(path)
    return str(sec.get("bilibili", {}).get("cookie", "")).strip()


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """清理错误日志或堆栈中的 API Key、Cookie 与 URL key 参数。"""
    if not text:
        return text
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "[REDACTED]")
    for pattern, label in _APP_PATHS:
        text = pattern.sub(label, text)
    out = _SPOKEN_TEXT.sub(r"\1[REDACTED]", text)
    out = _CHAT_PAYLOAD.sub(r"\1[REDACTED]", out)
    out = _ESCAPED_FIELD.sub(r"\1[REDACTED]", out)
    out = _HEADER.sub(_mask_value, out)
    out = _CREDENTIAL.sub(_mask_value, out)
    out = _BEARER.sub(r"\1[REDACTED]", out)
    out = _SECRET_PATTERN.sub("[REDACTED_KEY]", out)
    out = _COOKIE_KV_PATTERN.sub(r"\1=[REDACTED]", out)
    out = re.sub(r"([?&](?:key|q|keyword)=)[^&\s\"']+", r"\1[REDACTED]", out, flags=re.IGNORECASE)
    return _HOME_PATTERN.sub("<USER_HOME>", out)
