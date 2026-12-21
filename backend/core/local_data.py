"""Private JSON documents. A missing file is distinct from an unreadable one."""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import tempfile
from typing import Any


class LocalDataError(RuntimeError):
    """User-safe explanation. Never include the failing path or data."""


CONFIG_UNREADABLE = "设置文件无法读取，已保留原文件。请检查文件权限或从备份恢复设置。"
SECRETS_UNREADABLE = "密钥文件无法读取，已保留原文件。请检查文件权限或从备份恢复密钥。"


def _finite_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("数值超出可用范围")
    return number


def read_json_file(path: Path, warning: str) -> Any:
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw, parse_float=_finite_number, parse_constant=_finite_number)
        if "\\ud" in raw or "\\uD" in raw:
            # Valid UTF-16 pairs decode to a single scalar. Unpaired escapes
            # otherwise survive until the first UTF-8 response or auto-save.
            json.dumps(data, ensure_ascii=False).encode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise LocalDataError(warning) from None
    if data is None:
        raise LocalDataError(warning)
    return data


def read_document(path: Path, warning: str) -> dict[str, Any] | None:
    data = read_json_file(path, warning)
    if data is not None and not isinstance(data, dict):
        raise LocalDataError(warning)
    return data


def write_document(path: Path, data: Any) -> None:
    tmp = None
    try:
        payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=path.name + ".",
                                         suffix=".tmp", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
        tmp = None
    except (ValueError, RecursionError):
        raise ValueError("资料中有无法保存的字符或数值，已保留原文件。") from None
    except OSError:
        raise LocalDataError("未能保存设置。请检查剩余空间和文件写入权限，再试一次。") from None
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).warning("未能清理本次写入的临时文件，请检查目录权限。")
