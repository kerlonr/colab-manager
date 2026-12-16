from __future__ import annotations

import asyncio
import socket

import pytest

from app.infra.proxy import (
    ActivityTcpProxy,
    allocate_ephemeral_port,
    check_port_available,
)


def test_port_helpers() -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    assert port > 0
    assert check_port_available("127.0.0.1", port) is True

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        assert check_port_available("127.0.0.1", port) is False
    finally:
        sock.close()


@pytest.mark.asyncio
async def test_activity_tcp_proxy_half_close_and_connection_count() -> None:
    # Mock backend that waits for client EOF before sending full response (tests half-close!)
    payload_body = b"HTTP/1.1 200 OK\r\nContent-Length: 17\r\n\r\ncomplete-response"

    async def handle_backend(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_data = await reader.read()  # Waits for client write_eof()!
        assert b"GET /test" in request_data
        writer.write(payload_body)
        await writer.drain()
        writer.close()

    backend = await asyncio.start_server(handle_backend, host="127.0.0.1", port=0)
    backend_port = backend.sockets[0].getsockname()[1]

    activity_hits = 0
    observed_counts: list[int] = []

    def on_activity() -> None:
        nonlocal activity_hits
        activity_hits += 1

    proxy = ActivityTcpProxy(
        listen_host="127.0.0.1",
        listen_port=0,
        target_host="127.0.0.1",
        target_port=backend_port,
        on_activity=on_activity,
        on_connections_change=observed_counts.append,
    )
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.listen_port)
        writer.write(b"GET /test HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        writer.write_eof()

        # Give event loop a tick to observe active connection >= 1
        response = await reader.read()
        assert response == payload_body
        writer.close()
        await asyncio.sleep(0.02)

        assert activity_hits >= 2
        assert 1 in observed_counts
        assert proxy.active_connections == 0
    finally:
        await proxy.close()
        backend.close()
        await backend.wait_closed()
