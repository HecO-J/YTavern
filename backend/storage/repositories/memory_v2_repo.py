"""Character-scoped living memory and primary companion sessions."""
from __future__ import annotations

import json
import math
import sqlite3
import struct
import uuid

from backend.core.memory_profile import render_core_profile
from backend.storage.db import TavernDB, utc_now_iso
from backend.storage.repositories.promise_delivery import PRIMARY_PROMISE_SCOPE
from backend.storage.repositories.recall_turns import RecallTurns, detach_primary_recall
from backend.storage.repositories.library_schema import bump_library, clear_library, delete_owned


ROW_IDS = {"memory_items": "id", "memory_vectors": "memory_id", "core_profile_slots": "id",
           "rolling_context_state": "character_id", "open_promises": "id"}

_TIMELINE_FIELDS = {
    "rolling_context_state": (("primary_session_id", "sessions"), ("primary_branch_id", "branches"),
                              ("last_settled_msg_id", "messages")),
    "open_promises": (("session_id", "sessions"), ("source_msg_id", "messages")),
}


def validate_timeline_owner(conn, table, character_id, row):
    """Historical references may be missing after deletion. Existing targets must belong to the character."""
    for field, target in _TIMELINE_FIELDS.get(table, ()):
        ref = row.get(field)
        if ref:
            session = "?" if target == "sessions" else f"(SELECT session_id FROM {target} WHERE id=?)"
            if conn.execute(f"SELECT 1 FROM sessions WHERE id={session} AND character_id<>?",
                            (ref, character_id)).fetchone():
                raise ValueError("记忆的时间线引用属于其他角色")


def validate_vector(row) -> None:
    blob = row["embedding_blob"]
    if row["embedding_dim"] != 512 or not isinstance(blob, bytes) or len(blob) != 512 * 4:
        raise ValueError("记忆向量需要 512 维 float32 数据")
    values = struct.unpack("<512f", blob)
    if not math.isclose(sum(x * x for x in values), 1.0, abs_tol=1e-4):
        raise ValueError("记忆向量必须是有限且已归一化的数值")


def validate_protected_profile(conn: sqlite3.Connection, character_id: str) -> None:
    from backend.storage.repositories.sleep_repo import active_slots
    render_core_profile({}, [row for row in active_slots(conn,character_id)
                             if row["user_locked"] or row["slot_type"]=="taboo"])


def segment_memory_text(text_full, embed_text, cues: list[str]) -> tuple[str, str]:
    import jieba
    if not isinstance(cues, list) or not all(isinstance(cue, str) for cue in cues):
        raise ValueError("记忆线索需要是文字列表")
    def segment(text):
        return " ".join(w for w in jieba.cut(text) if w.strip())
    return segment(" ".join(dict.fromkeys([text_full, embed_text]))), segment(" ".join(cues))


def index_memory_item(conn: sqlite3.Connection, row) -> None:
    text, cues = segment_memory_text(row["text_full"], row["embed_text"], json.loads(row["cue_tags_json"]))
    conn.execute("DELETE FROM memory_items_fts WHERE memory_id=?", (row["id"],))
    conn.execute("INSERT INTO memory_items_fts(memory_id, character_id, segmented_text, segmented_cues) "
                 "VALUES(?,?,?,?)", (row["id"], row["character_id"], text, cues))


def clear_character_memory(conn: sqlite3.Connection, character_id: str) -> None:
    clear_library(conn, character_id)
    for table in ("memory_items_fts", *reversed(ROW_IDS)):
        conn.execute(f"DELETE FROM {table} WHERE character_id=?", (character_id,))


def _record(conn, table, character_id, row_id):
    column = ROW_IDS[table]
    return conn.execute(f"SELECT * FROM {table} WHERE character_id=? AND {column}=?",
                        (character_id, row_id)).fetchone()


def _reserve_create(conn, table, character_id, token, row_id, values):
    """Reserve a receipt under BEGIN IMMEDIATE. Store only opaque IDs, never the submitted text.

    Create lazily so an older snapshot works immediately after an in-process restore.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS memory_create_receipts (
            character_id TEXT, entity TEXT, token TEXT, row_id TEXT,
            created_at INTEGER NOT NULL DEFAULT (unixepoch()),
            PRIMARY KEY(character_id, entity, token)
        ) WITHOUT ROWID
    """)
    conn.execute("DELETE FROM memory_create_receipts WHERE character_id=? AND created_at<unixepoch()-604800",
                 (character_id,))
    key = (character_id, table, token)
    inserted = conn.execute(
        "INSERT OR IGNORE INTO memory_create_receipts(character_id,entity,token,row_id) VALUES(?,?,?,?)",
        (*key, row_id),
    ).rowcount
    if inserted:
        return None
    prior_id = conn.execute(
        "SELECT row_id FROM memory_create_receipts WHERE character_id=? AND entity=? AND token=?", key,
    ).fetchone()[0]
    prior = _record(conn, table, character_id, prior_id)
    if not prior or any(prior[k] != v for k, v in values.items()):
        raise ValueError("上次已保存，但记录或本次内容有变化。请先检查列表，确认需要新增后再提交。")
    return dict(prior)


def bind_companion_timeline(conn, character_id, session_id, branch_id):
    """The recall clock and the daily reflection belong to the character, cursors to a timeline."""
    changed = conn.execute("""
        INSERT OR REPLACE INTO rolling_context_state
            (character_id,primary_session_id,primary_branch_id,recall_turn,last_reflection_date,fresh_started_at,updated_at)
        SELECT character_id,?,?,recall_turn,last_reflection_date,fresh_started_at,? FROM rolling_context_state
        WHERE character_id=? AND (primary_session_id<>? OR primary_branch_id<>?)
    """, (session_id, branch_id, utc_now_iso(), character_id, session_id, branch_id)).rowcount
    if changed:
        # A bridge and its revision history belong to this exact conversation timeline.
        for table in ("memory_control","memory_edits","library_receipts","memory_activity"):
            conn.execute(f"DELETE FROM {table} WHERE character_id=? AND kind IN ('summary','glow')", (character_id,))
        bump_library(conn, character_id)
        _apply_fresh_start_boundary(conn, character_id, session_id, branch_id)


def _apply_fresh_start_boundary(conn, character_id, session_id, branch_id):
    row = conn.execute("""
        SELECT m.id,m.seq FROM messages m JOIN rolling_context_state r ON r.character_id=?
        WHERE m.session_id=? AND m.branch_id=? AND r.fresh_started_at<>'' AND m.created_at<=r.fresh_started_at
        ORDER BY m.seq DESC LIMIT 1
    """, (character_id, session_id, branch_id)).fetchone()
    if row:
        conn.execute("UPDATE rolling_context_state SET last_settled_msg_id=?,last_settled_seq=?,last_extracted_seq=? "
                     "WHERE character_id=?", (row["id"], row["seq"], row["seq"], character_id))


def mismatched_primary_cursors(conn):
    return conn.execute("""
        SELECT s.character_id,s.id,s.active_branch_id FROM sessions s
        JOIN rolling_context_state r ON r.character_id=s.character_id WHERE s.is_primary_companion=1
        AND (r.primary_session_id NOT IN ('',s.id) OR r.primary_branch_id NOT IN ('',s.active_branch_id))
    """).fetchall()


def resolve_primary_in(conn: sqlite3.Connection, character_id: str, *, migrating=False) -> str | None:
    row = conn.execute(
        "SELECT id, active_branch_id, is_primary_companion FROM sessions WHERE character_id=? AND is_test_session=0 "
        "ORDER BY is_primary_companion DESC, updated_at DESC, created_at DESC, id DESC LIMIT 1",
        (character_id,),
    ).fetchone()
    if row and not row["is_primary_companion"]:
        conn.execute("UPDATE sessions SET is_primary_companion=1 WHERE id=?", (row["id"],))
        if not migrating:
            bind_companion_timeline(conn, character_id, row["id"], row["active_branch_id"])
    return row["id"] if row else None


def new_session_flags(conn: sqlite3.Connection, character_id: str, session_id: str, branch_id: str) -> tuple[int, int]:
    """Reserve the choice and insert the session in the same write transaction."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    if resolve_primary_in(conn, character_id):
        return 0, 1
    bind_companion_timeline(conn, character_id, session_id, branch_id)
    return 1, 0


class MemoryV2Repository:
    def __init__(self, db: TavernDB):
        self.db = db
        self.recall_turns = RecallTurns(db)

    def get(self, table: str, character_id: str, row_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = _record(conn, table, character_id, row_id)
            return dict(row) if row else None

    def list_rows(self, table: str, character_id: str, *, status: str | None = None) -> list[dict]:
        column = ROW_IDS[table]
        sql = f"SELECT * FROM {table} WHERE character_id=?"
        args = [character_id]
        if status is not None:
            if table not in ("core_profile_slots", "open_promises"):
                raise ValueError("此类记录没有状态")
            sql += " AND status=?"
            args.append(status)
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql + f" ORDER BY {column}", args)]

    @staticmethod
    def save_in(conn, table, character_id, values, *, edit_existing=False, create_token=None):
        """Insert or patch one owned row. Search text and vectors follow the same transaction."""
        column = ROW_IDS[table]
        data = dict(values)
        if data.pop("character_id", character_id) != character_id:
            raise ValueError("记录不属于当前角色")
        row_id = character_id if column == "character_id" else data.pop(column, None)
        if column == "id" and row_id is None:
            row_id = uuid.uuid4().hex
        if not isinstance(row_id, str) or not row_id:
            raise ValueError("缺少记录标识")
        fields = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if data.keys() - (fields - {"updated_at", "created_at", "recall_turn", "pending_recall"}):
            raise ValueError("记忆记录字段无效")
        if create_token:
            prior = _reserve_create(conn, table, character_id, create_token, row_id, data)
            if prior is not None:
                return prior, False, set()
        validate_timeline_owner(conn, table, character_id, data)
        parent_id = row_id if table == "memory_vectors" else data.get("superseded_by")
        if parent_id and not _record(conn, "memory_items", character_id, parent_id):
            raise ValueError("引用的记忆不属于当前角色")
        existing = _record(conn, table, character_id, row_id)
        if edit_existing and existing is None:
            raise KeyError(row_id)
        if edit_existing and table == "memory_items" and existing["source_type"] == "seed":
            raise ValueError("出厂记忆只读")
        if table == "memory_items" and "text_full" in data and (not existing or (
                edit_existing and data["text_full"] != existing["text_full"])):
            data.setdefault("embed_text", data["text_full"])
        changes = {k for k, v in data.items() if existing is None or existing[k] != v}
        if table == "memory_items" and edit_existing and changes & {"text_full", "subject_scope"}:
            # The old citations support the original assertion, not a human replacement.
            data.update(evidence_refs_json="[]", evidence_count=1, source_date="", text_fuzzy="")
            if "text_full" in changes:
                data.setdefault("event_date", None)
                data.setdefault("event_year", None)
        if table == "memory_vectors" and existing and not changes:
            validate_vector(existing)
            return dict(existing), True, set()
        data["updated_at"] = utc_now_iso()
        if existing:
            columns = ", ".join(f"{name}=?" for name in data)
            conn.execute(f"UPDATE {table} SET {columns} WHERE character_id=? AND {column}=?",
                         (*data.values(), character_id, row_id))
        else:
            data.update({column: row_id, "character_id": character_id})
            if "created_at" in fields:
                data["created_at"] = data["updated_at"]
            conn.execute(f"INSERT INTO {table} ({','.join(data)}) VALUES ({','.join('?' for _ in data)})",
                         tuple(data.values()))
        row = _record(conn, table, character_id, row_id)
        if table == "memory_items":
            if not existing or any(existing[k] != row[k] for k in ("embed_text", "text_full", "cue_tags_json")):
                index_memory_item(conn, row)
            if existing and existing["embed_text"] != row["embed_text"]:
                conn.execute("DELETE FROM memory_vectors WHERE memory_id=?", (row_id,))
        elif table == "memory_vectors":
            validate_vector(row)
        elif table == "core_profile_slots" and row["status"] == "active" and (
                row["user_locked"] or row["slot_type"] == "taboo"):
            validate_protected_profile(conn, character_id)
        saved = dict(row)
        return saved, existing is not None, changes

    def save(self, table: str, character_id: str, values: dict, *, edit_existing=False, create_token=None,
             manual=False) -> dict:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if manual and edit_existing:
                from backend.storage.repositories.memory_library import control
                from backend.memory.memory_guard import remember_guard
                kind="live" if table=="memory_items" else "slot"
                rid=values["id"]
                if control(conn,character_id,kind,rid):
                    raise ValueError("此记录已在记忆页管理，请刷新并使用新版编辑器")
                prior=_record(conn,table,character_id,rid)
                if prior and values.get("text_full" if kind=="live" else "content"):
                    remember_guard(conn,character_id,kind,dict(prior))
                    values=dict(values)
                    if kind=="live" and prior["text_full"]!=values["text_full"]:
                        values.setdefault("topic_cluster","general")
                        values.setdefault("cue_tags_json","[]")
                        values.setdefault("user_locked",1)
                    elif kind=="slot" and prior["content"]!=values["content"]:
                        values.update(evidence_refs_json="[]",evidence_dates_json="[]",evidence_count=1)
                        values.setdefault("user_locked",1)
            saved, existing, changes = self.save_in(conn, table, character_id, values,
                                                    edit_existing=edit_existing, create_token=create_token)
            row_id = saved[ROW_IDS[table]]
            if manual and changes:
                from backend.storage.repositories.library_schema import note_action
                kind="live" if table=="memory_items" else "slot"
                note_action(conn,character_id,kind,row_id,"edit" if edit_existing else "create")
                bump_library(conn,character_id)
        if manual and changes:
            self.db.maintenance.invalidate_memory(character_id)
        # Locking an impression protects its full wording. Other lock changes need no index update.
        if table == "memory_items" and (not existing or changes - {"evidence_count", "user_locked"}
                                        or ("user_locked" in changes and saved["text_fuzzy"])):
            self.db.maintenance.invalidate_retrieval(character_id, rows=(row_id,))
        elif table == "memory_vectors" and changes:
            self.db.maintenance.invalidate_retrieval(character_id, rows=(row_id,))
        return saved

    def delete(self, table: str, character_id: str, row_id: str, *, live_only=False) -> bool:
        column = ROW_IDS[table]
        with self.db.connect() as conn:
            if table in ("memory_items","open_promises","core_profile_slots"):
                conn.execute("BEGIN IMMEDIATE")
                deleted = delete_owned(conn, character_id, table, row_id, live_only=live_only)
                if deleted:
                    bump_library(conn, character_id)
            else:
                deleted = conn.execute(f"DELETE FROM {table} WHERE character_id=? AND {column}=?",
                                       (character_id, row_id)).rowcount
        if deleted and table in ("memory_items","open_promises","core_profile_slots"):
            self.db.maintenance.invalidate_memory(character_id)
        elif deleted and table == "memory_vectors":
            self.db.maintenance.invalidate_retrieval(character_id, rows=(row_id,))
        return bool(deleted)

    def primary_scope(self, character_id):
        with self.db.connect() as conn:
            row = conn.execute("SELECT id,active_branch_id FROM sessions WHERE character_id=? "
                               "AND is_primary_companion=1 AND is_test_session=0", (character_id,)).fetchone()
            return (row[0], row[1]) if row else ("", "")

    def reminder_rows(self, character_id, *, status=None):
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            primary = conn.execute("SELECT id,active_branch_id FROM sessions WHERE character_id=? "
                                   "AND is_primary_companion=1 AND is_test_session=0", (character_id,)).fetchone()
            rows = conn.execute(f"""
                SELECT open_promises.*, {PRIMARY_PROMISE_SCOPE} AS on_primary
                FROM open_promises WHERE character_id=:character AND (:status IS NULL OR status=:status)
                ORDER BY julianday(trigger_at), id
            """, {"character": character_id, "status": status,
                  "session": primary[0] if primary else "", "branch": primary[1] if primary else ""})
            return [dict(r) for r in rows]

    def create_primary_promise(self, character_id, values, *, create_token=None):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            primary = conn.execute("SELECT id FROM sessions WHERE character_id=? AND is_primary_companion=1 "
                                   "AND is_test_session=0", (character_id,)).fetchone()
            if primary is None:
                raise ValueError("请先选择主陪伴会话")
            row_id = uuid.uuid4().hex
            if create_token:
                prior = _reserve_create(conn, "open_promises", character_id, create_token, row_id,
                                        {**values, "session_id": primary[0]})
                if prior is not None:
                    return prior
            stamp = utc_now_iso()
            row = conn.execute("""
                INSERT INTO open_promises(id,character_id,session_id,content,promise_type,trigger_at,expires_at,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?) RETURNING *
            """, (row_id, character_id, primary[0], values["content"], values["promise_type"],
                  values["trigger_at"], values["expires_at"], stamp, stamp)).fetchone()
            from backend.storage.repositories.library_schema import note_action
            note_action(conn,character_id,"promise",row_id,"create")
            bump_library(conn,character_id)
        self.db.maintenance.invalidate_memory(character_id)
        return dict(row)

    def retrieval_rows(self, character_id: str, model: str, ids=None) -> list[dict]:
        """Read the current character, matching vectors and previously segmented FTS text in one snapshot."""
        subset = " IN (SELECT value FROM json_each(?))"
        args = (json.dumps(sorted(ids)),) if ids is not None else ()
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            segments = {r["memory_id"]: (r["segmented_text"], r["segmented_cues"]) for r in conn.execute(
                "SELECT memory_id,segmented_text,segmented_cues FROM memory_items_fts WHERE character_id=?"
                + (" AND memory_id" + subset if args else ""), (character_id, *args))}
            rows = []
            for r in conn.execute("""
                    SELECT m.*, v.embedding_blob, COALESCE(mc.historical,0) AS historical
                    FROM memory_items m LEFT JOIN memory_vectors v
                    ON v.memory_id=m.id AND v.character_id=m.character_id AND v.embedding_model=?
                    LEFT JOIN memory_control mc ON mc.character_id=m.character_id AND mc.kind='live'
                         AND mc.record_id=m.id
                    WHERE m.character_id=? AND COALESCE(mc.disabled,0)=0 AND COALESCE(mc.historical,0)<>2
                    """ + (" AND m.id" + subset if args else "") + " ORDER BY m.id", (model, character_id, *args)):
                row = dict(r)
                row["segmented_text"], row["segmented_cues"] = segments.get(row["id"], ("", ""))
                rows.append(row)
            return rows

    def save_prepared_vectors(self, character_id, model, prepared, revision) -> None:
        """Fill missing vectors only while their owner, epoch and source text still match."""
        with self.db.maintenance.connection():
            if self.db.maintenance.memory_revision(character_id) != revision:
                return
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                changed = []
                for rid, text, blob in prepared:
                    validate_vector({"embedding_blob": blob, "embedding_dim": 512})
                    cursor = conn.execute("""
                        INSERT INTO memory_vectors(memory_id,character_id,embedding_blob,embedding_dim,embedding_model,updated_at)
                        SELECT id,character_id,?,512,?,? FROM memory_items
                        WHERE id=? AND character_id=? AND embed_text=? AND source_type='live'
                        ON CONFLICT(memory_id) DO UPDATE SET embedding_blob=excluded.embedding_blob,
                           embedding_dim=512,embedding_model=excluded.embedding_model,updated_at=excluded.updated_at
                        WHERE memory_vectors.embedding_model<>excluded.embedding_model
                           OR memory_vectors.embedding_dim<>512 OR length(memory_vectors.embedding_blob)<>2048
                        """, (blob, model, utc_now_iso(), rid, character_id, text))
                    if cursor.rowcount:
                        changed.append(rid)
            if changed:
                self.db.maintenance.invalidate_retrieval(character_id, rows=changed)

    def recall_usage(self, character_id: str) -> dict:
        with self.db.connect() as conn:
            return {r["id"]: dict(r) for r in conn.execute("""
                SELECT id,last_recalled_at,recall_count,stability_days,cooldown_until_turn FROM memory_items
                WHERE character_id=? AND (recall_count>0 OR cooldown_until_turn>0 OR last_recalled_at<>'')
                """, (character_id,))}

    def record_recalls(self, character_id, rows, turn, stamp, revision, session_id, branch_id, historical,
                       *, request=None, is_current=None):
        """Commit the items actually injected. Pack text stays read-only; a per-character row tracks seed use."""
        from backend.storage.repositories.library_schema import library_revision

        with self.db.maintenance.connection():
            if self.db.maintenance.memory_revision(character_id) != revision[:2]:
                return
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if len(revision) > 4 and library_revision(conn, character_id) != revision[4]:
                    return
                if request is not None:
                    if (self.db.maintenance.memory_revision(character_id) != request.revision
                            or not is_current() or not request.claim(conn, stamp)):
                        return
                elif session_id and not conn.execute(
                    "SELECT 1 FROM sessions WHERE id=? AND character_id=? AND active_branch_id=? "
                    "AND is_test_session=0 AND is_primary_companion=1", (session_id, character_id, branch_id)
                ).fetchone():
                    return
                for row in rows:
                    rid = row["storage_id"]
                    if row["source_type"] == "seed":
                        # The seed usage shadow must never persist a private override in the pack's row or FTS.
                        if "_original_seed" in row:
                            row = dict(row["_original_seed"], storage_id=rid)
                        inserted = conn.execute("""
                            INSERT INTO memory_items(id,character_id,source_type,subject_scope,category,durability,text_full,
                                text_fuzzy,embed_text,topic_cluster,cue_tags_json,event_year,event_date,source_date,
                                stability_days,importance,confidence,evidence_count,evidence_refs_json,user_locked,
                                recall_count,cooldown_until_turn,last_recalled_at,created_at,updated_at)
                            VALUES(:storage_id,:character_id,'seed',:subject_scope,:category,:durability,:text_full,
                                :text_fuzzy,:embed_text,:topic_cluster,:cue_tags_json,:event_year,:event_date,:source_date,
                                :stability_days,:importance,:confidence,:evidence_count,:evidence_refs_json,:user_locked,
                                :recall_count,:cooldown_until_turn,:last_recalled_at,:created_at,:updated_at)
                            ON CONFLICT(id) DO NOTHING
                            """, {**row, "created_at": row["created_at"] or stamp, "updated_at": stamp}).rowcount
                        if inserted:
                            conn.execute("INSERT INTO memory_items_fts(memory_id,character_id,segmented_text,segmented_cues) "
                                         "VALUES(?,?,?,?)", (rid, character_id, row["segmented_text"], row["segmented_cues"]))
                    cooldown = {"core_fact": 4, "milestone": 4, "inside_joke": 8}.get(row["category"], 12)
                    # A use changes ranking, not editorial order or the library's paging cursor.
                    conn.execute("""
                        UPDATE memory_items SET recall_count=recall_count+1,last_recalled_at=?,
                            stability_days=min(3650.0,stability_days*1.35),cooldown_until_turn=?
                        WHERE id=? AND character_id=? AND source_type=? AND cooldown_until_turn<=?
                        AND (source_type='seed' OR (embed_text=? AND text_full=? AND created_at=?))
                        AND confidence='confirmed' AND is_archived_dormant=0 AND (superseded_by IS NULL OR ?)
                        AND (category<>'inside_joke' OR last_recalled_at='' OR julianday(?)-julianday(last_recalled_at)>=1)
                        """, (stamp, turn+cooldown, rid, character_id, row["source_type"], turn,
                              row["embed_text"], row["text_full"], row["created_at"], historical, stamp))
            if rows:
                self.db.maintenance.invalidate_retrieval(character_id, usage_only=True)

    def migrate_legacy(self, character_id: str, mode: str) -> int:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if mode == "fresh_start":
                clear_character_memory(conn, character_id)
                scope = conn.execute("SELECT id,active_branch_id FROM sessions WHERE character_id=? "
                                     "AND is_primary_companion=1 AND is_test_session=0", (character_id,)).fetchone()
                session, branch = tuple(scope) if scope else ("", "")
                stamp = utc_now_iso()
                conn.execute("INSERT INTO rolling_context_state(character_id,primary_session_id,primary_branch_id,"
                             "fresh_started_at,updated_at) VALUES(?,?,?,?,?)", (character_id,session,branch,stamp,stamp))
                _apply_fresh_start_boundary(conn, character_id, session, branch)
                count = 0
            elif mode == "import_impressions":
                count = conn.execute("""
                    INSERT INTO core_profile_slots(id,character_id,slot_type,content,status,created_at,updated_at)
                    SELECT 'legacy_' || id, character_id, 'hard_fact', summary_text, 'active', created_at, updated_at
                    FROM global_impressions WHERE character_id=? ON CONFLICT(id) DO NOTHING
                """, (character_id,)).rowcount
            else:
                raise ValueError("未知的迁移方式")
        if mode == "fresh_start" or count:
            self.db.maintenance.invalidate_memory(character_id)
        return count

    def read_prompt_snapshot(self, character_id: str, session_id: str, branch_id: str,
                             known_cursor: int | None, now_iso: str, known_library: int | None = None):
        """Read the committed cursor and its bridge inputs from the same WAL snapshot."""
        from backend.storage.repositories.library_schema import library_revision
        from backend.storage.repositories.sleep_repo import active_slots, disabled_context_fields

        with self.db.connect() as conn:
            conn.execute("BEGIN")
            state = conn.execute("SELECT * FROM rolling_context_state WHERE character_id=? "
                                 "AND primary_session_id IN ('',?) AND primary_branch_id IN ('',?)",
                                 (character_id, session_id, branch_id)).fetchone()
            state = dict(state) if state else {}
            cursor = state.get("last_settled_seq", -1)
            version = library_revision(conn, character_id)
            if cursor == known_cursor and (known_library is None or version == known_library):
                return cursor, None
            state["_library_version"] = version
            for field in disabled_context_fields(conn, character_id):
                state[field] = ""
            slots = active_slots(conn, character_id)
            promises = [dict(r) for r in conn.execute(f"""
                SELECT content, status, expires_at, promise_type, trigger_at FROM open_promises
                WHERE character_id=:character AND {PRIMARY_PROMISE_SCOPE} AND status IN ('pending','notified')
                AND (expires_at='' OR julianday(expires_at)>julianday(:now)) AND trim(content)<>''
                ORDER BY julianday(trigger_at), id LIMIT 3
            """, dict(character=character_id, session=session_id, branch=branch_id, now=now_iso))]
            return cursor, (state, slots, promises)

    def resolve_primary(self, character_id: str) -> str | None:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return resolve_primary_in(conn, character_id)

    def switch_primary(self, character_id: str, session_id: str) -> None:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT active_branch_id, is_primary_companion FROM sessions "
                               "WHERE character_id=? AND id=? AND library_state!='trash'", (character_id, session_id)).fetchone()
            if not row:
                raise ValueError("会话不属于当前角色")
            if row["is_primary_companion"]:
                return
            previous = conn.execute("SELECT id FROM sessions WHERE character_id=? AND is_primary_companion=1",
                                    (character_id,)).fetchone()
            now = utc_now_iso()
            if previous:
                detach_primary_recall(conn, previous["id"], now)
            conn.execute("UPDATE sessions SET is_primary_companion=0, is_test_session=1, library_state='archived' "
                         "WHERE character_id=? AND is_primary_companion=1", (character_id,))
            conn.execute("UPDATE sessions SET is_test_session=0, is_primary_companion=1, library_state='active' WHERE id=?", (session_id,))
            bind_companion_timeline(conn, character_id, session_id, row["active_branch_id"])
        self.db.maintenance.invalidate_memory(character_id)
