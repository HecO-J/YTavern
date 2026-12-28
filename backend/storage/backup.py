"""Daily online SQLite backups. Publish only a closed, verified snapshot."""
from __future__ import annotations

import re
import sqlite3
import threading
import tempfile
import uuid
from collections import deque
from contextlib import ExitStack, closing, contextmanager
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
        self.cleanup_warning: dict[str, str] | None = None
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
            result = {"backups": sorted(snapshots, key=lambda n: snapshots[n]["saved_at"], reverse=True),
                      "snapshots": snapshots}
            if self.db.maintenance.cleanup_warning:
                result["cleanup_warning"] = self.db.maintenance.cleanup_warning.copy()
            return result

    def _rotate(self, kind: str) -> None:
        same_kind = [p for p in self.list_snapshots() if self._kind(p) == kind]
        for expired in same_kind[_LIMITS[kind]:]:
            expired.unlink()

    def _after_publish(self, kind: str) -> dict:
        """Rotation is best effort. Never invite a second restore after a committed one."""
        maintenance = self.db.maintenance
        try:
            self._rotate(kind)
        except (OSError, ValueError):
            warning = {"code": "backup_cleanup_failed", "kind": kind,
                       "message": "操作已完成，部分旧快照未能清理，请检查文件占用和目录权限。"}
            maintenance.cleanup_warning = warning
            return {"ok": True, "cleanup_warning": warning.copy()}
        if maintenance.cleanup_warning and maintenance.cleanup_warning["kind"] == kind:
            maintenance.cleanup_warning = None
        return {"ok": True}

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
            self._after_publish("manual")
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
            self._after_publish("daily")
            return target

    @contextmanager
    def _restore_directory(self, warnings: list[dict]):
        # Catch only the directory's __exit__. A restore error (including an
        # OSError) must still propagate even when cleanup also fails.
        stack = ExitStack()
        folder = stack.enter_context(tempfile.TemporaryDirectory(prefix=".restore-", dir=self.directory))
        try:
            yield folder
        finally:
            try:
                stack.close()
            except OSError:
                warnings.append({"code": "backup_cleanup_failed", "kind": "restore",
                                 "message": "还原已完成，临时目录未能清理，请检查文件占用和目录权限。"})

    def restore(self, name: str, *, stop_work: Callable[[], None], reset_caches: Callable[[], None]) -> dict:
        if not _NAME.fullmatch(name):
            raise ValueError("快照名称无效")
        with self.db.maintenance.snapshots:
            path = safe_path(self.directory, name)
            if not path.is_file():
                raise FileNotFoundError(path)
            warnings = []
            with self._restore_directory(warnings) as folder:
                from backend.storage.db import TavernDB
                from backend.storage.repositories.playback import settle_disconnected
                from backend.storage.repositories.session_repo import recover_active_branches

                # Run the same migrations as startup on a disposable copy. Never partially
                # upgrade the snapshot or replace the live DB with an untested schema.
                staged_path = Path(folder) / "upgraded.db"
                try:
                    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
                        self._verify(source)
                        with closing(sqlite3.connect(staged_path)) as copy:
                            source.backup(copy)
                    staged = TavernDB(staged_path)
                    with staged.connect() as upgraded:
                        recover_active_branches(upgraded)
                        settle_disconnected(upgraded)
                        self._verify(upgraded)
                except sqlite3.DatabaseError as exc:
                    raise ValueError("无法读取数据库快照") from exc
                with staged.connect() as ready, self.db.maintenance.exclusive_restore():
                    with closing(sqlite3.connect(self.db.db_path, timeout=15)) as destination:
                        # No writer can slip in between the safety copy and the restore.
                        self._savepoint(destination, "undo")
                        stop_work()
                        ready.backup(destination)
                    self.db.maintenance.invalidate_memory()
                    reset_caches()
            # Release the source first: on Windows it may itself be an older undo file.
            result = self._after_publish("undo")
            if "cleanup_warning" in result:
                warnings.append(result["cleanup_warning"])
            if warnings:
                result["cleanup_warnings"] = warnings
            return result
