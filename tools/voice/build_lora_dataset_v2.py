# -*- coding: utf-8 -*-
"""基于 v1 预提特征进行声学/语速/完整句/干净度精筛，生成 LoRA v2 净化数据集（支持任意说话人）。

硬性约束：
1. 对每条样本再次校验隔离场次（`--held-out`）及保留参考音（`--reserved-ref-*`，未传入时尝试从同目录 `dataset_manifest.json` 继承）。
2. 严格保留原 split（train / val）绝不跨集重划分，杜绝验证集泄漏。
3. 复用 v1 已提取好的 speech_token / speech_feat / embedding / text_token，零额外提特征耗时。
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import soundfile as sf
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_lora_dataset import (  # noqa: E402
    assert_not_held_out,
    is_reserved_ref,
    parse_csv_arg,
    resolve_wav_path,
)

from backend.core.paths import USER_DATA_DIR

DEFAULT_SRC_PT = USER_DATA_DIR / "refactor/voice/lora-run-01/dataset/dataset_feats.pt"
DEFAULT_OUT_DIR = USER_DATA_DIR / "refactor/voice/lora-run-02/dataset"

_COMPLETE_ENDINGS = set("。？！…~～")
_NOISY_INTERJECTION_RE = re.compile(r"嗯哼|双下巴|哈{3,}|呵{3,}")
_ZH_ALNUM_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def compute_chars_per_sec(text: str, dur_s: float) -> float:
    n_chars = len(_ZH_ALNUM_RE.findall(text or ""))
    return float(n_chars) / max(float(dur_s), 1e-6)


def analyze_wav_cleanliness(wav_path: Path | str, text: str, dur_s: float) -> Dict[str, Any]:
    """对音频做 -20 dBFS RMS 归一化并测量底噪 p10、8 kHz 以上毛刺占比与语速/完整句指标。"""
    audio, sr = sf.read(str(wav_path), dtype="float32")
    if audio.ndim == 2:
        audio = audio.mean(axis=1)
    if audio.size == 0 or not np.isfinite(audio).all():
        raise ValueError(f"音频为空或包含非有限样本：{wav_path}")

    rms_all = float(np.sqrt(np.mean(audio ** 2) + 1e-12))
    target_rms = 10.0 ** (-20.0 / 20.0)
    x_norm = audio * (target_rms / max(rms_all, 1e-12))

    frame = max(1, int(0.02 * sr))
    hop = max(1, frame // 2)
    starts = range(0, max(1, len(x_norm) - frame + 1), hop)
    frame_rms = np.array(
        [float(np.sqrt(np.mean(x_norm[i : i + frame] ** 2) + 1e-12)) for i in starts],
        dtype=np.float64,
    )
    frame_db = 20.0 * np.log10(np.maximum(frame_rms, 1e-12))
    p10_db = float(np.percentile(frame_db, 10))

    fft_mag = np.abs(np.fft.rfft(x_norm))
    freqs = np.fft.rfftfreq(len(x_norm), d=1.0 / float(sr))
    total_energy = float(np.sum(fft_mag ** 2)) + 1e-12
    hf8k_pct = float(np.sum(fft_mag[freqs > 8000.0] ** 2) / total_energy) * 100.0

    cps = compute_chars_per_sec(text, dur_s)
    stripped = (text or "").strip()
    complete_end = bool(stripped) and (stripped[-1] in _COMPLETE_ENDINGS)
    noisy_interjection = bool(_NOISY_INTERJECTION_RE.search(stripped))

    return {
        "p10_db": round(p10_db, 2),
        "hf8k_pct": round(hf8k_pct, 3),
        "cps": round(cps, 3),
        "complete_end": complete_end,
        "noisy_interjection": noisy_interjection,
    }


def evaluate_v2_flags(
    sample: Dict[str, Any],
    metrics: Dict[str, Any],
) -> Tuple[bool, bool, List[str], List[str]]:
    """按 v2 净化标准判定样本是否进入 LLM v2 / Flow v2 子集，并返回拒收原因。"""
    snr_raw = sample.get("snr_db")
    acc_raw = sample.get("acc_db")
    sv_raw = sample.get("global_sv")
    snr_db = float(snr_raw) if snr_raw is not None else None
    acc_db = float(acc_raw) if acc_raw is not None else None
    global_sv = float(sv_raw) if sv_raw is not None else None
    source = str(sample.get("source", ""))
    p10_db = float(metrics["p10_db"])
    hf8k_pct = float(metrics["hf8k_pct"])
    cps = float(metrics["cps"])
    complete_end = bool(metrics["complete_end"])
    noisy_interjection = bool(metrics["noisy_interjection"])

    llm_reasons: List[str] = []
    if not complete_end:
        llm_reasons.append("incomplete_end")
    if noisy_interjection:
        llm_reasons.append("noisy_interjection")
    if snr_db is not None and snr_db < 22.0:
        llm_reasons.append("low_snr_lt22")
    if acc_db is not None and source != "raw_dry" and acc_db > -21.0:
        llm_reasons.append("bgm_acc_gt_neg21")
    if p10_db > -47.0:
        llm_reasons.append("high_noise_floor_p10")
    if hf8k_pct > 1.0:
        llm_reasons.append("high_hf8k")
    if not (2.3 <= cps <= 4.7):
        llm_reasons.append("cps_out_of_range")

    flow_reasons: List[str] = []
    if noisy_interjection:
        flow_reasons.append("noisy_interjection")
    if snr_db is not None and snr_db < 23.0:
        flow_reasons.append("low_snr_lt23")
    if global_sv is not None and global_sv < 0.84:
        flow_reasons.append("low_sv_lt084")
    if acc_db is not None and source != "raw_dry" and acc_db > -22.0:
        flow_reasons.append("bgm_acc_gt_neg22")
    if p10_db > -48.0:
        flow_reasons.append("high_noise_floor_p10")
    if hf8k_pct > 0.9:
        flow_reasons.append("high_hf8k")

    return len(llm_reasons) == 0, len(flow_reasons) == 0, llm_reasons, flow_reasons


def _summarize_subset(items: Sequence[Dict[str, Any]], key: str) -> Dict[str, Any]:
    sub = [x for x in items if bool(x.get(key, False))]
    tr = [x for x in sub if x["split"] == "train"]
    va = [x for x in sub if x["split"] == "val"]
    by_date = {
        d: {
            "train": sum(1 for x in tr if x["date"] == d),
            "val": sum(1 for x in va if x["date"] == d),
        }
        for d in sorted({x["date"] for x in sub})
    }
    return {
        "total": len(sub),
        "train": len(tr),
        "val": len(va),
        "dur_min": round(sum(float(x["dur_s"]) for x in sub) / 60.0, 2),
        "raw_dry": sum(1 for x in sub if x["source"] == "raw_dry"),
        "bs_roformer": sum(1 for x in sub if x["source"] == "bs_roformer"),
        "mean_cps": round(float(np.mean([float(x["cps"]) for x in sub])), 3) if sub else 0.0,
        "median_p10_db": round(float(np.median([float(x["p10_db"]) for x in sub])), 2) if sub else 0.0,
        "by_date_split": by_date,
    }


def _load_manifest_guards(src_pt: Path) -> Dict[str, Any]:
    """若同目录下存在一阶段 dataset_manifest.json，则读取其隔离与根目录元数据。"""
    mp = src_pt.parent / "dataset_manifest.json"
    if not mp.is_file():
        return {}
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except Exception:
        return {}


def build_v2_dataset(
    src_pt: Path,
    out_dir: Path,
    *,
    held_out_stems: Optional[Sequence[str]] = None,
    reserved_files: Optional[Sequence[str]] = None,
    reserved_substrings: Optional[Sequence[str]] = None,
    min_train_samples: int = 60,
    audio_root: Optional[Path] = None,
) -> Dict[str, Any]:
    sibling_manifest = _load_manifest_guards(src_pt)
    effective_held_out = (
        tuple(held_out_stems)
        if held_out_stems is not None
        else tuple(sibling_manifest.get("held_out_stems_excluded", ()))
    )
    effective_ref_files = (
        tuple(reserved_files)
        if reserved_files is not None
        else tuple(sibling_manifest.get("reserved_ref_files", ()))
    )
    effective_ref_texts = (
        tuple(reserved_substrings)
        if reserved_substrings is not None
        else tuple(sibling_manifest.get("reserved_ref_texts", ()))
    )
    effective_audio_root = audio_root
    if effective_audio_root is None and sibling_manifest.get("audio_root"):
        effective_audio_root = Path(str(sibling_manifest["audio_root"]))

    samples: List[Dict[str, Any]] = torch.load(str(src_pt), map_location="cpu", weights_only=True)
    llm_rej: collections.Counter[str] = collections.Counter()
    flow_rej: collections.Counter[str] = collections.Counter()

    t0 = time.perf_counter()
    updated: List[Dict[str, Any]] = []
    for idx, sample in enumerate(samples, start=1):
        for field in ("date", "part", "wav_path"):
            assert_not_held_out(str(sample.get(field, "")), held_out_stems=effective_held_out)
        if is_reserved_ref(
            str(sample.get("wav_path", "")),
            str(sample.get("text", "")),
            reserved_files=effective_ref_files,
            reserved_substrings=effective_ref_texts,
        ):
            raise RuntimeError(f"命中保留参考音隔离红线：{sample['id']} | {sample['wav_path']}")

        wav_path = resolve_wav_path(str(sample["wav_path"]), base_dir=effective_audio_root)
        metrics = analyze_wav_cleanliness(wav_path, str(sample["text"]), float(sample["dur_s"]))
        llm_ok, flow_ok, l_reasons, f_reasons = evaluate_v2_flags(sample, metrics)
        for r in l_reasons:
            llm_rej[r] += 1
        for r in f_reasons:
            flow_rej[r] += 1

        new_item = dict(sample)
        new_item["wav_path"] = str(wav_path)
        new_item.update(metrics)
        new_item["llm_v2_clean"] = llm_ok
        new_item["flow_v2_clean"] = flow_ok
        updated.append(new_item)

        if idx % 200 == 0 or idx == len(samples):
            print(f"[v2-curate] {idx}/{len(samples)} ({time.perf_counter() - t0:.1f}s)", flush=True)

    llm_summary = _summarize_subset(updated, "llm_v2_clean")
    flow_summary = _summarize_subset(updated, "flow_v2_clean")
    if llm_summary["train"] < min_train_samples or flow_summary["train"] < min_train_samples:
        raise RuntimeError(
            f"v2 净化后训练样本低于安全下限 {min_train_samples}：llm_train={llm_summary['train']}, flow_train={flow_summary['train']}"
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    out_pt = out_dir / "dataset_feats_v2.pt"
    torch.save(updated, str(out_pt))

    manifest = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "source_pt": str(src_pt),
        "held_out_stems_excluded": list(effective_held_out),
        "reserved_ref_files": list(effective_ref_files),
        "reserved_ref_texts": list(effective_ref_texts),
        "held_out_leak_count": 0,
        "reserved_ref_leak_count": 0,
        "total_source_samples": len(updated),
        "llm_v2_clean": llm_summary,
        "flow_v2_clean": flow_summary,
        "llm_rejection_counts": dict(llm_rej),
        "flow_rejection_counts": dict(flow_rej),
        "feats_v2_path": str(out_pt),
        "feats_v2_mb": round(out_pt.stat().st_size / (1024 ** 2), 2),
    }
    manifest_path = out_dir / "dataset_manifest_v2.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src-pt", type=Path, default=DEFAULT_SRC_PT)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--held-out", type=str, default=None, help="逗号分隔的留出场次隔离关键词；省略时读取同目录 dataset_manifest.json")
    parser.add_argument("--reserved-ref-files", type=str, default=None, help="逗号分隔的保留参考音文件名；省略时读取 dataset_manifest.json")
    parser.add_argument("--reserved-ref-texts", type=str, default=None, help="逗号分隔的保留参考音文本子串；省略时读取 dataset_manifest.json")
    parser.add_argument("--min-train-samples", type=int, default=60)
    parser.add_argument("--audio-root", type=Path, default=None)
    args = parser.parse_args()

    held_out = parse_csv_arg(args.held_out) if args.held_out is not None else None
    ref_files = parse_csv_arg(args.reserved_ref_files) if args.reserved_ref_files is not None else None
    ref_texts = parse_csv_arg(args.reserved_ref_texts) if args.reserved_ref_texts is not None else None

    manifest = build_v2_dataset(
        args.src_pt,
        args.out_dir,
        held_out_stems=held_out,
        reserved_files=ref_files,
        reserved_substrings=ref_texts,
        min_train_samples=args.min_train_samples,
        audio_root=args.audio_root,
    )
    l = manifest["llm_v2_clean"]
    f = manifest["flow_v2_clean"]
    print(
        f"[v2-done] llm_v2_clean={l['total']} (train={l['train']}, val={l['val']}, raw={l['raw_dry']}, "
        f"{l['dur_min']}m, mean_cps={l['mean_cps']}, p10_med={l['median_p10_db']}dB) | "
        f"flow_v2_clean={f['total']} (train={f['train']}, val={f['val']}, raw={f['raw_dry']}, "
        f"{f['dur_min']}m, p10_med={f['median_p10_db']}dB)",
        flush=True,
    )


if __name__ == "__main__":
    main()
