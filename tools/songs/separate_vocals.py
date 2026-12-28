"""Offline dual-track (vocals + instrumental) separation worker supporting Mel-Band RoFormer and HTDemucs."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Callable

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.songs.prepare_demucs import DEREVERB_MODEL, ROFORMER_MODEL, dereverb_ready


def install_offline_hook() -> None:
    def _offline(event: str, _args) -> None:
        if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
            raise PermissionError("请先通过安装程序准备好本地模型")
    sys.addaudithook(_offline)


class _DemucsBackend:
    def __init__(self, device: str):
        import torch
        from demucs.pretrained import get_model

        torch.set_num_threads(4)
        self.device = device if (device == "cuda" and torch.cuda.is_available()) else "cpu"
        self.model = get_model("htdemucs").cpu().eval()
        self.model_name = "htdemucs"

    def run(self, source: Path, vocals_out: Path, inst_out: Path | None, on_progress: Callable[[int, int], None]) -> None:
        import numpy as np
        import soundfile as sf
        import torch
        from demucs.apply import apply_model
        from demucs.audio import convert_audio

        rate = self.model.samplerate
        channels = self.model.audio_channels
        v_idx = self.model.sources.index("vocals")
        other_indices = [i for i in range(len(self.model.sources)) if i != v_idx]
        v_fmt = "FLAC" if vocals_out.suffix.lower() == ".flac" else "WAV"
        i_fmt = ("FLAC" if inst_out.suffix.lower() == ".flac" else "WAV") if inst_out else None

        with sf.SoundFile(source) as track, sf.SoundFile(vocals_out, "w", rate, channels, subtype="PCM_16", format=v_fmt) as v_file:
            i_file = sf.SoundFile(inst_out, "w", rate, channels, subtype="PCM_16", format=i_fmt) if inst_out else None
            try:
                block = track.samplerate * 35
                margin = track.samplerate
                processed_blocks = 0
                for start in range(0, track.frames, block):
                    left, end = max(0, start - margin), min(start + block, track.frames)
                    track.seek(left)
                    samples = track.read(min(track.frames, end + margin) - left, dtype="float32", always_2d=True)
                    wave = convert_audio(torch.from_numpy(samples.T.copy()), track.samplerate, rate, channels)
                    ref = wave.mean(0)
                    mean, std = ref.mean(), ref.std(unbiased=False).clamp_min(1e-6)
                    with torch.inference_mode():
                        stems = apply_model(
                            self.model,
                            ((wave - mean) / std)[None],
                            device=self.device,
                            segment=7,
                            shifts=0,
                            split=True,
                            overlap=0.25,
                            progress=False,
                            num_workers=0,
                        )
                        v_stem = stems[0, v_idx].cpu() * std + mean
                        if i_file is not None:
                            i_stem = sum(stems[0, idx].cpu() for idx in other_indices) * std + mean
                    first = round((start - left) * rate / track.samplerate)
                    length = round(end * rate / track.samplerate) - round(start * rate / track.samplerate)
                    v_file.write(np.clip(v_stem[:, first:first + length].T.numpy(), -1.0, 1.0))
                    if i_file is not None:
                        i_file.write(np.clip(i_stem[:, first:first + length].T.numpy(), -1.0, 1.0))
                    processed_blocks += 1
                    on_progress(min(99, round(end * 100 / track.frames)), processed_blocks)
            finally:
                if i_file is not None:
                    i_file.close()
        on_progress(100, processed_blocks)


def _run_roformer(separator, source: Path, temp: str) -> tuple[list[str], float | None]:
    """MDXC uses a full final window even when the entire recording is shorter."""
    import numpy as np
    import soundfile as sf

    separator.output_dir = temp
    model = getattr(separator, "model_instance", None)
    if model is not None:
        model.output_dir = temp
    duration = None
    if getattr(model, "is_roformer", False):
        cfg = model.model_data_cfgdict
        segments = model.segment_size if getattr(model, "override_model_segment_size", False) else cfg.inference.dim_t
        window = cfg.audio.hop_length * (segments - 1)
        rate = model.sample_rate or cfg.audio.sample_rate
        with sf.SoundFile(source) as audio:
            required = (window * audio.samplerate + rate - 1) // rate
            if audio.frames < required:
                duration = audio.frames / audio.samplerate
                padded = np.zeros((required, audio.channels), dtype="float32")
                audio.read(out=padded[:audio.frames])
                source = Path(temp) / "padded.wav"
                sf.write(source, padded, audio.samplerate, subtype="FLOAT")
    return separator.separate(str(source)), duration


def _save_stem(source: Path, target: Path, duration: float | None) -> None:
    import soundfile as sf

    if duration is None and source.suffix.lower() == target.suffix.lower():
        shutil.move(str(source), str(target))
        return
    with sf.SoundFile(source) as audio:
        frames = -1 if duration is None else max(1, round(duration * audio.samplerate))
        data = audio.read(frames, dtype="float32", always_2d=True)
        sf.write(target, data, audio.samplerate, subtype="PCM_16")


class _RoFormerBackend:
    def __init__(self, device: str, models_dir: Path):
        import torch
        from audio_separator.separator import Separator

        self.device = device if (device == "cuda" and torch.cuda.is_available()) else "cpu"
        self.models_dir = models_dir
        self.model_name = "mel_band_roformer"
        self.separator = Separator(
            model_file_dir=str(models_dir),
            output_dir=str(models_dir.parent / "tmp"),
            output_format="FLAC",
            use_autocast=(self.device == "cuda"),
            mdxc_params={"segment_size": 256, "overlap": 4, "batch_size": 1},
        )
        self.separator.load_model(ROFORMER_MODEL)

    def run(self, source: Path, vocals_out: Path, inst_out: Path | None, on_progress: Callable[[int], None]) -> None:
        on_progress(15)
        work_parent = vocals_out.parent
        with tempfile.TemporaryDirectory(dir=work_parent, prefix="roformer-") as temp:
            outputs, duration = _run_roformer(self.separator, source, temp)
            on_progress(85)
            vocals_src: Path | None = None
            inst_src: Path | None = None
            for item in outputs:
                p = Path(item)
                if not p.is_absolute():
                    p = Path(temp) / p
                lower = p.name.lower()
                if "(vocals)" in lower:
                    vocals_src = p
                elif "(instrumental)" in lower or "(no_vocals)" in lower or "(other)" in lower:
                    inst_src = p
                elif vocals_src is None:
                    vocals_src = p
                elif inst_src is None:
                    inst_src = p
            if vocals_src is None or not vocals_src.is_file():
                raise RuntimeError("Mel-Band RoFormer 未生成纯人声文件")
            _save_stem(vocals_src, vocals_out, duration)
            if inst_out is not None:
                if inst_src is None or not inst_src.is_file():
                    raise RuntimeError("Mel-Band RoFormer 未生成纯伴奏文件")
                _save_stem(inst_src, inst_out, duration)
        on_progress(100)


class _DereverbBackend:
    """BS-RoFormer single-stem de-reverb backend for studio-to-dry acapella vocals."""

    def __init__(self, device: str, models_dir: Path):
        import torch
        from audio_separator.separator import Separator

        self.device = device if (device == "cuda" and torch.cuda.is_available()) else "cpu"
        self.models_dir = models_dir
        self.model_name = "mel_band_roformer_dereverb"
        self.separator = Separator(
            model_file_dir=str(models_dir),
            output_dir=str(models_dir.parent / "tmp"),
            output_format="FLAC",
            use_autocast=(self.device == "cuda"),
            mdxc_params={"segment_size": 256, "overlap": 4, "batch_size": 1},
        )
        self.separator.load_model(DEREVERB_MODEL)

    def run(self, source: Path, vocals_out: Path, inst_out: Path | None, on_progress: Callable[[int], None]) -> None:
        on_progress(15)
        work_parent = vocals_out.parent
        with tempfile.TemporaryDirectory(dir=work_parent, prefix="dereverb-") as temp:
            outputs, duration = _run_roformer(self.separator, source, temp)
            on_progress(85)
            dry_src: Path | None = None
            for item in outputs:
                p = Path(item)
                if not p.is_absolute():
                    p = Path(temp) / p
                lower = p.name.lower()
                if "(noreverb)" in lower or "(no reverb)" in lower or "(no_reverb)" in lower or "(dry)" in lower:
                    dry_src = p
                    break
            if dry_src is None:
                for item in outputs:
                    p = Path(item)
                    if not p.is_absolute():
                        p = Path(temp) / p
                    if "(reverb)" not in p.name.lower() and p.is_file():
                        dry_src = p
                        break
            if dry_src is None or not dry_src.is_file():
                raise RuntimeError("去混响模型未生成干声文件")
            _save_stem(dry_src, vocals_out, duration)
        on_progress(100)


def _load_backend(engine: str, device: str, models_dir: Path):
    if engine == "dereverb":
        if not dereverb_ready(models_dir):
            raise FileNotFoundError("清唱去混响模型或配置缺失、损坏，请重新安装")
        return _DereverbBackend(device, models_dir)
    want_roformer = engine in ("auto", "roformer")
    has_roformer = (models_dir / ROFORMER_MODEL).is_file()
    if engine == "roformer" and not has_roformer:
        raise FileNotFoundError("RoFormer 模型未安装")
    if want_roformer and has_roformer:
        try:
            return _RoFormerBackend(device, models_dir)
        except Exception:
            if engine == "roformer":
                raise
    return _DemucsBackend(device)


def separate(source: Path, vocals_out: Path, inst_out: Path | None, device: str, engine: str = "auto", models_dir: Path | None = None) -> str:
    resolved_models = models_dir or Path(os.environ.get("AUDIO_SEPARATOR_MODEL_DIR", "")) or (Path(__file__).resolve().parents[2] / ".runtime/songs/models")
    backend = _load_backend(engine, device, resolved_models)
    backend.run(source, vocals_out, inst_out, lambda pct, blocks=None: print(pct, flush=True))
    return backend.model_name


def run_batch_stdio(engine: str, device: str, models_dir: Path, *, stdin=None, stdout=None) -> None:
    inp = stdin if stdin is not None else sys.stdin
    protocol_out = stdout if stdout is not None else sys.stdout

    def emit(payload: dict) -> None:
        protocol_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        protocol_out.flush()

    with contextlib.redirect_stdout(sys.stderr):
        backend = _load_backend(engine, device, models_dir)
        emit({"event": "ready", "model": backend.model_name})
        for raw_line in inp:
            line = raw_line.strip()
            if not line:
                continue
            try:
                job = json.loads(line)
            except ValueError as exc:
                emit({"event": "error", "id": "", "error": f"无效任务消息: {exc}"})
                continue
            job_id = str(job.get("id") or "")
            try:
                source = Path(job["source"])
                vocals_out = Path(job["vocals_out"])
                inst_raw = job.get("instrumental_out")
                inst_out = Path(inst_raw) if inst_raw else None

                def report(pct, processed_blocks=None):
                    message = {"event": "progress", "id": job_id, "progress": int(pct)}
                    if processed_blocks is not None:
                        message["processed_blocks"] = processed_blocks
                    emit(message)

                backend.run(source, vocals_out, inst_out, report)
                emit({"event": "done", "id": job_id, "model": backend.model_name})
            except Exception as exc:
                emit({"event": "error", "id": job_id, "error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("instrumental", type=Path, nargs="?")
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--engine", choices=("auto", "roformer", "demucs", "dereverb"), default="auto")
    parser.add_argument("--models-dir", type=Path, default=None)
    parser.add_argument("--batch-stdio", action="store_true")
    args = parser.parse_args()
    install_offline_hook()
    models = args.models_dir or Path(os.environ.get("AUDIO_SEPARATOR_MODEL_DIR", "")) or (Path(__file__).resolve().parents[2] / ".runtime/songs/models")
    if args.batch_stdio:
        run_batch_stdio(args.engine, args.device, models)
    else:
        if not args.source or not args.output:
            parser.error("单文件模式需要提供 source 和 output 路径")
        separate(args.source, args.output, args.instrumental, args.device, args.engine, models)
