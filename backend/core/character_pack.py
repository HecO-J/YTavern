"""Discover character packs and resolve their declared resources."""
import json
import re
from dataclasses import dataclass, field, fields
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, get_origin

from backend.core.paths import APP_ROOT, USER_DATA_DIR, EngineLayout, nonempty_file


@dataclass(frozen=True)
class CharacterPack:
    id: str
    pack_root: Path
    source: Literal["builtin", "user", "plugin"]
    app_root: Path = APP_ROOT
    schema_version: int = 1
    display_name: str = ""
    app_title: str = ""
    subtitle: str = ""
    character_nickname: str = ""
    default_user_name: str = ""
    default_session_title: str = ""
    card_file: str = "card.json"
    world_info_file: str = "world_info.json"
    default_preset_id: str = "default_companion"
    presets_dir: str = "presets"
    default_emotion: str = "default_warm"
    audition_sample_text: str = ""
    hotword_rules: list[dict[str, str]] = field(default_factory=list)
    cover_image: str = "themes/shared/avatar.svg"
    cutout_image: str = "themes/shared/cutout.svg"
    default_live2d_model_id: str = ""
    default_live2d_view: str = ""
    themes_manifest: str = "themes/themes_manifest.json"
    emotions_file: str = "emotions/emotion_presets.json"
    soundboard_dir: str = "soundboard"
    stage_outfits_dir: str = "stage/outfits"
    default_stage_outfit_id: str = ""
    reference_stage_outfit_id: str = ""
    cosyvoice3_lora_dir: str = "voice_lora"
    gsv_gpt_weight: str = ""
    gsv_sovits_weight: str = ""
    corner_mascot_enabled: bool = False
    quick_replies: list[dict[str, Any]] = field(default_factory=list)
    legacy_data_fallback: bool = False
    is_default_pack: bool = False
    legacy_default_user_name: str = ""
    training_exclusions: dict[str, list[str]] = field(default_factory=dict)
    plugin_id: str = ""
    extends_pack_id: str = ""
    stage_expressions_file: str = ""
    user_data_dir: Path = USER_DATA_DIR
    seed_memory_dir: str = ""
    soundboard_labels: dict[str, str] = field(default_factory=dict)


def read_character_pack(manifest: Path, source, app_root: Path, user_data_dir: Path, **extension):
    data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("schema_version", 1) != 1:
        raise ValueError("角色包版本无效")
    reserved = {"source", "app_root", "pack_root", "user_data_dir", "plugin_id", "extends_pack_id",
                "stage_expressions_file"}
    options = {}
    for f in fields(CharacterPack):
        if f.name in data and f.name not in reserved:
            if type(data[f.name]) is not (get_origin(f.type) or f.type):
                raise ValueError(f"Invalid manifest field: {f.name}")
            options[f.name] = data[f.name]
    if source != "builtin":
        options["legacy_data_fallback"] = False
    if source == "plugin":
        from backend.plugins.paths import safe_path, validate_plugin_id
        validate_plugin_id(options["id"])
        options["is_default_pack"] = False
        for key in ("card_file", "world_info_file", "presets_dir", "cover_image", "cutout_image",
                    "themes_manifest", "emotions_file", "soundboard_dir", "stage_outfits_dir", "cosyvoice3_lora_dir",
                    "seed_memory_dir"):
            if options.get(key):
                safe_path(manifest.parent, options[key])
    elif options.get("id") != manifest.parent.name:
        raise ValueError("角色目录与清单标识不一致")
    pack = CharacterPack(**options, **extension, source=source, pack_root=manifest.parent,
                         app_root=app_root.resolve(), user_data_dir=user_data_dir)
    if not all(isinstance(reply, dict) for reply in pack.quick_replies):
        raise ValueError("快捷回复格式无效")
    for pattern, replacement in compile_pack_hotwords(pack):
        pattern.sub(replacement, "")
    return pack


_PACK_ERRORS = (ValueError, OSError, TypeError, KeyError, IndexError, re.error, OverflowError, RecursionError)


def list_character_packs(app_root: Path = APP_ROOT, user_data_dir: Path | None = USER_DATA_DIR,
                         *, include_plugins: bool = True) -> list[CharacterPack]:
    packs = {}
    for source, base in (("builtin", app_root), ("user", user_data_dir)):
        if base is None:
            continue
        directory = Path(base).resolve() / "characters"
        if directory.resolve() != directory or not directory.is_dir():
            continue
        for manifest in sorted(directory.glob("*/pack.json")):
            if manifest.resolve() == manifest:
                try:
                    pack = read_character_pack(manifest, source, app_root, user_data_dir or USER_DATA_DIR)
                    packs[pack.id] = pack
                except _PACK_ERRORS:
                    continue
    if user_data_dir is not None and include_plugins and (Path(user_data_dir) / "plugins_registry.json").is_file():
        from backend.plugins.registry import PluginRegistry
        registry = PluginRegistry(user_data_dir)
        parents = set(packs)
        if not registry.is_safe_mode():
            for plugin_id, record in registry.list_records().items():
                if not record.enabled or record.tripped:
                    continue
                from backend.plugins.manifest import load_plugin_manifest, safe_path
                try:
                    root = safe_path(user_data_dir, "plugins/" + plugin_id)
                    doc = load_plugin_manifest(root, builtin_pack_ids=parents)
                    ext = doc.pack_extension
                    if (doc.id != plugin_id or not ext
                            or record.approved_fingerprint != doc.consent_fingerprint()):
                        continue
                    parent_id = ext["extends_pack_id"]
                    if parent_id and parent_id not in parents:
                        continue
                    pack = read_character_pack(safe_path(root, ext["character_pack"]), "plugin", app_root,
                                               user_data_dir, plugin_id=plugin_id, extends_pack_id=parent_id,
                                               stage_expressions_file=ext["stage_expressions_file"])
                    if pack.id.casefold() not in {k.casefold() for k in packs}:
                        packs[pack.id] = pack
                except _PACK_ERRORS:
                    continue
    return list(packs.values())


def resolve_pack_parent(pack: CharacterPack, user_data_dir: Path | None = None):
    if pack.source == "plugin" and pack.extends_pack_id:
        parents = list_character_packs(pack.app_root, user_data_dir or pack.user_data_dir, include_plugins=False)
        return next((p for p in parents if p.id == pack.extends_pack_id), None)
    return None


def select_active_character_pack(cfg: dict[str, Any], packs: list[CharacterPack]) -> CharacterPack:
    if not packs:
        raise FileNotFoundError("No character pack found")
    for pack in packs:
        if pack.id == cfg.get("active_character_id"):
            return pack
    return next((p for p in packs if p.is_default_pack is True),
                next((p for p in packs if p.id == "_template"), packs[0]))


def resolve_active_character_pack(cfg: dict[str, Any], app_root: Path = APP_ROOT, user_data_dir: Path = USER_DATA_DIR) -> CharacterPack:
    return select_active_character_pack(cfg, list_character_packs(app_root, user_data_dir))


def _path(base: Path, name: str, roots: list[Path]) -> Path:
    if not isinstance(name, str) or not name or PureWindowsPath(name).anchor or ":" in name:
        raise ValueError("Expected a relative resource path")
    candidate = (base / name).resolve()
    if not any(candidate.is_relative_to(root) for root in roots):
        raise ValueError("Resource path escapes its directory")
    return candidate


def resolve_pack_resource(pack: CharacterPack, relative_path: str) -> Path:
    if pack.source == "plugin":
        from backend.plugins.paths import safe_path
        return safe_path(pack.pack_root, relative_path)
    roots = [pack.pack_root]
    if pack.source == "builtin" and pack.legacy_data_fallback is True:
        roots.append(pack.app_root / "data")
    return _path(pack.pack_root, relative_path, roots)


def resolve_pack_card_path(pack: CharacterPack) -> Path:
    return resolve_pack_resource(pack, pack.card_file)


def resolve_pack_world_info_path(pack: CharacterPack) -> Path:
    return resolve_pack_resource(pack, pack.world_info_file)


def resolve_pack_preset_path(pack: CharacterPack, preset_id: str, app_root: Path | None = None) -> Path:
    if PureWindowsPath(preset_id).name != preset_id or not preset_id:
        raise ValueError("Invalid preset id")
    directory = resolve_pack_resource(pack, pack.presets_dir)
    name = preset_id + ".json"
    candidate = _path(directory, name, [directory])
    if candidate.is_file():
        return candidate
    directory = Path(app_root or pack.app_root) / "data/presets"
    return _path(directory, name, [directory])


def resolve_pack_emotions_file(pack: CharacterPack) -> Path:
    return resolve_pack_resource(pack, pack.emotions_file)


def resolve_pack_reference(pack: CharacterPack, relative_path: str) -> Path:
    """Read new references from their pack, and old data-relative ones from the bundled library."""
    name = relative_path.replace("\\", "/")
    if pack.source == "plugin":
        from backend.plugins.paths import safe_path
        if name.startswith("plugin_data://"):
            return safe_path(pack.user_data_dir / "plugin_data" / pack.plugin_id, name.removeprefix("plugin_data://"))
        if name.startswith("parent://"):
            rel = name.removeprefix("parent://")
            parent = resolve_pack_parent(pack)
            if parent is None:
                raise ValueError("继承角色不存在")
            if parent.legacy_data_fallback and rel.startswith("data/"):
                return safe_path(parent.app_root / "data", rel.removeprefix("data/"))
            return safe_path(parent.pack_root, rel)
    if pack.legacy_data_fallback and name.startswith("data/"):
        return _path(pack.app_root, name, [pack.app_root / "data"])
    return resolve_pack_resource(pack, name)


def pack_persona(persona: dict[str, Any], pack: CharacterPack,
                legacy_names: set[str]) -> dict[str, Any]:
    result = dict(persona)
    if result.get("id") == "default_user" and (not result.get("name") or result["name"] in legacy_names):
        result["name"] = pack.default_user_name or "旅人"
    return result


def resolve_pack_soundboard_dir(pack: CharacterPack) -> Path:
    local = resolve_pack_resource(pack, pack.soundboard_dir)
    parent = resolve_pack_parent(pack) if not local.is_dir() else None
    return resolve_pack_soundboard_dir(parent) if parent else local


def resolve_pack_seed_memory_dir(pack: CharacterPack) -> Path | None:
    from backend.plugins.paths import safe_path
    override = safe_path(pack.user_data_dir, f"characters/{pack.id}/seed_memory")
    if override.is_dir():
        return override
    if pack.seed_memory_dir:
        local = safe_path(pack.pack_root, pack.seed_memory_dir)
        if local.is_dir():
            return local
    parent = resolve_pack_parent(pack)
    return resolve_pack_seed_memory_dir(parent) if parent else None


def resolve_pack_themes_dir(pack: CharacterPack) -> Path:
    return resolve_pack_resource(pack, pack.themes_manifest).parent


def resolve_pack_theme_asset(pack: CharacterPack, relative_path: str) -> Path:
    return resolve_pack_resource(pack, relative_path).relative_to(resolve_pack_themes_dir(pack))


def resolve_pack_stage_outfits_dir(pack: CharacterPack) -> Path:
    local = resolve_pack_resource(pack, pack.stage_outfits_dir)
    parent = resolve_pack_parent(pack) if not local.is_dir() else None
    return resolve_pack_stage_outfits_dir(parent) if parent else local


def resolve_pack_lora_dir(pack: CharacterPack) -> Path | None:
    if pack.cosyvoice3_lora_dir:
        path = resolve_pack_resource(pack, pack.cosyvoice3_lora_dir)
        if path.is_dir():
            return path
    parent = resolve_pack_parent(pack)
    return resolve_pack_lora_dir(parent) if parent else None


def resolve_pack_gsv_weights(pack: CharacterPack, layout: EngineLayout | None = None) -> tuple[Path | None, Path | None]:
    """Pack and release weights can be installed before the optional inference engine."""
    def weight(name: str, released_subdir: str, engine_dir: Path | None) -> Path | None:
        if not name:
            return None
        if PureWindowsPath(name).name != name:
            raise ValueError("Expected a weight filename")
        directory = resolve_pack_resource(pack, "voice_gsv")
        local = _path(directory, name, [directory])
        if local.is_file():
            return local
        if pack.source == "builtin" and pack.legacy_data_fallback is True:
            released_dir = pack.app_root / "data/models" / released_subdir
            released = _path(released_dir, name, [pack.app_root / "data/models"])
            if released.is_file():
                return released
            if engine_dir is not None:
                legacy = _path(engine_dir, name, [engine_dir])
                if legacy.is_file():
                    return legacy
        return None
    gpt = weight(pack.gsv_gpt_weight, "gpt", layout.gpt_weights_dir if layout else None)
    sovits = weight(pack.gsv_sovits_weight, "sovits", layout.sovits_weights_dir if layout else None)
    parent = resolve_pack_parent(pack) if gpt is None and sovits is None else None
    return resolve_pack_gsv_weights(parent, layout) if parent else (gpt, sovits)


def has_pack_gsv_weights(pack: CharacterPack, layout: EngineLayout | None = None) -> bool:
    return all(nonempty_file(path) for path in resolve_pack_gsv_weights(pack, layout))


def compile_pack_hotwords(pack: CharacterPack) -> list[tuple[re.Pattern[str], str]]:
    return [(re.compile(rule["pattern"], re.IGNORECASE), rule["replacement"])
            for rule in pack.hotword_rules]
