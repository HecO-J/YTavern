"""GitHub release discovery. Never follow a repository or download URL supplied by a client."""
from __future__ import annotations

import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
import sys
from urllib.parse import urljoin, urlsplit
import urllib.request

import httpx

from backend.services.update_package import ARCHIVE_NAME, MANIFEST_NAME, MAX_ARCHIVE_BYTES, repository, version_key

_HOSTS = {"api.github.com", "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
_CHECK_HOSTS = ("api.github.com", "github.com")
_HTTP_PROXY_SCHEMES = {"http", "https"}
_SOCKS_PROXY_SCHEMES = {"socks4", "socks4a", "socks5", "socks5h"}


class ReleaseError(ValueError):
    """Safe to display to the user."""


def select_release(rows, channel: str):
    if not isinstance(rows, list):
        raise ReleaseError("GitHub 返回的版本列表格式不正确，请稍后重试。")
    choices = []
    for row in rows:
        if not isinstance(row, dict) or row.get("draft"):
            continue
        key = version_key(row.get("tag_name"))
        if key and (channel == "beta" or (key[3] and not row.get("prerelease"))):
            choices.append((key, row))
    return max(choices, key=lambda pair: pair[0])[1] if choices else None


def release_url(repo: str, tag: str) -> str:
    if not repository(repo) or not version_key(tag):
        return ""
    return f"https://github.com/{repo}/releases/tag/{tag}"


async def _fetch(client: httpx.AsyncClient, url: str, limit: int, output: Path | None = None, guard=None):
    for _ in range(4):
        target = urlsplit(url)
        if target.scheme != "https" or target.netloc not in _HOSTS:
            raise ReleaseError("下载地址未通过校验，请从发布页手动更新。")
        if guard:
            guard()
        async with client.stream("GET", url) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers.get("location", ""))
                continue
            if response.status_code in (403, 429):
                raise ReleaseError("GitHub 暂时限制了访问，请稍后再试。")
            if response.status_code == 404:
                raise ReleaseError("找不到公开仓库或发行文件，请确认发布页是否可访问。")
            response.raise_for_status()
            if int(response.headers.get("content-length", "0")) > limit:
                raise ReleaseError("发行文件过大，已取消下载。")
            size = 0
            data = bytearray()
            stream = output.open("xb") if output else None
            try:
                async for chunk in response.aiter_bytes(64 * 1024):
                    if guard:
                        guard()
                    size += len(chunk)
                    if size > limit:
                        raise ReleaseError("发行文件过大，已取消下载。")
                    if stream:
                        stream.write(chunk)
                    else:
                        data.extend(chunk)
            finally:
                if stream:
                    stream.close()
            return None if output else json.loads(data)
    raise ReleaseError("下载地址多次跳转，已中止。")


def _normalize_proxy_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return None
    if "://" not in value:
        value = "http://" + value
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    allowed = _HTTP_PROXY_SCHEMES | (_SOCKS_PROXY_SCHEMES if find_spec("socksio") is not None else set())
    if (parsed.scheme.lower() not in allowed or not parsed.hostname
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment or port == 0):
        return None
    return value


def _parse_windows_proxy_server(spec: str) -> dict[str, str]:
    text = spec.strip()
    if not text:
        return {}
    if "=" not in text and ";" not in text:
        return {"http": text, "https": text}
    result: dict[str, str] = {}
    for entry in text.split(";"):
        part = entry.strip()
        if not part or "=" not in part:
            continue
        scheme, _, address = part.partition("=")
        key, val = scheme.strip().lower(), address.strip()
        if not key or not val:
            continue
        if key == "socks" and "://" not in val:
            val = "socks4://" + val
        result[key] = val
    if result.get("socks") and not result.get("https"):
        result["https"] = result["socks"]
    return result


def _windows_system_proxies() -> dict[str, str]:
    if sys.platform != "win32":
        return {}
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            if not winreg.QueryValueEx(key, "ProxyEnable")[0]:
                return {}
            server = str(winreg.QueryValueEx(key, "ProxyServer")[0])
    except (ImportError, OSError, ValueError, TypeError):
        return {}
    try:
        if any(urllib.request.proxy_bypass_registry(host) for host in _CHECK_HOSTS):
            return {}
    except (OSError, ValueError, TypeError):
        pass
    return _parse_windows_proxy_server(server)


def _system_proxies() -> dict[str, str]:
    if sys.platform == "win32":
        return _windows_system_proxies()
    if sys.platform == "darwin":
        getter = getattr(urllib.request, "getproxies_macosx_sysconf", None)
        bypass = getattr(urllib.request, "proxy_bypass_macosx_sysconf", None)
        if callable(getter):
            try:
                if callable(bypass) and any(bypass(host) for host in _CHECK_HOSTS):
                    return {}
                return getter()
            except (OSError, ValueError, TypeError):
                return {}
    return {}


def resolve_github_proxy() -> str | None:
    """Resolve an HTTP(S) proxy from env or OS settings without trusting .netrc or custom CAs."""
    env = urllib.request.getproxies_environment()
    if env.get("no"):
        try:
            if any(urllib.request.proxy_bypass_environment(host, env) for host in _CHECK_HOSTS):
                return None
        except (ValueError, TypeError):
            pass
    for key in ("https", "all"):
        url = _normalize_proxy_url(env.get(key))
        if url:
            return url
    system = _system_proxies()
    for key in ("https", "all"):
        url = _normalize_proxy_url(system.get(key))
        if url:
            return url
    return None


def github_client():
    kwargs = {
        "timeout": httpx.Timeout(15.0, connect=10.0),
        "trust_env": False,
        "headers": {"User-Agent": "YTavern-Updater", "Accept-Encoding": "identity"},
    }
    proxy = resolve_github_proxy()
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


async def discover(repo: str, channel: str, current: str, guard, client: httpx.AsyncClient):
    if not repository(repo) or not version_key(current):
        raise ReleaseError("本机发行清单无效，请确认仓库和版本号。")
    rows = await _fetch(client, f"https://api.github.com/repos/{repo}/releases?per_page=100", 8 << 20, guard=guard)
    row = select_release(rows, channel)
    if not row or version_key(row["tag_name"]) <= version_key(current):
        return {"state": "latest", "message": "已是最新版本，无需更新。"}
    tag = row["tag_name"]
    result = {
        "version": tag, "notes": str(row.get("body") or "").strip()[:600],
        "state": "manual", "message": "此版本未提供自动更新包，请前往发布页查看。"
    }
    if version_key(tag)[0] != version_key(current)[0]:
        result["message"] = "跨大版本更新，请先阅读发布说明并手动安装。"
        return result
    assets = {asset.get("name") for asset in row.get("assets", []) if isinstance(asset, dict)}
    if not {MANIFEST_NAME, ARCHIVE_NAME} <= assets:
        return result
    manifest = await _fetch(client, f"https://github.com/{repo}/releases/download/{tag}/{MANIFEST_NAME}",
                            256 << 10, guard=guard)
    result.update(manifest=manifest, state="available", message="发现新版本。")
    return result


async def download(repo: str, tag: str, path: Path, guard):
    if not release_url(repo, tag):
        raise ReleaseError("发行地址无效。")
    async with github_client() as client:
        await asyncio.wait_for(_fetch(client, f"https://github.com/{repo}/releases/download/{tag}/{ARCHIVE_NAME}",
                                      MAX_ARCHIVE_BYTES, path, guard), timeout=300)
