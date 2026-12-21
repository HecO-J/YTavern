"""核对回环端口的实际酒馆实例、引擎与就绪状态。供两个桌面启动入口共用。"""
from __future__ import annotations

import argparse
import enum
import http.client
import json
import os
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

APP = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APP))
from backend.core.instance import instance_id, windows_port_idle
from backend.core.paths import APP_ROOT, USER_DATA_DIR


class State(enum.IntEnum):
    READY = 0
    FREE = 1
    OCCUPIED = 2
    TEXT_ONLY = 3
    FAILED = 4
    NORMAL_INSTANCE = 5


def identify(health: object, expected_instance: str, engine: str) -> State:
    if not isinstance(health, dict) or health.get("status") != "ok" or health.get("instance_id") != expected_instance:
        return State.OCCUPIED
    if os.environ.get("YTAVERN_SAFE_MODE") == "1" and health.get("safe_mode") is not True:
        return State.NORMAL_INSTANCE
    if engine == "auto" or health.get("tts_requested_engine") == engine:
        if health.get("tts_ready") is False or engine == "auto" or health.get("tts_engine") == engine:
            return State.READY
    return State.OCCUPIED


def probe(port: int, expected_instance: str, engine: str, *, starting: bool = False, timeout: float = 5.0) -> State:
    if windows_port_idle(port):
        return State.FREE
    try:
        connect_timeout = min(.12, timeout) if starting else timeout
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=connect_timeout)) as connection:
            if starting:
                # Keep short retries confined to connect(). A slow first health
                # response (including older backends) still gets its usual budget.
                connection.connect()
                connection.sock.settimeout(timeout)
            connection.request("GET", "/api/health?startup=1")
            response = connection.getresponse()
            if response.status != 200:
                return State.OCCUPIED
            health = json.loads(response.read(65536))
    except ConnectionRefusedError:
        return State.FREE
    except (OSError, ValueError, http.client.HTTPException):
        return State.OCCUPIED
    return identify(health, expected_instance, engine)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--wait", type=float, default=0)
    parser.add_argument("--start", choices=("console", "hidden"), help="以独立控制台或后台进程启动当前包的后端")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or args.wait < 0:
        parser.error("请提供有效的回环端口及等待秒数。")
    expected = instance_id(APP_ROOT, USER_DATA_DIR)
    engine = os.environ.get("YTAVERN_TTS_ENGINE", "gsv").strip().lower()
    if args.start:
        existing = probe(args.port, expected, engine)
        if existing != State.FREE:
            return int(existing)
        env = os.environ.copy()
        env["YTAVERN_ROOT"] = str(APP_ROOT)
        if env.get("YTAVERN_USER_DATA", "").strip():
            env["YTAVERN_USER_DATA"] = str(USER_DATA_DIR)
        options = {"creationflags": getattr(subprocess, "CREATE_NEW_CONSOLE", 0)}
        if args.start == "hidden":
            options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                       "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-u", str(APP_ROOT / "backend/main.py"),
                          "--host", "127.0.0.1", "--port", str(args.port)], cwd=APP_ROOT,
                         env=env, close_fds=True, **options)
        return 0
    deadline = time.monotonic() + args.wait
    while True:
        state = probe(args.port, expected, engine)
        if state != State.FREE or not args.wait:
            break
        if time.monotonic() >= deadline:
            print("启动等待已超时。")
            return int(State.FAILED)
        time.sleep(0.4)
    if state == State.TEXT_ONLY:
        print("当前酒馆以文字模式运行，GPT-SoVITS 语音不可用。")
    elif state == State.OCCUPIED:
        print("此端口属于其他服务、其他酒馆目录或其他用户资料。请使用原服务窗口。")
    elif state == State.NORMAL_INSTANCE:
        print("请先退出正在运行的普通模式酒馆，再启动安全模式。")
    elif state == State.FAILED:
        print(f"当前酒馆的 {engine} 语音未就绪，请查看后端窗口。")
    return int(state)


if __name__ == "__main__":
    raise SystemExit(main())
