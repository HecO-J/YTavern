"""Compile only reviewed files. Run the normal v2 retriever and prompt composer offline."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from urllib.parse import unquote, urlsplit

from backend.plugins.paths import safe_path
from .project import (BASE_FILES, ROOT, TEMPLATE, create_directory, document, memories, permitted,
                      project, require, rows, sources, string, strings, write)


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _asset_files(work, records):
    paths = set(BASE_FILES)
    seen = {name.casefold() for name in paths}
    for key, record in rows(safe_path(work, "assets.jsonl")).items():
        name = string(record, "path", key)
        if re.fullmatch(r"emotions/[\w.-]+\.wav", name, re.I):
            permitted(records, record.get("source"), "reference", "voice_ref")
        else:
            permitted(records, record.get("source"), "build", "visual")
            require(re.fullmatch(r"themes/(?:[\w.-]+/)*[\w.-]+\.(?:png|jpe?g|webp)"
                                 r"|live2d/[\w-]+/(?:live2d\.json|[\w.-]+\.(?:p2lrt|png|webp|jpe?g))"
                                 r"|stage/outfits/[\w-]+/(?:outfit\.json|thumb\.png|[\w.-]+\.(?:vrm|yousapack))",
                                 name, re.I), f"{key} 不在媒体白名单内")
        require(name.casefold() not in seen, f"{key} 路径重复或覆盖基础文件")
        paths.add(name)
        seen.add(name.casefold())
    return sorted(paths)


def _check_public_json(value, name):
    from backend.core.security import contains_private_settings
    from backend.plugins.packager import SECRET
    require(not contains_private_settings(value) and not SECRET.search(json.dumps(value, ensure_ascii=False).encode()),
            f"{name} 含有私人配置或疑似凭据，请在私有草稿中移除后重试")


def _copy(work, dest, role, records, seeds):
    for name in _asset_files(work, records):
        source = safe_path(role, name)
        require(source.is_file() and source.stat().st_size, f"缺少文件 {name}")
        if source.suffix == ".svg":
            require(source.read_bytes() == (TEMPLATE / name).read_bytes(), "自绘图请用 PNG、WebP 或 JPG，并在 assets.jsonl 登记")
        if source.suffix.lower() == ".json":
            _check_public_json(document(source), name)
        target = safe_path(dest, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    if seeds:
        _check_public_json(list(seeds.values()), "背景记忆")
        write(dest / "seed_memory/seed_memories.json", list(seeds.values()))


def _media(pack, profile):
    from backend.avatar.live2d_store import list_live2d_models
    from backend.avatar.stage_protocol import load_merged_outfits, parse_vrm_glb_metadata
    from backend.voice.emotion_registry import read_recipes_file
    from PIL import Image
    import soundfile as sf

    root = pack.pack_root
    for name in (pack.cover_image, pack.cutout_image):
        require(safe_path(root, name).is_file() and name.startswith("themes/"), "角色头像或立绘未随包提供")
    theme = document(safe_path(root, pack.themes_manifest))
    require(isinstance(theme.get("shared"), dict) and isinstance(theme.get("packs"), list), "主题清单格式错误")
    for section in [theme["shared"], *theme["packs"]]:
        links = [(field, section.get(field)) for field in
                 ("avatar_url", "cutout_url", "portrait_default", "portrait_url", "wallpaper_url")]
        for option in section.get("alt_wallpapers", []):
            require(isinstance(option, dict) and option.get("url"), "备选壁纸缺少 url")
            links.append(("alt_wallpapers", option["url"]))
        for field, url in links:
            if url:
                path = unquote(urlsplit(url).path)
                require(url.startswith("/assets/pack/themes/") and path.startswith("/assets/pack/themes/")
                        and Path(path).suffix.lower() in (".svg", ".png", ".webp", ".jpg", ".jpeg")
                        and safe_path(root, path.removeprefix("/assets/pack/")).is_file(),
                        f"主题清单 {field} 应指向包内已有图片")
    for image in root.rglob("*"):
        if image.suffix.lower() in {".png", ".webp", ".jpg", ".jpeg"}:
            with Image.open(image) as obj:
                obj.verify()
        elif image.suffix.lower() in {".p2lrt", ".yousapack"}:
            magic = b"P2LRT" if image.suffix.lower() == ".p2lrt" else b"UnityFS"
            with image.open("rb") as stream:
                header = stream.read(32)
            require(len(header) == 32 and header.startswith(magic), f"{image.name} 缺少 {magic.decode()} 文件头")
        elif image.suffix.lower() == ".vrm":
            parse_vrm_glb_metadata(image.read_bytes())
    raw, recipes = read_recipes_file(safe_path(root, pack.emotions_file))
    require(pack.default_emotion in recipes and raw.get("anchor_id") in recipes, "默认情绪或锚点不存在")
    refs = 0
    for item in raw["presets"]:
        for ref in [item, *item.get("alt_refs", [])]:
            name = ref.get("ref_wav_rel", "")
            if name or ref.get("ref_text"):
                require(name and string(ref, "ref_text", item["id"]), "每条参考音需同时提供 WAV 和逐字稿")
                wav = safe_path(root, name)
                require(wav.is_file() and name.startswith("emotions/") and name.endswith(".wav"), "缺少情绪参考 WAV")
                data = sf.info(wav)
                require(data.format == "WAV" and data.frames > 0 and data.channels == 1 and data.samplerate >= 16000,
                        "请使用单声道、至少 16 kHz 的参考 WAV")
                refs += 1
    rigs = list_live2d_models(pack, user_data_dir=profile)
    models = {row["id"] for row in rigs}
    outfits = load_merged_outfits(safe_path(root, pack.stage_outfits_dir), profile / "outfits", profile / "tuning.json")
    for outfit in outfits:
        ext = Path(outfit["asset_file"]).suffix.lower()
        require(ext in (".vrm", ".yousapack") and ext == "." + outfit["format"]
                and Path(outfit["outfit_dir"]).name == outfit["id"], "服装格式、编号、目录和文件名不一致")
    costumes = {entry["id"] for entry in outfits}
    for name, ids, default in (("live2d", models, pack.default_live2d_model_id),
                               (pack.stage_outfits_dir, costumes, pack.default_stage_outfit_id)):
        folder = safe_path(root, name)
        children = {entry.name for entry in folder.iterdir() if entry.is_dir()} if folder.is_dir() else set()
        require(children == ids and (not default or default in ids), f"{name} 模型未被识别或默认 ID 无效")
    return {"references": refs, "live2d": sorted(models), "outfits": sorted(costumes)}


class CheckFailure(ValueError):
    def __init__(self, message, results):
        super().__init__(message)
        self.checks = results


def _explain(diagnostics, id_map):
    from backend.memory.retriever import _tokenize_zh
    fields = ("fts_pos", "sem_norm", "recency_factor", "final_score", "threshold", "via")
    return {
        "query_terms": _tokenize_zh(diagnostics.get("query", "")),
        "rank": {id_map[row["id"]]: {key: row[key] for key in fields}
                 for row in diagnostics["candidates"] if row["id"] in id_map},
        "skipped": diagnostics.get("skip_reason", ""),
    }


def _messages(probe, key):
    history = probe.get("history", [])
    require(isinstance(history, list) and len(history) <= 24, f"{key}.history 应为 0–24 组问答")
    messages = []
    for i, pair in enumerate(history, 1):
        label = f"{key}.history 第 {i} 轮"
        require(isinstance(pair, dict) and set(pair) == {"user", "assistant"}, f"{label} 需要 user 和 assistant")
        for role in ("user", "assistant"):
            text = string(pair, role, label)
            messages.append({"role": role, "raw_content": text, "display_text": text})
    ask = string(probe, "ask", key)
    messages.append({"role": "user", "raw_content": ask, "display_text": ask})
    return messages


def _probe(pack, card, preset, book, seeds, checks, profile, hybrid, explain):
    from backend.memory.retriever_v2 import LivingMemoryRetriever
    from backend.memory.types import EmbeddingProvider
    from backend.prompt.composer import compose_prompt
    from backend.prompt.living_memory import LivingMemoryContext
    from backend.prompt.world_info import WorldInfoEngine, parse_entries_container
    from backend.storage.db import TavernDB
    from backend.storage.repositories import MemoryV2Repository

    provider = EmbeddingProvider()
    if hybrid:
        from backend.memory.onnx_embedder import OnnxEmbeddingProvider
        provider = OnnxEmbeddingProvider()
        require(provider.is_ready(), "本机向量模型未就绪，请先安装最小档或去掉 --hybrid")
    engine = LivingMemoryRetriever(MemoryV2Repository(TavernDB(profile / "probe.db")), provider)
    id_map = {entry["id"]: key for key, entry in seeds.items()}
    world = WorldInfoEngine(book["entries"])
    entries = book["entries"] + parse_entries_container(card["data"].get("character_book"))
    uids = {str(entry.get("uid", "")).strip() for entry in entries}
    labels = {str(e.get("comment") or e.get("uid") or "世界设定词条"): str(e.get("uid")) for e in entries}
    require(not ({"", "None"} & uids) and len(uids) == len(entries) == len(labels),
            "两本世界书合计需逐条提供唯一 uid 和不重复的标题（默认标题为 uid）")
    results = []
    try:
        engine.activate(pack)
        if hybrid and seeds:
            require(engine.wait_ready(60), "向量索引未能在 60 秒内就绪")
        for key, probe in checks.items():
            fields = {"seeds", "world", "contains", "excludes"}
            require(set(probe) <= fields | {"id", "ask", "history"} and set(probe) & fields, f"{key} 检查字段无效")
            for field in fields & set(probe):
                strings(probe[field], key + "." + field, allow_empty=field in ("seeds", "world"))
            messages = _messages(probe, key)
            prior = len(messages) // 2
            fetched = engine.retrieve(pack, messages, current_turn=prior+1, seed_only=True, read_only=True)
            if hybrid and seeds:
                require(fetched.diagnostics["mode"] == "hybrid", "未使用向量检索，检查索引和模型")
            context = LivingMemoryContext()
            context.apply_retrieval(fetched)
            prompt = compose_prompt(card, preset, {"name": pack.default_user_name}, world, None,
                                    messages, [], [], living_memory=context, tts_engine="none")
            system = "\n".join(m["content"] for m in prompt.messages if m["role"] == "system")
            matched = sorted(labels[label] for label in prompt.activated_world_info)
            # Temporal comparisons carry the previous version inside the
            # current memory, so one rendered line can contain two facts.
            found = sorted(id_map[entry["id"]] for item in fetched.memories
                           for entry in (item, item.get("previous")) if entry)
            failed = []
            for field, actual in (("world", matched), ("seeds", found)):
                if field in probe and sorted(probe[field]) != actual:
                    failed.append(field)
            for field, expected in (("contains", True), ("excludes", False)):
                if any((part in system) != expected for part in probe.get(field, [])):
                    failed.append(field)
            blocked = {id_map[r["id"]]: r["reason"] for r in fetched.diagnostics["blocked"]
                       if r["id"] in id_map and id_map[r["id"]] in probe.get("seeds", [])}
            results.append(dict(id=key, mode=fetched.diagnostics["mode"], history_turns=prior,
                                world=matched, seeds=found, blocked=blocked,
                                failed=failed, static_tokens=prompt.static_prefix_tokens,
                                prefix_sha256=prompt.static_prefix_sha256))
            if explain:
                results[-1].update(_explain(fetched.diagnostics, id_map))
    finally:
        engine.close()
    errors = [f"{r['id']} ({','.join(r['failed'])}) 实得世界书 {r['world']}、记忆 {r['seeds']}、拦截 {r['blocked']}"
              for r in results if r["failed"]]
    if errors:
        raise CheckFailure("未通过检查：" + "，".join(errors), results)
    return results


def _audit(dest, profile, seeds, checks, hybrid, explain):
    from backend.core.character_pack import read_character_pack, resolve_pack_preset_path
    from backend.memory.seed_memory import read_seed_items
    from backend.prompt.card_loader import normalize_card_to_ccv3
    from backend.prompt.world_info import world_info_book

    raw = document(dest / "pack.json")
    require(raw.get("legacy_data_fallback") is False and raw.get("is_default_pack") is False,
            "独立角色应关闭 legacy_data_fallback 和 is_default_pack")
    require(raw.get("seed_memory_dir") == "seed_memory", "seed_memory_dir 应为 seed_memory")
    pack = read_character_pack(dest / "pack.json", "user", ROOT, profile)
    for field in ("card_file", "world_info_file", "presets_dir", "themes_manifest", "stage_outfits_dir",
                  "emotions_file", "cosyvoice3_lora_dir", "soundboard_dir"):
        safe_path(dest, getattr(pack, field))
    require(pack.app_title == "YTavern" and pack.display_name.strip() and pack.character_nickname.strip(),
            "请保留应用标题 YTavern，另填角色名和昵称")
    require(not pack.gsv_gpt_weight and not pack.gsv_sovits_weight,
            "工坊不打包可执行权重，请在信任来源且验证后单独配置")
    card = normalize_card_to_ccv3(document(safe_path(dest, pack.card_file)), validate=True)
    for key in ("name", "description", "first_mes"):
        string(card["data"], key, "角色卡", 32000)
    book = world_info_book(document(safe_path(dest, pack.world_info_file)))
    preset = document(resolve_pack_preset_path(pack, pack.default_preset_id, ROOT))
    loaded = read_seed_items(pack)
    require(len(loaded) == len(seeds) and {r["id"] for r in loaded} == {r["id"] for r in seeds.values()},
            "运行时丢弃了背景记忆，请检查日期、分类、置信度、重要性和重复 ID")
    require(checks, "checks.jsonl 至少需要一条可执行的检查")
    media = _media(pack, profile)
    results = _probe(pack, card, preset, book, seeds, checks, profile, hybrid, explain)
    files = {p.relative_to(dest).as_posix(): _digest(p) for p in sorted(dest.rglob("*")) if p.is_file()}
    return {"id": pack.id, "seed_count": len(loaded), "world_count": len(book["entries"]), "checks": results,
            "media": media, "files": files}


def _new_role_directory(profile, role_id):
    """Removing a directory does not remove sessions, settings, disabled plugins or artwork."""
    from backend.core.character_pack import list_character_packs
    from backend.plugins.packager import check_character_owner
    from backend.storage.repositories.memory_v2_repo import ROW_IDS

    ids = {p.id.casefold() for p in list_character_packs(ROOT, profile, include_plugins=False)}
    roots = ("characters", "overrides", "custom_themes", "stage", "stage/outfits")
    require(role_id not in ids and not (ROOT / "characters" / role_id).exists()
            and not any(safe_path(profile, f"{folder}/{role_id}").exists() for folder in roots),
            "该 ID 已有角色或覆盖文件，请用不同 ID 创建独立角色")
    if len(role_id) >= 2:  # A plugin character must have at least two characters in its ID.
        check_character_owner(profile, "", role_id, ids)
    config = safe_path(profile, "config.json")
    if config.exists():
        saved = document(config)
        require(isinstance(saved, dict) and isinstance(saved.get("character_states", {}), dict),
                "无法核对现有设置，已取消安装")
        require(saved.get("active_character_id") != role_id and role_id not in saved.get("character_states", {}),
                "该 ID 关联旧设置，请用不同 ID 安装，避免沿用原外观或改变当前角色")
    db = safe_path(profile, "tavern.db")
    if db.exists():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                conn.execute("BEGIN")
                # Fixed application tables only. Older profiles may lack some of them.
                for table in ("sessions", "global_impressions", "song_performances", *ROW_IDS):
                    if any(col[1] == "character_id" for col in conn.execute(f"PRAGMA table_info({table})")):
                        used = conn.execute(f"SELECT 1 FROM {table} WHERE character_id=? LIMIT 1", (role_id,)).fetchone()
                        require(not used, "该 ID 已有历史资料，请用不同 ID 创建角色，原对话和记忆已保留")
        except sqlite3.Error:
            raise ValueError("无法只读核对原有历史资料，已取消安装，请先检查资料库") from None
    return safe_path(profile, "characters")


def build(work: Path, output: Path | None, *, hybrid=False, install=False, explain=False):
    role_id, role = project(work)
    records = sources(work)
    seeds = memories(work, role_id, records)
    checks = rows(safe_path(work, "checks.jsonl"))
    with tempfile.TemporaryDirectory(prefix="yt-probe-") as temp:
        profile = Path(temp).resolve()
        if install:
            output = _new_role_directory(output, role_id)
        dest = (output or profile / "dry-run") / role_id
        require(not dest.is_relative_to(role), "输出不能放在角色草稿内")
        with create_directory(dest) as folder:
            _copy(work, folder, role, records, seeds)
            report = _audit(folder, profile, seeds, checks, hybrid, explain)
        report.update(installed=install, output=str(dest) if output else None)
        return report
