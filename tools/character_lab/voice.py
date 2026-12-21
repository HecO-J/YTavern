"""Prepare local PCM excerpts. The private receipts and evaluation inputs stay out of the role."""
import csv
import hashlib
import math
import re
import unicodedata

import numpy as np
from scipy.signal import resample_poly
import soundfile as sf

from backend.plugins.paths import safe_path
from .project import create_directory, permitted, require, rows, sources, string, write


SAMPLE_RATE = 24000
PARTS = {"build": ("voice_train", "train"), "reference": ("voice_ref", "refs"), "holdout": ("test", "holdout")}
QA = ("snr_db", "acc_db", "global_sv", "funasr", "whisper")


def audio_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resample(signal, rate):
    common = math.gcd(SAMPLE_RATE, rate)
    return resample_poly(signal, SAMPLE_RATE // common, rate // common) if rate != SAMPLE_RATE else signal.copy()


def validated_wav(path):
    info = sf.info(path)
    require(path.suffix.lower() == ".wav" and info.format in ("WAV", "WAVEX")
            and info.subtype in ("PCM_16", "PCM_24", "PCM_32", "FLOAT") and info.channels == 1
            and 16000 <= info.samplerate <= 192000, "请先转换为单声道 16–192 kHz 的 PCM WAV 文件")
    return info


def _cue_time(value, number):
    match = re.fullmatch(r"(?:(\d{2,6}):)?([0-5]\d):([0-5]\d)[.,](\d{3})", value)
    require(match, f"第 {number} 条字幕时间无效，请使用 HH:MM:SS,mmm 或 MM:SS.mmm")
    hour, minute, second, millis = map(int, match.groups(default="0"))
    return 3600 * hour + 60 * minute + second + millis / 1000


def timed_clips(work, source, split, audio, offset, candidates):
    """Keep only whole cues inside the recording, with file-relative cut points."""
    require(math.isfinite(offset) and offset >= 0, "--audio-start 需要非负的起始秒数")
    path = safe_path(work, "inputs/" + audio)
    info = validated_wav(path)
    digest = audio_digest(path)
    prefix = hashlib.sha256(f"{source}/{digest}/{offset:.6f}".encode()).hexdigest()[:12]
    result = []
    for number, (at, text) in enumerate(candidates, 1):
        fields = at.split()
        require(len(fields) >= 3 and fields[1] == "-->", f"第 {number} 条字幕时间范围无效")
        start, end = (round(_cue_time(t, number) - offset, 6) for t in (fields[0], fields[2]))
        require(start < end, f"第 {number} 条字幕的结束时间应晚于开始时间")
        if start < 0 or end > info.duration + .5 / info.samplerate:
            continue
        result.append(dict(id=f"c_{prefix}_{number:05d}", source=source, split=split, file=audio,
                           input_sha256=digest, audio_start=offset, at=at, start=start, end=end,
                           text=text, review="pending", audio_kind="raw_dry"))
    require(result, "没有完整处于录音时段内的字幕，请核对 --audio-start 与字幕时间轴")
    return result


def _excerpt(path, row, info, segments, split):
    key = row["id"]
    rate = info.samplerate
    start, end = row.get("start"), row.get("end")
    require(all(type(t) in (int, float) and math.isfinite(t) for t in (start, end))
            and 0 <= start < end <= info.duration + .5/rate, f"{key} 的起止秒数超出录音")
    first, last = round(start * rate), round(end * rate)
    duration = (last - first) / rate
    if split == "build":
        require(2.5 <= duration <= 10.5, f"{key} 训练语音需 2.5–10.5 秒")
    else:
        require(1 <= duration <= 30, f"{key} 参考或留出语音需 1–30 秒")
    require(not any(first < b and a < last for a, b in segments), f"{key} 在同一原音中重叠")
    segments.append((first, last))
    signal, _ = sf.read(path, start=first, stop=last, dtype="float32")
    require(len(signal) == last-first and np.isfinite(signal).all() and np.max(np.abs(signal)) > 1e-5,
            f"{key} 为空、静音或损坏")
    clip = resample(signal, rate)
    require(np.max(np.abs(clip)) < 1, f"{key} 有满幅样本，核对原始削波或降低转换增益后再听")
    return clip


def voice(work, out, *, ref_only=False, clips=None):
    records = sources(work)
    files, raw_ids, windows, texts, fingerprints = {}, {}, {}, {}, set()
    parts = {split: [] for split in PARTS}
    ignored = 0
    reviewed = {}
    for name in clips or ["clips.jsonl"]:
        for key, row in rows(safe_path(work, name)).items():
            require(key not in reviewed, f"{key} 在片段表之间重复，请只保留最新版")
            reviewed[key] = row
    with create_directory(out) as dest:
        for key, row in reviewed.items():
            require(row.get("review") in ("accept", "reject", "pending"), f"{key} 缺少核听状态")
            if row["review"] != "accept":
                ignored += 1
                continue
            source = string(row, "source", key)
            require(source in records, f"{key} 缺少已登记的来源")
            split = records[source]["split"]
            require(row.get("split", split) == split, f"{key} 来源分组已变化，请重新核听")
            if ref_only and split != "reference":
                continue
            use, folder = PARTS[split]
            permitted(records, source, split, use)
            path = safe_path(work, "inputs/" + string(row, "file", key))
            if path not in files:
                files[path] = (validated_wav(path), audio_digest(path))
            info, digest = files[path]
            require(row.get("input_sha256", digest) == digest, f"{key} 录音已变化，请重新导入核听")
            require(raw_ids.setdefault(digest, split) == split, f"{key} 原始录音跨分组重复")
            text = string(row, "text", key, 500)
            normalized = "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())
            require(normalized and texts.setdefault(normalized, split) == split, f"{key} 逐字稿为空或跨分组重复")
            signal = _excerpt(path, row, info, windows.setdefault(digest, []), split)
            name = f"{source}__{key}.wav"
            target = safe_path(dest, f"{folder}/{name}")
            require(not target.exists(), f"{key} 输出文件名冲突")
            target.parent.mkdir(exist_ok=True)
            sf.write(target, signal, SAMPLE_RATE, subtype="PCM_16")
            sha = audio_digest(target)
            require(sha not in fingerprints, f"{key} 有重复音频片段")
            fingerprints.add(sha)
            kind = row.get("audio_kind", "raw_dry")
            require(kind in ("raw_dry", "separated"), f"{key} 的 audio_kind 无效")
            for metric in QA[:3]:
                if metric in row:
                    require(type(row[metric]) in (int, float) and math.isfinite(row[metric]), f"{key} 的 {metric} 无效")
            parts[split].append(dict(id=key, date=source, file=name, source=kind, path=f"{folder}/{name}", text=text,
                                     dur_s=len(signal) / SAMPLE_RATE, sha256=sha, input_sha256=digest,
                                     start=row["start"], end=row["end"], **{k: row[k] for k in QA if k in row}))
        require(parts["reference"], "缺少已核听且允许推理的参考音")
        write(dest / "references.json", parts["reference"])
        if not ref_only:
            require(parts["build"] and parts["holdout"], "训练需独立的制作、参考、留出三组，请补充或改用 --ref-only")
            write(dest / "holdout.json", parts["holdout"])
            fields = ["path", "text", "file", "date", "source", "dur_s", *QA]
            with (dest / "metadata.csv").open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(parts["build"])
            write(dest / "guards.json", {
                "version": 1, "metadata_sha256": audio_digest(dest / "metadata.csv"),
                "train": parts["build"],
                "held_out": sorted({item["date"] + "__" for item in parts["holdout"]}),
                "reserved_ref_files": [item["file"] for item in parts["reference"]],
                "reserved_ref_texts": list(dict.fromkeys(
                    item["text"] for item in parts["reference"] + parts["holdout"]
                )),
            })
    return {"counts": {s: len(r) for s, r in parts.items()}, "ignored": ignored,
            "seconds": {s: round(sum(r["dur_s"] for r in group), 2) for s, group in parts.items()}}
