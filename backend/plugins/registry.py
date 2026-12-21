"""Persist consent and fault state with atomic replacement."""
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import RLock
from uuid import uuid4

from backend.core.paths import USER_DATA_DIR
from backend.plugins.paths import safe_path, validate_plugin_id

_LOCK = RLock()


def atomic_bytes(path: Path, raw: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_bytes(raw)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path, data):
    atomic_bytes(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8"))


@dataclass
class PluginRecord:
    enabled: bool = False
    approved_fingerprint: str = ""
    character_id: str = ""
    failures: int = 0
    tripped: bool = False
    last_error: str = ""
    stderr_tail: list[str] = field(default_factory=list)


class PluginRegistry:
    def __init__(self, user_data_dir: Path = USER_DATA_DIR):
        self.root = Path(user_data_dir)

    @property
    def path(self):
        return safe_path(self.root, "plugins_registry.json")

    @staticmethod
    def is_safe_mode() -> bool:
        return os.environ.get("YTAVERN_SAFE_MODE") == "1"

    def list_records(self):
        with _LOCK:
            if not self.path.exists():
                return {}
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                return {}
            records = {}
            for key, fields in data.items() if isinstance(data, dict) else ():
                try:
                    validate_plugin_id(key)
                    row = PluginRecord(**fields)
                    if row.character_id:
                        validate_plugin_id(row.character_id)
                    if (type(row.enabled) is bool and type(row.tripped) is bool and type(row.failures) is int
                            and isinstance(row.approved_fingerprint, str) and isinstance(row.stderr_tail, list)):
                        records[key] = row
                except (TypeError, ValueError):
                    continue
            return records

    def get_record(self, plugin_id):
        return self.list_records().get(plugin_id, PluginRecord())

    def _save(self, records):
        if records:
            write_json(self.path, {k: asdict(v) for k, v in records.items()})
        else:
            self.path.unlink(missing_ok=True)

    def set_enabled(self, plugin_id, enabled, approved_fingerprint=None, *, character_id=None):
        with _LOCK:
            records = self.list_records()
            row = records.setdefault(validate_plugin_id(plugin_id), PluginRecord())
            row.enabled = enabled
            if character_id is not None:
                row.character_id = validate_plugin_id(character_id) if character_id else ""
            if approved_fingerprint is not None:
                row.approved_fingerprint = approved_fingerprint
            if enabled:
                row.tripped, row.failures, row.last_error, row.stderr_tail = False, 0, "", []
            self._save(records)

    def record_failure(self, plugin_id, error, stderr_tail, trip_threshold=3):
        with _LOCK:
            records = self.list_records()
            row = records.setdefault(validate_plugin_id(plugin_id), PluginRecord())
            row.failures += 1
            row.last_error, row.stderr_tail = str(error)[:2048], list(stderr_tail)[-30:]
            if row.failures >= trip_threshold:
                row.enabled, row.tripped = False, True
            self._save(records)
            return row.tripped

    def reset_fault(self, plugin_id):
        with _LOCK:
            records = self.list_records()
            row = records.get(plugin_id)
            if row and row.failures and not row.tripped:
                row.failures = 0
                self._save(records)

    def remove_record(self, plugin_id):
        with _LOCK:
            records = self.list_records()
            records.pop(plugin_id, None)
            self._save(records)

    def disable_all(self):
        with _LOCK:
            records = self.list_records()
            for row in records.values():
                row.enabled = False
            self._save(records)
