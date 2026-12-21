"""One startup hardware recommendation, and on-demand readings for local diagnostics."""
from __future__ import annotations

import csv
import ctypes
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from backend.core.paths import USER_DATA_DIR


def probe_nvidia_vram() -> tuple[bool, int, int]:
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        first_gpu = next((line for line in result.stdout.splitlines() if line.strip()), "")
        free_mb, total_mb = map(int, first_gpu.split(","))
        if 0 <= free_mb <= total_mb and total_mb > 0:
            return True, free_mb, total_mb
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return False, 0, 0


@dataclass(frozen=True)
class DeviceDefaults:
    stage_quality: str
    auto_play: bool
    engine_order: tuple[str, ...]


def recommend_device_defaults(cuda: bool, free_mb: int, total_mb: int) -> DeviceDefaults:
    """Use the first CUDA device, as the speech workers do. Values are in MiB."""
    if not cuda or not 0 < free_mb <= total_mb:
        return DeviceDefaults("eco30", False, ("gsv",))
    # Allow for driver reservations on nominal 6/8/12 GB cards.
    quality = "eco30"
    if total_mb >= 12000 and free_mb >= 8192:
        quality = "uhd2k"
    elif total_mb >= 6000 and free_mb >= 3500:
        quality = "hd60"
    # GSV already falls back to CPU below 3500 MiB. Avoid automatic CPU reads
    # and leave the FP16 worker disabled when it cannot share space with Unity.
    engines = ("gsv",)
    if free_mb >= 4096:
        engines = ("cosyvoice3", "gsv") if total_mb >= 8000 and free_mb >= 5120 else ("gsv", "cosyvoice3")
    return DeviceDefaults(quality, free_mb >= 3500, engines)


@lru_cache(maxsize=1)
def startup_device_defaults() -> DeviceDefaults:
    # Never downgrade after the stage and voice workers allocate their own VRAM.
    return recommend_device_defaults(*probe_nvidia_vram())


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
        ("total_phys", ctypes.c_uint64), ("avail_phys", ctypes.c_uint64),
        ("total_page", ctypes.c_uint64), ("avail_page", ctypes.c_uint64),
        ("total_virtual", ctypes.c_uint64), ("avail_virtual", ctypes.c_uint64),
        ("avail_extended", ctypes.c_uint64),
    ]


def _cpu_totals() -> tuple[int, int] | None:
    """Return cumulative idle and total time across all logical processors."""
    if os.name == "nt":
        idle, kernel, user = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
        if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            # The Windows kernel counter includes idle time.
            return idle.value, kernel.value + user.value
    elif Path("/proc/stat").is_file():
        with open("/proc/stat", encoding="ascii") as stream:
            counters = [int(n) for n in stream.readline().split()[1:9]]
        return counters[3] + counters[4], sum(counters)
    return None


def _capacity(used: int, total: int) -> dict | None:
    if 0 <= used <= total and total > 0:
        return {"used_bytes": used, "total_bytes": total}
    return None


def _memory() -> dict | None:
    if os.name == "nt":
        status = _MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return _capacity(status.total_phys - status.avail_phys, status.total_phys)
    elif Path("/proc/meminfo").is_file():
        fields = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, values = line.split(":", 1)
            if key in ("MemTotal", "MemAvailable"):
                fields[key] = int(values.split()[0]) * 1024
        if len(fields) == 2:
            return _capacity(fields["MemTotal"] - fields["MemAvailable"], fields["MemTotal"])
    return None


def can_preload_asr() -> bool:
    """Leave room for the stage, the speech engine and other desktop apps."""
    if os.environ.get("YTAVERN_SAFE_MODE") == "1":
        return False
    memory = _memory()
    return bool(memory and memory["total_bytes"] - memory["used_bytes"] >= 8 * 1024**3)


def _gpu_readings() -> list[dict]:
    try:
        probe = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, errors="replace", check=True, timeout=1.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    cards = []
    for row in csv.reader(probe.stdout.splitlines(), skipinitialspace=True):
        if len(row) != 4:
            continue
        name, load, used, total = (item.strip() for item in row)
        cards.append({
            "name": name,
            "percent": int(load) if load.isdecimal() and int(load) <= 100 else None,
            "memory": _capacity(int(used) << 20, int(total) << 20) if used.isdecimal() and total.isdecimal() else None,
        })
    return cards


class PerformanceMonitor:
    def __init__(self):
        self._lock = threading.Lock()
        self._previous_cpu = None
        self._last_read = 0.0
        self._snapshot = None

    def sample(self) -> dict:
        with self._lock:
            now = time.monotonic()
            age = now - self._last_read
            if self._snapshot is not None and age < 2:
                return self._snapshot
            try:
                cpu = _cpu_totals()
            except (OSError, ValueError, IndexError):
                cpu = None
            percent = None
            if cpu and self._previous_cpu and age < 15:
                idle_delta, total_delta = (new - old for new, old in zip(cpu, self._previous_cpu))
                if 0 <= idle_delta <= total_delta and total_delta > 0:
                    percent = round(100 * (1 - idle_delta / total_delta), 1)
            self._previous_cpu = cpu
            try:
                memory = _memory()
            except (OSError, ValueError):
                memory = None
            try:
                disk = shutil.disk_usage(USER_DATA_DIR)
                storage = _capacity(disk.used, disk.total)
            except OSError:
                storage = None
            self._last_read = now
            self._snapshot = {
                "sampled_at": time.time(), "cpu_percent": percent, "cpu_available": cpu is not None,
                "memory": memory, "disk": storage, "gpus": _gpu_readings(),
            }
            return self._snapshot

