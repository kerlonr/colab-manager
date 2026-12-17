from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable

from fastapi import WebSocket, WebSocketDisconnect

from app.infra.runner import PtyProcess


class PtyTerminalBridge:
    """Bidirectional bridge between an interactive PtyProcess and a WebSocket."""

    async def run(
        self,
        websocket: WebSocket,
        pty_proc: PtyProcess,
        *,
        on_activity: Callable[[], None] | None = None,
    ) -> None:
        async def _forward_pty_output() -> None:
            while True:
                chunk = await pty_proc.read(4096)
                if not chunk:
                    break
                await websocket.send_text(chunk.decode("utf-8", errors="replace"))

        sender_task = asyncio.create_task(_forward_pty_output())
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    msg = {"type": "input", "data": raw}

                if not isinstance(msg, dict):
                    msg = {"type": "input", "data": raw}

                mtype = msg.get("type")
                if mtype == "resize":
                    try:
                        cols = max(10, min(500, int(msg.get("cols", 100))))
                        rows = max(10, min(500, int(msg.get("rows", 30))))
                    except (ValueError, TypeError):
                        continue
                    pty_proc.resize(cols, rows)
                elif mtype == "input":
                    data = msg.get("data", "")
                    if isinstance(data, str) and data:
                        await pty_proc.write(data.encode("utf-8"))
                        if on_activity is not None:
                            on_activity()
        except WebSocketDisconnect:
            pass
        finally:
            sender_task.cancel()
            with contextlib.suppress(BaseException):
                await sender_task
            await asyncio.to_thread(pty_proc.close)
