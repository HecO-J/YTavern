"""Installation-wide release checks, staging and explicit local restart."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import httpx

from backend.core.instance import instance_id
from backend.core.paths import APP_ROOT, USER_DATA_DIR
from backend.services import update_helper as helper, update_package as package, update_releases as releases
from backend.services.update_activity import is_idle
from backend.storage.backup import DatabaseBackups

INTERVAL = 12 * 3600
_LOG = logging.getLogger(__name__)


class UpdateConflict(ValueError):
    pass


class _Paused(Exception):
    pass


def read_object(path: Path) -> dict:
    try:
        result = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(result, dict):
            return result
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _describe(error):
    if isinstance(error, (package.PackageError, package.ManualUpdate, releases.ReleaseError, UpdateConflict)):
        return str(error)
    if isinstance(error, (asyncio.TimeoutError, httpx.TimeoutException)):
        return "连接 GitHub 超时，请稍后重试。"
    if isinstance(error, httpx.ProxyError):
        return "无法通过代理连接 GitHub，请检查系统代理设置或代理软件是否正在运行。"
    if isinstance(error, httpx.HTTPError):
        return "暂时无法连接 GitHub，请检查网络后再试。"
    if isinstance(error, OSError):
        return "无法读写更新文件，请检查磁盘空间和目录权限。"
    return "无法读取发行信息，请稍后重试或前往发布页查看。"


def _launch(root, port, owner, manifest):
    env = {**os.environ, "YTAVERN_USER_DATA": str(USER_DATA_DIR)}
    if owner:
        env["YTAVERN_DESKTOP_SHUTDOWN_TOKEN"] = owner
    child = subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", str(root / "backend/services/update_helper.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd=root, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        close_fds=True, start_new_session=os.name != "nt",
    )
    # Do not shut down if the helper cannot import its policy or pin this process.
    timer = threading.Timer(10, child.kill)
    timer.start()
    try:
        child.stdin.write(json.dumps({"manifest": manifest, "pid": os.getpid(), "port": port,
                                      "instance": instance_id(root, USER_DATA_DIR)}).encode() + b"\n")
        child.stdin.flush()
        with child.stdout as pipe:
            if pipe.readline().strip() != b"ready":
                raise UpdateConflict("启动更新程序失败，酒馆仍在运行。")
        return child.stdin
    except BaseException:
        child.stdin.close()
        raise
    finally:
        timer.cancel()


class UpdateManager:
    def __init__(self, rt, settings: dict, root: Path = APP_ROOT):
        self.rt, self.root = rt, root
        assets = read_object(root / "assets_manifest.json")
        self.repo = package.repository(assets.get("release_repo"))
        self.current = str(assets.get("tag") or "未知")
        self.settings = settings.copy()
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self._recover_interrupted()

    def _recover_interrupted(self):
        # The newly spawned backend can start while the helper still owns the lock.
        if not self.repo:
            return
        try:
            folder = helper.workspace(self.root)
            if not (folder / "state.json").is_file():
                return
            with helper.exclusive(folder):
                state = read_object(folder / "state.json")
                if state.get("state") in ("checking", "downloading", "applying"):
                    (folder / package.ARCHIVE_NAME).unlink(missing_ok=True)
                    state.update(state="error", message="上次更新被中断，请重新检查更新。")
                    helper.write_state(folder, state)
        except (OSError, package.PackageError):
            pass

    def configure(self, settings):
        self.settings = settings.copy()
        self.wake.set()

    def _state(self):
        if not self.repo:
            return {"state": "unbound", "message": "尚未绑定公开仓库，请等待发布者提供更新地址。"}
        saved = read_object(helper.workspace(self.root) / "state.json")
        if (saved.get("current"), saved.get("repo"), saved.get("channel")) == (
                self.current, self.repo, self.settings["channel"]):
            return saved
        return {"state": "idle", "message": "尚未检查更新。", "last_checked_at": saved.get("last_checked_at", "")}

    def status(self):
        try:
            state = self._state()
        except (OSError, package.PackageError) as exc:
            state = {"state": "error", "message": _describe(exc)}
        view = {key: str(state.get(key) or "") for key in ("state", "message", "last_checked_at", "version", "notes")}
        view["url"] = releases.release_url(self.repo, view["version"])
        return view

    async def check(self, *, automatic=False):
        if not self.repo or self.lock.locked() or (automatic and not self.settings["auto_check_enabled"]):
            return self.status()
        async with self.lock:
            folder = helper.workspace(self.root)
            with helper.exclusive(folder):
                old = self._state()
                if old.get("state") == "applying":
                    return self.status()
                now = time.time()
                if automatic:
                    try:
                        if now - datetime.fromisoformat(old.get("last_checked_at", "")).timestamp() < INTERVAL:
                            return self.status()
                    except (ValueError, TypeError, OverflowError):
                        pass
                timestamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
                channel = self.settings["channel"]
                state = dict(current=self.current, repo=self.repo, channel=channel, last_checked_at=timestamp,
                             state="checking", message="正在检查更新…")

                def guard():
                    if (channel != self.settings["channel"]
                            or (automatic and not self.settings["auto_check_enabled"])):
                        raise _Paused()

                # Reserve the time on disk before networking. A restart cannot bypass throttling.
                helper.write_state(folder, state)
                try:
                    async with releases.github_client() as client:
                        result = await asyncio.wait_for(
                            releases.discover(self.repo, channel, self.current, guard, client), timeout=20)
                    guard()
                    state.update(result)
                    if state["state"] == "available":
                        package.validate_manifest(self.root, state["manifest"], state["version"], self.repo)
                        if old.get("state") == "ready" and old.get("manifest") == state["manifest"]:
                            state.update(state="ready", message="新版本已就绪，重启后生效。")
                except package.ManualUpdate as exc:
                    state.update(state="manual", message=str(exc))
                except _Paused:
                    state = {**old, "last_checked_at": timestamp}
                except asyncio.CancelledError:
                    helper.write_state(folder, {**old, "last_checked_at": timestamp})
                    raise
                except Exception as exc:
                    if old.get("state") == "ready":
                        state = {**old, "last_checked_at": timestamp,
                                 "message": _describe(exc) + " 上次下载的新版本仍可应用。"}
                    else:
                        state.update(state="error", message=_describe(exc))
                if state["state"] != "ready":
                    (folder / package.ARCHIVE_NAME).unlink(missing_ok=True)
                helper.write_state(folder, state)
                self.wake.set()
        return self.status()

    async def prepare(self):
        if self.lock.locked() or not self.settings["auto_update_enabled"] or not is_idle(self.rt):
            return
        async with self.lock:
            folder = helper.workspace(self.root)
            with helper.exclusive(folder):
                state = self._state()
                if state.get("state") != "available":
                    return
                archive = folder / package.ARCHIVE_NAME

                def guard():
                    if (not self.settings["auto_update_enabled"] or self.settings["channel"] != state["channel"]
                            or not is_idle(self.rt)):
                        raise _Paused()

                try:
                    package.validate_manifest(self.root, state["manifest"], state["version"], self.repo)
                    state.update(state="downloading", message="正在下载并校验更新包…")
                    helper.write_state(folder, state)
                    archive.unlink(missing_ok=True)
                    await releases.download(self.repo, state["version"], archive, guard)
                    guard()
                    await asyncio.to_thread(package.verify_package, self.root, archive, state["manifest"],
                                            state["version"], self.repo)
                    guard()
                    state.update(state="ready", message="新版本已就绪，重启后生效。")
                except _Paused:
                    state.update(state="available", message="已暂停下载，等待空闲时再试。")
                except package.ManualUpdate as exc:
                    state.update(state="manual", message=str(exc))
                except asyncio.CancelledError:
                    state.update(state="available", message="发现新版本。")
                    raise
                except Exception as exc:
                    state.update(state="error", message=_describe(exc))
                finally:
                    if state["state"] != "ready":
                        archive.unlink(missing_ok=True)
                    helper.write_state(folder, state)

    async def apply(self, server):
        if self.lock.locked() or not is_idle(self.rt):
            raise UpdateConflict("酒馆正在工作，请等对话、语音或整理结束后重试。")
        if not getattr(server, "request_shutdown", None) or not getattr(server, "update_port", None):
            raise UpdateConflict("此启动方式无法自动重启，请使用酒馆启动器。")
        async with self.lock:
            folder = helper.workspace(self.root)
            with helper.exclusive(folder):
                state = self._state()
                if state.get("state") != "ready":
                    raise UpdateConflict("当前渠道没有已就绪的更新。")
                archive = folder / package.ARCHIVE_NAME
                try:
                    await asyncio.to_thread(package.verify_package, self.root, archive, state["manifest"],
                                            state["version"], self.repo)
                except Exception as exc:
                    archive.unlink(missing_ok=True)
                    state.update(state="manual" if isinstance(exc, package.ManualUpdate) else "error",
                                 message=_describe(exc))
                    helper.write_state(folder, state)
                    return self.status()
                try:
                    await asyncio.to_thread(DatabaseBackups(self.rt.db).create_manual)
                except Exception as exc:
                    raise UpdateConflict("数据库备份失败，已取消更新。请检查可用空间。") from exc
                if not is_idle(self.rt) or self.settings["channel"] != state["channel"]:
                    raise UpdateConflict("酒馆有新任务或更新渠道已改变，请稍后重试。")
                state.update(state="applying", message="备份已完成，正在重启应用更新…")
                helper.write_state(folder, state)
            try:
                pipe = await asyncio.to_thread(_launch, self.root, server.update_port, server.shutdown_token,
                                               state["manifest"])
                with pipe:
                    if not is_idle(self.rt) or self.settings["channel"] != state["channel"]:
                        raise UpdateConflict("酒馆有新任务或更新渠道已改变，请稍后重试。")
                    pipe.write(b"install\n")
            except Exception as exc:
                message = str(exc) if isinstance(exc, UpdateConflict) else "无法启动更新程序，旧版本仍在运行，请重试。"
                state.update(state="ready", message=message)
                helper.write_state(folder, state)
                raise UpdateConflict(state["message"]) from exc
            server.request_shutdown()
            return self.status()

    async def tick(self):
        if not self.repo:
            return
        if self.settings["auto_check_enabled"] and self._state().get("state") != "ready":
            await self.check(automatic=True)
        if self.settings["auto_update_enabled"] and self._state().get("state") == "available":
            await self.prepare()

    async def run(self):
        if not self.repo:
            return
        await asyncio.sleep(20)
        while True:
            self.wake.clear()
            if not self.settings["auto_check_enabled"] and not self.settings["auto_update_enabled"]:
                await self.wake.wait()
                continue
            try:
                await self.tick()
            except (ValueError, OSError) as exc:
                _LOG.warning("更新任务暂不可用 (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass
