"""Private evidence, role drafts and reproducible, character-scoped seed memories."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import tempfile

from backend.plugins.paths import RESERVED_CHARACTERS, safe_path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "characters/_template"
BASE_FILES = ("pack.json", "card.json", "world_info.json", "emotions/emotion_presets.json",
              "themes/themes_manifest.json", "themes/shared/avatar.svg", "themes/shared/cutout.svg")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def identifier(value, field="id"):
    require(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", value)
            and not PureWindowsPath(value).is_reserved(), f"{field} 需以小写英文字母开头，限 48 位小写字母、数字、-、_，避开设备名")
    return value


def string(row, field, label, maximum=2000):
    value = row.get(field)
    require(isinstance(value, str) and 0 < len(value.strip()) <= maximum, f"{label} 的 {field} 需要 1–{maximum} 个字符")
    return value.strip()


def strings(value, label, *, allow_empty=False):
    require(isinstance(value, list) and (allow_empty or value)
            and all(isinstance(v, str) and v.strip() for v in value), f"{label} 应为文字列表")
    require(len(set(value)) == len(value), f"{label} 有重复项")
    return value


def _unique_pairs(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, "JSON 键重复")
        result[name] = value
    return result


def decode(raw, label):
    try:
        result = json.loads(raw, object_pairs_hook=_unique_pairs)
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return result
    except json.JSONDecodeError as error:
        raise ValueError(f"{label} JSON 无效，第 {error.lineno} 行第 {error.colno} 列") from None
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{label} 有重复字段、无效字符或非法数值") from error


def document(path):
    return decode(path.read_text(encoding="utf-8-sig"), path.name)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8", newline="\n")


def rows(path):
    result = {}
    for line, text in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not text.strip():
            continue
        label = f"{path.name} 第 {line} 行"
        row = decode(text, label)
        require(isinstance(row, dict), f"{label} 应为一个对象")
        key = identifier(row.get("id"), label)
        require(key not in result, f"{label} 的 ID 重复")
        result[key] = row
    return result


@contextmanager
def create_directory(path):
    """Stage on the destination volume. Never merge into an existing directory."""
    path = path.absolute()
    require(path.resolve() == path and not os.path.lexists(path), "目标已存在或经过目录链接，请指定全新的普通目录")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".yt-") as temporary:
        staged = Path(temporary) / path.name
        staged.mkdir()
        yield staged
        require(not os.path.lexists(path) and path.resolve() == path, "目标已出现，保留已有内容")
        staged.rename(path)


def role_identifier(value):
    role_id = identifier(value)
    require(role_id not in RESERVED_CHARACTERS, "角色 ID 是系统保留目录名，请换一个")
    return role_id


def project(work):
    role_id = role_identifier(document(safe_path(work, "project.json"))["id"])
    return role_id, safe_path(work, "role/" + role_id)


def init(work, role_id, name, *, demo=False):
    role_id = role_identifier(role_id)
    require(0 < len(name.strip()) <= 80, "角色名需要 1–80 个字符")
    with create_directory(work) as base:
        write(base / "project.json", {"id": role_id})
        role = base / "role" / role_id
        for relative in BASE_FILES:
            (role / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(TEMPLATE / relative, role / relative)
        pack = document(role / "pack.json")
        pack.update(id=role_id, display_name=name, character_nickname=name, seed_memory_dir="seed_memory",
                    app_title="YTavern", is_default_pack=False, legacy_data_fallback=False)
        write(role / "pack.json", pack)
        card = document(role / "card.json")
        card["data"].update(name=name, nickname=name, description="", personality="", creator_notes="",
                            scenario="", first_mes="", mes_example="")
        book = {"version": 1, "name": name + "的世界", "entries": []}
        tables = {name: [] for name in ("sources", "notes", "memories", "checks", "assets", "clips")}
        if demo:
            from .sample import sample
            sample(card["data"], book, tables)
        write(role / "card.json", card)
        write(role / "world_info.json", book)
        for table, entries in tables.items():
            (base / (table + ".jsonl")).write_text(
                "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
                encoding="utf-8", newline="\n")
        (base / "inputs").mkdir()
    return {"id": role_id, "demo": demo, "installed": False}


def sources(work):
    records = rows(safe_path(work, "sources.jsonl"))
    splits = {}
    for key, row in records.items():
        origin = string(row, "origin", key).casefold()
        locator = string(row, "locator", key)
        split = row.get("split")
        require(split in ("build", "reference", "holdout"), f"{key} 的 split 无效")
        for identity in (("origin", origin), ("locator", locator.casefold())):
            require(splits.setdefault(identity, split) == split, f"{key} 同一原始来源跨分组，请按整场隔离")
        uses = strings(row.get("uses"), f"{key}.uses", allow_empty=True)
        allowed = {"build": {"persona", "voice_train", "visual"}, "reference": {"voice_ref"}, "holdout": {"test"}}
        require(set(uses) <= allowed[split], f"{key} 含不属于 {split} 分组的用途")
        if uses:
            string(row, "basis", key)
    return records


def permitted(records, key, split, use):
    require(isinstance(key, str) and key in records, "引用了不存在的来源")
    source = records[key]
    require(source["split"] == split and use in source["uses"],
            f"{key} 缺少 {use} 使用依据或不属于 {split} 组")
    return source


def memories(work, role_id, records):
    observations = rows(safe_path(work, "notes.jsonl"))
    for key, row in observations.items():
        require(isinstance(row.get("source"), str) and row["source"] in records, f"{key} 来源缺失")
        string(row, "at", key)
        string(row, "text", key)
        require(row.get("kind") in ("fact", "behavior", "inference", "conflict"), f"{key} 的 kind 无效")
        require(row.get("review") in ("accept", "pending", "reject"), f"{key} 的 review 无效")
        if row["review"] == "accept":
            permitted(records, row["source"], "build", "persona")
    result = {}
    drafts = rows(safe_path(work, "memories.jsonl"))
    revisions = {}
    for key, row in drafts.items():
        require(set(row) <= {"id", "text", "refs", "cues", "topic", "event_date", "category", "durability",
                             "importance", "embed_text", "superseded_by"}, f"{key} 包含未知字段，角色背景只支持 self")
        text = string(row, "text", key, 400)
        cues = strings(row.get("cues"), f"{key}.cues")
        require(1 <= len(cues) <= 12 and all(2 <= len(cue.strip()) <= 24 for cue in cues),
                f"{key} 需 1–12 个线索，每个 2–24 字")
        origins = set()
        for ref in strings(row.get("refs"), f"{key}.refs"):
            note = observations.get(ref)
            require(note and note["review"] == "accept" and note["kind"] == "fact", f"{key} 需要已核实的事实笔记")
            origins.add(records[note["source"]]["origin"].strip().casefold())
        seed = "seed_" + hashlib.sha256(f"{role_id}/{key}".encode()).hexdigest()[:12]
        result[key] = dict(id=seed, source_type="seed", subject_scope="self", cue_policy="focused",
                           category=row.get("category", "background_fact"), durability=row.get("durability", "durable_trait"),
                           text_full=text, embed_text=row.get("embed_text", text), topic_cluster=string(row, "topic", key, 80),
                           cue_tags_json=[cue.strip() for cue in cues], importance=row.get("importance", 3),
                           confidence="confirmed", evidence_count=len(origins))
        if "event_date" in row:
            when = date.fromisoformat(string(row, "event_date", key, 10))
            result[key].update(event_date=when.isoformat(), event_year=when.year)
        if "superseded_by" in row:
            revisions[key] = identifier(row["superseded_by"], "superseded_by")
    require(len(set(revisions.values())) == len(revisions), "同一版本不能合并不同前身，请整理为单条时间线")
    visited = set()
    for key, newer in revisions.items():
        require(newer in result and result[newer]["topic_cluster"] == result[key]["topic_cluster"],
                f"{key} 应指向本主题的后继记忆")
        chain = set()
        current = key
        while current in revisions and current not in visited:
            require(current not in chain, f"{key} 的记忆版本出现循环")
            chain.add(current)
            current = revisions[current]
        visited.update(chain)
        result[key]["superseded_by"] = result[newer]["id"]
    return result


def ingest(work, source, filename, out, *, audio=None, audio_start=None):
    """Produce located candidates. Never guess who spoke or mark them as reviewed."""
    registered = sources(work)
    require(source in registered, "请先登记来源 ID")
    split = registered[source]["split"]
    if audio is None:
        require(audio_start is None, "--audio-start 需与 --audio 一起使用")
        require(split != "reference", "参考音只供推理，不进入笔记")
        permitted(registered, source, split, "test" if split == "holdout" else "persona")
    else:
        from .voice import PARTS, timed_clips
        permitted(registered, source, split, PARTS[split][0])
    path = safe_path(work, "inputs/" + filename)
    require(path.suffix.lower() in (".srt", ".vtt", ".txt"), "需要 UTF-8 TXT、SRT 或 VTT 文件")
    raw = path.read_text(encoding="utf-8-sig")
    candidates = []
    if path.suffix.lower() == ".txt":
        require(audio is None, "核听需要带时间的 SRT 或 VTT 字幕")
        candidates = [(f"L{i}", s.strip()) for i, s in enumerate(raw.splitlines(), 1) if s.strip()]
    else:
        for i, part in enumerate(re.split(r"\n[ \t]*\n+", raw.strip()), 1):
            lines = part.strip().splitlines()
            if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
                continue
            pos = next((j for j, line in enumerate(lines[:2]) if "-->" in line), None)
            require(pos is not None and len(lines) > pos + 1, f"字幕第 {i} 块缺少时间或正文")
            require(not any("-->" in line for line in lines[pos+1:]), f"字幕第 {i} 块有多条时间线，请用空行分隔")
            candidates.append((lines[pos], " ".join(lines[pos + 1:])))
    require(candidates, "没有找到可供核对的片段")
    require(out.absolute() == out.resolve(), "输出路径不能经过链接")
    report = {"source": source, "split": split, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    if audio is not None:
        items = timed_clips(work, source, split, audio, audio_start or 0, candidates)
        report.update(outside=len(candidates)-len(items), input_sha256=items[0]["input_sha256"])
    else:
        digest = hashlib.sha256(f"{source}/{filename}".encode()).hexdigest()[:10]
        items = [dict(id=f"n_{digest}_{i:05d}", source=source, at=at, kind="inference", review="pending", text=text)
                 for i, (at, text) in enumerate(candidates, 1)]
    with out.open("x", encoding="utf-8", newline="\n") as stream:
        for item in items:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")
    return {**report, "pending": len(items)}
