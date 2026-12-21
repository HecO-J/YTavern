"""Keep upload ownership after a message, branch, or entire session is deleted."""
from contextlib import ExitStack
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3

STORED_NAME = re.compile(r"att_[a-zA-Z0-9]+_[\w.-]+")
_UPLOAD_KEY = secrets.token_bytes(32)


def attachment_names(raw: str) -> set[str]:
    items = json.loads(raw or "[]")
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise ValueError("消息附件格式无效")
    names = set()
    for item in items:
        name = item.get("stored_name")
        if isinstance(name, str) and STORED_NAME.fullmatch(name):
            names.add(name)
        url = item.get("url")
        if isinstance(url, str) and url.startswith("/api/uploads/"):
            name = url.removeprefix("/api/uploads/")
            if STORED_NAME.fullmatch(name):
                names.add(name)
    return names


def referenced_uploads(conn: sqlite3.Connection):
    for character, raw in conn.execute(
        """SELECT DISTINCT s.character_id, w.attachments_json FROM swipes AS w
           JOIN messages AS m ON m.id = w.message_id JOIN sessions AS s ON s.id = m.session_id
           WHERE w.attachments_json <> '[]'"""
    ):
        try:
            names = attachment_names(raw)
        except (ValueError, TypeError):
            continue
        for name in names:
            yield name, character


def init_upload_owners(conn: sqlite3.Connection):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_owners'").fetchone():
        return
    conn.execute("""CREATE TABLE upload_owners (
        stored_name TEXT NOT NULL, character_id TEXT NOT NULL,
        PRIMARY KEY (stored_name, character_id))""")
    conn.execute("CREATE INDEX idx_upload_owners_character ON upload_owners(character_id)")
    conn.executemany("INSERT OR IGNORE INTO upload_owners VALUES (?, ?)", referenced_uploads(conn))


def owns_upload(conn: sqlite3.Connection, name: str, character: str, *, legacy: bool = False) -> bool:
    if not STORED_NAME.fullmatch(name):
        return False
    rows = conn.execute("SELECT character_id FROM upload_owners WHERE stored_name = ?", (name,))
    return any(owner == character or (legacy and not owner) for owner, in rows)


def upload_receipt(name: str, owner: str, device: str | None = None) -> str:
    """Legacy clients can forward the original response during this server run.

    A URL copied out of history is insufficient. Neither the process key nor
    the receipt is persisted in a message, prompt or exported conversation.
    """
    binding = json.dumps([name, owner, device], separators=(",", ":")).encode()
    return hmac.digest(_UPLOAD_KEY, binding, "sha256").hex()


def check_uploads(conn: sqlite3.Connection, items: list, character: str, *, legacy: bool = False,
                  device: str | None = None, bind: bool = False) -> list[dict]:
    checked = []
    for item in items:
        item = item.copy()
        proof = item.pop("upload_receipt", None)
        item.pop("draft_token", None)
        name = item.get("stored_name")
        if name and not owns_upload(conn, name, character, legacy=legacy):
            owners = conn.execute("SELECT character_id FROM upload_owners WHERE stored_name=?", (name,))
            if not (isinstance(proof, str) and re.fullmatch(r"[0-9a-f]{64}", proof) and any(
                    hmac.compare_digest(proof, upload_receipt(name, owner, device)) for owner, in owners)):
                raise ValueError("当前角色无法使用这个附件，请移除后重新上传。")
            if bind:
                conn.execute("INSERT OR IGNORE INTO upload_owners VALUES (?, ?)", (name, character))
        if bind and name and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_drafts'").fetchone():
            # Once submitted a file must never be discarded as a draft, even after message deletion.
            conn.execute("DELETE FROM upload_drafts WHERE stored_name=?", (name,))
        checked.append(item)
    return checked


def save_upload(db, path: Path, character: str, raw: bytes, *, draft_token="", device=None):
    if not STORED_NAME.fullmatch(path.name) or path.resolve() != path.absolute():
        raise ValueError("上传目录或文件名无效")
    path.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as rollback:
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            with path.open("xb") as output:
                rollback.callback(path.unlink, missing_ok=True)
                output.write(raw)
            conn.execute("INSERT INTO upload_owners VALUES (?, ?)", (path.name, character))
            if draft_token:
                conn.execute("""CREATE TABLE IF NOT EXISTS upload_drafts (
                    stored_name TEXT PRIMARY KEY, character_id TEXT NOT NULL, device TEXT NOT NULL, token TEXT NOT NULL,
                    FOREIGN KEY(stored_name, character_id) REFERENCES upload_owners(stored_name, character_id)
                    ON DELETE CASCADE)""")
                conn.execute("INSERT INTO upload_drafts VALUES (?,?,?,?)",
                             (path.name, character, device or "", draft_token))
        rollback.pop_all()


def discard_draft_upload(db, folder: Path, name: str, character: str, token: str, device=None) -> bool:
    """Only explicit, unshared drafts can be discarded. Legacy and sent files are retained."""
    if not STORED_NAME.fullmatch(name) or ".." in name:
        return False
    path = folder / name
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_drafts'").fetchone():
            return False
        proof = conn.execute("SELECT token FROM upload_drafts WHERE stored_name=? AND character_id=? AND device=?",
                             (name, character, device or "")).fetchone()
        if not proof or not hmac.compare_digest(token, proof[0]):
            return False
        if conn.execute("SELECT 1 FROM upload_owners WHERE stored_name=? AND character_id<>?",
                        (name, character)).fetchone():
            return False
        if any(other == name for other, _ in referenced_uploads(conn)):
            return False
        if path.resolve() != path.absolute() or not path.is_file() or path.stat().st_nlink != 1:
            return False
        conn.execute("DELETE FROM upload_owners WHERE stored_name=? AND character_id=?", (name, character))
        path.unlink()
        return True


def release_character_uploads(conn: sqlite3.Connection, character: str) -> set[str]:
    """After session deletion, hand shared files to their surviving users and release the rest."""
    owned = {row[0] for row in conn.execute("SELECT stored_name FROM upload_owners WHERE character_id=?", (character,))}
    if not owned:
        return set()
    conn.executemany("INSERT OR IGNORE INTO upload_owners VALUES (?, ?)",
                     ((name, other) for name, other in referenced_uploads(conn) if name in owned))
    conn.execute("DELETE FROM upload_owners WHERE character_id = ?", (character,))
    return {name for name in owned if not conn.execute(
        "SELECT 1 FROM upload_owners WHERE stored_name = ?", (name,)).fetchone()}
