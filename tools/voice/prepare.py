"""在项目目录内准备或校验 Windows x64 的 CosyVoice 3 环境。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parents[1]
LOCK = json.loads((HERE / "runtime.json").read_text(encoding="utf-8"))
PIP_WHEEL = "https://files.pythonhosted.org/packages/44/3c/d717024885424591d5376220b5e836c2d5293ce2011523c9de23ff7bf068/pip-25.3-py3-none-any.whl"
PIP_SHA256 = "9655943313a94722b7774661c21049070f6bbb0a1516bf02f7c8d5d9201514cd"


def matches(path: Path, expected: str, size: int | None = None) -> bool:
    if not path.is_file() or (size is not None and path.stat().st_size != size):
        return False
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(2**20), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected


def download(path: Path, urls: list[str], sha256: str, size: int | None = None) -> None:
    if matches(path, sha256, size):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    for attempt in range(4):
        try:
            offset = partial.stat().st_size if partial.exists() else 0
            if size is not None and offset >= size:
                offset = 0
            request = urllib.request.Request(urls[attempt % len(urls)], headers={"User-Agent": "YTavern"})
            if offset:
                request.add_header("Range", f"bytes={offset}-")
            with urllib.request.urlopen(request, timeout=90) as response:
                append = response.status == 206 and offset > 0
                if append and not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                    raise OSError(f"{path.name} 续传位置不匹配")
                with partial.open("ab" if append else "wb") as handle:
                    shutil.copyfileobj(response, handle, length=2**20)
            if not matches(partial, sha256, size):
                partial.unlink()
                raise OSError(f"{path.name} 校验失败")
            partial.replace(path)
            print(f"已校验 {path.name}", flush=True)
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and partial.exists():
                partial.unlink(missing_ok=True)
            if attempt == 3:
                raise
            time.sleep(2**attempt)
        except OSError:
            if attempt == 3:
                raise
            time.sleep(2**attempt)


def child_env(runtime: Path) -> dict[str, str]:
    env = os.environ.copy()
    for name, url in urllib.request.getproxies().items():
        if name in {"http", "https"}:
            env.setdefault(name.upper() + "_PROXY", url)
    env.update(PIP_CACHE_DIR=str(runtime / "pip-cache"), PIP_DISABLE_PIP_VERSION_CHECK="1", PYTHONUTF8="1")
    return env


def package_mismatches(python: Path) -> list[str]:
    expected = {"pip": "25.3", "setuptools": "75.6.0", "wheel": "0.45.1"}
    for line in (HERE / "requirements-win-cu121.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if " @ " in line:
            name, url = line.split(" @ ", 1)
            filename = Path(urllib.parse.unquote(urllib.parse.urlsplit(url).path)).name
            pinned = filename.split("-")[1]
        else:
            name, pinned = line.split("==", 1)
        expected[re.sub(r"[-_.]+", "-", name.lower())] = pinned
    inspect = ("from importlib.metadata import distributions; import json,re; "
               "print(json.dumps({re.sub('[-_.]+','-',d.metadata['Name'].lower()):d.version for d in distributions()}))")
    installed = json.loads(subprocess.check_output([str(python), "-c", inspect], text=True))
    return [f"{key}=={pinned} (现为 {installed.get(key, '缺失')})" for key, pinned in expected.items()
            if installed.get(key) != pinned]


def verify_interpreter(python: Path) -> None:
    inspect = ("import json,sys; print(json.dumps([sys.version.split()[0],sys.flags.isolated,sys.path]))")
    version, isolated, paths = json.loads(subprocess.check_output([str(python), "-c", inspect], text=True))
    if version != "3.10.11" or not isolated or any(not Path(p).resolve().is_relative_to(python.parent) for p in paths):
        raise RuntimeError("语音解释器应使用隔离的 CPython 3.10.11，并仅从自己的目录载入依赖。")


def python_env(runtime: Path, env: dict[str, str]) -> Path:
    prefix = runtime / "python"
    python = prefix / "python.exe"
    if not python.is_file():
        archive = runtime / "download/python-embed.zip"
        download(archive, [LOCK["python_url"]], LOCK["python_sha256"])
        with zipfile.ZipFile(archive) as z:
            z.extractall(prefix)
    version = subprocess.check_output([str(python), "-V"], text=True).strip()
    if version != "Python 3.10.11":
        raise RuntimeError(f"此清单需要 Python 3.10.11，发现 {version}")
    (prefix / "python310._pth").write_text("python310.zip\n.\nLib/site-packages\nimport site\n", encoding="ascii")
    packages = prefix / "Lib/site-packages"
    if not (packages / "pip-25.3.dist-info").is_dir():
        pip = runtime / "download/pip-25.3.whl"
        download(pip, [PIP_WHEEL], PIP_SHA256)
        with zipfile.ZipFile(pip) as z:
            z.extractall(packages)
    if not package_mismatches(python):
        return python
    cmd = [str(python), "-m", "pip", "install", "--timeout", "120", "--retries", "5"]
    subprocess.run(cmd + ["setuptools==75.6.0", "wheel==0.45.1"], env=env, check=True)
    subprocess.run(cmd + ["--no-build-isolation", "-r", str(HERE / "requirements-win-cu121.txt")], env=env, check=True)
    return python


def revision(directory: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--verify", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def verify_sources(source: Path) -> None:
    for relative_dir, expected in LOCK["python_source_trees"].items():
        folder = source / relative_dir
        paths = sorted((p.relative_to(folder).as_posix(), p) for p in folder.rglob("*.py"))
        digest = hashlib.sha256()
        for name, path in paths:
            content = path.read_bytes().replace(b"\r\n", b"\n")
            digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(content).digest())
        if digest.hexdigest() != expected:
            raise RuntimeError(f"推理源码完整性校验失败 {folder}")


def upstream(runtime: Path, env: dict[str, str]) -> None:
    source = runtime / "upstream"
    source.mkdir(exist_ok=True)
    git = ["git", "-C", str(source)]
    if not (source / ".git").exists():
        if any(source.iterdir()):
            raise RuntimeError(f"源码目录中已有其他文件 {source}")
        subprocess.run(git + ["init", "-q"], env=env, check=True)
    current = revision(source)
    if current and current != LOCK["source_revision"]:
        raise RuntimeError(f"该源码目录使用了其他提交，请选择新的运行目录 {source}")
    if not current:
        subprocess.run(git + ["fetch", "--depth=1", LOCK["source_url"], LOCK["source_revision"]], env=env, check=True)
        subprocess.run(git + ["checkout", "--detach", "FETCH_HEAD"], env=env, check=True)
    subprocess.run(git + ["submodule", "update", "--init", "--depth", "1", "--", "third_party/Matcha-TTS"],
                   env=env, check=True)
    if revision(source / "third_party/Matcha-TTS") != LOCK["matcha_revision"]:
        raise RuntimeError("Matcha-TTS 提交校验失败")


def model(runtime: Path, verify_only: bool) -> None:
    model_id = LOCK["model_id"]
    folder = runtime / "models" / model_id.split("/")[-1]
    def check_one(item: tuple[str, dict]) -> None:
        name, expected = item
        path = folder / name
        if verify_only:
            if not matches(path, expected["sha256"], expected["bytes"]):
                raise ValueError(f"缺少或损坏的模型文件 {path}")
            return
        urls = [f"https://huggingface.co/{model_id}/resolve/{LOCK['model_revision']}/{name}?download=true",
                f"https://modelscope.cn/models/{model_id}/resolve/master/{name}"]
        download(path, urls, expected["sha256"], expected["bytes"])
    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(check_one, LOCK["files"].items()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=APP / ".runtime/voice")
    parser.add_argument("--verify", action="store_true", help="只读校验已准备的运行环境")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("当前提供的依赖清单适用于 Windows x64。")
    runtime = args.runtime.resolve()
    python = runtime / "python/python.exe"
    if args.verify:
        if not python.is_file():
            raise FileNotFoundError(python)
        verify_sources(runtime / "upstream")
        model(runtime, True)
    else:
        # 锁由 Windows 在进程退出时释放，失败后的准备工作可直接重试。
        import msvcrt

        runtime.mkdir(parents=True, exist_ok=True)
        with (runtime / ".install.lock").open("a+b") as lock:
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            env = child_env(runtime)
            upstream(runtime, env)
            verify_sources(runtime / "upstream")
            python = python_env(runtime, env)
            model(runtime, False)
    verify_interpreter(python)
    mismatches = package_mismatches(python)
    if mismatches:
        raise RuntimeError("解释器依赖与锁定版本不符：" + "、".join(mismatches))
    subprocess.run([str(python), "-m", "pip", "check"], check=True)
    print(f"语音运行环境已通过校验 {runtime}")


if __name__ == "__main__":
    main()
