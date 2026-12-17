from __future__ import annotations

import contextlib
import logging
from urllib.parse import urlparse

from fastapi import APIRouter, Query, WebSocket, status

from app.core.auth import authenticate_websocket
from app.core.config import SESSION_NAME_RE, Settings
from app.services.session_manager import ColabManagerService
from app.services.terminal import PtyTerminalBridge

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

ws_router = APIRouter()


def _extract_host_only(host_header: str | None) -> str:
    if not host_header:
        return ""
    parsed = urlparse(f"//{host_header.strip()}")
    return (parsed.hostname or "").lower()


def _is_origin_allowed(websocket: WebSocket, settings: Settings | None) -> bool:
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    origin_host = (urlparse(origin).hostname or "").lower()
    if not origin_host:
        return False

    request_host = _extract_host_only(websocket.headers.get("host"))
    if request_host and origin_host == request_host:
        return True

    public_host = (settings.public_host if settings else "").strip().lower()
    if public_host and origin_host == public_host:
        return True

    return origin_host in LOOPBACK_HOSTS and request_host in LOOPBACK_HOSTS


@ws_router.websocket("/ws/terminal/{session_name}")
async def ws_terminal(
    websocket: WebSocket,
    session_name: str,
    force: bool = Query(default=False),
    api_key: str | None = Query(default=None),
) -> None:
    """Authenticate, validate session/origin, and bridge an interactive PTY terminal."""
    if not await authenticate_websocket(websocket, api_key=api_key):
        return

    settings: Settings | None = getattr(websocket.app.state, "settings", None)
    if not _is_origin_allowed(websocket, settings):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    if not SESSION_NAME_RE.match(session_name):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    actor = getattr(websocket.state, "auth_subject", None) or "anonymous"
    logger.info("Terminal WebSocket conectado para sessão '%s' por '%s'.", session_name, actor)

    service: ColabManagerService = websocket.app.state.service
    cmd = service.colab_client.build_terminal_cmd(session_name, force=force)
    try:
        pty_proc = service.runner.spawn_pty(cmd, env={"TERM": "xterm-256color"})
    except Exception as exc:
        logger.warning("Falha ao abrir PTY para '%s': %s", session_name, exc)
        with contextlib.suppress(Exception):
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
        return

    def _on_activity() -> None:
        if session_name in service.sessions:
            service.sessions[session_name].touch()

    bridge = PtyTerminalBridge()
    try:
        await bridge.run(websocket, pty_proc, on_activity=_on_activity)
    finally:
        logger.info("Terminal WebSocket encerrado para sessão '%s' por '%s'.", session_name, actor)
