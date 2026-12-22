# -*- coding: utf-8 -*-
"""SQLite 持久化层：支持分支/检查点、Swipe 多版本、分句音频缓存、事件胶囊与 FTS5 检索。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from backend.core.paths import DB_PATH
from backend.storage.backup import maintenance_for
from backend.storage.upload_owners import init_upload_owners


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def legacy_capsule_origin(conn: sqlite3.Connection, row: Dict[str, Any]) -> str:
    """Recover older archives only when their source range or embedding metadata identifies them."""
    if row.get("embedding_model") == "manual" or row.get("leaf_msg_id") == "manual":
        return "manual"
    if int(row.get("start_seq", 0)) > 0 or row.get("embedding_model") == "fts5_bm25":
        return "archive"
    # Manual notes used the latest message at insertion. A later message that already
    # existed proves this was a summary of an earlier block, even after vector backfill.
    later_message = conn.execute(
        "SELECT 1 FROM messages WHERE session_id = ? AND branch_id = ? AND seq > ? AND created_at <= ? LIMIT 1",
        (row["session_id"], row["branch_id"], row["end_seq"], row["created_at"]),
    ).fetchone()
    return "archive" if later_message else "manual"


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS personas (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    injection_mode TEXT NOT NULL DEFAULT 'in_prompt',
    injection_depth INTEGER NOT NULL DEFAULT 2,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    character_id TEXT NOT NULL DEFAULT '',
    persona_id TEXT NOT NULL DEFAULT 'default_user',
    preset_id TEXT NOT NULL DEFAULT 'default_companion',
    profile_id TEXT NOT NULL DEFAULT 'deepseek-official',
    active_branch_id TEXT NOT NULL,
    author_note TEXT NOT NULL DEFAULT '',
    author_note_depth INTEGER NOT NULL DEFAULT 3,
    author_note_role TEXT NOT NULL DEFAULT 'system',
    greeting_index INTEGER NOT NULL DEFAULT 0,
    is_test_session INTEGER NOT NULL DEFAULT 0,
    library_state TEXT NOT NULL DEFAULT 'active' CHECK(library_state IN ('active','archived','trash')),
    is_primary_companion INTEGER NOT NULL DEFAULT 0 CHECK(is_primary_companion IN (0,1) AND
        (is_primary_companion = 0 OR is_test_session = 0)),
    last_interaction_at TEXT NOT NULL,
    last_user_interaction_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS branches (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    parent_branch_id TEXT,
    fork_message_id TEXT,
    name TEXT NOT NULL,
    is_checkpoint INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_branches_session_created ON branches(session_id, created_at);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    branch_id TEXT NOT NULL REFERENCES branches(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'chat',
    active_swipe_index INTEGER NOT NULL DEFAULT 0,
    is_hidden INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_branch_seq ON messages(branch_id, seq);

CREATE TABLE IF NOT EXISTS song_performances (
    id TEXT PRIMARY KEY, runtime_id TEXT NOT NULL, character_id TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    branch_id TEXT NOT NULL REFERENCES branches(id) ON DELETE CASCADE,
    playback_client TEXT NOT NULL, turn_id INTEGER NOT NULL, epoch INTEGER NOT NULL,
    song_id TEXT NOT NULL, title TEXT NOT NULL, mode TEXT NOT NULL,
    spontaneous INTEGER NOT NULL, issued_at REAL NOT NULL, seq INTEGER NOT NULL,
    outcome TEXT NOT NULL DEFAULT '', played_s REAL NOT NULL DEFAULT 0,
    start_s REAL, end_s REAL, request_text TEXT NOT NULL DEFAULT '', after_line TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_song_performances_branch ON song_performances(branch_id, issued_at);
CREATE INDEX IF NOT EXISTS idx_song_performances_character ON song_performances(character_id, spontaneous, issued_at);

CREATE TABLE IF NOT EXISTS swipes (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    swipe_index INTEGER NOT NULL,
    thought_text TEXT NOT NULL DEFAULT '',
    raw_content TEXT NOT NULL DEFAULT '',
    display_text TEXT NOT NULL DEFAULT '',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    model_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(message_id, swipe_index)
);

CREATE TABLE IF NOT EXISTS speech_segments (
    id TEXT PRIMARY KEY,
    swipe_id TEXT NOT NULL REFERENCES swipes(id) ON DELETE CASCADE,
    seg_idx INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    display_text TEXT NOT NULL,
    tts_text TEXT NOT NULL,
    emotion_id TEXT NOT NULL DEFAULT 'default_warm',
    intent TEXT NOT NULL DEFAULT '',
    speed REAL NOT NULL DEFAULT 1.0,
    pause_after_ms INTEGER NOT NULL DEFAULT 300,
    target_dbfs REAL NOT NULL DEFAULT -20.0,
    audio_rel_path TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    seed INTEGER NOT NULL DEFAULT 42,
    created_at TEXT NOT NULL,
    UNIQUE(swipe_id, seg_idx, revision)
);

CREATE TABLE IF NOT EXISTS memory_capsules (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    branch_id TEXT NOT NULL REFERENCES branches(id) ON DELETE CASCADE,
    leaf_msg_id TEXT NOT NULL,
    start_seq INTEGER NOT NULL,
    end_seq INTEGER NOT NULL,
    summary_text TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'archive' CHECK(origin IN ('manual', 'archive')),
    keywords_json TEXT NOT NULL DEFAULT '[]',
    is_pinned INTEGER NOT NULL DEFAULT 0,
    embedding_blob BLOB,
    embedding_dim INTEGER NOT NULL DEFAULT 0,
    embedding_model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_capsules_branch_range ON memory_capsules(branch_id, end_seq, start_seq);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_capsules_fts USING fts5(
    capsule_id UNINDEXED,
    session_id UNINDEXED,
    summary_text,
    keywords_text
);

CREATE TABLE IF NOT EXISTS token_calibration (
    provider_key TEXT PRIMARY KEY,
    ema_ratio REAL NOT NULL DEFAULT 1.0,
    samples INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS global_impressions (
    id TEXT PRIMARY KEY,
    character_id TEXT NOT NULL DEFAULT '',
    source_session_id TEXT NOT NULL DEFAULT '',
    source_session_title TEXT NOT NULL DEFAULT '',
    source_capsule_id TEXT NOT NULL DEFAULT '',
    summary_text TEXT NOT NULL,
    keywords_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_items (
    id TEXT PRIMARY KEY,
    character_id TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'live' CHECK(source_type IN ('seed', 'live')),
    subject_scope TEXT NOT NULL DEFAULT 'user' CHECK(subject_scope IN ('self', 'user', 'shared', 'third_party')),
    category TEXT NOT NULL CHECK(category IN ('core_fact', 'milestone', 'one_off_event', 'background_fact', 'inside_joke')),
    durability TEXT NOT NULL CHECK(durability IN ('durable_trait', 'temporary_state', 'milestone_event')),
    text_full TEXT NOT NULL,
    text_fuzzy TEXT NOT NULL DEFAULT '',
    embed_text TEXT NOT NULL,
    topic_cluster TEXT NOT NULL DEFAULT 'general',
    cue_tags_json TEXT NOT NULL DEFAULT '[]',
    event_year INTEGER,
    event_date TEXT,
    source_date TEXT NOT NULL DEFAULT '',
    importance INTEGER NOT NULL DEFAULT 3 CHECK(importance BETWEEN 1 AND 5),
    confidence TEXT NOT NULL DEFAULT 'confirmed' CHECK(confidence IN ('confirmed', 'low_confidence')),
    evidence_count INTEGER NOT NULL DEFAULT 1,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    stability_days REAL NOT NULL DEFAULT 30.0,
    last_recalled_at TEXT NOT NULL DEFAULT '',
    cooldown_until_turn INTEGER NOT NULL DEFAULT 0,
    recall_count INTEGER NOT NULL DEFAULT 0,
    superseded_by TEXT REFERENCES memory_items(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED,
    user_locked INTEGER NOT NULL DEFAULT 0,
    is_archived_dormant INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_items_char_active
    ON memory_items(character_id, superseded_by, confidence, is_archived_dormant);
CREATE INDEX IF NOT EXISTS idx_memory_items_cluster
    ON memory_items(character_id, topic_cluster);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_items_fts USING fts5(
    memory_id UNINDEXED,
    character_id UNINDEXED,
    segmented_text,
    segmented_cues
);

CREATE TABLE IF NOT EXISTS memory_vectors (
    memory_id TEXT PRIMARY KEY REFERENCES memory_items(id) ON DELETE CASCADE,
    character_id TEXT NOT NULL,
    embedding_blob BLOB NOT NULL,
    embedding_dim INTEGER NOT NULL,
    embedding_model TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_vectors_char ON memory_vectors(character_id);

CREATE TABLE IF NOT EXISTS core_profile_slots (
    id TEXT PRIMARY KEY,
    character_id TEXT NOT NULL,
    slot_type TEXT NOT NULL CHECK(slot_type IN ('hard_fact', 'taboo', 'long_term_trait', 'reflection')),
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('draft', 'active', 'superseded')),
    evidence_count INTEGER NOT NULL DEFAULT 1,
    evidence_dates_json TEXT NOT NULL DEFAULT '[]',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    user_locked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_core_profile_char_status ON core_profile_slots(character_id, status);

CREATE TABLE IF NOT EXISTS rolling_context_state (
    character_id TEXT PRIMARY KEY,
    primary_session_id TEXT NOT NULL DEFAULT '',
    primary_branch_id TEXT NOT NULL DEFAULT '',
    recent_summary TEXT NOT NULL DEFAULT '',
    emotional_afterglow TEXT NOT NULL DEFAULT '',
    afterglow_sentiment TEXT NOT NULL DEFAULT 'neutral' CHECK(afterglow_sentiment IN ('neutral', 'positive', 'negative')),
    afterglow_expires_at TEXT NOT NULL DEFAULT '',
    last_settled_msg_id TEXT NOT NULL DEFAULT '',
    last_settled_seq INTEGER NOT NULL DEFAULT -1,
    last_extracted_seq INTEGER NOT NULL DEFAULT -1,
    settled_summary TEXT NOT NULL DEFAULT '',
    extracted_summary TEXT NOT NULL DEFAULT '',
    fresh_started_at TEXT NOT NULL DEFAULT '',
    rewind_floor_seq INTEGER NOT NULL DEFAULT -1,
    epoch_turn_counter INTEGER NOT NULL DEFAULT 0,
    recall_turn INTEGER,
    pending_recall TEXT NOT NULL DEFAULT '',
    last_reflection_date TEXT NOT NULL DEFAULT '',
    pending_retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_after TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS open_promises (
    id TEXT PRIMARY KEY,
    character_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    promise_type TEXT NOT NULL CHECK(promise_type IN ('scheduled_event', 'care_followup')),
    trigger_at TEXT NOT NULL,
    expires_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'notified', 'resolved', 'expired')),
    notified_count INTEGER NOT NULL DEFAULT 0,
    last_notified_at TEXT NOT NULL DEFAULT '',
    source_msg_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_open_promises_due ON open_promises(character_id, status, trigger_at);
"""


class TavernDB:
    """线程安全的轻量级 SQLite 封装（每操作独立短连接 + WAL 并发）。"""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.maintenance = maintenance_for(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self.maintenance.connection(), self._connection() as conn:
            yield conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Serialize the schema check and ALTER when two entry points open the same older file.
            conn.execute("BEGIN IMMEDIATE")
            from backend.storage.history import install_history_stamps, upgrade_history_columns
            upgrade_history_columns(conn)
            from backend.storage.repositories.playback import upgrade_playback
            upgrade_playback(conn)
            install_history_stamps(conn)
            init_upload_owners(conn)
            song_columns = {row["name"] for row in conn.execute("PRAGMA table_info(song_performances)")}
            for name, definition in (("start_s", "REAL"), ("end_s", "REAL"),
                                     ("request_text", "TEXT NOT NULL DEFAULT ''"),
                                     ("after_line", "TEXT NOT NULL DEFAULT ''")):
                if name not in song_columns:
                    conn.execute(f"ALTER TABLE song_performances ADD COLUMN {name} {definition}")
            scols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "last_user_interaction_at" not in scols:
                conn.execute("ALTER TABLE sessions ADD COLUMN last_user_interaction_at TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE sessions SET last_user_interaction_at = last_interaction_at WHERE last_user_interaction_at = ''")
            mcols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
            if "source" not in mcols:
                conn.execute("ALTER TABLE messages ADD COLUMN source TEXT NOT NULL DEFAULT 'chat'")
            if "is_test_session" not in scols:
                conn.execute("ALTER TABLE sessions ADD COLUMN is_test_session INTEGER NOT NULL DEFAULT 0")
            if "library_state" not in scols:
                conn.execute("ALTER TABLE sessions ADD COLUMN library_state TEXT NOT NULL DEFAULT 'active' "
                             "CHECK(library_state IN ('active','archived','trash'))")
            if "is_primary_companion" not in scols:
                conn.execute("ALTER TABLE sessions ADD COLUMN is_primary_companion INTEGER NOT NULL DEFAULT 0 "
                             "CHECK(is_primary_companion IN (0,1) AND (is_primary_companion=0 OR is_test_session=0))")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_primary ON sessions(character_id) "
                         "WHERE is_primary_companion=1 AND is_test_session=0")
            from backend.storage.repositories.memory_v2_repo import (
                bind_companion_timeline, mismatched_primary_cursors, resolve_primary_in,
            )
            for row in conn.execute("SELECT DISTINCT character_id FROM sessions WHERE is_test_session=0").fetchall():
                resolve_primary_in(conn, row["character_id"], migrating=True)
            from backend.storage.repositories.recall_turns import upgrade_recall_turns
            upgrade_recall_turns(conn, utc_now_iso())
            from backend.storage.repositories.sleep_repo import upgrade_sleep_columns
            upgrade_sleep_columns(conn)
            from backend.storage.repositories.promise_delivery import upgrade_delivery_state
            upgrade_delivery_state(conn)
            from backend.storage.repositories.library_schema import upgrade_library
            upgrade_library(conn)
            # Repair a cursor left on a former primary by an older version of automatic election.
            for row in mismatched_primary_cursors(conn):
                bind_companion_timeline(conn, *row)
            segment_cols = {r["name"] for r in conn.execute("PRAGMA table_info(speech_segments)")}
            if "intent" not in segment_cols:
                conn.execute("ALTER TABLE speech_segments ADD COLUMN intent TEXT NOT NULL DEFAULT ''")
            capsule_cols = {r["name"] for r in conn.execute("PRAGMA table_info(memory_capsules)")}
            if "origin" not in capsule_cols:
                conn.execute("ALTER TABLE memory_capsules ADD COLUMN origin TEXT NOT NULL DEFAULT 'archive' "
                             "CHECK(origin IN ('manual', 'archive'))")
                for capsule in conn.execute("SELECT id, session_id, branch_id, leaf_msg_id, start_seq, end_seq, "
                                            "embedding_model, created_at FROM memory_capsules").fetchall():
                    if legacy_capsule_origin(conn, dict(capsule)) == "manual":
                        conn.execute("UPDATE memory_capsules SET origin = 'manual' WHERE id = ?", (capsule["id"],))
            now = utc_now_iso()
            conn.execute(
                """
                INSERT OR IGNORE INTO personas (id, name, description, avatar_url, injection_mode, injection_depth, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "default_user",
                    "",
                    "",
                    "",
                    "in_prompt",
                    2,
                    now,
                    now,
                ),
            )

    def upsert_capsule_fts(self, conn: sqlite3.Connection, capsule_id: str, session_id: str, summary: str, keywords: List[str]) -> None:
        conn.execute("DELETE FROM memory_capsules_fts WHERE capsule_id = ?", (capsule_id,))
        conn.execute(
            "INSERT INTO memory_capsules_fts (capsule_id, session_id, summary_text, keywords_text) VALUES (?, ?, ?, ?)",
            (capsule_id, session_id, summary, " ".join(keywords)),
        )

    def create_session(
        self,
        session_id: str,
        branch_id: str,
        title: str = "新对话",
        greeting_text: str = "",
        greeting_idx: int = 0,
        character_id: str | None = None,
    ) -> Dict[str, Any]:
        if character_id is None:
            from backend.core.character_pack import resolve_active_character_pack
            from backend.core.config_manager import load_user_config
            character_id = resolve_active_character_pack(load_user_config()).id
        now = utc_now_iso()
        with self.connect() as conn:
            from backend.storage.repositories.memory_v2_repo import new_session_flags
            primary, trial = new_session_flags(conn, character_id, session_id, branch_id)
            conn.execute(
                """
                INSERT INTO sessions (id, title, character_id, active_branch_id, greeting_index, last_interaction_at,
                    last_user_interaction_at, created_at, updated_at, is_primary_companion, is_test_session)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, title, character_id, branch_id, greeting_idx, now, now, now, now, primary, trial),
            )
            conn.execute(
                """
                INSERT INTO branches (id, session_id, parent_branch_id, fork_message_id, name, is_checkpoint, created_at)
                VALUES (?, ?, NULL, NULL, ?, 0, ?)
                """,
                (branch_id, session_id, "主时间线", now),
            )
            if greeting_text:
                msg_id = f"msg_{session_id}_0"
                swipe_id = f"swp_{msg_id}_0"
                conn.execute(
                    """
                    INSERT INTO messages (id, session_id, branch_id, seq, role, active_swipe_index, is_hidden, created_at, updated_at)
                    VALUES (?, ?, ?, 0, 'assistant', 0, 0, ?, ?)
                    """,
                    (msg_id, session_id, branch_id, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO swipes (id, message_id, swipe_index, thought_text, raw_content, display_text, created_at)
                    VALUES (?, ?, 0, '', ?, ?, ?)
                    """,
                    (swipe_id, msg_id, greeting_text, greeting_text, now),
                )
        return {"session_id": session_id, "branch_id": branch_id, "title": title}
