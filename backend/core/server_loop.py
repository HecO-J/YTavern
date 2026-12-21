"""Keep the Windows desktop server's IOCP transport safe on abrupt tab closes."""
from __future__ import annotations

import asyncio
import errno
import socket
import sys


def server_loop() -> str:
    # Only these CPython releases share the affected implementation and the
    # no-argument Server._detach API. Don't change other runtimes or loop policy.
    if (sys.platform == "win32" and sys.implementation.name == "cpython"
            and (3, 10) <= sys.version_info[:2] <= (3, 12)):
        return "backend.core.server_loop:windows_loop"
    return "auto"


def windows_loop() -> asyncio.AbstractEventLoop:
    import _overlapped
    import struct
    from asyncio.proactor_events import _ProactorSocketTransport
    from asyncio.windows_events import IocpProactor

    class DesktopProactor(IocpProactor):
        def accept(self, listener):
            # 3.10–3.12 close the listening socket on *any* failed AcceptEx.
            # Own the per-client socket until the result has been delivered.
            return self._loop.create_task(self._next_client(listener))

        async def _next_client(self, listener):
            self._register_with_iocp(listener)
            while listener.fileno() != -1:
                try:
                    return await self._accept_one(listener)
                except OSError as error:
                    if (not isinstance(error, (ConnectionResetError, ConnectionAbortedError))
                            and error.winerror != _overlapped.ERROR_NETNAME_DELETED):
                        raise
                    await asyncio.sleep(0)
            raise asyncio.CancelledError

        async def _accept_one(self, listener):
            client = self._get_accept_socket(listener.family)
            try:
                request = _overlapped.Overlapped(0)
                request.AcceptEx(listener.fileno(), client.fileno())
                await self._register(request, listener, lambda _n, _key, op: op.getresult())
                if listener.fileno() == -1:
                    raise asyncio.CancelledError
                client.setsockopt(socket.SOL_SOCKET, _overlapped.SO_UPDATE_ACCEPT_CONTEXT,
                                  struct.pack("@P", listener.fileno()))
                client.settimeout(listener.gettimeout())
                return client, client.getpeername()
            except BaseException:
                client.close()
                raise

    class DesktopSocketTransport(_ProactorSocketTransport):
        def _call_connection_lost(self, exc):
            # A peer reset can make shutdown() fail even after a normal close.
            # Finish releasing both references before forwarding any other error.
            if self._called_connection_lost:
                return
            self._called_connection_lost = True
            sock, server = self._sock, self._server
            try:
                self._protocol.connection_lost(exc)
            finally:
                try:
                    if sock.fileno() != -1:
                        sock.shutdown(socket.SHUT_RDWR)
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                    pass
                except OSError as error:
                    if error.errno != errno.ENOTCONN:
                        raise
                finally:
                    self._sock = self._server = None
                    try:
                        sock.close()
                    finally:
                        if server is not None:
                            server._detach()

    class DesktopLoop(asyncio.ProactorEventLoop):
        def _make_socket_transport(self, sock, protocol, waiter=None, extra=None, server=None):
            return DesktopSocketTransport(self, sock, protocol, waiter, extra, server)

    return DesktopLoop(DesktopProactor())
