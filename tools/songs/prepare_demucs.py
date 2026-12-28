"""Install or upgrade the isolated vocal/instrumental separation runtime inside .runtime/songs."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import errno
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / ".runtime/songs"
MANIFEST_NAME = "runtime_manifest.json"
ROFORMER_MODEL = "vocals_mel_band_roformer.ckpt"
ROFORMER_CONFIG = "config_vocals_mel_band_roformer.yaml"
DEREVERB_MODEL = "dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt"
DEREVERB_CONFIG = "dereverb_mel_band_roformer_anvuew.yaml"


def worker_env(runtime: Path = RUNTIME, *, pinned: bool = False) -> dict[str, str]:
    if not pinned:
        runtime = active_runtime(runtime)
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


def _manifest(runtime: Path) -> dict:
    try:
        data = json.loads((runtime / MANIFEST_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def active_runtime(runtime: Path, data: dict | None = None) -> Path:
    """Resolve a published generation once. Legacy installations live directly under runtime."""
    if data is None:
        data = _manifest(runtime)
    name = data.get("generation")
    if name is None:
        return runtime
    if not isinstance(name, str) or not re.fullmatch("[0-9a-f]{32}", name):
        raise ValueError("歌本组件版本目录无效")
    directory = runtime / "versions" / name
    if directory.resolve() != runtime.resolve() / "versions" / name:
        raise ValueError("歌本组件版本目录不能使用链接")
    return directory


def _python(directory: Path) -> Path:
    return directory / ("venv/Scripts/python.exe" if os.name == "nt" else "venv/bin/python")


def python_exe(runtime: Path = RUNTIME, *, pinned: bool = False) -> Path:
    return _python(runtime if pinned else active_runtime(runtime))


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


def _installed_metadata(runtime: Path) -> dict:
    data = _manifest(runtime)
    marker = runtime / "ready"
    if ("engines" not in data or "device" not in data) and marker.is_file():
        lines = marker.read_text(encoding="ascii", errors="ignore").split()
        # A legacy reader can straddle both atomic replacements. If the marker
        # is already new, the generation manifest must now be available too.
        data = _manifest(runtime)
        data.setdefault("device", "cuda" if "cuda" in lines else "cpu")
        data.setdefault("engines", ["roformer", "demucs"] if "roformer" in lines else ["demucs"])
        if "roformer" in data["engines"]:
            data.setdefault("roformer_model", ROFORMER_MODEL)
    return data


def read_runtime_manifest(runtime: Path = RUNTIME) -> dict:
    """Use one snapshot for the interpreter, assets, and both sets of installed capabilities."""
    data = _installed_metadata(runtime)
    directory = active_runtime(runtime, data)
    if not _python(directory).is_file():
        data = {}
    engines = [str(e) for e in (data.get("engines") or []) if str(e)]
    dereverb = bool(engines) and dereverb_ready(directory / "models", data)
    return {
        "installed": bool(engines),
        "generation": data.get("generation"),
        "device": ("cuda" if data.get("device") == "cuda" else "cpu") if data else None,
        "engines": engines,
        "roformer_model": str(data.get("roformer_model") or ""),
        "dereverb_installed": dereverb,
        "dereverb_model": DEREVERB_MODEL if dereverb else "",
        "lyrics_installed": bool(data.get("lyrics_installed", False)),
        "asr_model": str(data.get("asr_model") or ""),
        "aligner_model": str(data.get("aligner_model") or ""),
        "upgrade_available": bool(engines) and "roformer" not in engines,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@lru_cache(maxsize=32)
def _cached_sha256(path: Path, identity: tuple[int, ...]) -> str:
    # Status is polled frequently. Rehash on replacement or mutation.
    return _sha256_file(path)


def dereverb_ready(models: Path, data: dict | None = None) -> bool:
    if data is None:
        data = _manifest(models.parent)
    try:
        weight, config = models / DEREVERB_MODEL, models / DEREVERB_CONFIG
        for asset, key, minimum in ((weight, "dereverb_sha256", 10_000_000),
                                    (config, "dereverb_config_sha256", 200)):
            st = asset.stat()
            if not asset.is_file() or st.st_size < minimum:
                return False
            expected = data.get(key)
            if expected:
                identity = st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
                if _cached_sha256(asset, identity) != expected:
                    return False
            elif asset == weight:
                # Pre-checksum files have no trusted baseline. Repair with an offline load check.
                return False
        if config.stat().st_size > 1_048_576:
            return False
        text = config.read_text(encoding="utf-8-sig")
        return all(re.search(rf"^{section}:[ \t]*(?:#.*)?$", text, re.M)
                   for section in ("audio", "model", "inference"))
    except (OSError, UnicodeError):
        return False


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
    def verified_sha():
        if not model_file.is_file() or not yaml_file.is_file():
            return ""
        sha = _sha256_file(model_file)
        return sha if dereverb_ready(models_dir, {"dereverb_sha256": sha}) else ""

    if sha := verified_sha():
        return True, sha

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
        # These are staged copies only. A partial/bad previous download must not
        # cause the downloader's "already present" shortcut to suppress repair.
        model_file.unlink(missing_ok=True)
        yaml_file.unlink(missing_ok=True)
        proc = subprocess.run([python, "-I", "-B", "-c", dl_script], env=candidate_env, check=False)
        if proc.returncode == 0 and (sha := verified_sha()):
            return True, sha
    return False, ""


def _atomic_write(path: Path, payload: bytes) -> None:
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temp.write_bytes(payload)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _write_manifest(directory: Path, data: dict) -> None:
    _atomic_write(directory / MANIFEST_NAME,
                  (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def pin_worker_directory(runtime: Path, directory: Path) -> Path | None:
    """Register before spawning, then check that publication did not race registration."""
    if directory == runtime:
        return None  # An installer never removes the original legacy directory.
    marker = directory / f"worker-{uuid4().hex}.in-use"
    marker.touch(exist_ok=False)
    try:
        if active_runtime(runtime) != directory:
            raise RuntimeError("歌本组件已升级，请重试")
    except BaseException:
        marker.unlink(missing_ok=True)
        raise
    return marker


def _collect_retired(runtime: Path, previous: Path) -> None:
    """Only collect directories this installer retired after a successful switch."""
    try:
        if previous != runtime:
            (previous / ".retired").touch()
        for marker in (runtime / "versions").glob("*/.retired"):
            old = marker.parent
            if (not re.fullmatch("[0-9a-f]{32}", old.name)
                    or old.resolve() != runtime.resolve() / "versions" / old.name
                    or old == active_runtime(runtime) or any(old.glob("worker-*.in-use"))):
                continue
            # A running queue retains its old directory until the next upgrade.
            shutil.rmtree(old)
    except (OSError, ValueError):
        # Locked files must not turn a completed, verified install into a reported failure.
        print("旧版歌本组件仍在使用，稍后再清理")


def _check_runtime(directory: Path, manifest: dict) -> None:
    """Load the real workers offline, on CPU, with no input jobs. Verify preserved components too."""
    python = _python(directory)
    if not python.is_file():
        raise RuntimeError("歌本组件缺少 Python 环境")
    env = worker_env(directory)
    env["CUDA_VISIBLE_DEVICES"] = "-1"
    probes = [("separate_vocals.py", ["--engine", name]) for name in manifest["engines"]]
    if manifest.get("dereverb_installed"):
        if not dereverb_ready(directory / "models", manifest):
            raise RuntimeError("去混响模型或配置校验失败")
        probes.append(("separate_vocals.py", ["--engine", "dereverb"]))
    if manifest.get("lyrics_installed"):
        probes.extend(("lyrics_worker.py", ["--task", task, "--asr-model", manifest["asr_model"]])
                      for task in ("transcribe", "align"))
    for script, args in probes:
        subprocess.run([python, "-I", "-B", "-X", "utf8", ROOT / "tools/songs" / script,
                        "--batch-stdio", "--device", "cpu", "--models-dir", directory / "models", *args],
                       stdin=subprocess.DEVNULL, env=env, cwd=directory, timeout=600, check=True)


@contextmanager
def staged_runtime(runtime: Path):
    """The install lock serializes writers. One manifest replace switches all new readers.

    Build at the final path because venv launchers may embed it. Never hardlink mutable pip
    packages or downloads to the running generation. Existing workers keep their old paths.
    """
    data = _installed_metadata(runtime)
    previous = active_runtime(runtime, data)
    data.pop("generation", None)
    name = uuid4().hex
    directory = active_runtime(runtime, {"generation": name})
    directory.mkdir(parents=True)
    committed = False
    try:
        def ignore_caches(folder, names):
            return {"hf", "modelscope"} if Path(folder) == previous / "models" else set()

        for component in ("venv", "models", "bin"):
            source = previous / component
            if source.is_dir():
                # Exclude download caches, but keep torch hub and all offline model files.
                shutil.copytree(source, directory / component, symlinks=(component == "venv"), ignore=ignore_caches)
        data.setdefault("schema", 2)
        data.setdefault("engines", [])
        if not dereverb_ready(directory / "models", data):
            data.update(dereverb_installed=False, dereverb_model="", dereverb_sha256="", dereverb_config_sha256="")
            for asset in (DEREVERB_MODEL, DEREVERB_CONFIG):
                (directory / "models" / asset).unlink(missing_ok=True)
        yield directory, data
        _write_manifest(directory, data)
        _check_runtime(directory, data)

        # Commit the interpreter and its capabilities together. Legacy readers
        # must not see a new ready marker while the old generation is active.
        _write_manifest(runtime, {**data, "generation": name})
        committed = True
        if data["engines"]:
            try:
                _atomic_write(runtime / "ready", f"{data['engines'][0]}\n{data['device']}\n".encode("ascii"))
            except OSError:
                print("歌本组件已安装，旧版兼容标记更新失败")
        _collect_retired(runtime, previous)
    finally:
        if not committed:
            shutil.rmtree(directory)


def _record_dereverb(models: Path, manifest: dict, sha: str) -> None:
    manifest.update(dereverb_installed=True, dereverb_model=DEREVERB_MODEL, dereverb_sha256=sha,
                    dereverb_config_sha256=_sha256_file(models / DEREVERB_CONFIG))
    if not dereverb_ready(models, manifest):
        raise RuntimeError("去混响模型或配置校验失败")


def install_dereverb_only(*, runtime: Path = RUNTIME) -> None:
    """Install only the BS-RoFormer De-Reverb model into an existing separation runtime."""
    if not read_runtime_manifest(runtime)["installed"]:
        raise RuntimeError("请先安装人声分离组件")
    with staged_runtime(runtime) as (candidate, manifest):
        env = worker_env(candidate)
        python = _python(candidate)
        models_dir = candidate / "models"
        # An original HTDemucs-only venv predates audio-separator.
        probe = subprocess.run([python, "-I", "-B", "-c", "from audio_separator.separator import Separator"],
                               env=env, check=False)
        if probe.returncode:
            _install_audio_separator(python, env, manifest["device"])
        _ensure_ffmpeg_bin(candidate, python, env)
        ok, sha = _download_dereverb_model(python, env, models_dir)
        if not ok:
            raise RuntimeError("去混响模型下载失败，请检查网络后重试")
        _record_dereverb(models_dir, manifest, sha)
    print(f"清唱去混响模型已就绪（{DEREVERB_MODEL}）")


def main(device: str = "auto", *, runtime: Path = RUNTIME) -> None:
    resolved_device = ("cuda" if detect_nvidia_gpu() else "cpu") if device == "auto" else device
    with staged_runtime(runtime) as (candidate, manifest):
        _prepare(candidate, manifest, resolved_device)
    print(f"人声分离环境已就绪（引擎: {', '.join(manifest['engines'])}，设备: {manifest['device']}）")


def _install_audio_separator(python: Path, env: dict, device: str) -> None:
    sep_pkg = "audio-separator[gpu]" if device == "cuda" else "audio-separator[cpu]"
    _pip_install_with_mirrors(
        python, env, ["numpy<2", "soundfile", "demucs==4.0.1", sep_pkg],
        index_urls=["https://mirrors.aliyun.com/pypi/simple/", "https://pypi.org/simple/"],
    )


def _prepare(runtime: Path, manifest: dict, resolved_device: str) -> None:
    env = worker_env(runtime)
    python = python_exe(runtime)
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
    _install_audio_separator(python, env, resolved_device)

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
    if not roformer_ok and manifest["engines"]:
        raise RuntimeError("RoFormer 升级失败，已保留现有分离组件")
    dereverb_ok, dereverb_sha = _download_dereverb_model(python, env, models_dir)
    if dereverb_ok:
        _record_dereverb(models_dir, manifest, dereverb_sha)
    elif manifest.get("dereverb_installed"):
        raise RuntimeError("去混响模型升级失败，已保留现有分离组件")
    engines = ["roformer", "demucs"] if roformer_ok else ["demucs"]
    manifest.update({
        "schema": 2,
        "device": resolved_device,
        "engines": engines,
        "roformer_model": ROFORMER_MODEL if roformer_ok else "",
        "roformer_sha256": roformer_sha,
    })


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
