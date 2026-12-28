# -*- coding: utf-8 -*-
"""YousaStage Unity 6 standalone player process supervisor and loopback QOI WS client."""

from __future__ import annotations

import asyncio
import ctypes
import inspect
import io as io
import json
import logging
import os
import secrets
import socket
import subprocess
import threading as threading
import time
from dataclasses import dataclass as dataclass
from pathlib import Path
from typing import Any, Callable, Literal as Literal, Optional, Sequence

import websockets
from websockets.exceptions import ConnectionClosed

from backend.avatar.stage_frames import StageFrame as StageFrame, StageFrames as _StageFrames
from backend.avatar.stage_protocol import (
    ACTIVITY_STATES as ACTIVITY_STATES,
    DEFAULT_M1_OUTFIT_ID,
    compute_locked_16_9_viewport as compute_locked_16_9_viewport,
    crop_thumbnail_rgba_256 as crop_thumbnail_rgba_256,
    decode_qoi_rgba as decode_qoi_rgba,
    load_merged_outfits,
    resolve_default_outfit_id,
)
from backend.avatar.stage_thumbnails import StageThumbnails as _StageThumbnails
from backend.avatar.stage_viewports import (
    _VALID_WINDOW_MODES as _VALID_WINDOW_MODES,
    StageViewports as _StageViewports,
    StreamView as StreamView,
    WindowMode as WindowMode,
)
from backend.avatar.vrm_metadata import public_outfit_tuning
from backend.core.instance import windows_port_idle
from backend.core.paths import (
    BUILTIN_STAGE_DIR,
    LOGS_DIR,
    STAGE_OVERRIDES_FILE,
    TMP_DIR,
    USER_STAGE_DIR,
    resolve_stage_player_exe,
)

LOGGER = logging.getLogger(__name__)

_MAX_WS_PAYLOAD_BYTES = 24 * 1024 * 1024  # Worst-case 1440p QOI uses five bytes per pixel.
_STILL_ACTIVE = 259


def _outfit_asset(payload: dict[str, Any]) -> tuple[str, Optional[int]]:
    """An ID can refer to a user override or the built-in file it shadows."""
    path = str(payload.get("path") or "")
    try:
        return path, os.stat(path).st_mtime_ns
    except (OSError, ValueError):
        return path, None


def _alloc_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == _STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _default_spawn(cmd: list[str]) -> subprocess.Popen[bytes]:
    exe_dir = Path(cmd[0]).resolve().parent
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOGS_DIR / "yousa_stage_player.log"
    from backend.core.process_log import process_log_pipe
    with process_log_pipe(log_path) as log_file:
        return subprocess.Popen(
            cmd,
            cwd=str(exe_dir),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


class UnityStageProcess:
    """Manage single-instance YousaStage.exe lifecycle, WS auth, Sleep Gate, and QOI frames."""

    def __init__(
        self,
        *,
        exe_resolver: Callable[[], Optional[Path]] = resolve_stage_player_exe,
        builtin_stage_dir: Path = BUILTIN_STAGE_DIR,
        user_stage_dir: Path = USER_STAGE_DIR,
        lock_path: Path = TMP_DIR / "yousa_stage.lock",
        spawn_fn: Optional[Callable[[list[str]], Any]] = None,
        overrides_file: Optional[Path] = None,
        builtin_outfits_dir: Optional[Path] = None,
        user_outfits_dir: Optional[Path] = None,
        legacy_user_dir: Optional[Path] = None,
        legacy_overrides: Optional[Path] = None,
        preferred_id: Optional[str] = None,
        reference_id: Optional[str] = None,
        max_restarts: int = 3,
        backoff_delays: Sequence[float] = (0.25, 0.5, 1.0),
        ready_timeout: float = 20.0,
    ) -> None:
        self._exe_resolver = exe_resolver
        self._builtin_stage_dir = Path(builtin_stage_dir)
        self._user_stage_dir = Path(user_stage_dir)
        self._builtin_outfits_dir = builtin_outfits_dir or self._builtin_stage_dir / "outfits"
        self._user_outfits_dir = user_outfits_dir or self._user_stage_dir / "outfits"
        self._legacy_user_dir = legacy_user_dir
        self._legacy_overrides = legacy_overrides
        self._preferred_id = preferred_id
        self._reference_id = DEFAULT_M1_OUTFIT_ID if reference_id is None else reference_id
        if overrides_file is not None:
            self._overrides_file = Path(overrides_file)
        elif self._user_stage_dir == USER_STAGE_DIR:
            self._overrides_file = STAGE_OVERRIDES_FILE
        else:
            self._overrides_file = self._user_stage_dir / "outfit_overrides.json"
        self._lock_path = Path(lock_path)
        self._spawn_fn = spawn_fn or _default_spawn
        self._max_restarts = max(0, int(max_restarts))
        self._backoff_delays = tuple(float(d) for d in backoff_delays) or (0.25,)
        self._ready_timeout = max(0.2, float(ready_timeout))

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._start_lock: Optional[asyncio.Lock] = None
        self._send_lock: Optional[asyncio.Lock] = None

        self._proc: Any = None
        self._cleanup_task: Optional[asyncio.Task[None]] = None
        self._child_pid: Optional[int] = None
        self._port: Optional[int] = None
        self._ws: Any = None
        self._handshake_task: Optional[asyncio.Task[Any]] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._recovery_task: Optional[asyncio.Task[None]] = None

        self._closed = False
        self._ready = False
        self._frames = _StageFrames()
        self._viewports = _StageViewports(self, self._frames)
        self._thumbnails = _StageThumbnails()

        outfits = self.list_outfits()
        self._active_outfit_id = self.default_outfit_id(outfits)
        self._pending_load_outfit_id: Optional[str] = None
        self._loaded_outfit_id: Optional[str] = None
        self._pending_asset: Optional[tuple[str, Optional[int]]] = None
        self._loaded_asset: Optional[tuple[str, Optional[int]]] = None
        self._outfit_generation = 0
        self._queued_outfit_id: Optional[str] = None
        self._queued_tuning: dict[str, dict[str, Any]] = {}
        self._failed_outfit_id: Optional[str] = None
        self._unloaded = False
        self._player_stats: dict[str, Any] = {}
        self._player_capabilities: list[str] = []
        self._player_version = ""
        self._frames_received = 0
        self._restart_count = 0
        self._restarts_exhausted = False
        self._exhausted_at = 0.0
        self._last_error = ""
        self._event_callback: Optional[Callable[[dict[str, Any]], Any]] = None

    @property
    def builtin_outfits_dir(self) -> Path:
        return self._builtin_outfits_dir

    @property
    def user_outfits_dir(self) -> Path:
        return self._user_outfits_dir

    @property
    def overrides_file(self) -> Path:
        return self._overrides_file

    @property
    def legacy_user_dir(self):
        return self._legacy_user_dir

    @property
    def legacy_overrides(self):
        return self._legacy_overrides

    def default_outfit_id(self, outfits):
        if self._preferred_id is None:
            return resolve_default_outfit_id(outfits)
        return next((item["id"] for item in outfits if item["recommended"]), "")

    @property
    def active_outfit_id(self) -> str:
        return self._active_outfit_id

    @property
    def outfit_generation(self) -> int:
        """Invalidate encodes even when a replacement reuses the previous ID."""
        return self._outfit_generation

    @property
    def failed_outfit_id(self) -> Optional[str]:
        return self._failed_outfit_id

    def set_active_outfit_id(self, outfit_id: str) -> None:
        cleaned = str(outfit_id or "").strip()
        self._active_outfit_id = cleaned
        self._unloaded = not cleaned
        # An offline fallback may shadow the very ID sent during startup.
        self._outfit_generation += 1

    def clear_thumb_cache(self, outfit_id: str) -> None:
        self._thumbnails.clear_thumb_cache(outfit_id)

    @property
    def is_running(self) -> bool:
        return self._is_running()

    def _ensure_loop_primitives(self) -> asyncio.AbstractEventLoop:
        """Bind asyncio locks lazily to the active loop (Python 3.9 compatibility)."""
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._start_lock = asyncio.Lock()
            self._send_lock = asyncio.Lock()
        return loop

    def _get_start_lock(self) -> asyncio.Lock:
        self._ensure_loop_primitives()
        assert self._start_lock is not None
        return self._start_lock

    def _get_send_lock(self) -> asyncio.Lock:
        self._ensure_loop_primitives()
        assert self._send_lock is not None
        return self._send_lock

    def set_event_callback(self, callback: Optional[Callable[[dict[str, Any]], Any]]) -> None:
        """Register an optional listener for upstream JSON events from the Unity player."""
        self._event_callback = callback

    def list_outfits(self, *, for_player: bool = False) -> list[dict[str, Any]]:
        """Return merged read-only built-in and writable user outfits with overrides."""
        outfits = load_merged_outfits(
            self._builtin_outfits_dir,
            self._user_outfits_dir,
            self._overrides_file,
            legacy_user_dir=self._legacy_user_dir, legacy_overrides=self._legacy_overrides,
            preferred_id=self._preferred_id, reference_id=self._reference_id,
        )
        if not for_player:
            # /api/avatars projects these two fields directly. Unity alone
            # needs the other authored controls, including lights and vectors.
            for item in outfits:
                for field in ("tuning", "default_tuning"):
                    item[field] = public_outfit_tuning(item.get(field))
        return outfits

    def _is_running(self) -> bool:
        return (
            not self._closed
            and self._ws is not None
            and self._ready
            and not getattr(self._ws, "closed", False)
        )

    def _build_load_outfit_payload(self, outfit_id: str) -> dict[str, Any]:
        outfits = self.list_outfits(for_player=True)
        fallback_id = self.default_outfit_id(outfits)
        target_id = str(outfit_id or fallback_id).strip() or fallback_id
        for outfit in outfits:
            if outfit["id"] == target_id:
                # Runtime-only extensions. Preserve authored bindings and the catalog cache.
                authored = outfit.get("morph_map")
                morph_map = dict(authored) if isinstance(authored, dict) else {}
                for channel, shape in (
                    ("iris_squash", "瞳縦潰れ"), ("highlight_down", "高光下移"),
                    ("pupil_large", "瞳大"), ("pupil_small", "瞳小"), ("iris_narrow", "瞳細"),
                    ("lid_left", "ウィンク２"), ("lid_right", "ｳｨﾝｸ２右"),
                ):
                    morph_map.setdefault(channel, [[shape, 1.0]])
                return {
                    "type": "load_outfit",
                    "outfit_id": outfit["id"],
                    "format": outfit["format"],
                    "path": outfit["asset_path"],
                    "body_type": outfit.get("body_type", "standard"),
                    "default_stance": outfit.get("default_stance", "seated"),
                    "arm_scale": outfit.get("arm_scale", 1.0),
                    "morph_map": morph_map,
                    # Viewports own the global FPS ceiling, including on outfit changes.
                    "outfit_tuning": {k: v for k, v in outfit.get("tuning", {}).items() if k != "fps_limit"},
                }
        return {
            "type": "load_outfit",
            "outfit_id": target_id,
        }

    def _has_live_external_lock(self) -> bool:
        if not self._lock_path.is_file():
            return False
        try:
            data = json.loads(self._lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        parent_pid = data.get("parent_pid")
        child_pid = data.get("pid")
        if not isinstance(parent_pid, int) or not isinstance(child_pid, int):
            return False
        if parent_pid == os.getpid():
            return False
        return _is_pid_running(parent_pid) and _is_pid_running(child_pid)

    def _write_lockfile(self, child_pid: int, port: int) -> None:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "pid": int(child_pid),
                "parent_pid": os.getpid(),
                "port": int(port),
                "started_at": round(time.time(), 3),
            },
            ensure_ascii=False,
        )
        tmp = self._lock_path.with_name(f"{self._lock_path.name}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self._lock_path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def _remove_lockfile(self) -> None:
        if self._proc is not None or not self._lock_path.exists():
            return
        try:
            data = json.loads(self._lock_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("parent_pid") not in (None, os.getpid()):
                return
        except (OSError, ValueError):
            pass
        try:
            self._lock_path.unlink(missing_ok=True)
        except OSError:
            pass

    async def _terminate_proc(self) -> None:
        # Detach both resources before yielding. Concurrent startup joins this exact
        # cleanup, even when the old reader initiated it outside the start lock.
        task = self._cleanup_task
        if task is None or task.done():
            ws, self._ws = self._ws, None
            proc, self._proc = self._proc, None
            self._ready = False
            self._child_pid = self._port = None
            if ws is None and proc is None:
                return
            task = self._cleanup_task = asyncio.create_task(self._reclaim_player(ws, proc))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _reclaim_player(self, ws, proc) -> None:
        if ws is not None:
            ws_loop = getattr(ws, "loop", None)
            if ws_loop is None or ws_loop is asyncio.get_running_loop():
                try:
                    await asyncio.wait_for(ws.close(), timeout=1.0)
                except (asyncio.CancelledError, Exception):
                    pass

        if proc is None:
            return

        for method_name in ("aclose", "close", "terminate"):
            method = getattr(proc, method_name, None)
            if callable(method):
                try:
                    res = method()
                    if inspect.isawaitable(res):
                        await res
                except (asyncio.CancelledError, Exception):
                    pass
                break

        poll = getattr(proc, "poll", None)
        wait = getattr(proc, "wait", None)
        if callable(poll) and poll() is None:
            kill = getattr(proc, "kill", None)
            if callable(wait):
                try:
                    await asyncio.to_thread(wait, 2.0)
                except Exception:
                    if callable(kill):
                        try:
                            kill()
                        except Exception:
                            pass
                        try:
                            await asyncio.to_thread(wait, 2.0)
                        except Exception:
                            pass
            elif callable(kill):
                try:
                    kill()
                except Exception:
                    pass
        if callable(poll) and poll() is None:
            self._proc = proc
            self._child_pid = getattr(proc, "pid", None)
            self._last_error = "旧舞台进程尚未退出，已阻止重复启动。"
            return
        self._remove_lockfile()

    async def _handle_server_message(self, raw: Any) -> None:
        if isinstance(raw, (bytes, bytearray)):
            if (not self._loaded_outfit_id or self._failed_outfit_id or self._pending_load_outfit_id
                    or self._loaded_outfit_id != self._active_outfit_id):
                return
            qoi_bytes = bytes(raw)
            if not qoi_bytes or not self._viewports.matches_viewport(qoi_bytes):
                return
            self._restart_count = 0
            self._frames_received += 1
            await self._frames.publish(qoi=qoi_bytes)
            self._thumbnails.capture_if_missing(self._loaded_outfit_id, qoi_bytes, self.list_outfits)
            return
        if not isinstance(raw, str):
            return
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return

        msg_type = data.get("type")
        if msg_type == "ready":
            self._ready = True
            self._player_version = str(data.get("version") or "")
            caps = data.get("capabilities")
            if isinstance(caps, list):
                self._player_capabilities = [str(c) for c in caps]
        elif msg_type in ("outfit_loaded", "stats"):
            heartbeat = msg_type == "stats"
            oid = str(data.get("active_outfit_id" if heartbeat else "outfit_id") or "").strip()
            async with self._get_send_lock():
                # A legacy heartbeat may acknowledge an outstanding request only.
                # New players fence old pixels and explicitly acknowledge the committed rig.
                legacy_ack = (self._loaded_outfit_id and "outfit_ack" not in self._player_capabilities
                              and oid != self._failed_outfit_id)
                if oid and oid == self._pending_load_outfit_id and (not heartbeat or legacy_ack):
                    self._loaded_outfit_id = oid
                    self._loaded_asset, self._pending_asset = self._pending_asset, None
                    self._pending_load_outfit_id = None
                    self._failed_outfit_id = None
                    self._last_error = ""
                    self._active_outfit_id = self._queued_outfit_id or oid
                    self._player_stats["active_outfit_id"] = oid
                    await self._frames.reset()
                    await self._flush_outfit_queue_locked()
                if heartbeat:
                    self._player_stats = {k: v for k, v in data.items() if k != "type"}
                    self._player_stats["active_outfit_id"] = self._loaded_outfit_id or ""
        elif msg_type == "viewport_error" or (msg_type == "error" and data.get("code") == "viewport_error"):
            await self._viewports.viewport_error(data)
        elif msg_type == "error":
            err_oid = str(data.get("outfit_id") or "").strip()
            async with self._get_send_lock():
                load_error = err_oid and err_oid == self._pending_load_outfit_id
                if err_oid and self._unloaded:
                    return
                if load_error:
                    self._pending_load_outfit_id = None
                    self._pending_asset = None
                    self._failed_outfit_id = err_oid
                    self._queued_tuning.pop(err_oid, None)
                    self._active_outfit_id = self._queued_outfit_id or self._loaded_outfit_id or err_oid
                self._last_error = str(data.get("message") or data.get("error") or "Unity 舞台返回错误。")
                await self._frames.publish(error=self._last_error)
                if load_error:
                    await self._flush_outfit_queue_locked()

        cb = self._event_callback
        if cb is not None and msg_type not in ("ready", "stats"):
            try:
                res = cb(data)
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                LOGGER.warning("Unity stage event callback error (%s)", type(exc).__name__)

    async def _connect_and_handshake(self, port: int, token: str) -> Any:
        url = f"ws://127.0.0.1:{port}/stage"
        deadline = time.monotonic() + self._ready_timeout
        ws = None
        last_exc: Optional[Exception] = None

        while time.monotonic() < deadline and not self._closed:
            poll = getattr(self._proc, "poll", None)
            if callable(poll) and poll() is not None:
                raise RuntimeError(f"YousaStage.exe exited early with code {poll()}")
            # A cold graphics device can take over 10 s before Unity listens.
            # Avoid losing another Windows refusal interval once it is ready.
            if self._spawn_fn is _default_spawn and windows_port_idle(port):
                await asyncio.sleep(0.05)
                continue
            try:
                ws = await websockets.connect(
                    url,
                    compression=None,
                    max_size=_MAX_WS_PAYLOAD_BYTES,
                    max_queue=2,
                    ping_interval=5.0,
                    ping_timeout=5.0,
                    open_timeout=min(2.0, max(0.2, deadline - time.monotonic())),
                )
                break
            except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                last_exc = exc
                await asyncio.sleep(0.05)

        if ws is None:
            raise RuntimeError(f"无法连接 YousaStage 本地 WebSocket: {last_exc or 'timeout'}")

        try:
            await ws.send(json.dumps({"type": "hello_auth", "token": token}))
            load_payload = {} if self._unloaded else self._build_load_outfit_payload(self._active_outfit_id)
            if load_payload.get("outfit_id"):
                encoded = json.dumps(load_payload, allow_nan=False)
                self._pending_load_outfit_id = str(load_payload["outfit_id"])
                self._pending_asset = _outfit_asset(load_payload)
                await ws.send(encoded)

            while not self._ready:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("等待 YousaStage ready 握手超时。")
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                await self._handle_server_message(raw)
        except (Exception, asyncio.CancelledError):
            try:
                if self._closed:
                    # An unready player may not respond to a closing handshake either.
                    await asyncio.wait_for(ws.close(), timeout=0.25)
                else:
                    await ws.close()
            except Exception:
                pass
            raise

        return ws

    async def _launch_and_handshake_locked(self) -> bool:
        if self._closed:
            return False
        if self._proc is not None or (self._cleanup_task and not self._cleanup_task.done()):
            await self._terminate_proc()
            if self._proc is not None or self._closed:
                return False
        exe_path = self._exe_resolver()
        if exe_path is None:
            self._last_error = "未找到 YousaStage.exe 播放器，请先安装或切换到其他形象模式。"
            return False
        if self._has_live_external_lock():
            self._last_error = "另一个酒馆实例正在运行 YousaStage.exe，已阻止重复拉起。"
            return False

        port = _alloc_free_loopback_port()
        token = secrets.token_hex(32)
        cmd = [
            str(exe_path),
            "--port",
            str(port),
            "--token",
            token,
            "--parent-pid",
            str(os.getpid()),
            "--builtin-stage",
            str(self._builtin_stage_dir),
            "--user-stage",
            str(self._user_stage_dir),
        ]

        try:
            proc_res = self._spawn_fn(cmd)
            if inspect.isawaitable(proc_res):
                proc_res = await proc_res
            self._proc = proc_res
            child_pid = int(getattr(proc_res, "pid", None) or os.getpid())
            self._child_pid = child_pid
            self._port = port
            self._ready = False
            self._pending_load_outfit_id = None
            self._loaded_outfit_id = None
            self._pending_asset = self._loaded_asset = None
            self._outfit_generation += 1
            self._queued_outfit_id = None
            self._failed_outfit_id = None
            self._queued_tuning.clear()
            self._player_stats.clear()
            self._player_capabilities.clear()
            self._viewports.reset_negotiation()
            self._write_lockfile(child_pid, port)
            self._last_error = ""
            await self._frames.reset()

            if self._closed:
                return False  # close() reaps the player under the same start lock.
            generation = self._outfit_generation
            self._handshake_task = asyncio.create_task(self._connect_and_handshake(port, token))
            try:
                ws = await self._handshake_task
            finally:
                self._handshake_task = None
            self._ws = ws
            if self._closed:
                return False
            # Reconcile deletion or fallback while the handshake's transport
            # was private. Asset identity deduplicates an unchanged initial load.
            if self._unloaded or generation != self._outfit_generation:
                async with self._get_send_lock():
                    if self._unloaded:
                        await self._send_locked({"type": "unload_outfit"})
                    elif self._active_outfit_id:
                        await self._send_locked({"type": "load_outfit", "outfit_id": self._active_outfit_id})
            self._reader_task = asyncio.create_task(self._read_loop(ws))
            return True
        except asyncio.CancelledError:
            await self._terminate_proc()
            if self._closed:
                return False
            raise
        except Exception as exc:
            self._last_error = f"YousaStage 启动或鉴权失败: {type(exc).__name__}"
            LOGGER.warning("UnityStageProcess handshake failed (%s)", type(exc).__name__)
            await self._terminate_proc()
            self._remove_lockfile()
            return False

    async def _read_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                if self._closed or self._ws is not ws:
                    break
                await self._handle_server_message(raw)
        except (ConnectionClosed, OSError, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
        except Exception as exc:
            LOGGER.warning("UnityStageProcess reader error (%s)", type(exc).__name__)
        finally:
            if self._ws is ws and not self._closed:
                await self._terminate_proc()
                self._schedule_recovery()

    def _schedule_recovery(self) -> None:
        if self._closed:
            return
        if self._recovery_task is None or self._recovery_task.done():
            self._recovery_task = asyncio.create_task(self._recover_loop())

    async def _recover_loop(self) -> None:
        while not self._closed and self._restart_count < self._max_restarts:
            delay = self._backoff_delays[min(self._restart_count, len(self._backoff_delays) - 1)]
            self._restart_count += 1
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            if self._closed:
                return

            async with self._get_start_lock():
                if self._closed or self._is_running():
                    return
                await self._terminate_proc()
                ok = await self._launch_and_handshake_locked()

            if ok:
                await self._viewports.sync_window_mode()
                return

        if not self._closed:
            self._restarts_exhausted = True
            self._exhausted_at = time.monotonic()
            self._last_error = (
                f"YousaStage 渲染进程已异常重启 {self._max_restarts} 次仍失败，已停止自动重连。"
            )
            self._remove_lockfile()
            await self._frames.publish(error=self._last_error)

    async def ensure_started(self) -> bool:
        """Lazy-start YousaStage.exe once (single-flight lock + lockfile) and complete WS auth."""
        if self._closed:
            return False
        if self._is_running():
            return True

        async with self._get_start_lock():
            if self._closed:
                return False
            if self._is_running():
                return True
            if self._restarts_exhausted:
                if time.monotonic() - self._exhausted_at < 10.0:
                    return False
                self._restarts_exhausted = False
                self._restart_count = 0
            ok = await self._launch_and_handshake_locked()
            if ok and self._viewports.needs_sync():
                await self._viewports.sync_window_mode()
            return ok

    async def unload_outfit(self) -> None:
        """Retire the current model, including loads/acks in flight, even when the player is offline."""
        async with self._get_send_lock():
            self.set_active_outfit_id("")
            self._pending_load_outfit_id = self._queued_outfit_id = self._loaded_outfit_id = None
            self._pending_asset = self._loaded_asset = None
            self._failed_outfit_id = None
            self._queued_tuning.clear()
            self._last_error = ""
            self._player_stats["active_outfit_id"] = ""
            await self._frames.reset()
            if self._is_running():
                await self._send_locked({"type": "unload_outfit"})

    async def _flush_outfit_queue_locked(self) -> None:
        queued, self._queued_outfit_id = self._queued_outfit_id, None
        if queued:
            if self._loaded_outfit_id and queued != self._loaded_outfit_id:
                self._queued_tuning.pop(self._loaded_outfit_id, None)
            if not await self._send_locked({"type": "load_outfit", "outfit_id": queued}):
                self._queued_tuning.pop(queued, None)
                self._active_outfit_id = self._loaded_outfit_id or ""
        if not self._pending_load_outfit_id and self._loaded_outfit_id:
            patch = self._queued_tuning.pop(self._loaded_outfit_id, None)
            if patch:
                await self._send_locked(patch)

    async def _send_locked(self, payload: dict[str, Any]) -> bool:
        """Validate commands before committing any outfit change under _send_lock."""
        cmd_type = payload.get("type")
        if not isinstance(cmd_type, str) or not cmd_type:
            return False

        outbound = dict(payload)
        resolve_outfit = cmd_type == "load_outfit" and "path" not in outbound
        if resolve_outfit:
            outfit_id = str(outbound.get("outfit_id") or self._active_outfit_id)
            outbound = self._build_load_outfit_payload(outfit_id)
            if "path" not in outbound:
                return False
        elif cmd_type == "set_tuning":
            # Apply the global ceiling through viewport arbitration only. A raw
            # fps_limit in Unity would override background and TTS throttling.
            if "fps_limit" in outbound:
                fps = outbound.pop("fps_limit")
                if type(fps) is not int or fps not in (30, 60):
                    return False
                await self._viewports.set_fps_limit_locked(fps)
                if not outbound.keys() - {"type", "outfit_id"}:
                    return True
            target = outbound.setdefault("outfit_id", self._active_outfit_id)
            if not target or target != self._active_outfit_id:
                return False

        try:
            encoded = json.dumps(outbound, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            LOGGER.warning("UnityStageProcess rejected non-JSON/NaN command (%s)", cmd_type)
            return False

        pending_load_id: Optional[str] = None
        if cmd_type == "load_outfit":
            pending_load_id = str(outbound.get("outfit_id") or self._active_outfit_id)
            asset = _outfit_asset(outbound)
            if resolve_outfit and self._pending_load_outfit_id:
                # Keep only the latest validated selection until Unity acknowledges.
                same_load = self._pending_load_outfit_id == pending_load_id and self._pending_asset == asset
                if self._queued_outfit_id and self._queued_outfit_id != pending_load_id:
                    self._queued_tuning.pop(self._queued_outfit_id, None)
                if self._pending_load_outfit_id == pending_load_id and not same_load and not self._queued_outfit_id:
                    self._queued_tuning.pop(pending_load_id, None)
                self._queued_outfit_id = None if same_load else pending_load_id
                self._active_outfit_id = pending_load_id
                return True
            if resolve_outfit and self._loaded_outfit_id == pending_load_id and self._loaded_asset == asset:
                self._active_outfit_id = pending_load_id
                if self._failed_outfit_id:
                    self._failed_outfit_id = None
                    self._last_error = ""
                    await self._frames.reset()
                return True
        elif cmd_type == "set_tuning":
            target = outbound["outfit_id"]
            if target in (self._pending_load_outfit_id, self._queued_outfit_id):
                self._queued_tuning.setdefault(target, {}).update(outbound)
                return True
            if target != self._loaded_outfit_id:
                return False
        elif cmd_type == "window_mode":
            self._viewports.record_window_mode(outbound)

        current_ws = self._ws
        if self._closed or current_ws is None or not self._ready:
            return False
        try:
            await current_ws.send(encoded)
        except (ConnectionClosed, OSError, RuntimeError):
            return False
        # ACKs also take the send lock. Committing here leaves the old identity
        # and its frames intact on a rejected, cancelled or failed send.
        if pending_load_id:
            self._active_outfit_id = self._pending_load_outfit_id = pending_load_id
            self._pending_asset = asset
            self._queued_outfit_id = None
            self._unloaded = False
            self._outfit_generation += 1
            self._frames.discard_image()
        return True

    async def send_command(self, payload: dict[str, Any]) -> bool:
        """Serialize and send one JSON control message to the running Unity player."""
        if self._closed or not isinstance(payload, dict):
            return False
        async with self._get_send_lock():
            if self._closed or self._ws is None or not self._ready:
                return False
            return await self._send_locked(payload)

    async def set_window_mode(self, mode: WindowMode, spout_enabled: bool = False) -> None:
        await self._viewports.set_window_mode(mode, spout_enabled)

    async def subscribe_stream(self, owner=None, *, remote: bool = False, remote_hd: bool = False) -> None:
        await self._viewports.subscribe_stream(owner, remote=remote, remote_hd=remote_hd)

    async def set_remote_stream_hd(self, hd: bool) -> None:
        await self._viewports.set_remote_stream_hd(hd)

    async def unsubscribe_stream(self, owner=None, *, remote: bool = False, remote_hd: bool = False) -> None:
        await self._viewports.unsubscribe_stream(owner, remote=remote, remote_hd=remote_hd)

    # Legacy viewport access shares the controller's live state.
    def _effective_viewport(self) -> dict[str, int]:
        return self._viewports._effective_viewport()

    @property
    def _viewport(self) -> dict[str, int]:
        return self._viewports._viewport

    @_viewport.setter
    def _viewport(self, value: dict[str, int]) -> None:
        self._viewports._viewport = value

    @property
    def _activity(self) -> str:
        return self._viewports._activity

    @_activity.setter
    def _activity(self, value: str) -> None:
        self._viewports._activity = value

    @property
    def _tts_yield(self) -> bool:
        return self._viewports._tts_yield

    @_tts_yield.setter
    def _tts_yield(self, value: bool) -> None:
        self._viewports._tts_yield = value

    async def set_tts_yield(self, active: bool) -> None:
        await self._viewports.set_tts_yield(active)

    async def forget_view(self, owner):
        await self._viewports.forget_view(owner)

    async def set_viewport(self, display_height: int, quality_preset: str = "hd60", activity=None, *, owner=None):
        await self._viewports.set_viewport(display_height, quality_preset, activity, owner=owner)

    async def set_activity_state(self, activity, *, owner=None):
        await self._viewports.set_activity_state(activity, owner=owner)

    async def sleep(self):
        await self._viewports.sleep()

    async def wake(self):
        await self._viewports.wake()

    async def restart(self) -> bool:
        async with self._get_start_lock():
            if self._closed:
                return False
            # Detach first so the old reader cannot schedule recovery or terminate the new player.
            reader = self._reader_task
            await self._terminate_proc()
            if reader is not None:
                await asyncio.gather(reader, return_exceptions=True)
            self._remove_lockfile()
            self._restart_count = 0
            self._restarts_exhausted = False
            if not await self._launch_and_handshake_locked():
                await self._frames.publish(error=self._last_error)
                return False
            await self._viewports.sync_window_mode()
            return True

    @property
    def _latest_frame(self) -> StageFrame:
        return self._frames.latest

    def watch_push(self, listener: asyncio.Event):
        self._frames.watch_push(listener)

    def unwatch_push(self, listener: asyncio.Event):
        self._frames.unwatch_push(listener)

    def push_frame_after(self, sequence: int, *, credit: bool) -> Optional[StageFrame]:
        return self._frames.push_frame_after(sequence, credit=credit)

    async def next_frame(self, after_sequence: int, timeout: float = 2.0) -> StageFrame:
        """Wait for a newer QOI frame or diagnostic error from the Unity player."""
        frame = await self._frames.wait_for_frame(
            after_sequence, timeout, lambda: self._closed or (self._restarts_exhausted and bool(self._last_error)),
        )
        if self._closed:
            return StageFrame(after_sequence, error=self._last_error or "Unity 舞台服务正在关闭。")
        if frame is not None:
            return frame
        return StageFrame(after_sequence, error=self._last_error or "正在等待 Unity 舞台输出新画面。")

    def stats(self) -> dict[str, Any]:
        """Return supervisor and player telemetry without spawning the player."""
        return {
            "available": self._exe_resolver() is not None,
            "running": self._is_running(),
            "ready": self._ready,
            **self._viewports.stats(),
            "active_outfit_id": self._active_outfit_id,
            "loaded_outfit_id": self._loaded_outfit_id or "",
            "stream_push": True,
            "port": self._port,
            "pid": self._child_pid,
            "restarts": self._restart_count,
            "restarts_exhausted": self._restarts_exhausted,
            "frames_received": self._frames_received,
            "error": self._last_error,
            "player_version": self._player_version,
            "capabilities": list(self._player_capabilities),
            "player_stats": dict(self._player_stats),
        }

    def request_shutdown(self) -> None:
        """Release pending ASGI startup handlers before lifespan teardown can run."""
        if self._closed:
            return
        self._closed = True
        self._thumbnails.request_shutdown()
        task = self._handshake_task
        if task is not None and not task.done() and task.get_loop().is_running():
            task.get_loop().call_soon_threadsafe(task.cancel)

    async def close(self) -> None:
        """Shut down reader/recovery tasks, terminate YousaStage.exe, and remove lockfile."""
        self.request_shutdown()
        current_task = asyncio.current_task()
        current_loop = asyncio.get_running_loop()
        tasks = self._recovery_task, self._reader_task, self._viewports.take_pending_task()
        self._recovery_task = self._reader_task = None
        for task in tasks:
            if task is None or task is current_task or task.done():
                continue
            task_loop = task.get_loop()
            if task_loop.is_closed():
                continue
            if task_loop is current_loop:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            elif task_loop.is_running():
                task_loop.call_soon_threadsafe(task.cancel)

        async with self._get_start_lock():
            await self._terminate_proc()
            self._remove_lockfile()
        await self._frames.publish(error=self._last_error or "Unity 舞台服务正在关闭。")
        await self._thumbnails.join_workers()
