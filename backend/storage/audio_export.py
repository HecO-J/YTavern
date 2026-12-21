"""Render aligned audio and subtitles without retaining a conversation's PCM in RAM."""
from __future__ import annotations

from concurrent.futures import CancelledError
import hashlib
import json
from math import gcd
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
import threading

import numpy as np
import soundfile as sf

_BLOCK = 128 * 1024
_PUBLISH = threading.Lock()
_BAD_CLIP = "有一段语音无法读取，请重新合成后再导出。"
_MAX_FRAMES = (2**32 - 44) // 2  # RIFF/WAV mono PCM16


class AudioExportError(ValueError):
    """A recoverable export problem with a message suitable for remote clients."""


def _check_cancel(cancel: threading.Event | None):
    if cancel is not None and cancel.is_set():
        raise CancelledError()


def _format_srt_ts(ms: int) -> str:
    seconds, ms = divmod(max(0, ms), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def _clip_path(root: Path, name: str, directories: dict[str, Path]) -> Path | None:
    # Restores can contain older Windows separators and root-level WAV names.
    rel = name.replace("\\", "/")
    if rel.startswith("/audio_cache/"):
        rel = rel[1:]
    path = PureWindowsPath(rel)
    if (not path.name or path.anchor or ":" in rel or ".." in path.parts or "\0" in rel
            or any(part.endswith((" ", ".")) for part in path.parts)):
        raise AudioExportError("语音片段路径无效，请重新合成后再导出。")
    # Most conversations have thousands of siblings under one audio_cache.
    # Resolve the common directory once per export, then inspect every leaf
    # without following links. Resolve unusual files separately.
    parent = path.parent.as_posix()
    directory = directories.get(parent)
    if directory is None:
        directory = (root / parent).resolve()
        if not directory.is_relative_to(root):
            raise AudioExportError("语音片段路径超出了资料目录，请重新合成后再导出。")
        if len(directories) < 32:
            directories[parent] = directory
    target = directory / path.name
    try:
        info = target.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        resolved = target.resolve()
        if not resolved.is_relative_to(root):
            raise AudioExportError("语音片段路径超出了资料目录，请重新合成后再导出。")
        return resolved if resolved.is_file() else None
    return target if stat.S_ISREG(info.st_mode) else None


def _mono(source, frames):
    samples = source.read(frames, dtype="float32")
    if len(samples) != frames:
        raise AudioExportError(_BAD_CLIP)
    return samples.mean(axis=1) if samples.ndim > 1 else samples


def _blocks(source, rate):
    if source.samplerate == rate:
        while source.tell() < source.frames:
            yield _mono(source, min(_BLOCK, source.frames - source.tell()))
        return

    from scipy.signal import resample_poly

    divisor = gcd(rate, source.samplerate)
    up, down = rate // divisor, source.samplerate // divisor
    # Start every read at the same polyphase offset. Include both filter tails
    # (SciPy's default half-length is 10 * max(up, down) at the upsampled rate).
    stride = max(1, _BLOCK // max(up, down)) * down
    pad = ((16 * max(up, down) + up * down - 1) // (up * down)) * down
    for start in range(0, source.frames, stride):
        left = max(0, start - pad)
        end = min(start + stride, source.frames)
        right = min(end + pad, source.frames)
        if start:
            source.seek(left)
        samples = resample_poly(_mono(source, right - left), up, down)
        skip = (start - left) * up // down
        count = ((end - start) * up + down - 1) // down
        yield samples[skip:skip + count]


def _read_clip(path, rate):
    try:
        with sf.SoundFile(str(path)) as source:
            if not 0 < source.samplerate <= 384000 or not 0 < source.channels <= 64:
                raise AudioExportError(_BAD_CLIP)
            for samples in _blocks(source, rate or source.samplerate):
                yield samples, source.samplerate
    except (OSError, RuntimeError) as exc:
        raise AudioExportError(_BAD_CLIP) from exc


def _assemble(segments, root, track, cancel):
    lines = []
    cursor = pause = count = missing = 0
    rate = None
    peak = 0.0
    silence = np.zeros(_BLOCK, dtype=np.float32)
    last = None
    directories = {".": root}
    for seg in segments:
        _check_cancel(cancel)
        name = seg["audio_rel_path"]
        if not name:
            missing += 1
            continue
        if not isinstance(name, str):
            raise AudioExportError(_BAD_CLIP)
        if last and last[0] == name:
            blocks = (last[1],)
        else:
            path = _clip_path(root, name, directories)
            if path is None:
                missing += 1
                continue
            blocks = _read_clip(path, rate)
        start = None
        last = None
        for samples, sr in blocks:
            _check_cancel(cancel)
            level = float(np.max(np.abs(samples)))
            if not np.isfinite(level):
                raise AudioExportError(_BAD_CLIP)
            peak = max(peak, level)
            if start is None:
                rate = rate or sr
                gap = round(rate * pause / 1000)
                if gap + cursor > _MAX_FRAMES:
                    raise AudioExportError("语音长度超出 WAV 格式上限，请分段导出。")
                cursor += gap
                while gap > 0:
                    _check_cancel(cancel)
                    track.write(silence[:gap].data)
                    gap -= _BLOCK
                start = cursor
                last = name, (samples, sr)
            else:
                last = None
            if cursor + len(samples) > _MAX_FRAMES:
                raise AudioExportError("语音长度超出 WAV 格式上限，请分段导出。")
            track.write(samples.data)
            cursor += len(samples)
        if start is None:
            missing += 1
            continue
        try:
            pause = max(0, int(seg["pause_after_ms"]))
        except (TypeError, ValueError, OverflowError) as exc:
            raise AudioExportError("语音停顿记录损坏，请重新合成后再导出。") from exc
        count += 1
        text = seg["display_text"] or seg["tts_text"] or ""
        if not isinstance(text, str):
            raise AudioExportError("有一段字幕无法读取，请重新合成后再导出。")
        text = text.strip()
        if text:
            begin_ts = _format_srt_ts(round(start * 1000 / rate))
            end_ts = _format_srt_ts(round(cursor * 1000 / rate))
            lines.append(f"{len(lines) + 1}\n{begin_ts} --> {end_ts}\n{text}\n")

    if not count:
        raise AudioExportError("没有可导出的语音，请先合成需要的句子。")
    return rate, peak, "\n".join(lines), {"segment_count": count, "missing_segments": missing,
                                         "duration_ms": round(cursor * 1000 / rate)}


def _publish(wav_tmp, srt_tmp, wav_file, srt_file):
    # Concurrent exports of the same snapshot have the same stable filenames.
    # Never remove a previous download if publishing the second file fails.
    with _PUBLISH:
        created = not wav_file.is_file()
        if created:
            wav_tmp.replace(wav_file)
        try:
            if not srt_file.is_file():
                srt_tmp.replace(srt_file)
        except OSError:
            if created:
                wav_file.unlink(missing_ok=True)
            raise


def render_audio(segments, user_data, exports, title, session_id, branch_id, message_id, *, cancel=None):
    _check_cancel(cancel)
    exports.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=exports) as stage:
        wav_tmp, srt_tmp = Path(stage) / "audio.wav", Path(stage) / "subtitles.srt"
        with tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024, dir=stage) as track:
            rate, peak, subtitles, result = _assemble(segments, user_data.resolve(), track, cancel)
            identity = json.dumps([session_id, branch_id, message_id, rate, subtitles], ensure_ascii=False)
            signature = hashlib.sha256(identity.encode("utf-8"))
            track.seek(0)
            # Apply one gain for the entire recording. Hash the same normalized
            # float32 stream as earlier releases to preserve download identities.
            peak += 1e-9
            with sf.SoundFile(str(wav_tmp), "w", rate, 1, subtype="PCM_16") as wav:
                while data := track.read(_BLOCK * 4):
                    _check_cancel(cancel)
                    block = np.frombuffer(data, dtype=np.float32)
                    if peak > .95:
                        block = (block * (.94 / peak)).astype(np.float32, copy=False)
                    signature.update(block.data)
                    wav.write(block)
        srt_tmp.write_text(subtitles, encoding="utf-8-sig")
        safe = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", (title or "").strip()).strip("_")
        stem = f"{(safe or 'audio')[:48]}_{signature.hexdigest()[:24]}"
        wav_file, srt_file = exports / f"{stem}.wav", exports / f"{stem}.srt"
        _check_cancel(cancel)
        _publish(wav_tmp, srt_tmp, wav_file, srt_file)
    return {
        "wav_path": str(wav_file), "wav_url": f"/api/exports/{wav_file.name}",
        "srt_path": str(srt_file), "srt_url": f"/api/exports/{srt_file.name}",
        **result,
    }
