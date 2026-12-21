"""Standalone restart helper. No application modules or database handles in this process."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager

if __name__ == "__main__":
    # Run with -I -S. Load the installed policy before acknowledging the handoff.
    sys.path.append(str(Path(__file__).resolve().parent))
    import update_package as package
else:
    from backend.services import update_package as package


def workspace(root: Path) -> Path:
    path = root / ".runtime" / "updates"
    profile = (root / (os.getenv("YTAVERN_USER_DATA", "").strip() or "user_data")).resolve()
    if (path.resolve() != path or path.is_relative_to(profile) or profile.is_relative_to(path)
            or any((path / name).resolve() != path / name for name in ("lock", "state.json", package.ARCHIVE_NAME))):
        raise package.PackageError("更新目录经过链接或与个人资料重叠，已停止更新。")
    return path


@contextmanager
def exclusive(folder: Path):
    """One writer per installation, even with multiple server ports or profiles."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise package.PackageError("另一个酒馆实例正在更新，请稍后重试。") from exc
        yield


def write_state(folder: Path, state: dict) -> None:
    temp = tempfile.NamedTemporaryFile(dir=folder, delete=False)
    path = Path(temp.name)
    try:
        with temp:
            temp.write(json.dumps(state, ensure_ascii=True, allow_nan=False).encode())
            temp.flush()
            os.fsync(temp.fileno())
        path.replace(folder / "state.json")
    finally:
        path.unlink(missing_ok=True)


def _health(port, expected) -> bool:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/api/health?startup=true")
        response = conn.getresponse()
        return response.status == 200 and json.loads(response.read()).get("instance_id") == expected
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return False
    finally:
        conn.close()


def _restart(root, port, expected):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    child = subprocess.Popen(
        [sys.executable, "-B", "-X", "utf8", "-u", "-m", "backend.core.process_log", "--port", str(port)],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags, close_fds=True, start_new_session=os.name != "nt",
    )
    deadline = time.monotonic() + 90
    while child.poll() is None and time.monotonic() < deadline:
        if _health(port, expected) and child.poll() is None:
            return
        time.sleep(.25)
    if child.poll() is None:
        # The Windows venv redirector can own a second interpreter.
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(child.pid)],
                           creationflags=flags, capture_output=True, timeout=10)
        else:
            child.kill()
        child.wait(timeout=10)
    raise RuntimeError("新版本未能正常启动。")


def _wait_for_parent(pid):
    if os.name == "nt":
        import _winapi
        handle = _winapi.OpenProcess(0x00100000, False, pid)
        try:
            print("ready", flush=True)
            if sys.stdin.buffer.readline() != b"install\n":
                return None
            return _winapi.WaitForSingleObject(handle, 90000) == 0
        finally:
            _winapi.CloseHandle(handle)
    print("ready", flush=True)
    if sys.stdin.buffer.readline() != b"install\n":
        return None
    deadline = time.monotonic() + 90
    while os.getppid() == pid and time.monotonic() < deadline:
        time.sleep(.1)
    return os.getppid() != pid


def install(root: Path, folder: Path, state: dict, restart) -> None:
    archive = folder / package.ARCHIVE_NAME
    try:
        installed = json.loads((root / "assets_manifest.json").read_bytes())
        if installed.get("tag") != state["current"]:
            raise package.PackageError("本机版本已改变，请重新检查。")
        package.apply_package(root, archive, state["manifest"], state["version"], state["repo"], restart)
        state.update(current=state["version"], state="latest", message="新版本已安装。")
    except Exception as exc:
        reason = str(exc) if isinstance(exc, (package.PackageError, package.ManualUpdate)) else (
            "新版启动失败。" if isinstance(exc, RuntimeError) else "替换文件失败，请检查空间和占用情况。")
        state.update(state="error", message=f"更新未完成。{reason}")
        if isinstance(exc, package.RollbackError):
            return
        try:
            restart()
        except Exception:
            state["message"] += " 请手动重启酒馆。"
    finally:
        state.pop("manifest", None)
        write_state(folder, state)
        archive.unlink(missing_ok=True)


def main():
    root = Path(__file__).resolve().parents[2]
    folder = workspace(root)
    job = json.loads(sys.stdin.buffer.readline())
    with exclusive(folder):
        state = json.loads((folder / "state.json").read_bytes())
        if state["state"] != "applying" or state["manifest"] != job["manifest"]:
            raise ValueError("更新状态已改变。")
        exited = _wait_for_parent(job["pid"])
        if exited is None:
            return
        if not exited:
            state.update(state="error", message="等待旧版服务退出超时，未安装更新。")
            write_state(folder, state)
            return
        install(root, folder, state, lambda: _restart(root, job["port"], job["instance"]))


if __name__ == "__main__":
    main()
