"""A request-scoped cancellation flag shared with isolated speech workers."""
from __future__ import annotations

import mmap
import re
import secrets
import sys
from contextlib import contextmanager
from typing import Protocol


class StopFlag(Protocol):
    def is_set(self) -> bool: ...


class VoiceCancelSignal:
    """One anonymous Windows page per request, never reused across retries.

    stdin/stdout stay strictly request/reply. Old workers ignore the extra key
    and retain the existing bounded drain. Closing both handles frees the page.
    """
    def __init__(self, key: str):
        self._page = mmap.mmap(-1, 1, tagname="Local\\TavernVoice-" + key)

    @classmethod
    def issue(cls, request: dict, enabled: bool) -> VoiceCancelSignal | None:
        request.pop("cancel_signal", None)
        if not enabled or sys.platform != "win32":
            return None
        key = secrets.token_hex(16)
        flag = cls(key)
        request["cancel_signal"] = key
        return flag

    @classmethod
    @contextmanager
    def receive(cls, request: dict):
        key = request.get("cancel_signal")
        if sys.platform != "win32" or not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
            yield None
            return
        flag = cls(key)
        try:
            yield flag
        finally:
            flag.close()

    def is_set(self) -> bool:
        return bool(self._page[0])

    def set(self) -> None:
        self._page[0] = 1

    def close(self) -> None:
        self._page.close()


