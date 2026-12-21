# -*- coding: utf-8 -*-
"""EasyTier no-TUN subprocess supervisor, private TOML generator, and process-tree cleanup."""
from __future__ import annotations

from collections import deque
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from backend.core.logging_setup import get_logger
from backend.core.process_tree import kill_process_tree, own_windows_tree
from backend.core.security import redact_text

_LOGGER = get_logger("remote.easytier")
_MISSING_BINARY_MSG = "未检测到 EasyTier 组件，请先在设置或安装脚本中下载，局域网 Wi-Fi 直连仍可正常使用。"
_STDERR_TAIL_MAX = 40


def _toml_quote(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _build_easytier_toml(
    network_name: str,
    network_secret: str,
    virtual_ip: str,
    peers: List[str],
) -> str:
    lines = [
        'instance_name = "tavern-remote-host"',
        'hostname = "tavern-remote-host"',
        f"ipv4 = {_toml_quote(virtual_ip)}",
        "dhcp = false",
        "",
        "[network_identity]",
        f"network_name = {_toml_quote(network_name)}",
        f"network_secret = {_toml_quote(network_secret)}",
    ]
    for uri in peers:
        lines.extend(["", "[[peer]]", f"uri = {_toml_quote(uri)}"])
    lines.extend(
        [
            "",
            "[[proxy_network]]",
            'cidr = "127.0.0.1/32"',
            'allow = ["tcp"]',
            "",
            "[flags]",
            "no_tun = true",
            "use_smoltcp = true",
            "",
        ]
    )
    return "\n".join(lines)


class EasyTierController:
    """Lifecycle and configuration controller for the bundled no-TUN EasyTier core."""

    def __init__(
        self,
        runtime_dir: Path,
        data_dir: Path,
        binary_path: Optional[Path] = None,
    ) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.data_dir = Path(data_dir)
        default_bin = self.runtime_dir / "easytier" / ("easytier-core.exe" if os.name == "nt" else "easytier-core")
        self.binary_path = Path(binary_path) if binary_path is not None else default_bin
        self.config_path = self.data_dir / "remote_runtime" / "easytier.toml"

        self._lock = threading.RLock()
        self._tail_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._job_handle: Any = None
        self._readers: List[threading.Thread] = []
        self._stderr_tail: Deque[str] = deque(maxlen=_STDERR_TAIL_MAX)
        self._state = "stopped"
        self._error = ""
        self._virtual_ip = ""
        self._peers: List[str] = []
        self._active_secret = ""

    def is_binary_available(self) -> bool:
        return self.binary_path.is_file()

    def _redact(self, text: str) -> str:
        extras = (self._active_secret,) if self._active_secret else ()
        return redact_text(text, extra_secrets=extras)

    def _spawn_pipe_reader(self, stream: Any, *, record_stderr: bool, secret: str) -> threading.Thread:
        extras = (secret,) if secret else ()

        def _run() -> None:
            try:
                while True:
                    raw = stream.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        continue
                    cleaned = redact_text(line, extra_secrets=extras)
                    if record_stderr:
                        with self._tail_lock:
                            self._stderr_tail.append(cleaned)
            except (OSError, ValueError):
                pass

        t = threading.Thread(target=_run, name="tavern-easytier-pipe", daemon=True)
        t.start()
        return t

    def _cleanup_resources_unlocked(self, proc: Optional[subprocess.Popen[bytes]], job_handle: Any, readers: List[threading.Thread]) -> None:
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
                kill_process_tree(proc, job_handle)
            except OSError as exc:
                _LOGGER.warning("清理 EasyTier 进程树失败: %s", self._redact(repr(exc)))
        elif job_handle and os.name == "nt":
            import ctypes

            ctypes.windll.kernel32.CloseHandle(job_handle)

        # Join pipe readers before closing streams or clearing _active_secret so
        # any final stderr diagnostic lines are still read and redacted cleanly.
        for reader in readers:
            if reader.is_alive():
                reader.join(timeout=1.0)

        if proc is not None:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        self.config_path.unlink(missing_ok=True)
        self._active_secret = ""

    def start(
        self,
        network_name: str,
        network_secret: str,
        virtual_ip: str,
        peers: List[str],
        remote_port: int,
    ) -> Dict[str, Any]:
        clean_name = str(network_name or "").strip()
        clean_secret = str(network_secret or "").strip()
        clean_vip = str(virtual_ip or "").strip() or "10.144.144.1/24"
        clean_peers = [str(p).strip() for p in (peers or []) if str(p).strip()]
        port = int(remote_port)
        if not (1 <= port <= 65535):
            raise ValueError("远程端口必须在 1-65535 之间")
        if not clean_name or not clean_secret:
            raise ValueError("EasyTier 网络名称与密钥不能为空")

        with self._lock:
            self.stop()
            self._virtual_ip = clean_vip
            self._peers = clean_peers
            with self._tail_lock:
                self._stderr_tail.clear()

            if not self.is_binary_available():
                self._state = "missing_binary"
                self._error = _MISSING_BINARY_MSG
                return self.status()

            self._active_secret = clean_secret
            toml_text = _build_easytier_toml(clean_name, clean_secret, clean_vip, clean_peers)
            try:
                _atomic_write_text(self.config_path, toml_text)
            except OSError as exc:
                self._active_secret = ""
                self._state = "error"
                self._error = self._redact(f"写入 EasyTier 配置失败: {exc}")
                return self.status()

            if self.binary_path.suffix.lower() == ".py":
                cmd = [sys.executable, "-B", str(self.binary_path)]
            else:
                cmd = [str(self.binary_path)]
            cmd.extend(["-c", str(self.config_path), "--no-tun", "--tcp-whitelist", str(port)])

            popen_kwargs: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            else:
                popen_kwargs["start_new_session"] = True

            proc: Optional[subprocess.Popen[bytes]] = None
            job_handle: Any = None
            readers: List[threading.Thread] = []
            try:
                proc = subprocess.Popen(cmd, **popen_kwargs)
                job_handle = own_windows_tree(proc)
                if proc.stdout is not None:
                    readers.append(self._spawn_pipe_reader(proc.stdout, record_stderr=False, secret=clean_secret))
                if proc.stderr is not None:
                    readers.append(self._spawn_pipe_reader(proc.stderr, record_stderr=True, secret=clean_secret))
            except OSError as exc:
                self._cleanup_resources_unlocked(proc, job_handle, readers)
                self._state = "error"
                self._error = self._redact(f"启动 EasyTier 进程失败: {exc}")
                return self.status()

            time.sleep(0.05)
            rc = proc.poll()
            if rc is not None:
                self._cleanup_resources_unlocked(proc, job_handle, readers)
                self._state = "error"
                self._error = f"EasyTier 启动后立即退出 (退出码 {rc})"
                return self.status()

            self._proc = proc
            self._job_handle = job_handle
            self._readers = readers
            self._state = "running"
            self._error = ""
            return self.status()

    def stop(self) -> None:
        """Stop the EasyTier process tree and remove the temporary TOML file containing secrets."""
        with self._lock:
            proc = self._proc
            job_handle = self._job_handle
            readers = self._readers
            self._proc = None
            self._job_handle = None
            self._readers = []
            self._cleanup_resources_unlocked(proc, job_handle, readers)
            self._state = "stopped"
            self._error = ""

    def status(self) -> Dict[str, Any]:
        with self._lock:
            if self._proc is not None:
                rc = self._proc.poll()
                if rc is not None:
                    proc = self._proc
                    job_handle = self._job_handle
                    readers = self._readers
                    self._proc = None
                    self._job_handle = None
                    self._readers = []
                    self._cleanup_resources_unlocked(proc, job_handle, readers)
                    self._state = "error"
                    self._error = f"EasyTier 进程意外退出 (退出码 {rc})"

            running = self._proc is not None and self._state == "running"
            with self._tail_lock:
                stderr_tail = list(self._stderr_tail)

            return {
                "state": self._state,
                "running": running,
                "pid": self._proc.pid if running and self._proc is not None else None,
                "binary_available": self.is_binary_available(),
                "virtual_ip": self._virtual_ip,
                "peers": list(self._peers),
                "error": self._error,
                "stderr_tail": stderr_tail,
            }
