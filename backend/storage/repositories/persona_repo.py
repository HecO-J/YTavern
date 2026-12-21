# -*- coding: utf-8 -*-
"""用户人设 Personas 仓储。"""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from backend.storage.db import TavernDB, utc_now_iso


class PersonaRepository:
    def __init__(self, db: TavernDB) -> None:
        self.db = db

    def list_personas(self) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM personas ORDER BY created_at ASC").fetchall()
            return [dict(r) for r in rows]

    def get_persona(self, persona_id: str) -> Optional[Dict[str, Any]]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM personas WHERE id = ?", (persona_id,)).fetchone()
            return dict(row) if row else None

    def create_persona(
        self,
        *,
        name: str,
        description: str = "",
        avatar_url: str = "",
        injection_mode: str = "in_prompt",
        injection_depth: int = 2,
    ) -> Dict[str, Any]:
        pid = f"persona_{uuid.uuid4().hex[:8]}"
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO personas (id, name, description, avatar_url, injection_mode, injection_depth, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (pid, name, description, avatar_url, injection_mode, injection_depth, now, now),
            )
            row = conn.execute("SELECT * FROM personas WHERE id = ?", (pid,)).fetchone()
            return dict(row)

    def update_persona(self, persona_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {"name", "description", "avatar_url", "injection_mode", "injection_depth"}
        clean = {k: v for k, v in updates.items() if k in allowed and v is not None}
        if not clean:
            return self.get_persona(persona_id)
        clean["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in clean.keys())
        vals = list(clean.values()) + [persona_id]
        with self.db.connect() as conn:
            cur = conn.execute(f"UPDATE personas SET {cols} WHERE id = ?", vals)
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM personas WHERE id = ?", (persona_id,)).fetchone()
            return dict(row) if row else None

    def delete_persona(self, persona_id: str) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET persona_id = 'default_user' WHERE persona_id = ?", (persona_id,))
            conn.execute("DELETE FROM personas WHERE id = ?", (persona_id,))
