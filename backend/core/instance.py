"""本机酒馆实例标识。使用实际项目与用户资料目录的摘要，供回环启动器核对归属。"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


def user_data_path(app_root: Path, configured: str = "") -> Path:
    """资料覆盖目录的相对路径统一以实际项目目录为起点。"""
    return (app_root / (configured.strip() or "user_data")).resolve()


def instance_id(app_root: Path, user_dir: Path) -> str:
    # Stable v1 wire identity. Changing this salt would split a running instance on upgrade.
    paths = (os.path.normcase(str(path.resolve())) for path in (app_root, user_dir))
    return hashlib.sha256(("YousaTavern/instance-v1\0" + "\0".join(paths)).encode("utf-8")).hexdigest()


def windows_port_idle(port: int) -> bool:
    """Avoid two-second Windows refusal retries without binding the server's port."""
    if os.name != "nt":
        return False
    import ctypes
    import socket
    import struct

    # Windows allows an exclusive 127.0.0.1 bind over some wildcard listeners.
    # Check both TCP_TABLE_OWNER_PID_LISTENER tables, including dual-stack sockets.
    try:
        table = ctypes.windll.iphlpapi.GetExtendedTcpTable
        for family, row in (
            (socket.AF_INET, struct.Struct("!8xH14x")),    # MIB_TCPROW_OWNER_PID: local port at byte 8
            (socket.AF_INET6, struct.Struct("!20xH34x")),  # MIB_TCP6ROW_OWNER_PID: local port at byte 20
        ):
            size = ctypes.c_ulong()
            if table(None, ctypes.byref(size), False, family, 3, 0) != 122:  # ERROR_INSUFFICIENT_BUFFER
                return False
            buf = ctypes.create_string_buffer(size.value)
            if table(buf, ctypes.byref(size), False, family, 3, 0) != 0:
                return False
            count = ctypes.c_ulong.from_buffer(buf).value
            if 4 + count * row.size > size.value:
                return False
            if any(row.unpack_from(buf, 4 + i * row.size)[0] == port for i in range(count)):
                return False
    except (AttributeError, OSError, ValueError):
        return False
    return True
