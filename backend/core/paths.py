# -*- coding: utf-8 -*-
"""全项目唯一相对路径解析与便携自愈中心（零硬编码绝对盘符）。"""
from __future__ import annotations

import json
import os
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Iterator, Optional

from backend.core.instance import user_data_path


def _discover_app_root() -> Path:
    env_root = os.environ.get("YTAVERN_ROOT", "").strip()
    if env_root:
        return Path(env_root).resolve()
    # backend/core/paths.py -> ../../.. -> APP_ROOT
    return Path(__file__).resolve().parents[2]


APP_ROOT: Path = _discover_app_root()
BACKEND_DIR: Path = APP_ROOT / "backend"
FRONTEND_DIR: Path = APP_ROOT / "frontend"
FRONTEND_DIST_DIR: Path = APP_ROOT / "frontend_dist"
DATA_DIR: Path = APP_ROOT / "data"
TOOLS_DIR: Path = APP_ROOT / "tools"
USER_DATA_DIR: Path = user_data_path(APP_ROOT, os.environ.get("YTAVERN_USER_DATA", ""))


def character_songs_dir(character_id: str) -> Path:
    name = PureWindowsPath(character_id)
    if (not character_id or character_id in (".", "..") or name.name != character_id or name.is_reserved()
            or character_id.rstrip(". ") != character_id or any(c in '<>:"|?*' or ord(c) < 32 for c in character_id)):
        raise ValueError("角色目录名称无效")
    folder = USER_DATA_DIR.resolve() / "characters" / character_id / "songs"
    if folder.resolve() != folder:
        raise ValueError("歌库路径不能使用目录链接")
    return folder


def character_bgm_dir(character_id: str) -> Path:
    name = PureWindowsPath(character_id)
    if (not character_id or character_id in (".", "..") or name.name != character_id or name.is_reserved()
            or character_id.rstrip(". ") != character_id or any(c in '<>:"|?*' or ord(c) < 32 for c in character_id)):
        raise ValueError("角色目录名称无效")
    folder = USER_DATA_DIR.resolve() / "characters" / character_id / "bgm"
    if folder.resolve() != folder:
        raise ValueError("背景音乐路径不能使用目录链接")
    return folder

# 只读默认资产目录
CHAR_DIR: Path = DATA_DIR / "characters"
PRESETS_DIR: Path = DATA_DIR / "presets"
WORLD_INFO_DIR: Path = DATA_DIR / "world_info"
EMOTIONS_DIR: Path = DATA_DIR / "emotions"
SOUNDBOARD_DIR: Path = DATA_DIR / "soundboard"
THEMES_DIR: Path = DATA_DIR / "themes"
MODELS_DATA_DIR: Path = DATA_DIR / "models"
BUILTIN_STAGE_DIR: Path = DATA_DIR / "stage"
BUILTIN_STAGE_OUTFITS_DIR: Path = BUILTIN_STAGE_DIR / "outfits"
BUILTIN_STAGE_MOTIONS_DIR: Path = BUILTIN_STAGE_DIR / "motions"

def plugin_dirs_for(user_data_dir: Path):
    return (user_data_dir / "plugins", user_data_dir / "plugin_data", user_data_dir / "plugins_registry.json")


PLUGINS_DIR, PLUGIN_DATA_DIR, PLUGINS_REGISTRY_FILE = plugin_dirs_for(USER_DATA_DIR)

# 运行时个人隔离目录
SECRETS_FILE: Path = USER_DATA_DIR / "secrets.local.json"
REMOTE_DEVICES_FILE: Path = USER_DATA_DIR / "remote_devices.json"
DB_PATH: Path = USER_DATA_DIR / "tavern.db"
USER_CONFIG_FILE: Path = USER_DATA_DIR / "config.json"
AUDIO_CACHE_DIR: Path = USER_DATA_DIR / "audio_cache"
BGM_DIR: Path = USER_DATA_DIR / "bgm"
EXPORTS_DIR: Path = USER_DATA_DIR / "exports"
TMP_DIR: Path = USER_DATA_DIR / "tmp"
TMP_TTS_YAML: Path = TMP_DIR / "tts_infer.yaml"
GATHER_CACHE_DIR: Path = USER_DATA_DIR / "gather_cache"
CUSTOM_THEMES_DIR: Path = USER_DATA_DIR / "custom_themes"
UPLOADS_DIR: Path = USER_DATA_DIR / "uploads"
LOGS_DIR: Path = USER_DATA_DIR / "logs"

# 可写个人覆盖层（绝不污染只读 data/ 模板）与扩展资产目录
OVERRIDES_DIR: Path = USER_DATA_DIR / "overrides"
OVERRIDES_CHAR_DIR: Path = OVERRIDES_DIR / "characters"
OVERRIDES_PRESETS_DIR: Path = OVERRIDES_DIR / "presets"
OVERRIDES_WORLD_INFO_DIR: Path = OVERRIDES_DIR / "world_info"
OVERRIDES_EMOTIONS_DIR: Path = OVERRIDES_DIR / "emotions"
USER_STAGE_DIR: Path = USER_DATA_DIR / "stage"
USER_STAGE_OUTFITS_DIR: Path = USER_STAGE_DIR / "outfits"
USER_STAGE_MOTIONS_DIR: Path = USER_STAGE_DIR / "motions"
STAGE_OVERRIDES_FILE: Path = USER_STAGE_DIR / "outfit_overrides.json"
STAGE_PLAYER_DIR: Path = APP_ROOT / ".runtime" / "stage_player"
REMOTE_RUNTIME_DIR: Path = APP_ROOT / ".runtime" / "remote"

# 本地离线语音输入 / 向量模型根目录
ASR_MODELS_DIR: Path = MODELS_DATA_DIR / "asr"
ASR_SUBDIR = "speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-pytorch"
VAD_SUBDIR = "speech_fsmn_vad_zh-cn-16k-common-pytorch"
PUNC_SUBDIR = "punc_ct-transformer_zh-cn-common-vocab272727-pytorch"
_ASR_COMMON = ("model.pt", "config.yaml", "configuration.json")
ASR_MODEL_FILES = {
    ASR_SUBDIR: (*_ASR_COMMON, "am.mvn", "tokens.json", "seg_dict"),
    VAD_SUBDIR: (*_ASR_COMMON, "am.mvn"),
    PUNC_SUBDIR: (*_ASR_COMMON, "tokens.json"),
}
EMBEDDING_MODELS_DIR: Path = MODELS_DATA_DIR / "embedding"


@dataclass(frozen=True)
class EngineLayout:
    """定位随包或同级 GPT-SoVITS 推理引擎与必需资产路径。"""

    gsv_root: Path
    python_exe: Path
    gpt_weights_dir: Path
    sovits_weights_dir: Path
    bert_dir: Path
    cnhubert_dir: Path
    sv_ckpt: Path
    g2pw_dir: Path


def discover_gsv_root(app_root: Path = APP_ROOT, configured_root: Optional[str] = None) -> Optional[Path]:
    """按便携优先顺序发现 GPT-SoVITS 引擎根目录。"""
    candidates = []
    env_gsv = os.environ.get("YTAVERN_GSV_ROOT", "").strip()
    if env_gsv:
        resolved = Path(env_gsv).resolve()
        if (resolved / "GPT_SoVITS" / "TTS_infer_pack" / "TTS.py").is_file():
            return resolved
    if isinstance(configured_root, str) and configured_root.strip():
        raw_root = configured_root.strip()
        if not raw_root.startswith(("\\\\", "//")):
            resolved = Path(raw_root).resolve()
            if not resolved.anchor.startswith(("\\\\", "//")) and resolved.is_dir():
                return resolved
    candidates.extend(
        [
            app_root / "runtime_engine",
            app_root / "GPT-SoVITS-v2pro-20250604",
            app_root.parent / "VOICE" / "GPT-SoVITS-v2pro-20250604",
            app_root.parent / "GPT-SoVITS-v2pro-20250604",
        ]
    )
    for cand in candidates:
        resolved = cand.resolve()
        if (resolved / "GPT_SoVITS" / "TTS_infer_pack" / "TTS.py").is_file():
            return resolved
    return None


def resolve_engine_layout(
    app_root: Path = APP_ROOT, configured_root: Optional[str] = None, *, gsv_root: Optional[Path] = None,
) -> EngineLayout:
    gsv_root = discover_gsv_root(app_root, configured_root) if gsv_root is None else gsv_root.resolve()
    if gsv_root is None:
        raise FileNotFoundError(
            "未找到 GPT-SoVITS 引擎目录（runtime_engine 或同级 VOICE/GPT-SoVITS-v2pro-20250604），"
            "请检查目录放置或设置环境变量 YTAVERN_GSV_ROOT。"
        )
    return EngineLayout(
        gsv_root=gsv_root,
        python_exe=gsv_root / "runtime" / "python.exe",
        gpt_weights_dir=gsv_root / "GPT_weights_v2ProPlus",
        sovits_weights_dir=gsv_root / "SoVITS_weights_v2ProPlus",
        bert_dir=gsv_root / "GPT_SoVITS" / "pretrained_models" / "chinese-roberta-wwm-ext-large",
        cnhubert_dir=gsv_root / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base",
        sv_ckpt=gsv_root / "GPT_SoVITS" / "pretrained_models" / "sv" / "pretrained_eres2netv2w24s4ep4.ckpt",
        g2pw_dir=gsv_root / "GPT_SoVITS" / "text" / "G2PWModel",
    )


def nonempty_file(path: Path | None) -> bool:
    """Fast availability check only. Never load large model files in a health request."""
    if path is None:
        return False
    try:
        metadata = path.stat()
        return stat.S_ISREG(metadata.st_mode) and metadata.st_size > 0
    except (OSError, ValueError):
        return False


def _has_transformer_weights(folder: Path) -> bool:
    for filename in ("model.safetensors", "pytorch_model.bin"):
        if nonempty_file(folder / filename):
            return True
        # A sharded Hugging Face checkpoint needs every file referenced by its index.
        index = folder / (filename + ".index.json")
        if not nonempty_file(index):
            continue
        try:
            data = json.loads(index.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            continue
        weights = data.get("weight_map") if isinstance(data, dict) else None
        if not isinstance(weights, dict) or not weights or not all(isinstance(v, str) for v in weights.values()):
            continue
        if all(PureWindowsPath(v).name == v and nonempty_file(folder / v) for v in set(weights.values())):
            return True
    return False


def gsv_missing(directory: Path) -> list[str]:
    """Core GPT-SoVITS files shared by installation diagnostics and engine selection."""
    layout = resolve_engine_layout(gsv_root=directory)
    root = layout.gsv_root
    required = [layout.python_exe, root / "GPT_SoVITS/TTS_infer_pack/TTS.py", layout.sv_ckpt]
    missing = [p.relative_to(root).as_posix() for p in required if not nonempty_file(p)]
    for folder in (layout.bert_dir, layout.cnhubert_dir):
        if not nonempty_file(folder / "config.json"):
            missing.append((folder / "config.json").relative_to(root).as_posix())
        if not _has_transformer_weights(folder):
            missing.append(folder.relative_to(root).as_posix() + "/{model.safetensors,pytorch_model.bin}")
    return missing


def cosyvoice_runtime_ready(runtime: Path) -> bool:
    model = runtime / "models/Fun-CosyVoice3-0.5B-2512"
    tokenizer = model / "CosyVoice-BlankEN"
    return (nonempty_file(runtime / "python/python.exe")
            and nonempty_file(runtime / "upstream/cosyvoice/cli/cosyvoice.py")
            and (runtime / "upstream/third_party/Matcha-TTS/matcha").is_dir()
            and all(nonempty_file(model / name) for name in (
                "cosyvoice3.yaml", "llm.pt", "flow.pt", "hift.pt", "campplus.onnx", "speech_tokenizer_v3.onnx"))
            and nonempty_file(tokenizer / "config.json")
            and _has_transformer_weights(tokenizer)
            and (nonempty_file(tokenizer / "tokenizer.json") or
                 (nonempty_file(tokenizer / "vocab.json") and nonempty_file(tokenizer / "merges.txt"))))


def resolve_default_v2pp_weights(layout: Optional[EngineLayout] = None) -> tuple[Path, Path]:
    """兼容独立诊断和推理入口，按当前角色包的声明定位权重。"""
    from backend.core.character_pack import resolve_active_character_pack, resolve_pack_gsv_weights
    from backend.core.config_manager import load_user_config
    pack = resolve_active_character_pack(load_user_config())
    gpt, sovits = resolve_pack_gsv_weights(pack, layout or resolve_engine_layout())
    if gpt is None or sovits is None:
        raise FileNotFoundError("当前角色包缺少 GPT-SoVITS 权重")
    return gpt, sovits


ASR_PACKAGES = ("funasr", "av", "torch", "torchaudio")


def bundled_asr_layout(gsv_root: Optional[Path]) -> Optional[EngineLayout]:
    if gsv_root:
        layout = resolve_engine_layout(gsv_root=gsv_root)
        packages = layout.python_exe.parent / "Lib/site-packages"
        if nonempty_file(layout.python_exe) and all((packages / name).is_dir() for name in ASR_PACKAGES):
            return layout
    return None


def asr_model_candidates(gsv_root: Optional[Path], *, app_root: Optional[Path] = None) -> list[Path]:
    candidates = [ASR_MODELS_DIR if app_root is None else app_root / "data/models/asr"]
    if gsv_root is not None:
        candidates.append(gsv_root / "tools" / "asr" / "models")
    candidates.append((app_root or APP_ROOT).parent / "VOICE/GPT-SoVITS-v2pro-20250604/tools/asr/models")
    return list(dict.fromkeys(candidates))


def asr_has_install_script(directory: Path) -> bool:
    # The offline loader rejects these because older FunASR releases run pip automatically.
    return any((directory / name / "requirements.txt").exists() for name in ASR_MODEL_FILES)


def resolve_asr_models_dir(layout: Optional[EngineLayout] = None, *, configured_root: str | None = None) -> Optional[Path]:
    """发现本地离线 FunASR 三件套模型目录（优先应用内置 data/models/asr，其次引擎目录）。"""
    gsv_root = layout.gsv_root if layout is not None else discover_gsv_root(APP_ROOT, configured_root)
    for cand in asr_model_candidates(gsv_root):
        if asr_has_install_script(cand):
            continue
        if all(nonempty_file(cand / name / file) for name, files in ASR_MODEL_FILES.items() for file in files):
            return cand.resolve()
    return None


def resolve_embedding_model_dir() -> Optional[Path]:
    """发现本地 CPU ONNX 中文向量模型目录（要求包含 model*.onnx 与 tokenizer.json）。"""
    if not EMBEDDING_MODELS_DIR.is_dir():
        return None
    preferred = EMBEDDING_MODELS_DIR / "bge-small-zh-v1.5-int8"
    search_dirs = [preferred] + sorted(p for p in EMBEDDING_MODELS_DIR.iterdir() if p.is_dir() and p != preferred)
    for d in search_dirs:
        if not d.is_dir():
            continue
        has_tok = (d / "tokenizer.json").is_file()
        has_onnx = (d / "model_quantized.onnx").is_file() or (d / "model.onnx").is_file() or any(d.glob("*.onnx"))
        if has_tok and has_onnx:
            return d.resolve()
    return None


def resolve_stage_player_exe(app_root: Path = APP_ROOT) -> Optional[Path]:
    """发现 YousaStage Unity 播放器可执行文件（环境变量覆盖优先）。"""
    candidates: list[Path] = []
    env_exe = os.environ.get("YTAVERN_STAGE_PLAYER", "").strip()
    if env_exe:
        candidates.append(Path(env_exe))
    candidates.append(app_root / ".runtime" / "stage_player" / "YousaStage.exe")
    for cand in candidates:
        resolved = cand.resolve()
        if resolved.is_file():
            return resolved
    return None


def is_ascii_path(path: Path = APP_ROOT) -> bool:
    try:
        str(path).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def ensure_app_dirs() -> None:
    for d in (
        DATA_DIR,
        CHAR_DIR,
        PRESETS_DIR,
        WORLD_INFO_DIR,
        EMOTIONS_DIR,
        SOUNDBOARD_DIR,
        THEMES_DIR,
        MODELS_DATA_DIR,
        ASR_MODELS_DIR,
        EMBEDDING_MODELS_DIR,
        BUILTIN_STAGE_DIR,
        BUILTIN_STAGE_OUTFITS_DIR,
        BUILTIN_STAGE_MOTIONS_DIR,
        USER_DATA_DIR,
        PLUGINS_DIR,
        PLUGIN_DATA_DIR,
        AUDIO_CACHE_DIR,
        EXPORTS_DIR,
        TMP_DIR,
        GATHER_CACHE_DIR,
        CUSTOM_THEMES_DIR,
        UPLOADS_DIR,
        LOGS_DIR,
        OVERRIDES_DIR,
        OVERRIDES_CHAR_DIR,
        OVERRIDES_PRESETS_DIR,
        OVERRIDES_WORLD_INFO_DIR,
        OVERRIDES_EMOTIONS_DIR,
        USER_STAGE_DIR,
        USER_STAGE_OUTFITS_DIR,
        USER_STAGE_MOTIONS_DIR,
    ):
        d.mkdir(parents=True, exist_ok=True)


def configure_offline_and_loopback_env(layout: EngineLayout) -> None:
    """强制隔离离线缓存与本地回环代理旁路，绝不依赖宿主全局环境变量或污染 C 盘。"""
    cache_root = TMP_DIR / "cache"
    for sub in ("hf", "torch", "modelscope", "mpl", "numba", "fast_langdetect"):
        (cache_root / sub).mkdir(parents=True, exist_ok=True)

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["MODELSCOPE_OFFLINE"] = "1"
    os.environ["bert_path"] = str(layout.bert_dir)
    os.environ["HF_HOME"] = str(cache_root / "hf")
    os.environ["TORCH_HOME"] = str(cache_root / "torch")
    os.environ["MODELSCOPE_CACHE"] = str(cache_root / "modelscope")
    os.environ["MPLCONFIGDIR"] = str(cache_root / "mpl")
    os.environ["NUMBA_CACHE_DIR"] = str(cache_root / "numba")

    nltk_dir = layout.gsv_root / "runtime" / "nltk_data"
    if nltk_dir.is_dir():
        os.environ["NLTK_DATA"] = str(nltk_dir)

    ftlang_dir = layout.gsv_root / "GPT_SoVITS" / "pretrained_models" / "fast_langdetect"
    os.environ["FTLANG_CACHE"] = str(ftlang_dir if ftlang_dir.is_dir() else (cache_root / "fast_langdetect"))

    runtime_dir = layout.gsv_root / "runtime"
    if runtime_dir.is_dir():
        current_path = os.environ.get("PATH", "")
        path_parts = [p for p in current_path.split(os.pathsep) if p]
        rt_str = str(runtime_dir)
        lib_bin = str(runtime_dir / "Library" / "bin")
        prepended = [p for p in (rt_str, lib_bin) if Path(p).is_dir() and p not in path_parts]
        if prepended:
            os.environ["PATH"] = os.pathsep.join(prepended + path_parts)

    existing_no_proxy = os.environ.get("no_proxy", os.environ.get("NO_PROXY", ""))
    parts = [p.strip() for p in existing_no_proxy.split(",") if p.strip()]
    for host in ("127.0.0.1", "localhost", "::1"):
        if host not in parts:
            parts.append(host)
    joined = ",".join(parts)
    os.environ["no_proxy"] = joined
    os.environ["NO_PROXY"] = joined


def inject_gsv_sys_path(layout: EngineLayout) -> None:
    """将 GPT-SoVITS 所需模块路径追加到 sys.path 尾部，保障 backend.* 命名空间优先不冲突。"""
    app_str = str(APP_ROOT)
    if app_str not in sys.path:
        sys.path.insert(0, app_str)

    # Moved Windows bundles can retain the original installation's six
    # absolute entries in users.pth. Clear only those import roots. Keeping the
    # old tools or BigVGAN directory can mix modules from two installations.
    folders = ("", "GPT_SoVITS", "GPT_SoVITS/BigVGAN", "tools", "tools/asr", "tools/uvr5")
    paths = [(entry, Path(os.path.abspath(entry))) for entry in sys.path]
    candidates = set()
    for _, path in paths:
        if path.anchor.startswith(("\\\\", "//")):
            continue
        for folder in folders:
            if not folder or path.match(folder):
                candidates.add(path if not folder else path.parents[folder.count("/")])
    stale = {root for root in candidates if root != layout.gsv_root
             and (root / "GPT_SoVITS/TTS_infer_pack/TTS.py").is_file()}
    excluded = {root / folder for root in stale for folder in folders}
    sys.path[:] = [entry for entry, path in paths if path not in excluded or entry == app_str]
    present = {Path(os.path.abspath(entry)) for entry in sys.path}
    for folder in folders:
        directory = layout.gsv_root / folder
        if directory.is_dir() and directory not in present:
            sys.path.append(str(directory))


@contextmanager
def gsv_working_dir(layout: EngineLayout) -> Iterator[Path]:
    """在受控上下文内切换至 GSV 根目录加载模型（避开 sv.py / chinese2.py / i18n.py 相对路径及跨盘符问题）。"""
    prev_cwd = os.getcwd()
    try:
        os.chdir(str(layout.gsv_root))
        yield layout.gsv_root
    finally:
        os.chdir(prev_cwd)
