"""Install or upgrade the isolated vocal/instrumental separation runtime inside .runtime/songs."""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / ".runtime/songs"
MANIFEST_NAME = "runtime_manifest.json"
ROFORMER_MODEL = "vocals_mel_band_roformer.ckpt"
ROFORMER_CONFIG = "config_vocals_mel_band_roformer.yaml"
DEREVERB_MODEL = "dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt"
DEREVERB_CONFIG = "dereverb_mel_band_roformer_anvuew.yaml"


def worker_env(runtime: Path = RUNTIME) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH"):
        env.pop(key, None)
    for variable, directory in (
        ("TEMP", "tmp"),
        ("TMP", "tmp"),
        ("TMPDIR", "tmp"),
        ("PIP_CACHE_DIR", "pip-cache"),
        ("TORCH_HOME", "models"),
        ("AUDIO_SEPARATOR_MODEL_DIR", "models"),
        ("HF_HOME", "models/hf"),
        ("MODELSCOPE_CACHE", "models/modelscope"),
        ("XDG_CACHE_HOME", "cache"),
    ):
        path = runtime / directory
        path.mkdir(parents=True, exist_ok=True)
        env[variable] = str(path)
    env.update(
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
    )
    bin_dir = runtime / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    current_path = env.get("PATH", "")
    if str(bin_dir) not in current_path.split(os.pathsep):
        env["PATH"] = f"{bin_dir}{os.pathsep}{current_path}" if current_path else str(bin_dir)
    return env


def _ensure_ffmpeg_bin(runtime: Path, python: Path, env: dict[str, str]) -> None:
    """Ensure an isolated ffmpeg executable is available on PATH for audio-separator."""
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    target = runtime / "bin" / exe_name
    if target.is_file() or shutil.which("ffmpeg", path=env.get("PATH", "")):
        return
    # 1. Reuse bundled stage ffmpeg binary if present in this workspace.
    stage_dir = ROOT / ".runtime" / "stage"
    if stage_dir.is_dir():
        for cand in sorted(stage_dir.glob("ffmpeg*.exe" if os.name == "nt" else "ffmpeg*")):
            if cand.is_file() and cand.stat().st_size > 1_000_000:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cand, target)
                return
    # 2. Fallback: install imageio-ffmpeg inside the isolated songs venv and copy its static binary.
    try:
        _pip_install_with_mirrors(
            python,
            env,
            ["imageio-ffmpeg"],
            index_urls=["https://mirrors.aliyun.com/pypi/simple/", "https://pypi.org/simple/"],
        )
        probe = subprocess.run(
            [python, "-I", "-B", "-c", "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        src = Path(probe.stdout.strip()) if probe.returncode == 0 else Path()
        if src.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
    except Exception:
        pass


def python_exe(runtime: Path = RUNTIME) -> Path:
    return runtime / ("venv/Scripts/python.exe" if os.name == "nt" else "venv/bin/python")


def detect_nvidia_gpu() -> bool:
    if not shutil.which("nvidia-smi"):
        return False
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())
    except OSError:
        return False


def read_runtime_manifest(runtime: Path = RUNTIME) -> dict:
    """Inspect .runtime/songs and report installed engines, device, and whether upgrade is available."""
    exe_ok = python_exe(runtime).is_file()
    manifest_path = runtime / MANIFEST_NAME
    if exe_ok and manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            engines = [str(e) for e in (data.get("engines") or []) if str(e)]
            device = "cuda" if data.get("device") == "cuda" else "cpu"
            dereverb_file = runtime / "models" / DEREVERB_MODEL
            dereverb_installed = bool(
                data.get("dereverb_installed", False)
                or (dereverb_file.is_file() and dereverb_file.stat().st_size > 1_000_000)
            )
            return {
                "installed": bool(engines),
                "device": device,
                "engines": engines,
                "roformer_model": str(data.get("roformer_model") or ""),
                "dereverb_installed": dereverb_installed,
                "dereverb_model": str(data.get("dereverb_model") or (DEREVERB_MODEL if dereverb_installed else "")),
                "lyrics_installed": bool(data.get("lyrics_installed", False)),
                "upgrade_available": "roformer" not in engines,
            }
        except (OSError, ValueError):
            pass

    ready_path = runtime / "ready"
    if exe_ok and ready_path.is_file():
        lines = [ln.strip() for ln in ready_path.read_text(encoding="ascii", errors="ignore").splitlines() if ln.strip()]
        device = "cuda" if "cuda" in lines else "cpu"
        engines = ["roformer", "demucs"] if "roformer" in lines else ["demucs"]
        return {
            "installed": True,
            "device": device,
            "engines": engines,
            "roformer_model": ROFORMER_MODEL if "roformer" in engines else "",
            "dereverb_installed": False,
            "dereverb_model": "",
            "lyrics_installed": False,
            "upgrade_available": "roformer" not in engines,
        }

    return {
        "installed": False,
        "device": None,
        "engines": [],
        "roformer_model": "",
        "dereverb_installed": False,
        "dereverb_model": "",
        "lyrics_installed": False,
        "upgrade_available": False,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _lock_install(file, *, wait: bool) -> None:
    file.seek(0)
    if os.name == "nt":
        import msvcrt
        while True:
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if not wait or exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                time.sleep(0.2)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))


def installation_in_progress(runtime: Path) -> bool:
    try:
        with (runtime / "install.lock").open("r+b") as file:
            _lock_install(file, wait=False)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return True
        raise
    return False


def _pip_install_with_mirrors(
    python: Path,
    env: dict[str, str],
    packages: list[str],
    *,
    index_urls: list[str],
    extra_args: list[str] | None = None,
) -> None:
    """Install pip packages trying fast mainland mirrors first with official fallback."""
    base = [python, "-I", "-B", "-m", "pip", "install", "--no-input", "--no-compile"]
    if extra_args:
        base.extend(extra_args)
    last_exc: Exception | None = None
    for idx_url in index_urls:
        cmd = [*base, "--index-url", idx_url, *packages]
        try:
            subprocess.run(cmd, env=env, check=True)
            return
        except subprocess.CalledProcessError as exc:
            last_exc = exc
    if last_exc is not None:
        raise last_exc


def _download_roformer_model(python: Path, env: dict[str, str], models_dir: Path) -> tuple[bool, str]:
    """Download Mel-Band RoFormer model via audio-separator with mainland China mirror fallback."""
    script = (
        "from audio_separator.separator import Separator; "
        f"s = Separator(model_file_dir={str(models_dir)!r}); "
        f"s.load_model({ROFORMER_MODEL!r})"
    )
    mirror_envs = [
        {**env, "HF_ENDPOINT": env.get("HF_ENDPOINT") or "https://hf-mirror.com"},
        dict(env),
    ]
    for candidate_env in mirror_envs:
        proc = subprocess.run([python, "-I", "-B", "-c", script], env=candidate_env, check=False)
        model_file = models_dir / ROFORMER_MODEL
        if proc.returncode == 0 and model_file.is_file() and model_file.stat().st_size > 1_000_000:
            return True, _sha256_file(model_file)
    return False, ""


def _download_dereverb_model(python: Path, env: dict[str, str], models_dir: Path) -> tuple[bool, str]:
    """Download BS-RoFormer De-Reverb model + yaml config into models_dir with mainland mirror fallback."""
    models_dir.mkdir(parents=True, exist_ok=True)
    model_file = models_dir / DEREVERB_MODEL
    yaml_file = models_dir / DEREVERB_CONFIG
    if model_file.is_file() and model_file.stat().st_size > 1_000_000 and yaml_file.is_file():
        return True, _sha256_file(model_file)

    # First try direct mirror download for ckpt + yaml (much faster than raw HF in mainland China).
    dl_script = f"""import urllib.request
from pathlib import Path

models_dir = Path({str(models_dir)!r})
ckpt = models_dir / {DEREVERB_MODEL!r}
cfg = models_dir / {DEREVERB_CONFIG!r}
ckpt_urls = [
    "https://hf-mirror.com/anvuew/dereverb_mel_band_roformer/resolve/main/{DEREVERB_MODEL}",
    "https://huggingface.co/anvuew/dereverb_mel_band_roformer/resolve/main/{DEREVERB_MODEL}",
    "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/{DEREVERB_MODEL}",
]
cfg_urls = [
    "https://hf-mirror.com/anvuew/dereverb_mel_band_roformer/resolve/main/{DEREVERB_CONFIG}",
    "https://ghfast.top/https://github.com/nomadkaraoke/python-audio-separator/releases/download/model-configs/{DEREVERB_CONFIG}",
    "https://github.com/nomadkaraoke/python-audio-separator/releases/download/model-configs/{DEREVERB_CONFIG}",
]
def fetch(urls, dest, min_bytes):
    if dest.is_file() and dest.stat().st_size >= min_bytes:
        return True
    tmp = dest.with_suffix(dest.suffix + ".part")
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={{"User-Agent": "YTavern/1.0"}})
            with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            if tmp.stat().st_size >= min_bytes:
                tmp.replace(dest)
                return True
        except Exception:
            tmp.unlink(missing_ok=True)
    return False
ok_cfg = fetch(cfg_urls, cfg, 200)
ok_ckpt = fetch(ckpt_urls, ckpt, 10_000_000)
if not (ok_cfg and ok_ckpt):
    from audio_separator.separator import Separator
    s = Separator(model_file_dir=str(models_dir))
    s.load_model({DEREVERB_MODEL!r})
"""
    mirror_envs = [
        {**env, "HF_ENDPOINT": env.get("HF_ENDPOINT") or "https://hf-mirror.com"},
        dict(env),
    ]
    for candidate_env in mirror_envs:
        proc = subprocess.run([python, "-I", "-B", "-c", dl_script], env=candidate_env, check=False)
        if proc.returncode == 0 and model_file.is_file() and model_file.stat().st_size > 1_000_000 and yaml_file.is_file():
            return True, _sha256_file(model_file)
    return False, ""


def install_dereverb_only(*, runtime: Path = RUNTIME) -> None:
    """Install only the BS-RoFormer De-Reverb model into an existing separation runtime."""
    env = worker_env(runtime)
    python = python_exe(runtime)
    if not python.is_file():
        raise RuntimeError("请先安装人声分离组件")
    models_dir = runtime / "models"
    _ensure_ffmpeg_bin(runtime, python, env)
    ok, sha = _download_dereverb_model(python, env, models_dir)
    if not ok:
        raise RuntimeError("去混响模型下载失败，请检查网络后重试")
    manifest_path = runtime / MANIFEST_NAME
    manifest = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
    manifest["dereverb_installed"] = True
    manifest["dereverb_model"] = DEREVERB_MODEL
    manifest["dereverb_sha256"] = sha
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"清唱去混响模型已就绪（{DEREVERB_MODEL}）")


def main(device: str = "auto", *, runtime: Path = RUNTIME) -> None:
    resolved_device = ("cuda" if detect_nvidia_gpu() else "cpu") if device == "auto" else device
    env = worker_env(runtime)
    python = python_exe(runtime)
    if not python.is_file():
        subprocess.run([sys.executable, "-I", "-B", "-m", "venv", runtime / "venv"], env=env, check=True)
    pip = [python, "-I", "-B", "-m", "pip", "install", "--no-input", "--no-compile"]
    build = "cu121" if resolved_device == "cuda" else "cpu"
    marker = runtime / "ready"
    manifest_path = runtime / MANIFEST_NAME
    prev_manifest = {}
    if manifest_path.is_file():
        try:
            prev_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev_manifest = {}
    marker.unlink(missing_ok=True)
    manifest_path.unlink(missing_ok=True)

    _pip_install_with_mirrors(
        python,
        env,
        [f"torch==2.5.1+{build}", f"torchaudio==2.5.1+{build}"],
        index_urls=[
            f"https://mirror.sjtu.edu.cn/pytorch-wheels/{build}/",
            f"https://download.pytorch.org/whl/{build}",
        ],
    )
    sep_pkg = "audio-separator[gpu]" if resolved_device == "cuda" else "audio-separator[cpu]"
    _pip_install_with_mirrors(
        python,
        env,
        ["numpy<2", "soundfile", "demucs==4.0.1", sep_pkg],
        index_urls=[
            "https://mirrors.aliyun.com/pypi/simple/",
            "https://pypi.org/simple/",
        ],
    )

    if resolved_device == "cuda":
        cuda_check = subprocess.run(
            [python, "-I", "-B", "-c", "import torch; assert torch.cuda.is_available(), 'CUDA driver unavailable'"],
            env=env,
            check=False,
        )
        if cuda_check.returncode != 0:
            resolved_device = "cpu"

    subprocess.run(
        [python, "-I", "-B", "-c", "from demucs.pretrained import get_model; get_model('htdemucs')"],
        env=env,
        check=True,
    )

    models_dir = runtime / "models"
    _ensure_ffmpeg_bin(runtime, python, env)
    roformer_ok, roformer_sha = _download_roformer_model(python, env, models_dir)
    dereverb_ok, dereverb_sha = _download_dereverb_model(python, env, models_dir)
    engines = ["roformer", "demucs"] if roformer_ok else ["demucs"]
    manifest = {
        "schema": 2,
        "device": resolved_device,
        "engines": engines,
        "roformer_model": ROFORMER_MODEL if roformer_ok else "",
        "roformer_sha256": roformer_sha,
        "dereverb_installed": dereverb_ok,
        "dereverb_model": DEREVERB_MODEL if dereverb_ok else "",
        "dereverb_sha256": dereverb_sha,
        "lyrics_installed": bool(prev_manifest.get("lyrics_installed", False)),
    }
    for key in ("asr_model", "aligner_model"):
        if prev_manifest.get(key):
            manifest[key] = prev_manifest[key]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    marker.write_text(f"{engines[0]}\n{resolved_device}\n", encoding="ascii")
    print(f"人声分离环境已就绪（引擎: {', '.join(engines)}，设备: {resolved_device}）")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto",
                        help="自动检测 NVIDIA 显卡或手动指定 cpu / cuda")
    parser.add_argument("--upgrade", action="store_true", help="强制升级已有旧版分离环境")
    parser.add_argument("--dereverb-only", action="store_true", help="仅安装清唱去混响模型")
    args = parser.parse_args()
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with (RUNTIME / "install.lock").open("a+b") as lock:
        _lock_install(lock, wait=True)
        if args.dereverb_only:
            install_dereverb_only(runtime=RUNTIME)
            sys.exit(0)
        info = read_runtime_manifest(RUNTIME)
        if info["installed"] and not info["upgrade_available"] and not args.upgrade:
            if args.device == "auto" or info["device"] == args.device:
                print("人声分离环境已就绪")
                sys.exit(0)
        main(args.device)
