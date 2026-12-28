"""Portable plugin bundles. Stage every file and commit character rows in one transaction."""
import base64
from datetime import datetime, timezone
from contextlib import ExitStack, contextmanager
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import zipfile

from backend.core.character_pack import list_character_packs, read_character_pack
from backend.core.config_defaults import DEFAULT_CONFIG
from backend.core.config_manager import (CHARACTER_PALETTE_KEYS, CHARACTER_THEME_KEYS, _CONFIG_LOCK, _normalize_theme_section,
                                         load_user_config, mutate_user_config)
from backend.core.paths import APP_ROOT
from backend.core.security import contains_private_settings
from backend.plugins.manifest import load_plugin_manifest, safe_path, validate_plugin_id
from backend.plugins.paths import RESERVED_CHARACTERS
from backend.plugins.registry import PluginRegistry, atomic_bytes
from backend.storage.db import legacy_capsule_origin
from backend.storage.repositories.library_edits import normalize_promise_times
from backend.storage.repositories.memory_v2_repo import (
    ROW_IDS, clear_character_memory, index_memory_item, resolve_primary_in,
    validate_protected_profile, validate_timeline_owner, validate_vector,
)
from backend.storage.repositories.session_repo import recover_active_branches
from backend.storage.upload_owners import attachment_names, release_character_uploads

MAX_BYTES = 200 * 1024**2
MAX_FILES = 1000
STATE_KEYS = {*CHARACTER_PALETTE_KEYS, *CHARACTER_THEME_KEYS, "active_theme_id", "quick_replies",
              "active_preset_id", "bgm_last_track_id", "bgm_enabled"}


def _valid_character_setting(key, value):
    if key == "quick_replies":
        return isinstance(value, list)
    if key == "bgm_enabled":
        return isinstance(value, bool)
    kind = type(DEFAULT_CONFIG["theme_settings"].get(key, ""))
    if kind not in (float, int, dict):
        return type(value) is kind
    if type(value) not in ((dict,) if kind is dict else (float, int)):
        return False
    try:
        theme = {key: value}
        _normalize_theme_section(theme)
        return theme.get(key) == value
    except (TypeError, ValueError, OverflowError):
        return False


SESSION_IDS = "SELECT id FROM sessions WHERE character_id=?"
MESSAGE_IDS = f"SELECT id FROM messages WHERE session_id IN ({SESSION_IDS})"
SWIPE_IDS = f"SELECT id FROM swipes WHERE message_id IN ({MESSAGE_IDS})"
SESSION_SCOPE = f"session_id IN ({SESSION_IDS})"
SCOPES = {"sessions": "character_id=?", "branches": SESSION_SCOPE, "messages": SESSION_SCOPE,
          "swipes": f"message_id IN ({MESSAGE_IDS})", "speech_segments": f"swipe_id IN ({SWIPE_IDS})",
          "memory_capsules": SESSION_SCOPE, "global_impressions": "character_id=?", "song_performances": "character_id=?",
          **{table: "character_id=?" for table in ROW_IDS}}
# Only an explicit private backup may include these decisions. Never copy
# management history, suggestions, receipts, trace rows or local revision counters.
LIBRARY_FIELDS = {
    "memory_control": ("character_id", "kind", "record_id", "disabled", "historical", "favorite",
                       "manual", "override_text", "original_hash", "updated_at"),
    "memory_guards": ("character_id", "kind", "record_id", "fact_key", "source_key", "topic_key", "updated_at"),
}
PERSONA_SETTINGS = ("name", "description", "avatar_url", "injection_mode", "injection_depth")
PERSONA_COLUMNS = ("id", *PERSONA_SETTINGS, "created_at", "updated_at")
PRIVATE_NAMES = {"secrets.local.json", ".env", "config.json.bak", "plugins_registry.json", "tavern.db"}
SECRET = re.compile(rb"(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{35})")
AUDIO_PATH = re.compile(r"audio_cache/[\w.-]+\.wav")


def document(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


def private_path(name):
    return any(p.casefold() in PRIVATE_NAMES or p.casefold().startswith(".env.") for p in name.split("/"))


def secret_values(root):
    path = safe_path(root, "secrets.local.json")
    if not path.exists():
        return set()
    def values(value):
        if isinstance(value, dict):
            for item in value.values():
                yield from values(item)
        elif isinstance(value, list):
            for item in value:
                yield from values(item)
        elif isinstance(value, str) and len(value) >= 6:
            yield value.encode("utf-8")
    return set(values(json.loads(path.read_text(encoding="utf-8-sig"))))


def character_id_for(root, doc, builtin_ids, user_data):
    if not doc.pack_extension:
        return ""
    ext = doc.pack_extension
    pack = read_character_pack(safe_path(root, ext["character_pack"]), "plugin", APP_ROOT, user_data,
                               plugin_id=doc.id, extends_pack_id=ext["extends_pack_id"])
    if pack.id.casefold() in {p.casefold() for p in builtin_ids} | RESERVED_CHARACTERS:
        raise ValueError("角色标识与现有资料冲突")
    return pack.id


def check_character_owner(user_data, plugin_id, character, builtin_ids):
    if not character:
        return
    validate_plugin_id(character)
    if character.casefold() in {key.casefold() for key in builtin_ids} | RESERVED_CHARACTERS:
        raise ValueError("角色标识与现有资料冲突")
    for key, record in PluginRegistry(user_data).list_records().items():
        if key != plugin_id and record.character_id == character:
            raise ValueError("另一个插件已使用该角色标识")
    for path in safe_path(user_data, "plugins").glob("*/plugin.json"):
        if plugin_id.casefold() == path.parent.name.casefold():
            continue
        try:
            other = load_plugin_manifest(path.parent, builtin_pack_ids=builtin_ids)
            other_character = character_id_for(path.parent, other, builtin_ids, user_data)
        except (ValueError, TypeError, OSError, KeyError):
            continue
        if other_character == character:
            raise ValueError("另一个插件已使用该角色标识")


def ensure_owner(user_data, root, doc, builtin_ids):
    character = character_id_for(root, doc, builtin_ids, user_data)
    check_character_owner(user_data, doc.id, character, builtin_ids)
    return character


def directories(user_data, plugin_id, char_id):
    folders = {"plugin": f"plugins/{plugin_id}", "plugin_data": f"plugin_data/{plugin_id}"}
    if char_id:
        for key, location in (("overrides", "overrides"), ("custom_themes", "custom_themes"),
                              ("stage_overrides", "stage"), ("stage_outfits", "stage/outfits"),
                              ("characters", "characters")):
            folders[f"character_state/{key}"] = f"{location}/{char_id}"
    return {key: safe_path(user_data, path) for key, path in folders.items()}


def snapshot(conn, character):
    result = {}
    for table, where in SCOPES.items():
        rows = [dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE {where}", (character,))]
        if table in ("memory_capsules", "memory_vectors"):
            for row in rows:
                if row["embedding_blob"] is not None:
                    row["embedding_blob"] = base64.b64encode(row["embedding_blob"]).decode("ascii")
        result[table] = rows
    controls = {}
    for table, fields in LIBRARY_FIELDS.items():
        controls[table] = [dict(row) for row in conn.execute(
            f"SELECT {','.join(fields)} FROM {table} WHERE character_id=?", (character,))]
    if any(controls.values()):
        result.update(controls)
    from backend.storage.repositories.playback import acknowledged_text
    cutoffs = {}
    for swipe in result["swipes"]:
        raw = swipe.pop("playback_pending_json", "")
        if raw:
            cutoff = json.loads(raw)["completed"]
            cutoffs[swipe["id"]] = cutoff
            text = acknowledged_text(conn, swipe["id"], cutoff)
            swipe.update(display_text=text, raw_content=text, thought_text="")
    result["speech_segments"] = [seg for seg in result["speech_segments"]
                                 if seg["swipe_id"] not in cutoffs or seg["seg_idx"] <= cutoffs[seg["swipe_id"]]]
    normalize_branch_lineage(conn, result)
    result["personas"] = [dict(row) for row in conn.execute(
        f"SELECT {','.join(PERSONA_COLUMNS)} FROM personas WHERE id <> 'default_user' "
        "AND id IN (SELECT persona_id FROM sessions WHERE character_id = ?)", (character,))]
    available = {row["id"] for row in result["personas"]} | {"default_user"}
    for session in result["sessions"]:
        if session["persona_id"] not in available:
            session["persona_id"] = "default_user"
    return result


def normalize_branch_lineage(conn, rows):
    """Detach references left by historical deletions, preserving every surviving branch and message."""
    branches = {row["id"]: row for row in rows["branches"]}
    messages = {row["id"]: row for row in rows["messages"]}
    by_session = {}
    for branch in branches.values():
        by_session.setdefault(branch["session_id"], []).append(branch)
        for key, table, included in (("parent_branch_id", "branches", branches),
                                     ("fork_message_id", "messages", messages)):
            target = branch.get(key)
            if not target:
                continue
            linked = included.get(target)
            if linked is None:
                if conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (target,)).fetchone():
                    raise ValueError("备份的分支引用超出角色范围")
                branch[key] = None
            elif linked["session_id"] != branch["session_id"]:
                raise ValueError("备份的分支引用属于另一个会话")
        fork = messages.get(branch.get("fork_message_id"))
        if (branch.get("parent_branch_id") == branch["id"] or
                fork is not None and fork["branch_id"] != branch.get("parent_branch_id")):
            raise ValueError("备份的分叉来源无效")
    for session in rows["sessions"]:
        active_id = session.get("active_branch_id")
        active = branches.get(active_id)
        if active is not None:
            if active["session_id"] != session["id"]:
                raise ValueError("备份的活动分支属于另一个会话")
            continue
        if conn.execute("SELECT 1 FROM branches WHERE id = ?", (active_id,)).fetchone():
            raise ValueError("备份的活动分支超出角色范围")
        surviving = by_session.get(session["id"])
        if not surviving:
            raise ValueError("备份的会话缺少分支")
        preferred = min(surviving, key=lambda b: (b.get("is_checkpoint", 0), b["created_at"], b["id"]))
        session["active_branch_id"] = preferred["id"]


def media_names(data):
    names = set()
    for row in data["speech_segments"]:
        name = row.get("audio_rel_path") or ""
        if AUDIO_PATH.fullmatch(name):
            names.add(name)
    for row in data["swipes"]:
        names.update("uploads/" + name for name in attachment_names(row.get("attachments_json") or "[]"))
    return names


def _check_bundle_limits(count, size):
    if count > MAX_FILES or size > MAX_BYTES:
        raise ValueError("插件备份超过体积或文件数限制")


def export_plugin_bundle(plugin_id, *, user_data_dir, db, include_data=True):
    root = safe_path(user_data_dir, "plugins/" + validate_plugin_id(plugin_id))
    doc = load_plugin_manifest(root)
    if doc.id != plugin_id:
        raise ValueError("插件标识不一致")
    parents = [p.id for p in list_character_packs(APP_ROOT, user_data_dir, include_plugins=False)]
    character = ensure_owner(user_data_dir, root, doc, parents)
    secrets = secret_values(user_data_dir)
    version = 1
    out, hashes, size = io.BytesIO(), {}, 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        def add(name, raw):
            nonlocal size
            size += len(raw)
            _check_bundle_limits(len(hashes) + 1, size)
            if SECRET.search(raw) or any(s in raw for s in secrets):
                raise ValueError("备份内容含有凭据，请先移除")
            if name.casefold().endswith(".json") and contains_private_settings(json.loads(raw)):
                raise ValueError("备份含有模型服务商配置或凭据，请先移除")
            archive.writestr(name, raw)
            hashes[name] = hashlib.sha256(raw).hexdigest()

        def add_file(name, path):
            _check_bundle_limits(len(hashes) + 1, path.stat().st_size + size)
            add(name, path.read_bytes())

        for prefix, folder in directories(user_data_dir, plugin_id, character).items():
            if prefix != "plugin" and not include_data:
                continue
            for path in sorted(folder.rglob("*")):
                rel = path.relative_to(folder).as_posix()
                checked = safe_path(folder, rel)
                if checked.is_file() and path.name != ".card-undo.zip" and not private_path(rel) and "__pycache__" not in path.parts:
                    add_file(prefix + "/" + rel, checked)
        if include_data and character:
            with _CONFIG_LOCK, db.connect() as conn:
                conn.execute("BEGIN")
                rows = snapshot(conn, character)
                if LIBRARY_FIELDS.keys() <= rows.keys():
                    version = 2
                cfg = load_user_config(safe_path(user_data_dir, "config.json"))
                state = cfg.get("character_states", {}).get(character, {})
                add("character_state/config_state.json", document({k: v for k, v in state.items() if k in STATE_KEYS}))
                add("character_state/db_snapshot.json", document(rows))
                for name in media_names(rows):
                    path = safe_path(user_data_dir, name)
                    if path.is_file():
                        add_file("character_state/media/" + name, path)
        meta = document({"schema_version": version, "plugin_id": plugin_id, "sha256": hashes})
        _check_bundle_limits(len(hashes) + 1, size + len(meta))
        archive.writestr("bundle_meta.json", meta)
    if len(out.getbuffer()) > MAX_BYTES:
        raise ValueError("插件备份超过 200 MB")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")[:-3]
    label = f"private-{stamp}Z" if include_data else "share"
    return f"{plugin_id}.{label}.ytplugin.zip", out.getvalue()


@contextmanager
def staging(user_data):
    folder = safe_path(user_data, "tmp")
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plugin-", dir=folder) as tmp:
        yield Path(tmp)


def preserve(path, rollback):
    if path.is_file():
        rollback.callback(atomic_bytes, path, path.read_bytes())
    else:
        rollback.callback(path.unlink, missing_ok=True)


def move(source, destination, rollback):
    if destination.exists():
        raise ValueError("目标目录或记录已存在")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.replace(destination)
    rollback.callback(destination.replace, source)


def uninstall_plugin_files_and_data(plugin_id, character_id, *, user_data_dir, db, purge_data=True):
    root = safe_path(user_data_dir, "plugins/" + validate_plugin_id(plugin_id))
    parents = [p.id for p in list_character_packs(APP_ROOT, user_data_dir, include_plugins=False)]
    owner = PluginRegistry(user_data_dir).get_record(plugin_id).character_id
    if character_id and not owner:
        doc = load_plugin_manifest(root)
        if doc.id != plugin_id or character_id != ensure_owner(user_data_dir, root, doc, parents):
            raise ValueError("插件资料归属已变更")
    elif owner != character_id:
        raise ValueError("插件资料归属已变更")
    check_character_owner(user_data_dir, plugin_id, character_id, parents)
    with staging(user_data_dir) as tmp, _CONFIG_LOCK, ExitStack() as rollback:
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if purge_data and character_id:
                audio = {row[0] for row in conn.execute(
                    f"SELECT DISTINCT audio_rel_path FROM speech_segments WHERE swipe_id IN ({SWIPE_IDS})",
                    (character_id,)) if AUDIO_PATH.fullmatch(row[0])}
                conn.execute(f"DELETE FROM memory_capsules_fts WHERE {SESSION_SCOPE}", (character_id,))
                conn.execute("DELETE FROM song_performances WHERE character_id=?", (character_id,))
                conn.execute("DELETE FROM global_impressions WHERE character_id=?", (character_id,))
                clear_character_memory(conn, character_id)
                conn.execute("DELETE FROM sessions WHERE character_id=?", (character_id,))
                media = {name for name in audio if not conn.execute(
                    "SELECT 1 FROM speech_segments WHERE audio_rel_path = ?", (name,)).fetchone()}
                media.update("uploads/" + name for name in release_character_uploads(conn, character_id))
                for name in media:
                    path = safe_path(user_data_dir, name)
                    if path.is_file():
                        move(path, tmp / "media" / name, rollback)
                cfg = safe_path(user_data_dir, "config.json")
                preserve(cfg, rollback)
                mutate_user_config(lambda c: c["character_states"].pop(character_id, None), cfg)
            for name, path in directories(user_data_dir, plugin_id, character_id).items():
                if path.exists() and (name == "plugin" or purge_data):
                    move(path, tmp / name, rollback)
            registry = PluginRegistry(user_data_dir)
            preserve(registry.path, rollback)
            registry.remove_record(plugin_id)
        rollback.pop_all()
    if purge_data and character_id:
        db.maintenance.invalidate_memory(character_id)
    return {"ok": True}


def unpack(raw, tmp):
    if len(raw) > MAX_BYTES:
        raise ValueError("插件压缩包超过 200 MB")
    hashes, seen = {}, set()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        infos = archive.infolist()
        _check_bundle_limits(len(infos), sum(info.file_size for info in infos))
        for info in infos:
            name = info.filename.rstrip("/") if info.is_dir() else info.filename
            target = safe_path(tmp, name)
            key = name.casefold()
            mode = stat.S_IFMT(info.external_attr >> 16)
            if (key in seen or "\\" in name or info.orig_filename != info.filename or private_path(key)
                    or mode not in (0, stat.S_IFDIR, stat.S_IFREG) or info.external_attr & 0x400
                    or info.flag_bits & 1):
                raise ValueError("压缩包含不安全或重复的文件")
            seen.add(key)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            contents = archive.read(info)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as file:
                file.write(contents)
            hashes[name] = hashlib.sha256(contents).hexdigest()
    meta_path = tmp / "bundle_meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_bytes())
        hashes.pop("bundle_meta.json")
        version = meta.get("schema_version")
        if type(version) is not int or version not in (1, 2):
            raise ValueError("备份版本不受支持，请升级酒馆后再恢复")
        if meta.get("sha256") != hashes:
            raise ValueError("备份文件校验失败")
        if version == 2 and "character_state/db_snapshot.json" not in hashes:
            raise ValueError("个人迁移包缺少记忆管理资料")
        return meta
    return None


def restore_personas(conn, rows, character):
    used = {row.get("persona_id", "default_user") for row in rows["sessions"]} - {"default_user"}
    if "personas" not in rows:
        # Older bundles only carried IDs. A profile still installed here keeps its local edits.
        return {key: key for key in used if conn.execute("SELECT 1 FROM personas WHERE id = ?", (key,)).fetchone()}
    mappings = {}
    personas = rows["personas"]
    if not isinstance(personas, list):
        raise ValueError("备份的用户画像无效")
    for persona in personas:
        if (not isinstance(persona, dict) or persona.keys() != set(PERSONA_COLUMNS)
                or any(not isinstance(persona[k], str) for k in PERSONA_COLUMNS if k != "injection_depth")
                or type(persona["injection_depth"]) is not int):
            raise ValueError("备份的用户画像字段无效")
        original = persona["id"]
        if not original or original == "default_user" or original not in used or original in mappings:
            raise ValueError("备份的用户画像与会话不匹配")
        candidate = original
        attempt = 0
        while existing := conn.execute("SELECT * FROM personas WHERE id = ?", (candidate,)).fetchone():
            if all(existing[k] == persona[k] for k in PERSONA_SETTINGS):
                break
            # A repeated import after uninstall finds the same copy without changing a local identity.
            attempt += 1
            suffix = hashlib.sha256(document([character, original, attempt])).hexdigest()[:24]
            candidate = "persona_" + suffix
        else:
            values = {**persona, "id": candidate}
            conn.execute(f"INSERT INTO personas ({','.join(PERSONA_COLUMNS)}) "
                         f"VALUES ({','.join('?' for _ in PERSONA_COLUMNS)})",
                         [values[k] for k in PERSONA_COLUMNS])
        mappings[original] = candidate
    if used != mappings.keys():
        raise ValueError("备份缺少会话使用的用户画像")
    return mappings


def _restore_library(conn, rows, by_id, character):
    """Validate all ownership and shape constraints inside the existing import transaction."""
    from backend.storage.repositories.library_schema import bump_library
    targets = {"live": "memory_items", "slot": "core_profile_slots", "promise": "open_promises"}
    fixed = {"summary": {"recent_summary", "extracted_summary", "settled_summary"},
             "glow": {"emotional_afterglow"}}
    digest = re.compile(r"[0-9a-f]{64}")
    for table, fields in LIBRARY_FIELDS.items():
        records = rows.get(table, [])
        if not isinstance(records, list):
            raise ValueError("备份的记忆状态格式无效")
        for record in records:
            if (not isinstance(record, dict) or record.keys() != set(fields)
                    or record["character_id"] != character or not isinstance(record["kind"], str)
                    or not isinstance(record["record_id"], str) or not record["record_id"]
                    or not isinstance(record["updated_at"], str)):
                raise ValueError("备份的记忆状态字段或归属无效")
            kind, rid = record["kind"], record["record_id"]
            if kind in targets:
                owner = by_id[targets[kind]].get(rid)
                if owner is None or (kind == "live" and owner.get("source_type") != "live"):
                    raise ValueError("备份的记忆状态未关联到本角色条目")
            elif kind == "seed":
                # A removed factory item remains addressable as a conflict.
                if not re.fullmatch(r"seed_[0-9a-f]{12}", rid):
                    raise ValueError("自带记忆标识无效")
            elif rid not in fixed.get(kind, ()):
                raise ValueError("备份的记忆类型无效")
            if table == "memory_control":
                text, original = record["override_text"], record["original_hash"]
                if (any(type(record[f]) is not int or record[f] not in (0, 1) for f in ("disabled", "manual", "favorite"))
                        or type(record["historical"]) is not int or record["historical"] not in (0, 1, 2)
                        or not isinstance(text, str) or len(text) > 2000 or not isinstance(original, str)
                        or (text and not original) or (original and (kind != "seed" or not digest.fullmatch(original)))):
                    raise ValueError("备份的个人记忆版本无效")
            elif (kind not in targets or not record["fact_key"]
                  or any(not isinstance(record[f], str) or record[f] and not digest.fullmatch(record[f])
                         for f in ("fact_key", "source_key", "topic_key"))):
                raise ValueError("备份的记忆保护标记无效")
        conn.executemany(f"INSERT INTO {table} ({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
                         (tuple(row[k] for k in fields) for row in records))
    if any(rows.get(table) for table in LIBRARY_FIELDS):
        bump_library(conn, character)


def restore_rows(conn, db, rows, character):
    if not isinstance(rows, dict):
        raise ValueError("备份的数据表无效")
    tables = set(rows) - {"personas"}
    if tables == SCOPES.keys() - ROW_IDS.keys():
        rows = {**rows, **{table: [] for table in ROW_IDS}}
    elif tables != SCOPES.keys() and tables != SCOPES.keys() | LIBRARY_FIELDS.keys():
        raise ValueError("备份的数据表无效")
    by_id = {}
    for table in SCOPES:
        fields = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        by_id[table] = {}
        id_column = ROW_IDS.get(table, "id")
        if not isinstance(rows[table], list):
            raise ValueError("备份表内容无效")
        for row in rows[table]:
            if not isinstance(row, dict) or row.keys() - fields or not isinstance(row.get(id_column), str):
                raise ValueError("备份字段无效")
            if row[id_column] in by_id[table]:
                raise ValueError("备份记录重复")
            by_id[table][row[id_column]] = row
            if "character_id" in fields and row.get("character_id") != character:
                raise ValueError("备份引用了其他角色")
    normalize_branch_lineage(conn, rows)
    session_link = ("session_id", "sessions")
    branch_link = ("branch_id", "branches")
    links = {"branches": [session_link],
             "messages": [session_link, branch_link], "swipes": [("message_id", "messages")],
             "speech_segments": [("swipe_id", "swipes")], "song_performances": [session_link, branch_link],
             "memory_capsules": [session_link, branch_link],
             "memory_vectors": [("memory_id", "memory_items")]}
    for table, targets in links.items():
        for row in rows[table]:
            for field, parent in targets:
                linked = by_id[parent].get(row.get(field))
                if linked is None:
                    raise ValueError("备份含有跨角色记录")
                if parent == "branches" and linked["session_id"] != row["session_id"]:
                    raise ValueError("备份的分支归属无效")
    for row in rows["memory_items"]:
        if row.get("superseded_by") and row["superseded_by"] not in by_id["memory_items"]:
            raise ValueError("记忆演进记录不属于当前角色")
    personas = restore_personas(conn, rows, character)
    for table in SCOPES:
        for source in rows[table]:
            row = dict(source)
            if table == "swipes":
                row.pop("playback_pending_json", None)
            validate_timeline_owner(conn, table, character, row)
            if table == "sessions":
                row["persona_id"] = personas.get(row.get("persona_id"), "default_user")
            if table == "memory_capsules" and "origin" not in row:
                row["origin"] = legacy_capsule_origin(conn, row)
            if table in ("memory_capsules", "memory_vectors") and row.get("embedding_blob") is not None:
                row["embedding_blob"] = base64.b64decode(row["embedding_blob"], validate=True)
            if table == "memory_vectors":
                validate_vector(row)
            columns = ",".join(row)
            placeholders = ",".join("?" for _ in row)
            conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(row.values()))
            if table == "memory_capsules":
                db.upsert_capsule_fts(conn, row["id"], row["session_id"], row["summary_text"],
                                      json.loads(row.get("keywords_json", "[]")))
            elif table == "memory_items":
                index_memory_item(conn, conn.execute("SELECT * FROM memory_items WHERE id=?", (row["id"],)).fetchone())
    if rows["open_promises"]:
        normalize_promise_times(conn, character)
    _restore_library(conn, rows, by_id, character)
    validate_protected_profile(conn, character)
    resolve_primary_in(conn, character)
    for session in rows["sessions"]:
        if by_id["branches"][session["active_branch_id"]].get("is_checkpoint"):
            recover_active_branches(conn, session["id"])


def import_plugin_bundle(zip_bytes, *, user_data_dir, db, builtin_pack_ids):
    try:
        with staging(user_data_dir) as tmp:
            extracted = tmp / "incoming"
            meta = unpack(zip_bytes, extracted)
            root = extracted if (extracted / "plugin.json").is_file() else extracted / "plugin"
            if not (root / "plugin.json").is_file() and meta is None:
                top = list(extracted.iterdir())
                if len(top) == 1 and top[0].is_dir():
                    root = top[0]
            doc = load_plugin_manifest(root, builtin_pack_ids=builtin_pack_ids)
            if meta and (meta.get("plugin_id") != doc.id or root != extracted / "plugin"):
                raise ValueError("备份标识无效")
            character = ensure_owner(user_data_dir, root, doc, builtin_pack_ids)
            if doc.runtime and not safe_path(root, doc.runtime["entry"]).is_file():
                raise ValueError("后台入口缺失")
            if file := doc.pack_extension.get("stage_expressions_file"):
                from backend.avatar.expression_profile import load_stage_expression_profile
                load_stage_expression_profile(safe_path(root, file))
            dirs = directories(user_data_dir, doc.id, character)
            if dirs["plugin"].exists():
                raise ValueError("插件已安装")
            state = extracted / "character_state"
            if root != extracted and any(p.name not in {"plugin", root.name, "plugin_data", "character_state", "bundle_meta.json"}
                                         for p in extracted.iterdir()):
                raise ValueError("备份结构无效")
            if (state.exists() or (extracted / "plugin_data").exists()) and not meta and root != extracted:
                raise ValueError("恢复资料需要带校验清单的备份")
            if state.exists() and (not character or (state / "characters/pack.json").exists()):
                raise ValueError("角色资料归属无效")
            with _CONFIG_LOCK, ExitStack() as rollback:
                with db.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if meta and state.is_dir():
                        rows = json.loads((state / "db_snapshot.json").read_bytes())
                        if not isinstance(rows, dict):
                            raise ValueError("备份的数据表无效")
                        if meta["schema_version"] == 2:
                            if not LIBRARY_FIELDS.keys() <= rows.keys():
                                raise ValueError("个人迁移包缺少记忆管理资料，无法保留原来的使用状态")
                        elif LIBRARY_FIELDS.keys() & rows.keys():
                            raise ValueError("旧格式无法保存记忆管理状态，请重新导出个人迁移包")
                        cfg_state = json.loads((state / "config_state.json").read_bytes())
                        if not isinstance(cfg_state, dict) or cfg_state.keys() - STATE_KEYS:
                            raise ValueError("角色设置中含有未允许的字段")
                        for key, value in cfg_state.items():
                            if not _valid_character_setting(key, value):
                                raise ValueError("备份中的角色设置值无效")
                        restore_rows(conn, db, rows, character)
                        media = media_names(rows)
                        media_root = state / "media"
                        for file in media_root.rglob("*"):
                            if file.is_file():
                                name = file.relative_to(media_root).as_posix()
                                dest = safe_path(user_data_dir, name)
                                if name not in media:
                                    raise ValueError("附件与会话不匹配")
                                if not dest.exists() or dest.read_bytes() != file.read_bytes():
                                    move(file, dest, rollback)
                                if name.startswith("uploads/"):
                                    conn.execute("INSERT OR IGNORE INTO upload_owners VALUES (?, ?)", (dest.name, character))
                        cfg = safe_path(user_data_dir, "config.json")
                        preserve(cfg, rollback)
                        mutate_user_config(lambda c: c["character_states"].update({character: cfg_state}), cfg)
                    for prefix, dest in dirs.items():
                        source = root if prefix == "plugin" else extracted / prefix
                        if source.exists() and (prefix == "plugin" or meta):
                            move(source, dest, rollback)
                    registry = PluginRegistry(user_data_dir)
                    preserve(registry.path, rollback)
                    registry.remove_record(doc.id)
                rollback.pop_all()
            if character and meta and state.is_dir():
                db.maintenance.invalidate_memory(character)
            return {"id": doc.id, "enabled": False}
    except (zipfile.BadZipFile, sqlite3.Error, UnicodeError, TypeError, KeyError, AttributeError, OSError) as exc:
        raise ValueError("插件备份无效或与现有资料冲突") from exc
