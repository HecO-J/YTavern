# -*- coding: utf-8 -*-
"""会话导出模块：支持 SillyTavern 兼容 .jsonl、Markdown 脚本，以及分句合成语音无损拼接 .wav + 对齐字幕 .srt。"""
from __future__ import annotations

from contextlib import contextmanager
from itertools import groupby
import json
from threading import Event
from typing import Any, Dict, Optional

from backend.core.paths import EXPORTS_DIR, USER_DATA_DIR
from backend.storage.audio_export import render_audio
from backend.storage.db import TavernDB
from backend.storage.history import VISIBLE_SWIPE_ID
from backend.storage.repositories.session_repo import BranchNotFound


def _session(conn, session_id, branch_id):
    # Validate the target in the same snapshot as the export. An empty branch is valid.
    row = conn.execute(
        "SELECT s.* FROM sessions s JOIN branches b ON b.session_id=s.id "
        "WHERE s.id=? AND b.id=? AND s.library_state!='trash'", (session_id, branch_id),
    ).fetchone()
    if not row:
        raise BranchNotFound("会话或分支不存在")
    return row


def _messages(conn, session_id, branch_id):
    rows = conn.execute("""
        SELECT m.id, m.role, m.active_swipe_index, m.created_at,
               s.swipe_index, s.thought_text, s.display_text, s.raw_content
        FROM messages m LEFT JOIN swipes s ON s.message_id=m.id AND s.reply_status!='regenerating'
        WHERE m.session_id=? AND m.branch_id=? AND NOT m.is_hidden
        ORDER BY m.seq, m.rowid, s.swipe_index
    """, (session_id, branch_id))
    for _, versions in groupby(rows, key=lambda row: row["id"]):
        # Keep only the current message's versions, including sparse old swipe indexes.
        swipes = list(versions)
        m = swipes[0]
        if m["swipe_index"] is None:
            swipes.clear()
        active = next((s for s in swipes if s["swipe_index"] == m["active_swipe_index"]),
                      swipes[0] if swipes else None)
        yield m, active, swipes


@contextmanager
def _text_history(db, session_id, branch_id):
    from backend.core.character_pack import list_character_packs, pack_persona, resolve_active_character_pack

    with db.connect() as conn:
        conn.execute("BEGIN")
        sess = _session(conn, session_id, branch_id)
        persona = conn.execute("SELECT * FROM personas WHERE id=?", (sess["persona_id"],)).fetchone()
        pack = resolve_active_character_pack({"active_character_id": sess["character_id"]})
        legacy = {p.legacy_default_user_name for p in list_character_packs() if p.legacy_data_fallback}
        rendered = pack_persona(dict(persona) if persona else {"id": "default_user"}, pack, legacy)
        yield (sess, rendered.get("name") or pack.default_user_name, pack.display_name or pack.id,
               _messages(conn, session_id, branch_id))


def _visible(s):
    return str(s["display_text"] or s["raw_content"] or "") if s else ""


def export_session_jsonl(db: TavernDB, session_id: str, branch_id: str) -> str:
    """导出兼容 SillyTavern 导入的 JSONL 对话记录。"""
    with _text_history(db, session_id, branch_id) as (sess, user, character, messages):
        lines = [json.dumps({
            "user_name": user, "character_name": character, "create_date": sess["created_at"],
            "chat_metadata": {"ytavern_session_id": session_id, "branch_id": branch_id, "title": sess["title"]},
        }, ensure_ascii=False)]
        for m, active, swipes in messages:
            is_user = m["role"] == "user"
            lines.append(json.dumps({
                "name": user if is_user else character,
                "is_user": is_user, "is_system": m["role"] == "system",
                "send_date": m["created_at"], "mes": _visible(active),
                "swipes": [_visible(s) for s in swipes],
                "swipe_id": swipes.index(active) if active is not None else 0,
                "extra": {
                    "thought": str(active["thought_text"] or "") if active else "",
                    "raw_content": str(active["raw_content"] or "") if active else "",
                },
            }, ensure_ascii=False))
    lines.append("")
    return "\n".join(lines)


def export_session_markdown(db: TavernDB, session_id: str, branch_id: str, include_thoughts: bool = True) -> str:
    """导出带可选内心想法折叠块的 Markdown 对话脚本。"""
    with _text_history(db, session_id, branch_id) as (sess, user, character, messages):
        out = [f"# {sess['title']}", f"> 导出时间：{sess['updated_at']} | 分支：{branch_id}", ""]
        for m, active, _ in messages:
            if not active:
                continue
            out.append(f"### {user if m['role'] == 'user' else character}")
            thought = str(active["thought_text"] or "").strip()
            if include_thoughts and thought and m["role"] != "user":
                out.extend((f"> 💭 *{thought.replace(chr(10), ' ')}*", ""))
            out.extend((_visible(active).strip(), ""))
    return "\n".join(out)


def export_audio_and_srt(
    db: TavernDB,
    session_id: str,
    branch_id: str,
    message_id: Optional[str] = None,
    file_prefix: Optional[str] = None,
    *,
    cancel: Event | None = None,
) -> Dict[str, Any]:
    """取当前版本中最新的语音片段。拼接音频前释放数据库的读事务。"""
    with db.connect() as conn:
        conn.execute("BEGIN")
        sess = _session(conn, session_id, branch_id)
        query = f"""
            SELECT a.display_text, a.tts_text, a.audio_rel_path, a.pause_after_ms
            FROM messages m JOIN swipes s ON s.id={VISIBLE_SWIPE_ID}
            JOIN speech_segments a ON a.swipe_id=s.id
            WHERE m.session_id=? AND m.branch_id=? AND NOT m.is_hidden
              AND a.revision=(SELECT MAX(revision) FROM speech_segments
                              WHERE swipe_id=s.id AND seg_idx=a.seg_idx)
        """
        params = [session_id, branch_id]
        if message_id:
            query += " AND m.id=?"
            params.append(message_id)
        segments = conn.execute(query + " ORDER BY m.seq, m.rowid, a.seg_idx", params).fetchall()
    return render_audio(segments, USER_DATA_DIR, EXPORTS_DIR, file_prefix or sess["title"],
                        session_id, branch_id, message_id, cancel=cancel)
