"""Validate declarative plugin capabilities and portable, relative resource names."""
import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.core.paths import APP_ROOT
from backend.plugins.paths import safe_path, validate_plugin_id

PERMISSION_LABELS_ZH = {
    "character_pack": "添加独立角色", "voice:emotions": "扩展语音情绪", "voice:speak": "试听与播报语音",
    "stage:expressions": "扩展舞台表情", "stage:trigger": "触发舞台表情", "chat:read_context": "读取当前对话",
    "chat:inject_prompt": "补充提示词与回复指令", "runtime:subprocess": "运行独立后台程序",
    "plugin:storage": "保存插件设置与素材",
}
ALLOWED_PERMISSIONS = frozenset(PERMISSION_LABELS_ZH)
Id = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Label = Annotated[str, Field(min_length=1, max_length=400)]


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Extension(Schema):
    character_pack: str
    extends_pack_id: str = ""
    stage_expressions_file: str = ""
    auto_switch_on_enable: bool = False


class Runtime(Schema):
    entry: str
    protocol: Literal["jsonrpc-stdio-v1"] = "jsonrpc-stdio-v1"
    timeout_ms: int = Field(default=3000, ge=50, le=5000)
    hooks: list[Literal["chat.before_prompt", "chat.after_reply"]] = []


class Setting(Schema):
    key: Id
    type: Literal["toggle", "text", "textarea", "select", "slider", "number", "notice"]
    label: Label
    default: str | float | bool | None = None
    min: float | None = None
    max: float | None = None
    step: float | None = Field(default=None, gt=0)
    options: list[str] = []


class Action(Schema):
    id: Id
    label: Label
    kind: Literal["switch_character", "stage_expr", "voice_emotion", "worker", "simulate_fault"]
    expr_id: Id | None = None
    emotion_id: Id | None = None
    duration_s: float = Field(default=4, gt=0, le=15)


class Slot(Schema):
    id: Id
    label: Label
    kind: Literal["wallpaper", "portrait", "emotion_ref_wav"]
    accept: list[Literal[".png", ".jpeg", ".jpg", ".webp", ".wav"]]
    emotion_id: Id | None = None


class Section(Schema):
    id: Id
    title: Label
    fields: list[Setting] = []
    actions: list[Action] = []
    asset_slots: list[Slot] = []


class Panel(Schema):
    sections: list[Section] = Field(default_factory=list, max_length=32)


class Document(Schema):
    schema_version: Literal[1]
    id: str
    name: Label
    version: Label
    description: str = ""
    author: str = ""
    permissions: list[str]
    pack_extension: Extension | None = None
    runtime: Runtime | None = None
    ui: Panel = Field(default_factory=Panel)


@dataclass(frozen=True)
class PluginManifest:
    id: str
    name: str
    version: str
    description: str
    author: str
    permissions: list[str]
    pack_extension: dict
    runtime: dict
    ui: dict
    entry_sha256: str = ""

    def consent_fingerprint(self) -> str:
        permissions = permissions_fingerprint(self.permissions)
        if not self.runtime:
            return permissions
        scope = [self.id, self.author, self.version, permissions, self.runtime, self.entry_sha256]
        return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def permissions_fingerprint(permissions) -> str:
    return hashlib.sha256("\n".join(sorted(set(permissions))).encode()).hexdigest()


def validate_setting(field: dict, value):
    kind = field["type"]
    if kind == "toggle":
        valid = type(value) is bool
    elif kind in ("slider", "number"):
        valid = (type(value) in (int, float) and math.isfinite(value)
                 and (field.get("min") is None or value >= field["min"])
                 and (field.get("max") is None or value <= field["max"]))
    else:
        valid = isinstance(value, str) and len(value) <= 8192 and kind != "notice"
        if kind == "select":
            valid = valid and value in field["options"]
    if not valid:
        raise ValueError("设置值超出声明范围")


def load_plugin_manifest(plugin_dir: Path, *, builtin_pack_ids=None) -> PluginManifest:
    path = safe_path(plugin_dir, "plugin.json")
    if path.stat().st_size > 256 * 1024:
        raise ValueError("插件清单过大")
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    doc = Document.model_validate(raw)
    if type(raw["schema_version"]) is not int:
        raise ValueError("清单版本无效")
    validate_plugin_id(doc.id)
    if builtin_pack_ids is None:
        builtin_pack_ids = (p.parent.name for p in (APP_ROOT / "characters").glob("*/pack.json"))
    if doc.id in builtin_pack_ids or set(doc.permissions) - ALLOWED_PERMISSIONS:
        raise ValueError("插件标识冲突或声明了未知权限")
    if doc.pack_extension:
        if "character_pack" not in doc.permissions:
            raise ValueError("角色扩展缺少权限")
        safe_path(plugin_dir, doc.pack_extension.character_pack)
        if doc.pack_extension.stage_expressions_file:
            safe_path(plugin_dir, doc.pack_extension.stage_expressions_file)
            if "stage:expressions" not in doc.permissions:
                raise ValueError("表情扩展缺少权限")
    entry_digest = ""
    if doc.runtime:
        if "runtime:subprocess" not in doc.permissions:
            raise ValueError("后台程序缺少运行权限")
        entry = safe_path(plugin_dir, doc.runtime.entry)
        if entry.is_file():
            with entry.open("rb") as stream:
                entry_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    ui = doc.ui.model_dump(exclude_none=True)
    seen = set()
    for section in ui["sections"]:
        for item in [section, *section["fields"], *section["actions"], *section["asset_slots"]]:
            key = item.get("key") or item["id"]
            if key in seen:
                raise ValueError("插件面板含重复标识")
            seen.add(key)
        for field in section["fields"]:
            if "default" in field and field["type"] != "notice":
                validate_setting(field, field["default"])
        for slot in section["asset_slots"]:
            if slot["kind"] == "emotion_ref_wav" and (not slot.get("emotion_id") or slot["accept"] != [".wav"]):
                raise ValueError("语音素材槽声明无效")
    return PluginManifest(doc.id, doc.name, doc.version, doc.description, doc.author, doc.permissions,
                          doc.pack_extension.model_dump() if doc.pack_extension else {},
                          doc.runtime.model_dump() if doc.runtime else {}, ui, entry_digest)
