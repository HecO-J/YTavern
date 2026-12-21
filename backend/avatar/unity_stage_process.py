# -*- coding: utf-8 -*-
"""YousaStage Unity 6 standalone player process supervisor and loopback QOI WS client."""

from __future__ import annotations

import asyncio
import ctypes
import inspect
import io
import json
import logging
import os
import secrets
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Optional, Sequence

import websockets
from websockets.exceptions import ConnectionClosed

from backend.avatar.stage_protocol import (
    ACTIVITY_STATES,
    DEFAULT_M1_OUTFIT_ID,
    compute_locked_16_9_viewport,
    crop_thumbnail_rgba_256,
    decode_qoi_rgba,
    load_merged_outfits,
    resolve_default_outfit_id,
)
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

WindowMode = Literal["embedded", "sleep", "desktop_pet"]
_VALID_WINDOW_MODES: frozenset[str] = frozenset({"embedded", "sleep", "desktop_pet"})
_MAX_WS_PAYLOAD_BYTES = 24 * 1024 * 1024  # Worst-case 1440p QOI uses five bytes per pixel.
_STILL_ACTIVE = 259


@dataclass
class StreamView:
    activity: str = "foreground"
    height: int = 1080
    quality: str = "hd60"


@dataclass(frozen=True)
class StageFrame:
    """Single QOI frame or diagnostic error emitted by YousaStage.exe."""

    sequence: int
    qoi: bytes = b""
    error: str = ""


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
        self._frame_cond: Optional[asyncio.Condition] = None

        self._proc: Any = None
        self._child_pid: Optional[int] = None
        self._port: Optional[int] = None
        self._ws: Any = None
        self._handshake_task: Optional[asyncio.Task[Any]] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._recovery_task: Optional[asyncio.Task[None]] = None

        self._closed = False
        self._ready = False
        self._mode: WindowMode = "sleep"
        self._resume_mode: WindowMode = "sleep"
        self._resume_spout = False
        self._activity = "foreground"
        self._tray_sleep = False
        self._tts_yield = False
        self._quality = "hd60"
        self._viewport = compute_locked_16_9_viewport(1080)
        self._sent_viewport = None
        self._viewport_task: Optional[asyncio.Task] = None
        self._spout_enabled = False
        self._subscribers = 0
        self._remote_subscribers = 0
        self._remote_hd_subscribers = 0
        self._views: dict[object, StreamView] = {}
        outfits = self.list_outfits()
        self._active_outfit_id = self.default_outfit_id(outfits)
        self._pending_load_outfit_id: Optional[str] = None
        self._loaded_outfit_id: Optional[str] = None
        self._queued_outfit_id: Optional[str] = None
        self._thumb_lock = threading.Lock()
        self._thumb_capture_inflight: set[str] = set()
        self._thumb_checked_present: set[str] = set()
        self._thumb_threads: list[threading.Thread] = []
        self._player_stats: dict[str, Any] = {}
        self._player_capabilities: list[str] = []
        self._player_version = ""
        self._frames_received = 0
        self._restart_count = 0
        self._restarts_exhausted = False
        self._exhausted_at = 0.0
        self._last_error = ""
        self._latest_frame = StageFrame(0)
        self._latest_error = StageFrame(0)
        self._push_listeners: set[asyncio.Event] = set()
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

    def set_active_outfit_id(self, outfit_id: str) -> None:
        cleaned = str(outfit_id or "").strip()
        self._active_outfit_id = cleaned

    def clear_thumb_cache(self, outfit_id: str) -> None:
        cleaned = str(outfit_id or "").strip()
        if cleaned:
            with self._thumb_lock:
                self._thumb_checked_present.discard(cleaned)

    @property
    def is_running(self) -> bool:
        return self._is_running()

    def _ensure_loop_primitives(self) -> asyncio.AbstractEventLoop:
        """Bind asyncio Lock/Condition lazily to the active loop (Python 3.9 compatibility)."""
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._start_lock = asyncio.Lock()
            self._send_lock = asyncio.Lock()
            self._frame_cond = asyncio.Condition()
        return loop

    def _get_start_lock(self) -> asyncio.Lock:
        self._ensure_loop_primitives()
        assert self._start_lock is not None
        return self._start_lock

    def _get_send_lock(self) -> asyncio.Lock:
        self._ensure_loop_primitives()
        assert self._send_lock is not None
        return self._send_lock

    def _get_frame_cond(self) -> asyncio.Condition:
        self._ensure_loop_primitives()
        assert self._frame_cond is not None
        return self._frame_cond

    def set_event_callback(self, callback: Optional[Callable[[dict[str, Any]], Any]]) -> None:
        """Register an optional listener for upstream JSON events from the Unity player."""
        self._event_callback = callback

    def list_outfits(self) -> list[dict[str, Any]]:
        """Return merged read-only built-in and writable user outfits with overrides."""
        return load_merged_outfits(
            self._builtin_outfits_dir,
            self._user_outfits_dir,
            self._overrides_file,
            legacy_user_dir=self._legacy_user_dir, legacy_overrides=self._legacy_overrides,
            preferred_id=self._preferred_id, reference_id=self._reference_id,
        )

    def _is_running(self) -> bool:
        return (
            not self._closed
            and self._ws is not None
            and self._ready
            and not getattr(self._ws, "closed", False)
        )

    def _build_load_outfit_payload(self, outfit_id: str) -> dict[str, Any]:
        outfits = self.list_outfits()
        fallback_id = self.default_outfit_id(outfits)
        target_id = str(outfit_id or fallback_id).strip() or fallback_id
        for outfit in outfits:
            if outfit["id"] == target_id:
                return {
                    "type": "load_outfit",
                    "outfit_id": outfit["id"],
                    "format": outfit["format"],
                    "path": outfit["asset_path"],
                    "body_type": outfit.get("body_type", "standard"),
                    "default_stance": outfit.get("default_stance", "seated"),
                    "arm_scale": outfit.get("arm_scale", 1.0),
                    "morph_map": outfit.get("morph_map", {}),
                    "outfit_tuning": outfit.get("tuning", {}),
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
        if not self._lock_path.exists():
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
        ws, self._ws = self._ws, None
        self._ready = False
        if ws is not None:
            ws_loop = getattr(ws, "loop", None)
            try:
                cur_loop = asyncio.get_running_loop()
            except RuntimeError:
                cur_loop = None
            if ws_loop is None or (not ws_loop.is_closed() and ws_loop is cur_loop):
                try:
                    await ws.close()
                except Exception:
                    pass

        proc, self._proc = self._proc, None
        self._child_pid = None
        self._port = None
        if proc is None:
            return

        for method_name in ("aclose", "close", "terminate"):
            method = getattr(proc, method_name, None)
            if callable(method):
                try:
                    res = method()
                    if inspect.isawaitable(res):
                        await res
                except Exception:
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

    async def _publish_frame(self, *, qoi: bytes = b"", error: str = "") -> None:
        cond = self._get_frame_cond()
        async with cond:
            self._latest_frame = StageFrame(
                self._latest_frame.sequence + 1,
                qoi=qoi,
                error=error,
            )
            if error:
                self._latest_error = self._latest_frame
            for listener in self._push_listeners:
                listener.set()
            cond.notify_all()

    def _capture_thumb_worker(self, oid: str, outfit_dir: Path, qoi_bytes: bytes) -> None:
        """Decode one live QOI frame off-thread and atomically save 256x256 thumb.png."""
        tmp_path: Optional[Path] = None
        try:
            thumb_path = outfit_dir / "thumb.png"
            if self._closed or not outfit_dir.is_dir():
                return
            if thumb_path.is_file():
                with self._thumb_lock:
                    self._thumb_checked_present.add(oid)
                return

            rgba_img = decode_qoi_rgba(qoi_bytes)
            thumb = crop_thumbnail_rgba_256(rgba_img, size=256, top_pad_ratio=0.08)
            if thumb.getchannel("A").getextrema()[1] <= 16:
                return

            buf = io.BytesIO()
            thumb.save(buf, format="PNG")
            png_bytes = buf.getvalue()
            if self._closed or not outfit_dir.is_dir():
                return

            tmp_path = outfit_dir / f"thumb.png.{secrets.token_hex(4)}.tmp"
            tmp_path.write_bytes(png_bytes)
            tmp_path.replace(thumb_path)
            with self._thumb_lock:
                self._thumb_checked_present.add(oid)
        except Exception as exc:
            LOGGER.warning("First-frame thumb capture failed for %s (%s)", oid, type(exc).__name__)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            with self._thumb_lock:
                self._thumb_capture_inflight.discard(oid)

    def _maybe_capture_user_thumb(self, qoi_bytes: bytes) -> None:
        """Trigger a single background thumb capture if active user outfit has no thumb.png."""
        if self._closed or self._pending_load_outfit_id is not None:
            return
        oid = self._active_outfit_id
        if not oid:
            return

        with self._thumb_lock:
            if oid in self._thumb_checked_present or oid in self._thumb_capture_inflight:
                return
            outfit = next((o for o in self.list_outfits() if o["id"] == oid), None)
            if outfit is None or outfit.get("source") != "user":
                self._thumb_checked_present.add(oid)
                return
            outfit_dir = Path(outfit["outfit_dir"])
            if (outfit_dir / "thumb.png").is_file():
                self._thumb_checked_present.add(oid)
                return
            self._thumb_capture_inflight.add(oid)
            self._thumb_threads = [t for t in self._thumb_threads if t.is_alive()]
            worker = threading.Thread(
                target=self._capture_thumb_worker,
                args=(oid, outfit_dir, qoi_bytes),
                name=f"ytavern-thumb-{oid}",
                daemon=True,
            )
            self._thumb_threads.append(worker)
            worker.start()

    async def _handle_server_message(self, raw: Any) -> None:
        if isinstance(raw, (bytes, bytearray)):
            qoi_bytes = bytes(raw)
            if not qoi_bytes or not self._matches_viewport(qoi_bytes):
                return
            self._restart_count = 0
            self._frames_received += 1
            await self._publish_frame(qoi=qoi_bytes)
            self._maybe_capture_user_thumb(qoi_bytes)
            return
        if not isinstance(raw, str):
            return
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return

        pending_before = self._pending_load_outfit_id
        msg_type = data.get("type")
        if msg_type == "ready":
            self._ready = True
            self._player_version = str(data.get("version") or "")
            caps = data.get("capabilities")
            if isinstance(caps, list):
                self._player_capabilities = [str(c) for c in caps]
        elif msg_type == "outfit_loaded":
            oid = str(data.get("outfit_id") or "").strip()
            if oid:
                self._loaded_outfit_id = oid
                if self._pending_load_outfit_id in (None, oid):
                    self._active_outfit_id = oid
                if self._pending_load_outfit_id == oid:
                    self._pending_load_outfit_id = None
        elif msg_type == "stats":
            stats_copy = {k: v for k, v in data.items() if k != "type"}
            self._player_stats = stats_copy
            oid = str(stats_copy.get("active_outfit_id") or "").strip()
            if oid and (self._pending_load_outfit_id is None or self._pending_load_outfit_id == oid):
                self._loaded_outfit_id = oid
                self._active_outfit_id = oid
                if self._pending_load_outfit_id == oid:
                    self._pending_load_outfit_id = None
        elif msg_type == "error":
            err_oid = str(data.get("outfit_id") or "").strip()
            if err_oid and self._pending_load_outfit_id == err_oid:
                self._pending_load_outfit_id = None
            if err_oid == self._loaded_outfit_id:
                self._loaded_outfit_id = None
            if err_oid and self._loaded_outfit_id and not self._pending_load_outfit_id:
                self._active_outfit_id = self._loaded_outfit_id
            err = str(data.get("message") or data.get("error") or "Unity 舞台返回错误。")
            self._last_error = err
            await self._publish_frame(error=err)

        if pending_before and not self._pending_load_outfit_id and self._queued_outfit_id:
            async with self._get_send_lock():
                if not self._pending_load_outfit_id and self._queued_outfit_id:
                    await self._send_locked({"type": "load_outfit", "outfit_id": self._queued_outfit_id})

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
            load_payload = self._build_load_outfit_payload(self._active_outfit_id)
            if "path" in load_payload:
                self._pending_load_outfit_id = str(load_payload.get("outfit_id") or "")
            if load_payload.get("outfit_id"):
                await ws.send(json.dumps(load_payload))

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
            self._queued_outfit_id = None
            self._sent_viewport = None
            self._write_lockfile(child_pid, port)

            if self._closed:
                return False  # close() reaps the player under the same start lock.
            self._handshake_task = asyncio.create_task(self._connect_and_handshake(port, token))
            try:
                ws = await self._handshake_task
            except asyncio.CancelledError:
                if self._closed:
                    return False
                await self._terminate_proc()
                self._remove_lockfile()
                raise
            finally:
                self._handshake_task = None
            self._ws = ws
            if self._closed:
                return False
            self._last_error = ""
            async with self._get_frame_cond():
                self._latest_frame = StageFrame(self._latest_frame.sequence)
                self._latest_error = StageFrame(self._latest_frame.sequence)
            self._reader_task = asyncio.create_task(self._read_loop(ws))
            return True
        except Exception as exc:
            self._last_error = f"YousaStage 启动或鉴权失败: {type(exc).__name__}"
            LOGGER.warning("UnityStageProcess handshake failed (%s)", type(exc).__name__)
            await self._terminate_proc()
            self._remove_lockfile()
            return False

    async def _read_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                if self._closed:
                    break
                await self._handle_server_message(raw)
        except (ConnectionClosed, OSError, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
        except Exception as exc:
            LOGGER.warning("UnityStageProcess reader error (%s)", type(exc).__name__)
        finally:
            if self._ws is ws:
                self._ws = None
                self._ready = False
                if not self._closed:
                    await self._terminate_proc()
                    self._schedule_recovery()

    def _schedule_recovery(self) -> None:
        if self._closed:
            return
        if self._recovery_task is None or self._recovery_task.done():
            self._recovery_task = asyncio.create_task(self._recover_loop())

    async def _sync_window_mode_locked(self) -> None:
        """Re-apply active Sleep Gate window mode and Spout flag under _send_lock."""
        async with self._get_send_lock():
            if self._closed:
                return
            if self._tray_sleep or self._activity == "hidden":
                target_mode = "sleep"
            elif self._mode != "sleep":
                target_mode: WindowMode = self._mode
            elif self._subscribers > 0:
                target_mode = "embedded"
            else:
                target_mode = "sleep"
            if target_mode != "sleep":
                await self._send_viewport_locked()
            if target_mode != "sleep" or self._spout_enabled or self._tray_sleep or self._activity == "hidden":
                await self._send_locked(
                    {
                        "type": "window_mode",
                        "mode": target_mode,
                        "spout_enabled": self._spout_enabled,
                    }
                )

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
                await self._sync_window_mode_locked()
                return

        if not self._closed:
            self._restarts_exhausted = True
            self._exhausted_at = time.monotonic()
            self._last_error = (
                f"YousaStage 渲染进程已异常重启 {self._max_restarts} 次仍失败，已停止自动重连。"
            )
            self._remove_lockfile()
            await self._publish_frame(error=self._last_error)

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
            if ok and (self._subscribers > 0 or self._mode != "sleep" or self._spout_enabled):
                await self._sync_window_mode_locked()
            return ok

    async def _send_locked(self, payload: dict[str, Any]) -> bool:
        """Mutate mode/outfit state, serialize JSON (allow_nan=False), and write under _send_lock."""
        cmd_type = payload.get("type")
        if not isinstance(cmd_type, str) or not cmd_type:
            return False

        outbound = dict(payload)
        if cmd_type == "load_outfit":
            outfit_id = str(outbound.get("outfit_id") or self._active_outfit_id)
            if "path" not in outbound:
                outbound = self._build_load_outfit_payload(outfit_id)
                if "path" in outbound:
                    # Unity frees its old bundle after the replacement finishes loading.
                    # Keep the last browser selection while a load is still outstanding.
                    self._active_outfit_id = outfit_id
                    if self._pending_load_outfit_id:
                        self._queued_outfit_id = None if self._pending_load_outfit_id == outfit_id else outfit_id
                        return True
                    self._queued_outfit_id = None
                    if self._loaded_outfit_id == outfit_id:
                        return True
            else:
                self._queued_outfit_id = None

        try:
            encoded = json.dumps(outbound, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            LOGGER.warning("UnityStageProcess rejected non-JSON/NaN command (%s)", cmd_type)
            return False

        pending_load_id: Optional[str] = None
        if cmd_type == "load_outfit" and "path" in outbound:
            pending_load_id = str(outbound.get("outfit_id") or self._active_outfit_id)
            self._active_outfit_id = pending_load_id
        elif cmd_type == "window_mode":
            mode = str(outbound.get("mode") or "")
            if mode in _VALID_WINDOW_MODES:
                self._mode = mode  # type: ignore[assignment]
            if "spout_enabled" in outbound:
                self._spout_enabled = bool(outbound["spout_enabled"])

        current_ws = self._ws
        if self._closed or current_ws is None or not self._ready:
            return False
        if pending_load_id:
            self._pending_load_outfit_id = pending_load_id
        try:
            await current_ws.send(encoded)
            return True
        except (ConnectionClosed, OSError, RuntimeError):
            if pending_load_id and self._pending_load_outfit_id == pending_load_id:
                self._pending_load_outfit_id = None
            return False

    async def send_command(self, payload: dict[str, Any]) -> bool:
        """Serialize and send one JSON control message to the running Unity player."""
        if self._closed or not isinstance(payload, dict):
            return False
        async with self._get_send_lock():
            if self._closed or self._ws is None or not self._ready:
                return False
            return await self._send_locked(payload)

    async def set_window_mode(self, mode: WindowMode, spout_enabled: bool = False) -> None:
        """Switch Unity player between embedded, sleep, and desktop_pet modes."""
        if mode not in _VALID_WINDOW_MODES:
            raise ValueError(f"Unsupported window mode: {mode!r}")
        async with self._get_send_lock():
            self._resume_mode = mode
            self._resume_spout = bool(spout_enabled)
            if self._tray_sleep or self._activity == "hidden":
                mode, spout_enabled = "sleep", False
            elif mode != "sleep":
                await self._send_viewport_locked()
            await self._send_locked(
                {
                    "type": "window_mode",
                    "mode": mode,
                    "spout_enabled": bool(spout_enabled),
                }
            )

    async def subscribe_stream(self, owner=None, *, remote: bool = False, remote_hd: bool = False) -> None:
        """Increment stream subscriber count and wake Unity from sleep on first viewer."""
        async with self._get_send_lock():
            self._subscribers += 1
            if remote:
                self._remote_subscribers += 1
                if remote_hd:
                    self._remote_hd_subscribers += 1
            if owner is not None:
                self._views.setdefault(owner, StreamView())
                await self._merge_views_locked()
            elif remote:
                await self._merge_views_locked()
            if self._resume_mode == "sleep":
                self._resume_mode = "embedded"
            if self._subscribers == 1 and self._mode != "desktop_pet" and not self._tray_sleep and self._activity != "hidden":
                await self._send_viewport_locked()
                await self._send_locked(
                    {
                        "type": "window_mode",
                        "mode": "embedded",
                        "spout_enabled": self._spout_enabled,
                    }
                )

    async def set_remote_stream_hd(self, hd: bool) -> None:
        """Adjust remote HD subscriber count when a remote viewer toggles QOI vs WebP."""
        async with self._get_send_lock():
            if hd:
                self._remote_hd_subscribers += 1
            else:
                self._remote_hd_subscribers = max(0, self._remote_hd_subscribers - 1)
            if self._remote_subscribers > 0:
                await self._merge_views_locked()

    async def unsubscribe_stream(self, owner=None, *, remote: bool = False, remote_hd: bool = False) -> None:
        """Decrement stream subscriber count and put Unity to sleep when last viewer leaves."""
        async with self._get_send_lock():
            self._subscribers = max(0, self._subscribers - 1)
            if remote:
                self._remote_subscribers = max(0, self._remote_subscribers - 1)
                if remote_hd:
                    self._remote_hd_subscribers = max(0, self._remote_hd_subscribers - 1)
            if self._views.pop(owner, None) is not None:
                await self._merge_views_locked()
            elif remote:
                if self._views or self._remote_subscribers > 0:
                    await self._merge_views_locked()
                else:
                    self._viewport = compute_locked_16_9_viewport(1080, "hd60")
                    self._quality = "hd60"
            if self._subscribers == 0 and self._resume_mode == "embedded":
                self._resume_mode = "sleep"
            if self._subscribers == 0 and self._mode != "desktop_pet":
                await self._send_locked(
                    {
                        "type": "window_mode",
                        "mode": "sleep",
                        "spout_enabled": self._spout_enabled,
                    }
                )

    def _has_newer_frame(self, after_sequence: int) -> bool:
        return self._latest_frame.sequence > after_sequence and bool(
            self._latest_frame.qoi or self._latest_frame.error
        )

    def _effective_viewport(self):
        viewport = self._viewport.copy()
        if self._activity == "background":
            viewport["fps"] = min(int(viewport.get("fps", 60)), 15 if self._quality == "eco30" else 24)
        if self._tts_yield:
            viewport["fps"] = min(int(viewport.get("fps", 60)), 12)
        return viewport

    async def set_tts_yield(self, active: bool) -> None:
        """语音合成期间临时降低 Unity 舞台帧率以让出 GPU 算力，开口或结束后立即恢复。"""
        want = bool(active)
        async with self._get_send_lock():
            if self._tts_yield == want:
                return
            self._tts_yield = want
            if self._is_running() and self._mode != "sleep" and not self._closed:
                await self._send_viewport_locked()

    def _matches_viewport(self, qoi):
        if self._sent_viewport is None or "set_viewport" not in self._player_capabilities:
            return True  # Fixed-size players predate negotiation.
        return (qoi[:4] == b"qoif" and int.from_bytes(qoi[4:8], "big") == self._sent_viewport["width"]
                and int.from_bytes(qoi[8:12], "big") == self._sent_viewport["height"])

    async def _send_viewport_locked(self):
        viewport = self._effective_viewport()
        if viewport != self._sent_viewport and await self._send_locked({"type": "set_viewport", **viewport}):
            self._sent_viewport = viewport
            if self._latest_frame.qoi and not self._matches_viewport(self._latest_frame.qoi):
                self._latest_frame = StageFrame(self._latest_frame.sequence)

    async def _flush_viewport(self):
        # Collapse a burst of OS resize events into the latest geometry in one frame interval.
        await asyncio.sleep(1 / 60)
        async with self._get_send_lock():
            if self._mode != "sleep" and not self._closed:
                await self._send_viewport_locked()

    async def forget_view(self, owner):
        async with self._get_send_lock():
            if self._views.pop(owner, None) is not None:
                await self._merge_views_locked()

    async def _merge_views_locked(self):
        if not self._views:
            if self._remote_subscribers > 0:
                if self._remote_hd_subscribers > 0:
                    await self._set_view_locked(
                        compute_locked_16_9_viewport(1080, "hd60"),
                        "hd60",
                        "foreground",
                    )
                else:
                    await self._set_view_locked(
                        compute_locked_16_9_viewport(432, "eco30"),
                        "eco30",
                        "foreground",
                    )
            return
        priority = {"hidden": 0, "background": 1, "foreground": 2}
        view = max(self._views.values(), key=lambda v: (priority[v.activity], v.height))
        if view.activity == "hidden" and self._remote_subscribers > 0:
            if self._remote_hd_subscribers > 0:
                await self._set_view_locked(
                    compute_locked_16_9_viewport(1080, "hd60"),
                    "hd60",
                    "foreground",
                )
            else:
                await self._set_view_locked(
                    compute_locked_16_9_viewport(432, "eco30"),
                    "eco30",
                    "foreground",
                )
            return
        await self._set_view_locked(compute_locked_16_9_viewport(view.height, view.quality), view.quality, view.activity)

    async def _set_view_locked(self, viewport, quality, activity):
        self._viewport, self._quality = viewport, quality
        if activity is not None and activity != self._activity:
            await self._apply_activity_locked(activity)
        if self._is_running() and (self._viewport_task is None or self._viewport_task.done()):
            self._viewport_task = asyncio.create_task(self._flush_viewport())

    async def set_viewport(self, display_height: int, quality_preset: str = "hd60", activity=None, *, owner=None):
        viewport = compute_locked_16_9_viewport(display_height, quality_preset)
        if activity is not None and activity not in ACTIVITY_STATES:
            raise ValueError("Unsupported activity")
        async with self._get_send_lock():
            if owner is None:
                await self._set_view_locked(viewport, quality_preset, activity)
                return
            view = self._views.setdefault(owner, StreamView())
            view.height, view.quality = display_height, quality_preset
            if activity:
                view.activity = activity
            await self._merge_views_locked()

    async def _apply_activity_locked(self, activity):
        self._activity = activity
        if self._tray_sleep or activity == "hidden":
            if self._mode != "sleep":
                self._resume_mode = self._mode
                self._resume_spout = self._spout_enabled
                await self._send_locked({"type": "window_mode", "mode": "sleep", "spout_enabled": False})
        elif self._subscribers or self._resume_mode != "sleep" or self._mode != "sleep":
            await self._send_viewport_locked()
            if self._mode == "sleep":
                await self._send_locked({"type": "window_mode", "mode": self._resume_mode,
                                         "spout_enabled": self._resume_spout})

    async def set_activity_state(self, activity, *, owner=None):
        if activity not in ACTIVITY_STATES:
            raise ValueError("Unsupported activity")
        async with self._get_send_lock():
            if owner is None:
                await self._apply_activity_locked(activity)
            else:
                self._views.setdefault(owner, StreamView()).activity = activity
                await self._merge_views_locked()

    async def sleep(self):
        async with self._get_send_lock():
            self._tray_sleep = True
            await self._apply_activity_locked(self._activity)

    async def wake(self):
        async with self._get_send_lock():
            self._tray_sleep = False
            self._sent_viewport = None
            await self._apply_activity_locked(self._activity if self._views else "foreground")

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
                await self._publish_frame(error=self._last_error)
                return False
            await self._sync_window_mode_locked()
            return True

    def watch_push(self, listener: asyncio.Event):
        self._push_listeners.add(listener)
        listener.set()

    def unwatch_push(self, listener: asyncio.Event):
        self._push_listeners.discard(listener)

    def push_frame_after(self, sequence: int, *, credit: bool) -> Optional[StageFrame]:
        if self._latest_error.sequence > sequence and self._latest_error.error:
            return self._latest_error
        if credit and self._latest_frame.sequence > sequence and self._latest_frame.qoi:
            return self._latest_frame
        return None

    async def next_frame(self, after_sequence: int, timeout: float = 2.0) -> StageFrame:
        """Wait for a newer QOI frame or diagnostic error from the Unity player."""
        cond = self._get_frame_cond()
        async with cond:
            if not self._closed and not self._has_newer_frame(after_sequence):
                if self._restarts_exhausted and self._last_error:
                    return StageFrame(after_sequence, error=self._last_error)
                try:
                    await asyncio.wait_for(
                        cond.wait_for(lambda: self._closed or self._has_newer_frame(after_sequence)),
                        timeout=max(0.05, float(timeout)),
                    )
                except asyncio.TimeoutError:
                    pass

            if self._closed:
                return StageFrame(after_sequence, error=self._last_error or "Unity 舞台服务正在关闭。")
            if self._has_newer_frame(after_sequence):
                return self._latest_frame
            return StageFrame(
                after_sequence,
                error=self._last_error or "正在等待 Unity 舞台输出新画面。",
            )

    def stats(self) -> dict[str, Any]:
        """Return supervisor and player telemetry without spawning the player."""
        return {
            "available": self._exe_resolver() is not None,
            "running": self._is_running(),
            "ready": self._ready,
            "mode": self._mode,
            "spout_enabled": self._spout_enabled,
            "active_outfit_id": self._active_outfit_id,
            "subscribers": self._subscribers,
            "stream_push": True,
            "viewport": self._effective_viewport(),
            "quality_preset": self._quality,
            "activity": "hidden" if self._tray_sleep else self._activity,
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
        task = self._handshake_task
        if task is not None and not task.done() and task.get_loop().is_running():
            task.get_loop().call_soon_threadsafe(task.cancel)

    async def close(self) -> None:
        """Shut down reader/recovery tasks, terminate YousaStage.exe, and remove lockfile."""
        self.request_shutdown()
        current_task = asyncio.current_task()
        current_loop = asyncio.get_running_loop()
        for task_attr in ("_recovery_task", "_reader_task", "_viewport_task"):
            task = getattr(self, task_attr)
            setattr(self, task_attr, None)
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
        await self._publish_frame(error=self._last_error or "Unity 舞台服务正在关闭。")
        with self._thumb_lock:
            thumb_threads = [t for t in self._thumb_threads if t.is_alive()]
            self._thumb_threads.clear()
        for t in thumb_threads:
            await asyncio.to_thread(t.join, 2.0)
        if self._frame_cond is not None and self._loop is current_loop:
            async with self._frame_cond:
                self._frame_cond.notify_all()
