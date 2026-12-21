# -*- coding: utf-8 -*-
"""筛选并清洗语音语料并预提取 CosyVoice 3 LoRA 训练/验证特征（支持任意说话人）。

硬性约束：
1. 对每条样本校验指定的隔离场次（`--held-out`），禁止任何留出样本进入训练集或验证集。
2. 排除推理保留参考音（`--reserved-ref-files` / `--reserved-ref-texts`），防止评估参考音泄漏。
3. 支持完整 QA 元数据表与最小通用表（`path,text`），直接写入 `dataset_feats.pt` 与 `dataset_manifest.json`。
"""
from __future__ import annotations

import argparse
import collections
import csv
import difflib
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import soundfile as sf
import torch

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.core.character_pack import list_character_packs
from backend.core.paths import USER_DATA_DIR

RUNTIME_DIR = ROOT_DIR / (os.environ.get("YTAVERN_COSYVOICE_RUNTIME") or ".runtime/voice")
UPSTREAM_DIR = RUNTIME_DIR / "upstream"
MATCHA_DIR = UPSTREAM_DIR / "third_party" / "Matcha-TTS"
MODEL_DIR = RUNTIME_DIR / "models" / "Fun-CosyVoice3-0.5B-2512"
DEFAULT_CSV = Path(os.environ.get("YTAVERN_DATASET_DIR") or "datasets") / "metadata.csv"
DEFAULT_OUT_DIR = USER_DATA_DIR / "refactor/voice/lora-run-01/dataset"

INSTRUCT_TEXT = "You are a helpful assistant.<|endofprompt|>"


def _default_training_exclusions() -> dict[str, tuple[str, ...]]:
    """Read the defaults for legacy helper callers from this distribution's built-in pack."""
    default = next((pack for pack in list_character_packs(ROOT_DIR, user_data_dir=None) if pack.is_default_pack), None)
    exclusions = {}
    for key, values in (default.training_exclusions if default else {}).items():
        if not isinstance(values, list) or not all(isinstance(value, str) and value.strip() for value in values):
            raise ValueError(f"training_exclusions.{key} must contain nonempty strings")
        exclusions[key] = tuple(values)
    return exclusions


_EXCLUSIONS = _default_training_exclusions()
HELD_OUT_STEMS = _EXCLUSIONS.get("held_out_stems", ())
RESERVED_REF_FILES = _EXCLUSIONS.get("reserved_files", ())
RESERVED_REF_TEXT_SUBSTRINGS = _EXCLUSIONS.get("reserved_substrings", ())

_ASCII_PUNCT_MAP = str.maketrans({
    ",": "，",
    "?": "？",
    "!": "！",
    ":": "：",
    ";": "；",
})


def parse_csv_arg(raw: str) -> Tuple[str, ...]:
    """将逗号分隔的 CLI 参数拆分为去空白非空元组（仅按 ASCII 逗号分隔以保留中文标点）。"""
    return tuple(item.strip() for item in (raw or "").split(",") if item.strip())


def workshop_guards(guard_path: Path, table: Path, root: Path):
    """Catch accidental changes to reviewed clips before using GPU time."""
    from backend.plugins.paths import safe_path
    from tools.character_lab.project import document, require, strings
    from tools.character_lab.voice import audio_digest

    guards = document(guard_path)
    require(guards["version"] == 1 and guards["train"], "不支持的工坊数据或制作组为空")
    require(audio_digest(table) == guards["metadata_sha256"], "CSV 已变化，请回到工坊核听并重新切片")
    with table.open("r", encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    require(len(rows) == len(guards["train"]), "CSV 样本数不匹配")
    for row, item in zip(rows, guards["train"]):
        name = row["path"]
        require(name == item["path"] and name.startswith("train/") and row["text"] == item["text"],
                "CSV 出现未登记的路径或逐字稿")
        path = safe_path(root.resolve(), name)
        require(path.is_file() and audio_digest(path) == item["sha256"], f"WAV {name} 已变化，请重新核听")
    return (tuple(strings(guards["held_out"], "held_out")),
            tuple(strings(guards["reserved_ref_files"], "reserved_ref_files")),
            tuple(normalize_zh_text(v) for v in strings(guards["reserved_ref_texts"], "reserved_ref_texts")))


def resolve_wav_path(raw_path: str, base_dir: Optional[Path] = None) -> Path:
    """解析 WAV 路径：相对路径按 base_dir 展开，绝对路径保持原样。"""
    cleaned = (raw_path or "").strip()
    p = Path(cleaned)
    if not p.is_absolute() and base_dir is not None:
        return (base_dir / p).resolve()
    return p


def _parse_optional_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return float(s)


def assert_not_held_out(value: str, held_out_stems: Sequence[str] = HELD_OUT_STEMS) -> None:
    """命中留出场次隔离关键词时立即报错终止。"""
    lowered = (value or "").lower()
    for stem in held_out_stems:
        token = (stem or "").strip().lower()
        if token and token in lowered:
            raise RuntimeError(f"命中独立留出场次隔离红线 ({stem})：{value}")


def normalize_zh_text(text: str) -> str:
    """将半角中式标点规范为全角并清除多余空白，适配 CosyVoice 3 文本规范化习惯。"""
    cleaned = text.strip().translate(_ASCII_PUNCT_MAP)
    cleaned = re.sub(r"\s+", " ", cleaned)
    # 清除汉字及中文全角标点前后紧邻的多余空格
    cleaned = re.sub(r"(?<=[\u4e00-\u9fff，。？！：；、])\s+", "", cleaned)
    cleaned = re.sub(r"\s+(?=[\u4e00-\u9fff，。？！：；、])", "", cleaned)
    return cleaned.strip()


def compute_asr_similarity(funasr_text: str, whisper_text: str) -> float:
    """仅保留中英文与数字字符后计算双模型转写文本相似度。"""
    a = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", funasr_text or "")
    b = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", whisper_text or "")
    if not a and not b:
        return 0.0
    return float(difflib.SequenceMatcher(None, a, b).ratio())


def is_heavy_laughter(text: str) -> bool:
    """过滤长串爆笑/哄笑切片，避免声学噪声污染正常说话声线。"""
    return bool(re.search(r"哈{4,}|呵{4,}|嘿{4,}", text))


def is_reserved_ref(
    path_or_file: str,
    norm_text: str,
    *,
    reserved_files: Sequence[str] = RESERVED_REF_FILES,
    reserved_substrings: Sequence[str] = RESERVED_REF_TEXT_SUBSTRINGS,
) -> bool:
    norm_path = (path_or_file or "").replace("\\", "/")
    if any(fn and fn in norm_path for fn in reserved_files):
        return True
    if any(sub and sub in norm_text for sub in reserved_substrings):
        return True
    return False


def curate_rows(
    rows: Sequence[Dict[str, str]],
    *,
    base_dir: Optional[Path] = None,
    speaker_id: str = "spk",
    held_out_stems: Sequence[str] = (),
    reserved_files: Sequence[str] = (),
    reserved_substrings: Sequence[str] = (),
    min_dur: float = 2.5,
    max_dur: float = 10.5,
    min_snr: float = 20.0,
    min_sv: float = 0.82,
    min_asr_sim: float = 0.75,
    val_ratio: float = 0.07,
    seed: int = 20261124,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """对语料索引做安全性校验、留出隔离、质量分级与确定性分层切分。"""
    rejection_counts: collections.Counter[str] = collections.Counter()
    reserved_excluded: List[Dict[str, str]] = []
    curated: List[Dict[str, Any]] = []
    norm_changed_count = 0
    spk_clean = re.sub(r"[^A-Za-z0-9_-]+", "_", (speaker_id or "spk").strip()) or "spk"

    for row in rows:
        raw_path = (row.get("path") or row.get("wav_path") or "").strip()
        for val in (row.get("date", ""), row.get("part", ""), row.get("file", ""), raw_path):
            assert_not_held_out(val, held_out_stems=held_out_stems)

        raw_text = row.get("final_text") if row.get("final_text") not in (None, "") else row.get("text", "")
        norm_text = normalize_zh_text(raw_text or "")
        if norm_text != (raw_text or "").strip():
            norm_changed_count += 1

        wav_path = resolve_wav_path(raw_path, base_dir=base_dir) if raw_path else Path("")
        file_name = (row.get("file") or "").strip() or wav_path.name
        date = (row.get("date") or "").strip() or "default"
        part = (row.get("part") or "").strip() or "p01"
        source = (row.get("source") or "").strip() or "raw_dry"

        if is_reserved_ref(
            f"{raw_path} {file_name}",
            norm_text,
            reserved_files=reserved_files,
            reserved_substrings=reserved_substrings,
        ):
            rejection_counts["reserved_ref"] += 1
            reserved_excluded.append({"file": file_name, "date": date, "text": norm_text})
            continue

        if not raw_path or not wav_path.is_file():
            rejection_counts["missing_audio"] += 1
            continue

        dur_opt = _parse_optional_float(row.get("dur_s"))
        dur_s = dur_opt if dur_opt is not None else float(sf.info(str(wav_path)).duration)
        snr_db = _parse_optional_float(row.get("snr_db"))
        acc_db = _parse_optional_float(row.get("acc_db"))
        global_sv = _parse_optional_float(row.get("global_sv"))

        funasr_txt = (row.get("funasr") or "").strip()
        whisper_txt = (row.get("whisper") or "").strip()
        asr_sim: Optional[float] = (
            compute_asr_similarity(funasr_txt, whisper_txt) if (funasr_txt and whisper_txt) else None
        )

        if not (min_dur <= dur_s <= max_dur):
            rejection_counts["dur_out_of_range"] += 1
            continue
        if snr_db is not None and snr_db < min_snr:
            rejection_counts["low_snr"] += 1
            continue
        if global_sv is not None and global_sv < min_sv:
            rejection_counts["low_sv"] += 1
            continue
        if asr_sim is not None and asr_sim < min_asr_sim:
            rejection_counts["low_asr_sim"] += 1
            continue
        if is_heavy_laughter(norm_text):
            rejection_counts["heavy_laughter"] += 1
            continue
        if len(norm_text) < 4:
            rejection_counts["short_text"] += 1
            continue

        flow_clean = bool(
            (snr_db is None or snr_db >= 22.0)
            and (global_sv is None or global_sv >= 0.84)
            and (source == "raw_dry" or acc_db is None or acc_db <= -21.0)
        )

        curated.append({
            "date": date,
            "part": part,
            "file": file_name,
            "source": source,
            "grade": row.get("grade", ""),
            "dur_s": round(float(dur_s), 4),
            "snr_db": snr_db,
            "acc_db": acc_db,
            "global_sv": global_sv,
            "asr_sim": round(asr_sim, 4) if asr_sim is not None else None,
            "flow_clean": flow_clean,
            "text": norm_text,
            "wav_path": str(wav_path),
        })

    # 确定性分层切分：按 (date, flow_clean) 分桶，每桶取 val_ratio（非空桶至少 2 条）入验证集
    rng = random.Random(int(seed))
    buckets: Dict[Tuple[str, bool], List[Dict[str, Any]]] = collections.defaultdict(list)
    for item in curated:
        buckets[(item["date"], item["flow_clean"])].append(item)

    for key in sorted(buckets.keys()):
        bucket = buckets[key]
        bucket.sort(key=lambda x: (x["part"], x["file"]))
        rng.shuffle(bucket)
        if val_ratio <= 0.0:
            n_val = 0
        elif len(bucket) > 2:
            n_val = max(2, round(len(bucket) * float(val_ratio)))
        elif len(bucket) == 2:
            n_val = 1
        else:
            n_val = 0
        for idx, item in enumerate(bucket):
            item["split"] = "val" if idx < n_val else "train"

    # 全局确定性排序并赋予唯一 sample id
    curated.sort(key=lambda x: (0 if x["split"] == "train" else 1, x["date"], x["part"], x["file"]))
    for i, item in enumerate(curated):
        item["id"] = f"{spk_clean}_{i:04d}"

    stats = {
        "speaker_id": spk_clean,
        "held_out_stems_excluded": list(held_out_stems),
        "total_csv_rows": len(rows),
        "held_out_leak_count": 0,
        "text_normalized_changed": norm_changed_count,
        "reserved_excluded_count": len(reserved_excluded),
        "reserved_excluded": reserved_excluded,
        "rejection_counts": dict(rejection_counts),
        "llm_clean_count": len(curated),
        "llm_clean_dur_min": round(sum(x["dur_s"] for x in curated) / 60.0, 2),
        "flow_clean_count": sum(1 for x in curated if x["flow_clean"]),
        "flow_clean_dur_min": round(sum(x["dur_s"] for x in curated if x["flow_clean"]) / 60.0, 2),
        "train_count": sum(1 for x in curated if x["split"] == "train"),
        "val_count": sum(1 for x in curated if x["split"] == "val"),
        "flow_train_count": sum(1 for x in curated if x["split"] == "train" and x["flow_clean"]),
        "flow_val_count": sum(1 for x in curated if x["split"] == "val" and x["flow_clean"]),
        "by_date_split": {
            d: {
                "train": sum(1 for x in curated if x["date"] == d and x["split"] == "train"),
                "val": sum(1 for x in curated if x["date"] == d and x["split"] == "val"),
                "flow_train": sum(1 for x in curated if x["date"] == d and x["split"] == "train" and x["flow_clean"]),
                "flow_val": sum(1 for x in curated if x["date"] == d and x["split"] == "val" and x["flow_clean"]),
            }
            for d in sorted({x["date"] for x in curated})
        },
        "by_source": dict(collections.Counter(x["source"] for x in curated)),
    }
    return curated, stats


def extract_features(
    curated: List[Dict[str, Any]],
    out_dir: Path,
    *,
    runtime_dir: Path = RUNTIME_DIR,
    model_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """使用本地锁定特征提取链将全量清洗语料抽出并落盘。"""
    os.environ.pop("onnx_path", None)
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    from backend.voice.cosyvoice3 import configure_offline_caches  # noqa: E402

    rt_dir = Path(runtime_dir).resolve()
    up_dir = rt_dir / "upstream"
    ma_dir = up_dir / "third_party" / "Matcha-TTS"
    mdl_dir = (Path(model_dir) if model_dir is not None else (rt_dir / "models" / "Fun-CosyVoice3-0.5B-2512")).resolve()

    configure_offline_caches(rt_dir)
    for p in (str(ma_dir), str(up_dir)):
        if p not in sys.path:
            sys.path.insert(0, p)

    import onnxruntime
    import torchaudio
    import torchaudio.compliance.kaldi as kaldi
    import whisper
    from hyperpyyaml import load_hyperpyyaml

    yaml_path = mdl_dir / "cosyvoice3.yaml"
    with yaml_path.open("r", encoding="utf-8") as f:
        configs = load_hyperpyyaml(
            f,
            overrides={
                "qwen_pretrain_path": str(mdl_dir / "CosyVoice-BlankEN"),
                "llm": None,
                "flow": None,
                "hift": None,
                "hifigan": None,
            },
        )
    tokenizer = configs["get_tokenizer"]()
    feat_extractor = configs["feat_extractor"]
    allowed_special = configs["allowed_special"]

    opts = onnxruntime.SessionOptions()
    opts.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL
    opts.intra_op_num_threads = 2
    campplus = onnxruntime.InferenceSession(
        str(mdl_dir / "campplus.onnx"), sess_options=opts, providers=["CPUExecutionProvider"]
    )
    tok_providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if torch.cuda.is_available() else ["CPUExecutionProvider"]
    try:
        speech_tok = onnxruntime.InferenceSession(str(mdl_dir / "speech_tokenizer_v3.onnx"), sess_options=opts, providers=tok_providers)
    except Exception:
        speech_tok = onnxruntime.InferenceSession(str(mdl_dir / "speech_tokenizer_v3.onnx"), sess_options=opts, providers=["CPUExecutionProvider"])

    tok_active_providers = speech_tok.get_providers()
    tok_in_feat = speech_tok.get_inputs()[0].name
    tok_in_len = speech_tok.get_inputs()[1].name
    camp_in = campplus.get_inputs()[0].name

    instruct_token = torch.tensor(tokenizer.encode(INSTRUCT_TEXT, allowed_special=allowed_special), dtype=torch.int64)

    resamplers_24k: Dict[int, torchaudio.transforms.Resample] = {}
    resamplers_16k: Dict[int, torchaudio.transforms.Resample] = {}

    samples: List[Dict[str, Any]] = []
    skipped_short_tok = 0
    t0 = time.perf_counter()

    for idx, item in enumerate(curated, start=1):
        wav_path = Path(item["wav_path"])
        audio_np, sr = sf.read(str(wav_path), dtype="float32")
        if audio_np.ndim == 2:
            audio_np = audio_np.mean(axis=1)
        wav_t = torch.from_numpy(audio_np).unsqueeze(0)
        peak = float(wav_t.abs().max())
        if peak > 1.0:
            wav_t = wav_t / peak

        if sr not in resamplers_24k and sr != 24000:
            resamplers_24k[sr] = torchaudio.transforms.Resample(sr, 24000)
        if sr not in resamplers_16k and sr != 16000:
            resamplers_16k[sr] = torchaudio.transforms.Resample(sr, 16000)

        wav_24k = resamplers_24k[sr](wav_t) if sr != 24000 else wav_t
        rem = wav_24k.shape[1] % 960
        if rem != 0:
            wav_24k = torch.cat([wav_24k, torch.zeros(1, 960 - rem)], dim=1)
        speech_feat = feat_extractor(wav_24k).squeeze(0).transpose(0, 1).contiguous().float()  # (Lm, 80)

        wav_16k = resamplers_16k[sr](wav_t) if sr != 16000 else wav_t
        mel_128 = whisper.log_mel_spectrogram(wav_16k, n_mels=128)
        toks = speech_tok.run(
            None,
            {
                tok_in_feat: mel_128.cpu().numpy(),
                tok_in_len: np.array([mel_128.shape[2]], dtype=np.int32),
            },
        )[0].flatten().tolist()

        aligned_tok_len = min(len(toks), speech_feat.shape[0] // 2)
        if aligned_tok_len < 20:
            skipped_short_tok += 1
            continue
        speech_token = torch.tensor(toks[:aligned_tok_len], dtype=torch.int64)
        speech_feat = speech_feat[: aligned_tok_len * 2]
        assert speech_feat.shape[0] == 2 * speech_token.numel(), (
            f"特征帧数不对齐：{speech_feat.shape[0]} != 2 * {speech_token.numel()}"
        )

        fbank = kaldi.fbank(wav_16k, num_mel_bins=80, dither=0, sample_frequency=16000)
        fbank = fbank - fbank.mean(dim=0, keepdim=True)
        emb = campplus.run(None, {camp_in: fbank.unsqueeze(0).numpy()})[0].flatten()
        embedding = torch.tensor(emb, dtype=torch.float32)

        text_token = torch.tensor(tokenizer.encode(item["text"], allowed_special=allowed_special), dtype=torch.int64)

        samples.append({
            "id": item["id"],
            "split": item["split"],
            "flow_clean": item["flow_clean"],
            "date": item["date"],
            "part": item["part"],
            "source": item["source"],
            "dur_s": item["dur_s"],
            "snr_db": item["snr_db"],
            "acc_db": item["acc_db"],
            "global_sv": item["global_sv"],
            "asr_sim": item["asr_sim"],
            "wav_path": item["wav_path"],
            "text": item["text"],
            "text_token": text_token,
            "instruct_token": instruct_token.clone(),
            "speech_token": speech_token,
            "speech_feat": speech_feat.to(torch.float16),
            "embedding": embedding,
        })

        if idx % 50 == 0 or idx == len(curated):
            elapsed = time.perf_counter() - t0
            rate = idx / max(elapsed, 1e-6)
            eta = (len(curated) - idx) / max(rate, 1e-6)
            print(f"[extract] {idx}/{len(curated)} ({elapsed:.1f}s, {rate:.2f} clips/s, ETA {eta:.0f}s)", flush=True)

    out_dir.mkdir(parents=True, exist_ok=True)
    feats_path = out_dir / "dataset_feats.pt"
    torch.save(samples, str(feats_path))

    total_sec = time.perf_counter() - t0
    return {
        "extracted_count": len(samples),
        "skipped_short_tok": skipped_short_tok,
        "speech_tokenizer_providers": tok_active_providers,
        "extract_total_sec": round(total_sec, 2),
        "per_sample_sec": round(total_sec / max(1, len(samples)), 3),
        "feats_path": str(feats_path),
        "feats_mb": round(feats_path.stat().st_size / (1024 ** 2), 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--guards", type=Path, help="工坊生成的 guards.json，校验 CSV、音频和留出隔离")
    parser.add_argument("--curate-only", action="store_true", help="仅检查清洗和划分结果，保留门槛，不提取特征")
    parser.add_argument("--audio-root", type=Path, default=None, help="相对路径解析根目录（默认使用 CSV 所在目录）")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--speaker-id", type=str, default="spk")
    parser.add_argument("--held-out", type=str, default="", help="逗号分隔的留出场次隔离关键词，禁止进入 train/val")
    parser.add_argument("--reserved-ref-files", type=str, default="", help="逗号分隔的保留参考音文件名，禁止进入 train/val")
    parser.add_argument("--reserved-ref-texts", type=str, default="", help="逗号分隔的保留参考音文本子串，禁止进入 train/val")
    parser.add_argument("--min-dur", type=float, default=2.5)
    parser.add_argument("--max-dur", type=float, default=10.5)
    parser.add_argument("--min-snr", type=float, default=20.0)
    parser.add_argument("--min-sv", type=float, default=0.82)
    parser.add_argument("--min-asr-sim", type=float, default=0.75)
    parser.add_argument("--val-ratio", type=float, default=0.07)
    parser.add_argument("--seed", type=int, default=20261124)
    parser.add_argument("--min-llm-samples", type=int, default=80)
    parser.add_argument("--min-flow-samples", type=int, default=60)
    parser.add_argument("--runtime-dir", type=Path, default=RUNTIME_DIR)
    parser.add_argument("--model-dir", type=Path, default=None)
    args = parser.parse_args()

    audio_root = args.audio_root if args.audio_root is not None else args.csv.resolve().parent
    held_out_stems = parse_csv_arg(args.held_out)
    reserved_files = parse_csv_arg(args.reserved_ref_files)
    reserved_texts = parse_csv_arg(args.reserved_ref_texts)
    if args.guards:
        held, files, texts = workshop_guards(args.guards, args.csv, audio_root)
        held_out_stems += held
        reserved_files += files
        reserved_texts += texts

    with args.csv.open("r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    curated, curate_stats = curate_rows(
        rows,
        base_dir=audio_root,
        speaker_id=args.speaker_id,
        held_out_stems=held_out_stems,
        reserved_files=reserved_files,
        reserved_substrings=reserved_texts,
        min_dur=args.min_dur,
        max_dur=args.max_dur,
        min_snr=args.min_snr,
        min_sv=args.min_sv,
        min_asr_sim=args.min_asr_sim,
        val_ratio=args.val_ratio,
        seed=args.seed,
    )
    print(f"[curate] spk={curate_stats['speaker_id']}, llm_clean={curate_stats['llm_clean_count']} ({curate_stats['llm_clean_dur_min']} min), "
          f"flow_clean={curate_stats['flow_clean_count']} ({curate_stats['flow_clean_dur_min']} min), "
          f"train={curate_stats['train_count']}, val={curate_stats['val_count']}", flush=True)

    if args.curate_only:
        print(json.dumps({k: curate_stats[k] for k in (
            "rejection_counts", "train_count", "val_count", "flow_train_count", "flow_val_count", "by_date_split"
        )}, ensure_ascii=False), flush=True)
    if curate_stats["llm_clean_count"] < args.min_llm_samples or curate_stats["flow_clean_count"] < args.min_flow_samples:
        raise RuntimeError(
            f"可用语料数量低于阈值：llm={curate_stats['llm_clean_count']} (<{args.min_llm_samples}), "
            f"flow={curate_stats['flow_clean_count']} (<{args.min_flow_samples})"
        )

    if args.guards and min(curate_stats["flow_train_count"], curate_stats["flow_val_count"]) == 0:
        raise RuntimeError("训练集或验证集为空，请补充同一制作来源的独立短句并重新检查分组")
    if args.curate_only:
        return

    extract_stats = extract_features(
        curated,
        args.out_dir,
        runtime_dir=args.runtime_dir,
        model_dir=args.model_dir,
    )
    manifest = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "source_csv": str(args.csv),
        "audio_root": str(audio_root),
        "speaker_id": curate_stats["speaker_id"],
        "held_out_stems_excluded": list(held_out_stems),
        "reserved_ref_files": list(reserved_files),
        "reserved_ref_texts": list(reserved_texts),
        "instruct_text": INSTRUCT_TEXT,
        "curate": curate_stats,
        "extract": extract_stats,
    }
    manifest_path = args.out_dir / "dataset_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] manifest={manifest_path}", flush=True)


if __name__ == "__main__":
    main()
