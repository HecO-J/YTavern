"""Install offline Qwen3-ASR + Qwen3-ForcedAligner-0.6B lyrics & word-alignment runtime into .runtime/songs."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from tools.songs.prepare_demucs import (
    MANIFEST_NAME,
    RUNTIME,
    _lock_install,
    _pip_install_with_mirrors,
    detect_nvidia_gpu,
    python_exe,
    read_runtime_manifest,
    worker_env,
)

ALIGNER_REPO = "Qwen/Qwen3-ForcedAligner-0.6B"
ALIGNER_NAME = "Qwen3-ForcedAligner-0.6B"
ASR_REPOS = {
    "1.7b": ("Qwen/Qwen3-ASR-1.7B", "Qwen3-ASR-1.7B"),
    "0.6b": ("Qwen/Qwen3-ASR-0.6B", "Qwen3-ASR-0.6B"),
}


def read_lyrics_runtime(runtime: Path = RUNTIME) -> dict:
    info = read_runtime_manifest(runtime)
    manifest_path = runtime / MANIFEST_NAME
    asr_model = ""
    aligner_model = ""
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            asr_model = str(data.get("asr_model") or "")
            aligner_model = str(data.get("aligner_model") or "")
        except (OSError, ValueError):
            pass
    return {
        "installed": bool(info["lyrics_installed"] and python_exe(runtime).is_file()),
        "device": info["device"],
        "asr_model": asr_model,
        "aligner_model": aligner_model,
    }


def _write_dir_checksums(model_dir: Path) -> None:
    sums: dict[str, str] = {}
    for p in sorted(model_dir.rglob("*")):
        if not p.is_file() or p.name == "sha256sums.json":
            continue
        digest = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        sums[p.relative_to(model_dir).as_posix()] = digest.hexdigest()
    (model_dir / "sha256sums.json").write_text(json.dumps(sums, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _download_modelscope(python: Path, env: dict[str, str], repo_id: str, target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    script = (
        "from modelscope import snapshot_download; "
        f"snapshot_download(model_id={repo_id!r}, local_dir={str(target_dir)!r})"
    )
    subprocess.run([python, "-I", "-B", "-c", script], env=env, check=True)
    _write_dir_checksums(target_dir)


def main(asr_size: str = "1.7b", *, runtime: Path = RUNTIME) -> None:
    if asr_size not in ASR_REPOS:
        raise ValueError(f"不支持的听写模型规格: {asr_size}")
    env = worker_env(runtime)
    python = python_exe(runtime)
    info = read_runtime_manifest(runtime)
    resolved_device = info["device"] or ("cuda" if detect_nvidia_gpu() else "cpu")

    if not python.is_file():
        subprocess.run([sys.executable, "-I", "-B", "-m", "venv", runtime / "venv"], env=env, check=True)
        build = "cu121" if resolved_device == "cuda" else "cpu"
        _pip_install_with_mirrors(
            python,
            env,
            [f"torch==2.5.1+{build}", f"torchaudio==2.5.1+{build}"],
            index_urls=[
                f"https://mirror.sjtu.edu.cn/pytorch-wheels/{build}/",
                f"https://download.pytorch.org/whl/{build}",
            ],
        )
        _pip_install_with_mirrors(
            python,
            env,
            ["numpy<2", "soundfile"],
            index_urls=[
                "https://mirrors.aliyun.com/pypi/simple/",
                "https://pypi.org/simple/",
            ],
        )

    constraints_path = runtime / "lyrics-pip-constraints.txt"
    constraints = ["numpy<2"]
    probe = subprocess.run(
        [
            python,
            "-I",
            "-B",
            "-c",
            "import importlib.metadata as m; "
            "print('\\n'.join(f'{n}=={m.version(n)}' for n in ('torch','torchaudio') if n))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode == 0:
        for line in probe.stdout.splitlines():
            if line.strip():
                constraints.append(line.strip())
    constraints_path.write_text("\n".join(constraints) + "\n", encoding="utf-8")

    # Install lean inference dependencies without gradio/flask demo UI bloat (which conflicts with numpy<2).
    _pip_install_with_mirrors(
        python,
        env,
        [
            "transformers==4.57.6",
            "accelerate==1.12.0",
            "nagisa==0.2.11",
            "soynlp==0.0.493",
            "qwen-omni-utils",
            "modelscope",
            "numpy<2",
        ],
        index_urls=[
            "https://mirrors.aliyun.com/pypi/simple/",
            "https://pypi.org/simple/",
        ],
        extra_args=["-c", str(constraints_path)],
    )
    _pip_install_with_mirrors(
        python,
        env,
        ["qwen-asr==0.0.6"],
        index_urls=[
            "https://mirrors.aliyun.com/pypi/simple/",
            "https://pypi.org/simple/",
        ],
        extra_args=["--no-deps"],
    )

    effective_size = asr_size if resolved_device == "cuda" else "0.6b"
    asr_repo, asr_name = ASR_REPOS[effective_size]
    lyrics_models_dir = runtime / "models" / "lyrics"
    _download_modelscope(python, env, ALIGNER_REPO, lyrics_models_dir / ALIGNER_NAME)
    _download_modelscope(python, env, asr_repo, lyrics_models_dir / asr_name)

    manifest_path = runtime / MANIFEST_NAME
    manifest = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
    manifest.setdefault("schema", 2)
    manifest["device"] = resolved_device
    manifest.setdefault("engines", info["engines"])
    manifest["lyrics_installed"] = True
    manifest["asr_model"] = asr_name
    manifest["aligner_model"] = ALIGNER_NAME
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"歌词生成与字字对轴组件已就绪（{asr_name} + {ALIGNER_NAME}，设备: {resolved_device}）")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asr-size", choices=("1.7b", "0.6b"), default="1.7b")
    args = parser.parse_args()
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with (RUNTIME / "install.lock").open("a+b") as lock:
        _lock_install(lock, wait=True)
        main(args.asr_size)
