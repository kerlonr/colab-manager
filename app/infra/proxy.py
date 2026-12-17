from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import Callable


def check_port_available(host: str, port: int) -> bool:
    """Return True if a TCP listener can bind to (host, port)."""
    if port <= 0 or port > 65535:
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def allocate_ephemeral_port(host: str = "127.0.0.1") -> int:
    """Allocate a free ephemeral TCP port on host."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


class ActivityTcpProxy:
    """Async TCP proxy tracking active connections, activity, and half-close."""

    def __init__(
        self,
        *,
        listen_host: str,
        listen_port: int,
        target_host: str,
        target_port: int,
        on_activity: Callable[[], None],
        on_connections_change: Callable[[int], None] | None = None,
        connect_timeout: float = 10.0,
        half_close_timeout: float = 5.0,
    ) -> None:
        self.listen_host = listen_host
        self._requested_port = listen_port
        self.target_host = target_host
        self.target_port = target_port
        self._on_activity = on_activity
        self._on_connections_change = on_connections_change
        self.connect_timeout = connect_timeout
        self.half_close_timeout = half_close_timeout
        self._server: asyncio.AbstractServer | None = None
        self._active_connections = 0
        self._conn_tasks: set[asyncio.Task[None]] = set()

    @property
    def active_connections(self) -> int:
        return self._active_connections

    @property
    def listen_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self._requested_port

    def _set_connections(self, delta: int) -> None:
        self._active_connections = max(0, self._active_connections + delta)
        if self._on_connections_change is not None:
            self._on_connections_change(self._active_connections)

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._accept_client,
            host=self.listen_host,
            port=self._requested_port,
        )

    def _accept_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.create_task(self._handle_client(client_reader, client_writer))
        self._conn_tasks.add(task)
        task.add_done_callback(self._conn_tasks.discard)

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        self._on_activity()
        self._set_connections(1)
        remote_writer: asyncio.StreamWriter | None = None
        try:
            remote_reader, remote_writer = await asyncio.wait_for(
                asyncio.open_connection(self.target_host, self.target_port),
                timeout=self.connect_timeout,
            )

            async def pipe(
                src: asyncio.StreamReader,
                dst: asyncio.StreamWriter,
            ) -> None:
                try:
                    while True:
                        data = await src.read(65536)
                        if not data:
                            break
                        self._on_activity()
                        dst.write(data)
                        await dst.drain()
                    if dst.can_write_eof() and not dst.is_closing():
                        dst.write_eof()
                        await dst.drain()
                except Exception:
                    pass

            c2r = asyncio.create_task(pipe(client_reader, remote_writer))
            r2c = asyncio.create_task(pipe(remote_reader, client_writer))
            try:
                _, pending = await asyncio.wait(
                    {c2r, r2c},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if pending:
                    _, still_pending = await asyncio.wait(
                        pending,
                        timeout=self.half_close_timeout,
                    )
                    for task in still_pending:
                        task.cancel()
            finally:
                for task in (c2r, r2c):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(c2r, r2c, return_exceptions=True)
        except Exception:
            pass
        finally:
            for writer in (remote_writer, client_writer):
                if writer is not None and not writer.is_closing():
                    with contextlib.suppress(Exception):
                        writer.close()
            self._set_connections(-1)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        for task in list(self._conn_tasks):
            task.cancel()
        if self._conn_tasks:
            await asyncio.gather(*self._conn_tasks, return_exceptions=True)
            self._conn_tasks.clear()
        self._active_connections = 0
        if self._on_connections_change is not None:
            self._on_connections_change(0)
