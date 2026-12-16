from __future__ import annotations

from fastapi import APIRouter, Query, WebSocket

from app.core.auth import authenticate_websocket
from app.services.session_manager import ColabManagerService
from app.services.terminal import PtyTerminalBridge

ws_router = APIRouter()


@ws_router.websocket("/ws/terminal/{session_name}")
async def ws_terminal(
    websocket: WebSocket,
    session_name: str,
    force: bool = Query(default=False),
    api_key: str | None = Query(default=None),
) -> None:
    if not await authenticate_websocket(websocket, api_key=api_key):
        return

    await websocket.accept()
    service: ColabManagerService = websocket.app.state.service
    cmd = service.colab_client.build_terminal_cmd(session_name, force=force)
    pty_proc = service.runner.spawn_pty(cmd, env={"TERM": "xterm-256color"})

    def _on_activity() -> None:
        if session_name in service.sessions:
            service.sessions[session_name].touch()

    bridge = PtyTerminalBridge()
    await bridge.run(websocket, pty_proc, on_activity=_on_activity)
