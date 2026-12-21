# -*- coding: utf-8 -*-
"""统一脱敏日志与后台异步任务异常兜底。"""
from __future__ import annotations

import logging
import os
import re
import stat
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from backend.core.paths import LOGS_DIR
from backend.core.security import redact_text

if TYPE_CHECKING:
    import asyncio

_CONFIGURED = False
client_logger = logging.getLogger("ytavern.frontend")


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # The formatter sees exc_info and stack_info as well as message arguments.
        return redact_text(super().format(record))


def cleanup_old_logs(log_dir: Path, max_age_days: int = 14, max_total_bytes: int = 100 * 1024 * 1024) -> int:
    log_dir = Path(log_dir)
    cutoff = time.time() - max_age_days * 86400
    # On POSIX an open file can be unlinked. Preserve our writers and the launcher's redirected output.
    active = set()
    for fd in (1, 2):
        try:
            info = os.fstat(fd)
            active.add((info.st_dev, info.st_ino))
        except OSError:
            pass
    for logger in (logging.getLogger("ytavern"), client_logger):
        for handler in logger.handlers:
            stream = handler.stream if isinstance(handler, logging.FileHandler) else None
            if stream is not None:
                try:
                    info = os.fstat(stream.fileno())
                    active.add((info.st_dev, info.st_ino))
                except (ValueError, OSError):
                    pass
    files = []
    try:
        if log_dir.resolve() != log_dir.absolute():
            return 0
        for path in log_dir.iterdir():
            if not re.search(r"\.log(?:\.\d+)?$", path.name, re.I):
                continue
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    files.append((info.st_mtime_ns, path, info))
            except OSError:
                continue
    except OSError:
        return 0
    total = sum(info.st_size for _, _, info in files)
    removed = 0
    for _, path, info in sorted(files):
        if info.st_mtime >= cutoff and total <= max_total_bytes:
            break
        if (info.st_dev, info.st_ino) in active:
            continue
        try:
            current = path.lstat()
            if not os.path.samestat(info, current) or current.st_mtime_ns != info.st_mtime_ns:
                continue
            path.unlink()
        except OSError:
            continue  # A live Windows writer or another cleanup may own the file.
        total -= info.st_size
        removed += 1
    return removed


def rotating_log_handler(path: Path) -> RotatingFileHandler:
    handler = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8", delay=True)
    handler.setFormatter(RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                                            datefmt="%Y-%m-%d %H:%M:%S"))
    return handler


def setup_logging(log_dir: Optional[Path] = None, level: int = logging.INFO) -> logging.Logger:
    """初始化旋转文件日志与控制台输出（幂等）。"""
    global _CONFIGURED
    root_logger = logging.getLogger("ytavern")
    root_logger.setLevel(level)
    if _CONFIGURED and root_logger.handlers:
        return root_logger

    target_dir = log_dir or LOGS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    cleanup_old_logs(target_dir)
    file_handler = rotating_log_handler(target_dir / "tavern.log")
    file_handler.setLevel(level)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(file_handler.formatter)

    root_logger.handlers.clear()
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)
    root_logger.propagate = False
    client_logger.addHandler(rotating_log_handler(target_dir / "frontend-errors.log"))
    client_logger.setLevel(logging.DEBUG)
    client_logger.propagate = False
    _CONFIGURED = True
    return root_logger


def get_logger(name: str = "ytavern") -> logging.Logger:
    """获取带有统一脱敏与落盘配置的子模块 Logger。"""
    setup_logging()
    if name == "ytavern" or name.startswith("ytavern."):
        return logging.getLogger(name)
    return logging.getLogger(f"ytavern.{name}")


def attach_task_exception_logger(task: asyncio.Task[object], task_name: str) -> asyncio.Task[object]:
    """为 fire-and-forget 异步任务挂接完成回调，避免后台异常被静默吞没。"""
    logger = get_logger("async")

    def _on_done(done_task: asyncio.Task[object]) -> None:
        if done_task.cancelled():
            return
        exc = done_task.exception()
        if exc is not None:
            logger.error("后台任务 [%s] 执行异常: %s", task_name, redact_text(repr(exc)))

    task.add_done_callback(_on_done)
    return task
