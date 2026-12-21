# -*- coding: utf-8 -*-
"""Dedicated secondary uvicorn listener host for physically isolated remote traffic."""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from typing import Any, Dict, Iterator, Optional

import uvicorn


class _NoSignalUvicornServer(uvicorn.Server):
    """Uvicorn server variant that leaves process-wide SIGINT/SIGTERM handlers untouched."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class _RemoteListenerASGIWrapper:
    """Marks all HTTP/WebSocket scopes arriving via the remote port without mutating caller scopes."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            while True:
                message = await receive()
                msg_type = message.get("type")
                if msg_type == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg_type == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
                else:
                    return
        if scope_type in ("http", "websocket"):
            remote_scope = {**scope, "tavern_remote_listener": True}
            await self.app(remote_scope, receive, send)
            return
        await self.app(scope, receive, send)


def _bind_tcp_socket(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if (host and ":" in host) else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return sock
    except BaseException:
        sock.close()
        raise


class RemoteListenerHost:
    """Dynamically starts and stops an isolated remote HTTP/WebSocket listener on the running loop."""

    def __init__(self, app: Any) -> None:
        self._wrapped_app = _RemoteListenerASGIWrapper(app)
        self._server: Optional[_NoSignalUvicornServer] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._sock: Optional[socket.socket] = None
        self._bound_host: Optional[str] = None
        self._bound_port: Optional[int] = None
        self._last_error: str = ""

    @property
    def running(self) -> bool:
        return (
            self._server is not None
            and self._server.started
            and self._task is not None
            and not self._task.done()
        )

    @property
    def bound_port(self) -> Optional[int]:
        return self._bound_port if self.running else None

    @property
    def bound_host(self) -> Optional[str]:
        return self._bound_host if self.running else None

    @property
    def last_error(self) -> str:
        return self._last_error

    async def start(self, host: str, port: int, *, startup_timeout: float = 5.0) -> None:
        clean_host = str(host or "0.0.0.0").strip() or "0.0.0.0"
        target_port = int(port)
        if not (0 <= target_port <= 65535):
            self._last_error = "远程端口配置无效，必须在 1–65535 之间"
            raise ValueError(self._last_error)

        if self.running and target_port != 0 and self._bound_host == clean_host and self._bound_port == target_port:
            self._last_error = ""
            return

        await self.stop()

        try:
            sock = _bind_tcp_socket(clean_host, target_port)
        except OSError as exc:
            self._last_error = f"远程端口 {target_port} 已被占用或无法监听 ({exc})"
            raise

        actual_port = int(sock.getsockname()[1])
        config = uvicorn.Config(
            self._wrapped_app,
            host=clean_host,
            port=actual_port,
            log_level="warning",
            ws_per_message_deflate=False,
            proxy_headers=False,
            lifespan="off",
        )
        server = _NoSignalUvicornServer(config)
        loop = asyncio.get_running_loop()
        task = loop.create_task(server.serve(sockets=[sock]))
        self._server = server
        self._task = task
        self._sock = sock

        deadline = loop.time() + max(0.5, float(startup_timeout))
        try:
            while not server.started:
                if task.done():
                    exc = task.exception()
                    if exc is not None:
                        raise RuntimeError(f"远程监听启动失败: {exc}") from exc
                    raise RuntimeError("远程监听启动提前退出")
                if loop.time() >= deadline:
                    raise RuntimeError(f"远程监听在端口 {actual_port} 启动超时")
                await asyncio.sleep(0.01)
        except BaseException as exc:
            self._last_error = str(exc)
            await self.stop(clear_error=False)
            raise

        self._bound_host = clean_host
        self._bound_port = actual_port
        self._last_error = ""

    async def stop(self, *, clear_error: bool = True) -> None:
        server = self._server
        task = self._task
        sock = self._sock
        self._server = None
        self._task = None
        self._sock = None
        self._bound_host = None
        self._bound_port = None
        if clear_error:
            self._last_error = ""

        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except asyncio.TimeoutError:
                if server is not None:
                    server.force_exit = True
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
            except BaseException:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
