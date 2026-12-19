from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from app.core.config import Settings
from app.domain.models import ManagedSession, SessionStatus
from app.infra.colab_client import ColabClient
from app.infra.sqlite_repo import SQLiteRepository
from app.services.errors import SessionStopError
from app.services.tunnel_supervisor import TunnelSupervisor

logger = logging.getLogger(__name__)


class SessionMonitor:
    """Periodic monitor enforcing max runtime, tunnel liveness, idle stop, and keep-alive."""

    def __init__(
        self,
        *,
        settings: Settings,
        sessions: dict[str, ManagedSession],
        colab_client: ColabClient,
        repo: SQLiteRepository,
        tunnel_supervisor: TunnelSupervisor,
        session_lock: Callable[[str], AbstractAsyncContextManager[asyncio.Lock]],
        stop_session_locked: Callable[..., Awaitable[dict[str, Any]]],
        refresh_colab_state: Callable[[], Awaitable[dict[str, Any]]],
        notify: Callable[[], None],
        shutdown_event: asyncio.Event,
    ) -> None:
        self.settings = settings
        self._sessions = sessions
        self._colab_client = colab_client
        self._repo = repo
        self._tunnel_supervisor = tunnel_supervisor
        self._session_lock = session_lock
        self._stop_session_locked = stop_session_locked
        self._refresh_colab_state = refresh_colab_state
        self._notify = notify
        self._shutdown_event = shutdown_event
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the periodic background monitor task if not already running."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Cancel and await the background monitor task if active."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _enforce_max_runtime(self, name: str, sess: ManagedSession, now: float) -> bool:
        if sess.max_runtime_min <= 0 or (now - sess.started_at) < sess.max_runtime_min * 60.0:
            return False

        stopped = False
        stop_error: SessionStopError | None = None
        async with self._session_lock(name):
            current = self._sessions.get(name)
            if (
                current is not None
                and current.status == SessionStatus.RUNNING
                and current.max_runtime_min > 0
                and (time.time() - current.started_at) >= current.max_runtime_min * 60.0
            ):
                current.log(
                    f"Tempo máximo de execução ({current.max_runtime_min} min) atingido. "
                    "Encerrando..."
                )
                try:
                    await self._stop_session_locked(name, reason="max_runtime")
                    stopped = True
                except SessionStopError as exc:
                    stop_error = exc
        if stop_error is not None:
            logger.warning("Erro ao encerrar '%s' por max_runtime: %s", name, stop_error)
            return True
        if stopped:
            await self._refresh_colab_state()
            return True
        return False

    async def _check_tunnel(self, name: str, sess: ManagedSession) -> bool:
        if sess.local_port <= 0 or sess.remote_port <= 0 or sess.tunnel_alive:
            return False

        reopen_failed = False
        async with self._session_lock(name):
            current = self._sessions.get(name)
            if (
                current is not None
                and current.status == SessionStatus.RUNNING
                and not current.tunnel_alive
            ):
                try:
                    reopened = await self._tunnel_supervisor.ensure_tunnel_alive(
                        current,
                        log_message="Túnel SSH caiu; tentando reabrir...",
                        check_health=True,
                    )
                    if reopened:
                        await asyncio.to_thread(self._repo.save_managed_session, current)
                        self._notify()
                except Exception:
                    await asyncio.to_thread(self._repo.save_managed_session, current)
                    self._notify()
                    reopen_failed = True
        return reopen_failed

    async def _enforce_idle_timeout(self, name: str) -> bool:
        current = self._sessions.get(name)
        if current is None or current.status != SessionStatus.RUNNING:
            return True
        if current.idle_timeout_min <= 0 or current.active_connections != 0:
            return False

        idle_sec = time.time() - current.last_activity_at
        if idle_sec < current.idle_timeout_min * 60.0:
            return False

        stopped = False
        stop_error: SessionStopError | None = None
        async with self._session_lock(name):
            locked_sess = self._sessions.get(name)
            if (
                locked_sess is not None
                and locked_sess.status == SessionStatus.RUNNING
                and locked_sess.active_connections == 0
                and locked_sess.idle_timeout_min > 0
            ):
                recheck_idle_sec = time.time() - locked_sess.last_activity_at
                if recheck_idle_sec >= locked_sess.idle_timeout_min * 60.0:
                    locked_sess.log(
                        f"Inativa há {int(recheck_idle_sec // 60)} min "
                        f"(limite: {locked_sess.idle_timeout_min} min). Encerrando..."
                    )
                    try:
                        await self._stop_session_locked(name, reason="idle_timeout")
                        stopped = True
                    except SessionStopError as exc:
                        stop_error = exc
        if stop_error is not None:
            logger.warning("Erro ao encerrar '%s' por idle_timeout: %s", name, stop_error)
            return True
        if stopped:
            await self._refresh_colab_state()
            return True
        return False

    async def _send_keep_alive(self, name: str) -> None:
        current = self._sessions.get(name)
        if current is None or current.status != SessionStatus.RUNNING:
            return
        if (
            not current.keep_alive
            or time.time() - current.last_ping_at < current.keep_alive_interval_min * 60.0
        ):
            return

        current.last_ping_at = time.time()
        current.log("Keep-alive: enviando ping para manter VM ativa...")
        rc, _, err = await self._colab_client.exec_python(name, "print('keepalive')", timeout=20.0)
        if rc == 0:
            current.log("Keep-alive OK.")
        else:
            current.log(f"Keep-alive falhou: {err.strip()[:120]}")
        if self._sessions.get(name) is current:
            await asyncio.to_thread(self._repo.save_managed_session, current)

    async def run_tick(self, *, sync_remote: bool = False) -> None:
        """Execute a single monitor cycle with lock-revalidated stop checks.

        Args:
            sync_remote: When True, refreshes remote Colab session state before checking sessions.
        """
        if sync_remote:
            await self._refresh_colab_state()
        now = time.time()

        for name, sess in list(self._sessions.items()):
            if sess.status != SessionStatus.RUNNING:
                continue
            if await self._enforce_max_runtime(name, sess, now):
                continue
            if await self._check_tunnel(name, sess):
                continue
            if await self._enforce_idle_timeout(name):
                continue
            await self._send_keep_alive(name)

    async def _loop(self) -> None:
        tick = 0
        while not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(self.settings.monitor_interval_sec)
                if self._shutdown_event.is_set():
                    break
                tick += 1
                sync_remote = tick % self.settings.colab_sync_ticks == 0
                await self.run_tick(sync_remote=sync_remote)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Erro inesperado no loop de monitoramento em background.")
                await asyncio.sleep(min(5.0, self.settings.monitor_interval_sec))
