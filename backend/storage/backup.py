"""Daily online SQLite backups. Publish only a closed, verified snapshot."""
from __future__ import annotations

import re
import sqlite3
import threading
import tempfile
import uuid
from collections import deque
from contextlib import closing, contextmanager, ExitStack
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, TYPE_CHECKING
from weakref import WeakValueDictionary

from backend.plugins.paths import safe_path

if TYPE_CHECKING:
    from backend.storage.db import TavernDB


class DatabaseMaintenance:
    def __init__(self):
        self.condition = threading.Condition()
        self.active = {}
        self.restoring = False
        self.snapshots = threading.RLock()
        self.restore_revision = 0
        self.library_instance = uuid.uuid4().hex
        self.character_revisions = {}
        self.index_revisions = {}
        self.recall_revisions = {}
        self.index_changes = {}

    def retrieval_revision(self, character_id: str) -> tuple[int, int, int, int]:
        with self.condition:
            return (*self.memory_revision(character_id), self.index_revisions.get(character_id, 0),
                    self.recall_revisions.get(character_id, 0))

    def invalidate_retrieval(self, character_id: str, *, usage_only=False, rows=()) -> None:
        with self.condition:
            revisions = self.recall_revisions if usage_only else self.index_revisions
            revisions[character_id] = revisions.get(character_id, 0) + 1
            if not usage_only:
                changes = self.index_changes.setdefault(character_id, deque(maxlen=128))
                changes.append((revisions[character_id], tuple(rows)))

    def changed_index_rows(self, character_id, previous, current):
        """Return the covered changes, or request a fresh snapshot after a reset or journal gap."""
        with self.condition:
            changes = self.index_changes.get(character_id)
            if not changes or previous + 1 < changes[0][0]:
                return None
            rows = set()
            for version, row_ids in changes:
                if previous < version <= current:
                    if not row_ids:
                        return None
                    rows.update(row_ids)
            return rows

    def memory_revision(self, character_id: str) -> tuple[int, int]:
        with self.condition:
            return self.restore_revision, self.character_revisions.get(character_id, 0)

    def invalidate_memory(self, character_id: str | None = None) -> None:
        with self.condition:
            if character_id is None:
                self.restore_revision += 1
                self.character_revisions.clear()
                self.index_revisions.clear()
                self.recall_revisions.clear()
                self.index_changes.clear()
            else:
                self.character_revisions[character_id] = self.character_revisions.get(character_id, 0) + 1
                self.index_changes.pop(character_id, None)

    @contextmanager
    def connection(self):
        thread = threading.get_ident()
        with self.condition:
            self.condition.wait_for(lambda: not self.restoring or thread in self.active)
            self.active[thread] = self.active.get(thread, 0) + 1
        try:
            yield
        finally:
            with self.condition:
                self.active[thread] -= 1
                if not self.active[thread]:
                    del self.active[thread]
                self.condition.notify_all()

    @contextmanager
    def exclusive_restore(self):
        with self.condition:
            if threading.get_ident() in self.active:
                raise RuntimeError("请先结束当前数据库事务")
            self.restoring = True
            try:
                self.condition.wait_for(lambda: not self.active)
                yield
            finally:
                self.restoring = False
                self.condition.notify_all()


_handles = WeakValueDictionary()
_handles_lock = threading.Lock()


def maintenance_for(path: Path) -> DatabaseMaintenance:
    with _handles_lock:
        return _handles.setdefault(path.resolve(), DatabaseMaintenance())


SNAPSHOT_PATTERN = r"^tavern_\d{4}-\d{2}-\d{2}(?:_\d{6}_\d{6}_(manual|undo)_[a-f0-9]{8})?\.db$"
_NAME = re.compile(SNAPSHOT_PATTERN)
_LIMITS = {"daily": 14, "manual": 14, "undo": 3}


class DatabaseBackups:
    def __init__(self, db: TavernDB):
        self.db = db

    @property
    def directory(self) -> Path:
        return safe_path(self.db.db_path.parent, "backups")

    def list_snapshots(self) -> list[Path]:
        folder = self.directory
        return sorted((safe_path(folder, p.name) for p in folder.glob("tavern_*.db")
                       if _NAME.fullmatch(p.name) and p.is_file()), reverse=True)

    @staticmethod
    def _kind(path: Path) -> str:
        return _NAME.fullmatch(path.name).group(1) or "daily"

    def describe(self):
        with self.db.maintenance.snapshots:
            paths = self.list_snapshots()
            snapshots = {p.name: {"kind": self._kind(p),
                                   "saved_at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat()}
                         for p in paths}
            return {"backups": sorted(snapshots, key=lambda n: snapshots[n]["saved_at"], reverse=True),
                    "snapshots": snapshots}

    def _rotate(self, kind: str) -> None:
        same_kind = [p for p in self.list_snapshots() if self._kind(p) == kind]
        for expired in same_kind[_LIMITS[kind]:]:
            expired.unlink()

    def _publish(self, source: sqlite3.Connection, target: Path) -> None:
        staging = target.parent / (uuid.uuid4().hex + ".tmp")
        try:
            with closing(sqlite3.connect(staging)) as destination:
                source.backup(destination, pages=128)
                destination.execute("PRAGMA journal_mode=DELETE")
                self._verify(destination)
            staging.replace(target)
        finally:
            staging.unlink(missing_ok=True)

    def _savepoint(self, source: sqlite3.Connection, kind: str) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S_%f")
        target = safe_path(self.directory, f"tavern_{stamp}_{kind}_{uuid.uuid4().hex[:8]}.db")
        self._publish(source, target)
        return target

    def create_manual(self) -> Path:
        with self.db.maintenance.snapshots:
            self.directory.mkdir(parents=True, exist_ok=True)
            with self.db.connect() as source:
                target = self._savepoint(source, "manual")
            self._rotate("manual")
            return target

    @staticmethod
    def _verify(conn):
        required = {"sessions", "branches", "messages", "swipes", "memory_items", "core_profile_slots",
                    "memory_vectors", "memory_items_fts", "rolling_context_state", "open_promises"}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if (not required <= tables or conn.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or conn.execute("PRAGMA foreign_key_check").fetchone()):
            raise ValueError("数据库快照不完整")

    def ensure_daily(self, day: date | None = None) -> Path:
        name = f"tavern_{(day or date.today()).isoformat()}.db"
        with self.db.maintenance.snapshots:
            folder = self.directory
            folder.mkdir(parents=True, exist_ok=True)
            target = safe_path(folder, name)
            valid = False
            if target.is_file():
                with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as existing:
                    try:
                        self._verify(existing)
                        valid = True
                    except (ValueError, sqlite3.DatabaseError):
                        pass
            if not valid:
                with self.db.connect() as source:
                    self._publish(source, target)
            self._rotate("daily")
            return target

    def restore(self, name: str, *, stop_work: Callable[[], None], reset_caches: Callable[[], None]) -> None:
        if not _NAME.fullmatch(name):
            raise ValueError("快照名称无效")
        with self.db.maintenance.snapshots:
            path = safe_path(self.directory, name)
            if not path.is_file():
                raise FileNotFoundError(path)
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source, ExitStack() as resources:
                try:
                    self._verify(source)
                    from backend.storage.db import utc_now_iso
                    from backend.storage.history import (
                        has_history_stamps, install_history_stamps, missing_history_columns, upgrade_history_columns,
                    )
                    from backend.storage.repositories.memory_v2_repo import bind_companion_timeline, mismatched_primary_cursors
                    from backend.storage.repositories.recall_turns import missing_recall_columns, upgrade_recall_turns
                    from backend.storage.repositories.sleep_repo import missing_sleep_columns, upgrade_sleep_columns
                    from backend.storage.repositories.playback import has_playback_column, settle_disconnected, upgrade_playback
                    from backend.storage.repositories.promise_delivery import has_delivery_state, upgrade_delivery_state
                    from backend.storage.repositories.library_schema import has_library, upgrade_library
                    has_playback = has_playback_column(source)
                    pending = has_playback and source.execute("SELECT 1 FROM swipes WHERE playback_pending_json<>'' LIMIT 1").fetchone()
                    mismatched = mismatched_primary_cursors(source)
                    if (missing_recall_columns(source) or missing_sleep_columns(source) or not has_playback
                            or not has_delivery_state(source) or not has_history_stamps(source)
                            or missing_history_columns(source) or pending or mismatched or not has_library(source)):
                        folder = resources.enter_context(tempfile.TemporaryDirectory(prefix=".restore-", dir=self.directory))
                        upgraded = resources.enter_context(closing(sqlite3.connect(Path(folder) / "upgraded.db")))
                        source.backup(upgraded)
                        upgraded.row_factory = sqlite3.Row
                        with upgraded:
                            upgraded.execute("BEGIN IMMEDIATE")
                            upgrade_recall_turns(upgraded, utc_now_iso())
                            upgrade_sleep_columns(upgraded)
                            upgrade_history_columns(upgraded)
                            upgrade_playback(upgraded)
                            install_history_stamps(upgraded)
                            upgrade_delivery_state(upgraded)
                            upgrade_library(upgraded)
                            settle_disconnected(upgraded)
                            for row in mismatched:
                                bind_companion_timeline(upgraded, *row)
                        self._verify(upgraded)
                        source = upgraded
                except sqlite3.DatabaseError as exc:
                    raise ValueError("无法读取数据库快照") from exc
                with self.db.maintenance.exclusive_restore():
                    with closing(sqlite3.connect(self.db.db_path, timeout=15)) as destination:
                        # No writer can slip in between the safety copy and the restore.
                        self._savepoint(destination, "undo")
                        stop_work()
                        source.backup(destination)
                    self.db.maintenance.invalidate_memory()
                    reset_caches()
            # Release the source first: on Windows it may itself be an older undo file.
            self._rotate("undo")
