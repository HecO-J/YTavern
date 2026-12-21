"""Start or reuse the local YTavern server."""
import argparse
import os
import sys
import subprocess
import time
import webbrowser
from importlib.util import find_spec
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.voice.service_probe import State, probe
from backend.core.instance import instance_id
from backend.core.paths import APP_ROOT, USER_DATA_DIR


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18790)
    parser.add_argument("--engine", choices=("auto", "none", "cosyvoice3", "gsv"))
    parser.add_argument("--safe-mode", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    return args


def resolve_python_exe(root):
    exe = root / ".venv/Scripts/python.exe"
    return exe if exe.is_file() else Path(sys.executable)


def is_desktop_runtime_available() -> bool:
    return os.name == "nt" and all(find_spec(name) is not None for name in ("webview", "pystray", "PIL"))


def _same_python(exe: Path) -> bool:
    try:
        return exe.resolve() == Path(sys.executable).resolve()
    except OSError:
        return False


def _desktop_runtime_ready(exe: Path) -> bool:
    if _same_python(exe):
        return is_desktop_runtime_available()
    probe_cmd = [
        exe, "-B", "-X", "utf8", "-c",
        "from importlib.util import find_spec; raise SystemExit(0 if all(find_spec(n) is not None for n in ('webview', 'pystray', 'PIL')) else 1)",
    ]
    try:
        return subprocess.run(
            probe_cmd,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def wait_for_backend(child, port, expected, *, timeout=90, cancelled=None):
    deadline = time.monotonic() + timeout
    while child.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (cancelled and cancelled()):
            break
        if probe(port, expected, "auto", starting=True, timeout=min(remaining, 5.0)) == State.READY:
            return child.poll() is None
        time.sleep(.05)
    return False


def spawn_backend(port, engine, data_dir, shutdown_token=None, *, creationflags=0):
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    if engine:
        env["YTAVERN_TTS_ENGINE"] = engine
    if shutdown_token:
        env["YTAVERN_DESKTOP_SHUTDOWN_TOKEN"] = shutdown_token
    env["YTAVERN_USER_DATA"] = str(data_dir)
    return subprocess.Popen(
        [resolve_python_exe(ROOT), "-B", "-X", "utf8", "-u", "-m", "backend.core.process_log", "--port", str(port)],
        cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT, close_fds=True,
        creationflags=creationflags | getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=os.name != "nt",
    )


def main(argv=None):
    args = parse_args(argv)
    if args.safe_mode:
        os.environ["YTAVERN_SAFE_MODE"] = "1"
    expected = instance_id(APP_ROOT, USER_DATA_DIR)
    safe_mode = os.environ.get("YTAVERN_SAFE_MODE") == "1"
    state = probe(args.port, expected, "auto") if safe_mode else None
    if state == State.NORMAL_INSTANCE:
        print("请先退出正在运行的普通模式酒馆，再启动安全模式。")
        return 1
    if os.name == "nt" and not args.headless and not args.browser and os.getenv("YTAVERN_NO_DESKTOP") != "1":
        exe = resolve_python_exe(ROOT)
        if _desktop_runtime_ready(exe):
            if safe_mode:
                # pythonw runs detached. Report a conflict to this caller while
                # retaining the same check in the child for simultaneous starts.
                from tools.desktop_app import SingleInstanceGuard
                try:
                    if SingleInstanceGuard(USER_DATA_DIR).wake_running_windows_desktop():
                        return 0
                except (RuntimeError, OSError) as exc:
                    print(f"无法启动安全模式。{exc}")
                    return 1
            pythonw = exe.with_name("pythonw.exe")
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            command = [pythonw if pythonw.is_file() else exe, "-B", "-X", "utf8", ROOT / "tools/desktop_app.py",
                       "--port", str(args.port)]
            if args.engine:
                command.extend(["--engine", args.engine])
            subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             creationflags=subprocess.CREATE_NO_WINDOW)
            return 0
        print("桌面组件未就绪，将使用浏览器打开 YTavern。")
    if state is None:
        state = probe(args.port, expected, "auto")
    if state == State.OCCUPIED:
        print("端口已被其他服务或用户资料占用。")
        return 1
    if state == State.FREE:
        exe = resolve_python_exe(ROOT)
        # A second Python process importing FastAPI duplicates most of server startup.
        if _same_python(exe):
            available = all(find_spec(name) is not None for name in ("fastapi", "uvicorn", "regex"))
        else:
            available = subprocess.run([exe, "-B", "-c", "import fastapi, uvicorn, regex"]).returncode == 0
        if not available:
            print("请运行 python tools/setup_tavern.py 安装服务依赖。")
            return 1
        log_path = USER_DATA_DIR / "logs" / f"server-{args.port}.log"
        child = spawn_backend(args.port, args.engine, USER_DATA_DIR)
        if not wait_for_backend(child, args.port, expected):
            if child.poll() is None:
                if os.name == "nt":
                    # The Windows venv executable can own a CPython subprocess.
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(child.pid)],
                                   capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                else:
                    child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            print(f"服务未在预期端口就绪，请检查 {log_path}。")
            return 1
    if not args.headless:
        webbrowser.open(f"http://127.0.0.1:{args.port}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
