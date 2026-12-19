from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from app.core.config import PresetsStore, Settings
from app.domain.models import (
    ColabAuthStatus,
    ManagedSession,
    OllamaHealthResult,
    RemoteSession,
    SessionStatus,
    UsageSnapshot,
)
from app.infra.colab_client import ColabClient, ColabCliError
from app.infra.health import OllamaHealthChecker
from app.infra.proxy import check_port_available
from app.infra.runner import CommandRunner, ManagedProcess
from app.infra.sqlite_repo import SQLiteRepository
from app.services.errors import (
    PortConflictError,
    PresetNotFoundError,
    SessionConflictError,
    SessionNotFoundError,
    SessionProvisionError,
    SessionStopError,
    SessionTimeoutError,
)
from app.services.event_hub import EventHub
from app.services.monitor import SessionMonitor
from app.services.provisioner import (
    await_session_ready,
    create_and_launch_session,
    resolve_existing_session,
    validate_reused_running,
)
from app.services.reconciler import (
    reconcile_persisted_row,
    stop_managed_session_locked,
    stop_remote_only_session,
    sync_sessions_with_remote,
)
from app.services.tunnel_supervisor import TunnelSupervisor

logger = logging.getLogger(__name__)

__all__ = [
    "ColabManagerService",
    "PortConflictError",
    "PresetNotFoundError",
    "SessionConflictError",
    "SessionNotFoundError",
    "SessionProvisionError",
    "SessionStopError",
    "SessionTimeoutError",
    "StartResult",
]


@dataclass(frozen=True)
class StartResult:
    """Result returned by ``ColabManagerService.start_preset``."""

    session: ManagedSession
    reused: bool


class ColabManagerService:
    """Orchestrates Colab VM provisioning, tunnels, proxies, health, and auto-stop."""

    def __init__(
        self,
        *,
        settings: Settings,
        presets_store: PresetsStore,
        colab_client: ColabClient,
        runner: CommandRunner,
        health_checker: OllamaHealthChecker,
        repo: SQLiteRepository,
    ) -> None:
        self.settings = settings
        self.presets_store = presets_store
        self.colab_client = colab_client
        self.runner = runner
        self.health_checker = health_checker
        self.repo = repo

        self.sessions: dict[str, ManagedSession] = {}
        self.usage_cache: UsageSnapshot = UsageSnapshot()
        self.colab_auth: ColabAuthStatus = ColabAuthStatus(
            status="unknown",
            auth_mode=settings.colab_auth_mode,
            ssh_key_found=True,
            detail="Ainda não verificado.",
            checked_at=0.0,
        )
        self.remote_sessions_cache: list[RemoteSession] = []
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_lock_refs: dict[str, int] = {}
        self._shutdown_event = asyncio.Event()
        self._total_estimated_units_cache: float | None = None

        self._event_hub = EventHub()
        self._tunnel_supervisor = TunnelSupervisor(
            settings=settings,
            colab_client=colab_client,
            health_checker=health_checker,
            check_port_free=self._check_port_free_for_session,
        )
        self._monitor = SessionMonitor(
            settings=settings,
            sessions=self.sessions,
            colab_client=colab_client,
            repo=repo,
            tunnel_supervisor=self._tunnel_supervisor,
            session_lock=self._session_lock,
            stop_session_locked=self._stop_session_locked,
            refresh_colab_state=self.refresh_colab_state,
            notify=self.notify,
            shutdown_event=self._shutdown_event,
        )

    @property
    def _subscribers(self) -> set[asyncio.Queue[str | None]]:
        return self._event_hub.subscribers

    @property
    def is_shutting_down(self) -> bool:
        """Return True once service shutdown has been initiated."""
        return self._shutdown_event.is_set()

    def _set_remote_sessions(self, sessions: list[RemoteSession]) -> None:
        self.remote_sessions_cache = sessions

    def _get_session_lock(self, session_name: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_name)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_name] = lock
        return lock

    def _prune_session_lock(self, session_name: str, lock: asyncio.Lock | None = None) -> None:
        if session_name in self.sessions:
            return
        current = self._session_locks.get(session_name)
        if current is None:
            self._session_lock_refs.pop(session_name, None)
            return
        if lock is not None and current is not lock:
            return
        if self._session_lock_refs.get(session_name, 0) > 0 or current.locked():
            return
        self._session_locks.pop(session_name, None)
        self._session_lock_refs.pop(session_name, None)

    @contextlib.asynccontextmanager
    async def _session_lock(self, session_name: str) -> AsyncIterator[asyncio.Lock]:
        lock = self._get_session_lock(session_name)
        self._session_lock_refs[session_name] = self._session_lock_refs.get(session_name, 0) + 1
        try:
            async with lock:
                yield lock
        finally:
            remaining = self._session_lock_refs.get(session_name, 1) - 1
            if remaining <= 0:
                self._session_lock_refs.pop(session_name, None)
                self._prune_session_lock(session_name, lock)
            else:
                self._session_lock_refs[session_name] = remaining

    def _get_total_estimated_units(self) -> float:
        if self._total_estimated_units_cache is None:
            self._total_estimated_units_cache = self.repo.get_total_estimated_units()
        return self._total_estimated_units_cache

    async def _ensure_total_estimated_units(self) -> float:
        if self._total_estimated_units_cache is None:
            self._total_estimated_units_cache = await asyncio.to_thread(
                self.repo.get_total_estimated_units
            )
        return self._total_estimated_units_cache

    def _record_session_end(
        self,
        record_id: int | None,
        session_name: str,
        stop_reason: str,
        rate_per_hour: float = 0.0,
        stopped_by: str = "",
    ) -> None:
        self.repo.record_session_end(
            record_id,
            session_name,
            stop_reason,
            rate_per_hour,
            stopped_by=stopped_by,
        )
        self._total_estimated_units_cache = None

    async def _record_session_end_async(
        self,
        record_id: int | None,
        session_name: str,
        stop_reason: str,
        rate_per_hour: float = 0.0,
        stopped_by: str = "",
    ) -> None:
        await asyncio.to_thread(
            self.repo.record_session_end,
            record_id,
            session_name,
            stop_reason,
            rate_per_hour,
            stopped_by,
        )
        self._total_estimated_units_cache = None

    def _classify_auth_status(self, usage: UsageSnapshot) -> ColabAuthStatus:
        checked_at = usage.updated_at or time.time()
        raw = self.colab_client.classify_auth_status(usage)
        if isinstance(raw, ColabAuthStatus):
            if raw.checked_at == 0.0:
                return ColabAuthStatus(
                    status=raw.status,
                    auth_mode=raw.auth_mode,
                    ssh_key_found=raw.ssh_key_found,
                    detail=raw.detail,
                    checked_at=checked_at,
                )
            return raw
        return ColabAuthStatus(
            status=str(raw.get("status", "unknown")),
            auth_mode=str(raw.get("auth_mode", self.settings.colab_auth_mode)),
            ssh_key_found=bool(raw.get("ssh_key_found", True)),
            detail=str(raw.get("detail", "")),
            checked_at=float(raw.get("checked_at") or checked_at),
        )

    def subscribe(self) -> asyncio.Queue[str | None]:
        """Register an SSE subscriber queue for overview change notifications."""
        return self._event_hub.subscribe()

    def unsubscribe(self, q: asyncio.Queue[str | None]) -> None:
        """Remove an SSE subscriber queue."""
        self._event_hub.unsubscribe(q)

    def notify(self) -> None:
        """Schedule a debounced SSE update broadcast to all active subscribers."""
        self._event_hub.notify()

    async def _drain_tunnel_stderr(
        self,
        sess: ManagedSession,
        proc: ManagedProcess,
        tail: deque[str],
    ) -> None:
        await self._tunnel_supervisor.drain_stderr(sess, proc, tail)

    async def start_background_monitor(self) -> None:
        """Start the periodic background monitoring task if not already running."""
        self._monitor.start()

    async def shutdown(self) -> None:
        """Gracefully close SSE streams, monitor loop, start tasks, and local proxies."""
        self._shutdown_event.set()
        self._event_hub.close_all()
        await self._monitor.stop()

        for sess in list(self.sessions.values()):
            if sess.start_task and not sess.start_task.done():
                sess.start_task.cancel()
                with contextlib.suppress(BaseException):
                    await sess.start_task
            await self._tunnel_supervisor.cleanup(sess)

    def _check_port_free_for_session(self, session_name: str, local_port: int) -> None:
        if local_port <= 0:
            return
        for other_name, other in self.sessions.items():
            if (
                other_name != session_name
                and other.status in (SessionStatus.STARTING, SessionStatus.RUNNING)
                and other.local_port == local_port
            ):
                raise PortConflictError(
                    f"Porta local {local_port} já reservada pela sessão '{other_name}'."
                )
        if not check_port_available(self.settings.proxy_bind_host, local_port):
            raise PortConflictError(f"Porta local {local_port} já está ocupada no host.")

    async def reconcile_on_startup(self) -> None:
        """Reconcile persisted ``managed_sessions`` against live Colab state."""
        saved_rows = await asyncio.to_thread(self.repo.list_managed_sessions)
        usage = await self.colab_client.get_usage()
        self.usage_cache = usage
        self.colab_auth = self._classify_auth_status(usage)

        try:
            remote_sessions = await self.colab_client.list_sessions()
        except ColabCliError as exc:
            logger.warning(
                "Falha ao consultar sessões do Colab no startup (%s); "
                "mantendo estado persistido sem remoção.",
                exc,
            )
            self.notify()
            return

        self.remote_sessions_cache = remote_sessions
        remote_map = {r.session_name: r for r in remote_sessions}
        now = time.time()

        for row in saved_rows:
            sess = await reconcile_persisted_row(
                row,
                remote_map,
                settings=self.settings,
                colab_client=self.colab_client,
                repo=self.repo,
                tunnel_supervisor=self._tunnel_supervisor,
                health_checker=self.health_checker,
                record_session_end=self._record_session_end_async,
                notify=self.notify,
                now=now,
            )
            if sess is not None:
                self.sessions[sess.session_name] = sess

        await asyncio.to_thread(self.repo.close_orphan_history_records, set(self.sessions.keys()))
        self._total_estimated_units_cache = None
        self.notify()

    async def refresh_colab_state(self) -> dict[str, Any]:
        """Refresh Colab usage, auth classification, and remote session status."""
        usage = await self.colab_client.get_usage()
        self.usage_cache = usage
        self.colab_auth = self._classify_auth_status(usage)

        try:
            remote_sessions = await self.colab_client.list_sessions()
        except ColabCliError as exc:
            logger.warning(
                "Falha ao listar sessões do Colab (%s); mantendo sessões locais ativas.",
                exc,
            )
            await self._ensure_total_estimated_units()
            self.notify()
            return self.get_overview()

        self.remote_sessions_cache = remote_sessions
        await sync_sessions_with_remote(
            sessions=self.sessions,
            active_names={r.session_name for r in remote_sessions},
            usage_rate=usage.usage_rate,
            repo=self.repo,
            tunnel_supervisor=self._tunnel_supervisor,
            session_lock=self._session_lock,
            record_session_end=self._record_session_end_async,
        )

        await self._ensure_total_estimated_units()
        self.notify()
        return self.get_overview()

    async def get_colab_auth(self, refresh: bool = False) -> ColabAuthStatus:
        """Return cached or freshly probed Colab CLI/SSH authentication status."""
        if refresh:
            usage = await self.colab_client.get_usage()
            self.usage_cache = usage
            self.colab_auth = self._classify_auth_status(usage)
            self.notify()
        return self.colab_auth

    async def logout_colab(self) -> tuple[bool, str, ColabAuthStatus]:
        """Execute ``colab logout`` via client and refresh Colab auth status."""
        rc, output = await self.colab_client.logout()
        usage = await self.colab_client.get_usage()
        self.usage_cache = usage
        self.colab_auth = self._classify_auth_status(usage)
        self.notify()
        return rc == 0, output, self.colab_auth

    def get_overview(self) -> dict[str, Any]:
        """Return current usage, Colab auth status, managed/unmanaged sessions, and history."""
        managed_names = set(self.sessions.keys())
        unmanaged = [
            r.to_dict() for r in self.remote_sessions_cache if r.session_name not in managed_names
        ]
        return {
            "usage": self.usage_cache.to_dict(),
            "colab_auth": self.colab_auth.to_dict(),
            "managed_sessions": [s.to_dict() for s in self.sessions.values()],
            "unmanaged_sessions": unmanaged,
            "total_estimated_units_history": self._get_total_estimated_units(),
        }

    def get_session(self, session_name: str) -> ManagedSession:
        """Fetch an actively managed session by name or raise ``SessionNotFoundError``."""
        sess = self.sessions.get(session_name)
        if sess is None:
            raise SessionNotFoundError(f"Sessão '{session_name}' não está gerenciada.")
        return sess

    async def start_preset(
        self,
        preset_id: str,
        *,
        wait: bool = False,
        timeout_sec: int | None = None,
        reuse_if_running: bool = True,
        adopt_existing: bool = True,
        idle_timeout_min: int | None = None,
        stop_on_error: bool = True,
        actor: str = "",
    ) -> StartResult:
        """Start or reuse a Colab session from a configured preset."""
        presets = await asyncio.to_thread(self.presets_store.load)
        if preset_id not in presets:
            raise PresetNotFoundError(f"Preset '{preset_id}' não encontrado.")
        cfg = presets[preset_id]

        reused, reused_running = False, False
        sess: ManagedSession | None = None

        async with self._session_lock(cfg.session):
            existing = self.sessions.get(cfg.session)
            if existing is not None:
                sess, reused, reused_running = await resolve_existing_session(
                    existing,
                    cfg,
                    sessions=self.sessions,
                    repo=self.repo,
                    tunnel_supervisor=self._tunnel_supervisor,
                    notify=self.notify,
                    reuse_if_running=reuse_if_running,
                    idle_timeout_min=idle_timeout_min,
                    wait=wait,
                )

            if sess is None:
                sess = await create_and_launch_session(
                    preset_id,
                    cfg,
                    settings=self.settings,
                    sessions=self.sessions,
                    colab_client=self.colab_client,
                    repo=self.repo,
                    tunnel_supervisor=self._tunnel_supervisor,
                    check_port_free=self._check_port_free_for_session,
                    set_remote_sessions=self._set_remote_sessions,
                    refresh_colab_state=self.refresh_colab_state,
                    get_usage_rate=lambda: self.usage_cache.usage_rate,
                    get_active_remote_count=lambda: len(self.remote_sessions_cache),
                    record_session_end=self._record_session_end_async,
                    notify=self.notify,
                    adopt_existing=adopt_existing,
                    idle_timeout_min=idle_timeout_min,
                    stop_on_error=stop_on_error,
                    actor=actor,
                )

        if reused_running:
            await validate_reused_running(
                sess,
                sessions=self.sessions,
                repo=self.repo,
                session_lock=self._session_lock,
                check_health=self.check_session_health,
                notify=self.notify,
                wait=wait,
            )
            return StartResult(session=sess, reused=True)

        if wait:
            await await_session_ready(sess, cfg, timeout_sec=timeout_sec)

        return StartResult(session=sess, reused=reused)

    async def check_session_health(self, session_name: str) -> OllamaHealthResult:
        """Probe Ollama health via ``internal_tunnel_port`` without touching activity."""
        sess = self.get_session(session_name)
        if sess.local_port <= 0 or sess.internal_tunnel_port <= 0:
            return OllamaHealthResult(
                ok=sess.status == SessionStatus.RUNNING,
                detail="Sessão sem encaminhamento de porta configurado.",
            )
        if not sess.tunnel_alive:
            sess.ollama_ready = False
            return OllamaHealthResult(
                ok=False,
                endpoint=f"http://127.0.0.1:{sess.internal_tunnel_port}",
                expected_model=sess.ollama_model,
                detail="Túnel SSH não está ativo.",
            )
        res = await self.health_checker.check(
            port=sess.internal_tunnel_port,
            expected_model=sess.ollama_model,
            timeout=self.settings.health_probe_timeout_sec,
        )
        sess.ollama_ready = res.ok
        return res

    async def _stop_session_locked(
        self,
        session_name: str,
        *,
        reason: str = "manual",
        if_exists: bool = True,
        actor: str = "",
    ) -> dict[str, Any]:
        sess = self.sessions.get(session_name)
        if sess is None:
            return await stop_remote_only_session(
                session_name,
                reason=reason,
                if_exists=if_exists,
                colab_client=self.colab_client,
                repo=self.repo,
                usage_rate=self.usage_cache.usage_rate,
                set_remote_sessions=self._set_remote_sessions,
                record_session_end=self._record_session_end_async,
                actor=actor,
            )
        return await stop_managed_session_locked(
            sess,
            reason=reason,
            sessions=self.sessions,
            colab_client=self.colab_client,
            repo=self.repo,
            tunnel_supervisor=self._tunnel_supervisor,
            set_remote_sessions=self._set_remote_sessions,
            record_session_end=self._record_session_end_async,
            notify=self.notify,
            actor=actor,
        )

    async def stop_session(
        self,
        session_name: str,
        *,
        reason: str = "manual",
        if_exists: bool = True,
        actor: str = "",
    ) -> dict[str, Any]:
        """Stop a managed or remote Colab session and record history on confirmation."""
        async with self._session_lock(session_name):
            result = await self._stop_session_locked(
                session_name,
                reason=reason,
                if_exists=if_exists,
                actor=actor,
            )
        await self.refresh_colab_state()
        return result

    def set_keep_alive(self, session_name: str, enabled: bool) -> dict[str, Any]:
        """Toggle keep-alive pings for a managed session."""
        sess = self.get_session(session_name)
        sess.keep_alive = enabled
        sess.touch()
        sess.log(f"Keep-alive {'ATIVADO' if enabled else 'DESATIVADO'}.")
        self.repo.save_managed_session(sess)
        self.notify()
        return sess.to_dict()

    def set_idle_timeout(self, session_name: str, minutes: int) -> dict[str, Any]:
        """Update idle auto-stop timeout (minutes) for a managed session."""
        sess = self.get_session(session_name)
        sess.idle_timeout_min = max(0, minutes)
        sess.touch()
        sess.log(f"Auto-stop ajustado para {sess.idle_timeout_min} min.")
        self.repo.save_managed_session(sess)
        self.notify()
        return sess.to_dict()

    def touch_session(self, session_name: str) -> dict[str, Any]:
        """Reset inactivity timer for a managed session."""
        sess = self.get_session(session_name)
        sess.touch()
        self.repo.save_managed_session(sess)
        self.notify()
        return sess.to_dict()

    async def run_monitor_tick(self, *, sync_remote: bool = False) -> None:
        """Execute a single monitor cycle (exposed for deterministic testing)."""
        await self._monitor.run_tick(sync_remote=sync_remote)
