from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from typing import Any

from app.core.config import PresetConfig, PresetsStore, Settings
from app.domain.models import (
    ManagedSession,
    OllamaHealthResult,
    RemoteSession,
    SessionStage,
    SessionStatus,
    UsageSnapshot,
)
from app.infra.colab_client import ColabClient, build_bootstrap_script
from app.infra.health import OllamaHealthChecker
from app.infra.proxy import (
    ActivityTcpProxy,
    allocate_ephemeral_port,
    check_port_available,
)
from app.infra.runner import CommandRunner
from app.infra.sqlite_repo import SQLiteRepository


class PresetNotFoundError(Exception):
    """Raised when a requested preset ID does not exist."""


class SessionNotFoundError(Exception):
    """Raised when a requested session does not exist."""


class SessionConflictError(Exception):
    """Raised when a session operation conflicts with current state."""


class PortConflictError(SessionConflictError):
    """Raised when the requested local proxy port is already bound."""


class SessionProvisionError(Exception):
    """Raised when provisioning, bootstrap, tunneling, or healthcheck fails."""

    def __init__(self, message: str, *, failed_stage: str | None = None) -> None:
        super().__init__(message)
        self.failed_stage = failed_stage


class SessionTimeoutError(Exception):
    """Raised when waiting for a session to become ready times out."""


@dataclass(frozen=True)
class StartResult:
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
        self.remote_sessions_cache: list[RemoteSession] = []
        self._monitor_task: asyncio.Task[None] | None = None
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._notify_pending = False

    def _get_session_lock(self, session_name: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_name)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_name] = lock
        return lock

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=20)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def notify(self) -> None:
        if not self._subscribers or self._notify_pending:
            return
        self._notify_pending = True

        def _flush() -> None:
            self._notify_pending = False
            for q in list(self._subscribers):
                if q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait("update")

        try:
            loop = asyncio.get_running_loop()
            loop.call_later(0.25, _flush)
        except RuntimeError:
            self._notify_pending = False

    async def start_background_monitor(self) -> None:
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def shutdown(self) -> None:
        if self._monitor_task:
            self._monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._monitor_task
            self._monitor_task = None
        for sess in list(self.sessions.values()):
            if sess.start_task and not sess.start_task.done():
                sess.start_task.cancel()
                with contextlib.suppress(BaseException):
                    await sess.start_task
            await self._cleanup_local_forwarding(sess)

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
        """Reconcile persisted managed_sessions against live Colab state."""
        saved_rows = self.repo.list_managed_sessions()
        usage = await self.colab_client.get_usage()
        remote_sessions = await self.colab_client.list_sessions()
        self.usage_cache = usage
        self.remote_sessions_cache = remote_sessions
        remote_map = {r.session_name: r for r in remote_sessions}
        now = time.time()

        for row in saved_rows:
            name = row["session_name"]
            remote = remote_map.get(name)
            db_record_id = row.get("db_record_id")
            rate = float(row.get("rate_per_hour") or 0.0)

            if remote is None:
                self.colab_client.cleanup_control_socket(name)
                self.repo.record_session_end(db_record_id, name, "external_or_restart", rate)
                self.repo.delete_managed_session(name)
                continue

            status = row.get("status", "")
            if status == SessionStatus.STOPPING:
                await self.colab_client.stop_session(name)
                self.colab_client.cleanup_control_socket(name)
                self.repo.record_session_end(db_record_id, name, "restart_cleanup", rate)
                self.repo.delete_managed_session(name)
                continue

            if status == SessionStatus.ERROR:
                self.colab_client.cleanup_control_socket(name)
                self.repo.record_session_end(db_record_id, name, "error_recovery", rate)
                self.repo.delete_managed_session(name)
                continue

            max_runtime_min = int(row.get("max_runtime_min") or 0)
            started_at = float(row.get("started_at") or now)
            if max_runtime_min > 0 and (now - started_at) >= max_runtime_min * 60.0:
                await self.colab_client.stop_session(name)
                self.colab_client.cleanup_control_socket(name)
                self.repo.record_session_end(db_record_id, name, "max_runtime_recovery", rate)
                self.repo.delete_managed_session(name)
                continue

            keep_alive = bool(row.get("keep_alive"))
            idle_timeout_min = int(row.get("idle_timeout_min") or 0)
            last_activity_at = float(row.get("last_activity_at") or now)
            if (
                not keep_alive
                and idle_timeout_min > 0
                and (now - last_activity_at) >= idle_timeout_min * 60.0
            ):
                await self.colab_client.stop_session(name)
                self.colab_client.cleanup_control_socket(name)
                self.repo.record_session_end(db_record_id, name, "idle_timeout_recovery", rate)
                self.repo.delete_managed_session(name)
                continue

            sess = ManagedSession(
                session_name=name,
                preset_id=row.get("preset_id"),
                preset_name=row.get("preset_name") or name,
                gpu=row.get("gpu") or "none",
                status=SessionStatus.STARTING,
                stage=SessionStage.TUNNELING,
                started_at=started_at,
                last_activity_at=last_activity_at,
                last_ping_at=float(row.get("last_ping_at") or now),
                idle_timeout_min=idle_timeout_min,
                max_runtime_min=max_runtime_min,
                keep_alive=keep_alive,
                keep_alive_interval_min=int(row.get("keep_alive_interval_min") or 10),
                local_port=int(row.get("local_port") or 0),
                remote_port=int(row.get("remote_port") or 0),
                internal_tunnel_port=0,
                ollama_model=row.get("ollama_model") or "",
                rate_per_hour=rate,
                db_record_id=db_record_id,
                public_host=self.settings.public_host,
                _on_change=self.notify,
            )
            self.sessions[name] = sess
            sess.log("Sessão reidratada após reinício do manager.")

            if sess.local_port > 0 and sess.remote_port > 0:
                if not check_port_available(self.settings.proxy_bind_host, sess.local_port):
                    sess.mark_error(
                        f"Porta local {sess.local_port} ocupada durante recovery.",
                        failed_stage=SessionStage.TUNNELING,
                    )
                    self.repo.save_managed_session(sess)
                    continue
                try:
                    sess.internal_tunnel_port = allocate_ephemeral_port()
                    await self._start_tunnel_and_proxy(sess)
                    if sess.ollama_model:
                        health = await self.health_checker.check(
                            port=sess.internal_tunnel_port,
                            expected_model=sess.ollama_model,
                            timeout=self.settings.health_probe_timeout_sec,
                        )
                        sess.ollama_ready = health.ok
                except Exception as exc:
                    await self._cleanup_local_forwarding(sess)
                    sess.mark_error(
                        f"Falha ao restaurar túnel: {exc}",
                        failed_stage=SessionStage.TUNNELING,
                    )
                    self.repo.save_managed_session(sess)
                    continue

            sess.mark_ready()
            self.repo.save_managed_session(sess)

        self.repo.close_orphan_history_records(set(self.sessions.keys()))
        self.notify()

    async def refresh_colab_state(self) -> dict[str, Any]:
        usage = await self.colab_client.get_usage()
        self.usage_cache = usage

        remote_sessions = await self.colab_client.list_sessions()
        self.remote_sessions_cache = remote_sessions

        active_names = {r.session_name for r in remote_sessions}
        total_rate = usage.usage_rate
        n_active = max(1, len(active_names))

        for name, sess in list(self.sessions.items()):
            if sess.status == SessionStatus.RUNNING and name not in active_names:
                sess.log("Sessão encerrada externamente no Colab.")
                await self._cleanup_local_forwarding(sess)
                self.repo.record_session_end(
                    sess.db_record_id, name, "external", sess.rate_per_hour
                )
                self.repo.delete_managed_session(name)
                del self.sessions[name]
            elif (
                sess.status == SessionStatus.RUNNING
                and sess.rate_per_hour == 0.0
                and total_rate > 0
            ):
                sess.rate_per_hour = round(total_rate / n_active, 2)
                if sess.db_record_id is not None:
                    self.repo.update_session_rate(sess.db_record_id, sess.rate_per_hour)
                self.repo.save_managed_session(sess)

        self.notify()
        return self.get_overview()

    def get_overview(self) -> dict[str, Any]:
        managed_names = set(self.sessions.keys())
        unmanaged = [
            r.to_dict() for r in self.remote_sessions_cache if r.session_name not in managed_names
        ]
        return {
            "usage": self.usage_cache.to_dict(),
            "managed_sessions": [s.to_dict() for s in self.sessions.values()],
            "unmanaged_sessions": unmanaged,
            "total_estimated_units_history": self.repo.get_total_estimated_units(),
        }

    def get_session(self, session_name: str) -> ManagedSession:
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
    ) -> StartResult:
        presets = self.presets_store.load()
        if preset_id not in presets:
            raise PresetNotFoundError(f"Preset '{preset_id}' não encontrado.")
        cfg = presets[preset_id]

        lock = self._get_session_lock(cfg.session)
        reused = False
        sess: ManagedSession | None = None

        async with lock:
            existing = self.sessions.get(cfg.session)
            if existing is not None:
                if existing.status == SessionStatus.RUNNING:
                    if not reuse_if_running:
                        raise SessionConflictError(f"Sessão '{cfg.session}' já está em execução.")
                    existing.touch()
                    if idle_timeout_min is not None:
                        existing.idle_timeout_min = max(0, idle_timeout_min)
                    self.repo.save_managed_session(existing)
                    self.notify()
                    return StartResult(session=existing, reused=True)

                if existing.status == SessionStatus.STARTING:
                    if not reuse_if_running:
                        raise SessionConflictError(f"Sessão '{cfg.session}' já está iniciando.")
                    sess = existing
                    reused = True
                elif existing.status == SessionStatus.STOPPING:
                    raise SessionConflictError(f"Sessão '{cfg.session}' está sendo encerrada.")
                else:
                    # Previous attempt errored out; clean up and allow retry
                    await self._cleanup_local_forwarding(existing)
                    self.repo.delete_managed_session(cfg.session)
                    self.sessions.pop(cfg.session, None)

            if sess is None:
                remote_sessions = await self.colab_client.list_sessions()
                self.remote_sessions_cache = remote_sessions
                remote_exists = any(r.session_name == cfg.session for r in remote_sessions)
                if remote_exists and not adopt_existing:
                    raise SessionConflictError(f"Sessão '{cfg.session}' já existe no Colab.")

                self._check_port_free_for_session(cfg.session, cfg.local_port)

                eff_idle = (
                    max(0, idle_timeout_min)
                    if idle_timeout_min is not None
                    else cfg.idle_timeout_min
                )
                internal_port = (
                    allocate_ephemeral_port() if cfg.local_port > 0 and cfg.remote_port > 0 else 0
                )
                sess = ManagedSession(
                    session_name=cfg.session,
                    preset_id=preset_id,
                    preset_name=cfg.name,
                    gpu=cfg.gpu,
                    status=SessionStatus.STARTING,
                    stage=(
                        SessionStage.BOOTSTRAPPING if remote_exists else SessionStage.PROVISIONING
                    ),
                    idle_timeout_min=eff_idle,
                    max_runtime_min=cfg.max_runtime_min,
                    keep_alive=cfg.keep_alive,
                    keep_alive_interval_min=cfg.keep_alive_interval_min,
                    local_port=cfg.local_port,
                    remote_port=cfg.remote_port,
                    internal_tunnel_port=internal_port,
                    ollama_model=cfg.ollama_model,
                    public_host=self.settings.public_host,
                    _on_change=self.notify,
                )
                if remote_exists:
                    sess.log(f"Adotando sessão remota '{cfg.session}' para preset '{cfg.name}'...")
                else:
                    sess.log(
                        f"Iniciando preset '{cfg.name}' "
                        f"(sessão='{cfg.session}', GPU='{cfg.gpu}')..."
                    )
                self.sessions[cfg.session] = sess
                self.repo.save_managed_session(sess)
                sess.start_task = asyncio.create_task(
                    self._provision_session(sess, cfg, skip_provision=remote_exists)
                )
                self.notify()

        if wait:
            eff_timeout = float(timeout_sec if timeout_sec is not None else cfg.ready_timeout_sec)
            try:
                await asyncio.wait_for(sess.ready_event.wait(), timeout=eff_timeout)
            except TimeoutError as exc:
                raise SessionTimeoutError(
                    f"Timeout ({eff_timeout}s) aguardando sessão '{cfg.session}' ficar pronta "
                    f"(stage={sess.stage})."
                ) from exc

            if sess.status == SessionStatus.RUNNING:
                return StartResult(session=sess, reused=reused)
            if sess.status == SessionStatus.ERROR:
                raise SessionProvisionError(
                    sess.error_message or "Falha ao provisionar sessão.",
                    failed_stage=sess.failed_stage,
                )
            raise SessionProvisionError(
                f"Sessão '{cfg.session}' não está pronta (status={sess.status}).",
                failed_stage=sess.failed_stage,
            )

        return StartResult(session=sess, reused=reused)

    async def _provision_session(
        self,
        sess: ManagedSession,
        cfg: PresetConfig,
        *,
        skip_provision: bool = False,
    ) -> None:
        try:
            # 1. Provision Colab runtime
            if not skip_provision:
                sess.set_stage(SessionStage.PROVISIONING)
                self.repo.save_managed_session(sess)
                rc, tail = await self.colab_client.create_session(
                    cfg.session,
                    gpu=cfg.gpu,
                    high_mem=cfg.high_mem,
                    on_log=sess.log,
                    timeout=self.settings.provision_timeout_sec,
                )
                if rc != 0:
                    raise RuntimeError(tail or f"colab new falhou (rc={rc})")

            await self.refresh_colab_state()
            rate = self.usage_cache.usage_rate
            n_active = max(1, self.usage_cache.active_assignments or 1)
            sess.rate_per_hour = round(rate / n_active, 2)
            sess.db_record_id = self.repo.record_session_start(
                sess.session_name, sess.preset_id, sess.gpu, sess.rate_per_hour
            )
            self.repo.save_managed_session(sess)

            # 2. Bootstrap VM via SSH
            bootstrap_script = build_bootstrap_script(
                ollama_model=cfg.ollama_model,
                ollama_context_length=cfg.ollama_context_length,
                custom_script=cfg.bootstrap_script,
            )
            if bootstrap_script:
                sess.set_stage(SessionStage.BOOTSTRAPPING)
                self.repo.save_managed_session(sess)
                rc_b, tail_b = await self.colab_client.run_bootstrap(
                    cfg.session,
                    bootstrap_script,
                    on_log=sess.log,
                    timeout=self.settings.bootstrap_timeout_sec,
                )
                if rc_b != 0:
                    raise RuntimeError(f"Bootstrap falhou (rc={rc_b}): {tail_b[-400:]}")

            # 3. Open SSH tunnel + local TCP activity proxy
            if cfg.local_port > 0 and cfg.remote_port > 0:
                sess.set_stage(SessionStage.TUNNELING)
                self.repo.save_managed_session(sess)
                await self._start_tunnel_and_proxy(sess)

            # 4. Healthcheck Ollama via internal tunnel port (no proxy touch)
            if cfg.local_port > 0 and cfg.ollama_model:
                sess.set_stage(SessionStage.HEALTHCHECK)
                self.repo.save_managed_session(sess)
                await self._wait_for_ollama_health(sess, cfg)

            # 5. Ready
            sess.touch()
            sess.last_ping_at = time.time()
            sess.mark_ready()
            self.repo.save_managed_session(sess)
            sess.log("Sessão pronta para uso!")
        except asyncio.CancelledError:
            sess.ready_event.set()
        except Exception as exc:
            failed_stage = str(sess.stage)
            await self._cleanup_local_forwarding(sess)
            sess.mark_error(str(exc), failed_stage=failed_stage)
            sess.log(f"ERRO ({failed_stage}): {exc}")
            self.repo.save_managed_session(sess)

    async def _wait_for_ollama_health(self, sess: ManagedSession, cfg: PresetConfig) -> None:
        deadline = time.monotonic() + min(
            float(cfg.ready_timeout_sec),
            self.settings.healthcheck_timeout_sec,
        )
        last_detail = "Ollama did not become healthy before timeout."
        while True:
            if not sess.tunnel_alive:
                raise RuntimeError("Túnel SSH caiu durante o healthcheck do Ollama.")
            res = await self.health_checker.check(
                port=sess.internal_tunnel_port,
                expected_model=cfg.ollama_model,
                timeout=self.settings.health_probe_timeout_sec,
            )
            if res.ok:
                sess.ollama_ready = True
                sess.log(f"Healthcheck Ollama OK ({res.endpoint}).")
                return
            last_detail = res.detail or "Healthcheck failed"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"Ollama healthcheck falhou após timeout: {last_detail}")
            await asyncio.sleep(min(self.settings.health_poll_interval_sec, remaining))

    async def _start_tunnel_and_proxy(self, sess: ManagedSession) -> None:
        if sess.internal_tunnel_port <= 0:
            sess.internal_tunnel_port = allocate_ephemeral_port()

        sess.log(
            f"Abrindo túnel SSH (localhost:{sess.local_port} -> "
            f"127.0.0.1:{sess.internal_tunnel_port} -> VM:{sess.remote_port})..."
        )
        sess.tunnel_proc = await self.colab_client.open_tunnel(
            sess.session_name,
            local_port=sess.internal_tunnel_port,
            remote_port=sess.remote_port,
        )
        if self.settings.tunnel_startup_delay_sec > 0:
            await asyncio.sleep(self.settings.tunnel_startup_delay_sec)

        if sess.tunnel_proc.returncode is not None:
            err_b = await sess.tunnel_proc.read_stderr()
            raise RuntimeError(f"Túnel SSH caiu ao abrir: {err_b.decode(errors='replace')}")

        def _on_conns(count: int) -> None:
            sess.active_connections = count

        proxy = ActivityTcpProxy(
            listen_host=self.settings.proxy_bind_host,
            listen_port=sess.local_port,
            target_host="127.0.0.1",
            target_port=sess.internal_tunnel_port,
            on_activity=sess.touch,
            on_connections_change=_on_conns,
        )
        await proxy.start()
        sess.proxy_server = proxy
        sess.log(f"Proxy ativo em {sess.ollama_base_url}.")

    async def _cleanup_local_forwarding(self, sess: ManagedSession) -> None:
        if sess.proxy_server is not None:
            await sess.proxy_server.close()
            sess.proxy_server = None
        sess.active_connections = 0

        if sess.tunnel_proc is not None:
            if sess.tunnel_proc.returncode is None:
                sess.tunnel_proc.terminate()
                try:
                    await asyncio.wait_for(sess.tunnel_proc.wait(), timeout=5.0)
                except TimeoutError:
                    sess.tunnel_proc.kill()
                    await sess.tunnel_proc.wait()
            sess.tunnel_proc = None

        self.colab_client.cleanup_control_socket(sess.session_name)

    async def check_session_health(self, session_name: str) -> OllamaHealthResult:
        """Probe Ollama health via internal_tunnel_port without updating last_activity_at."""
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

    async def stop_session(
        self,
        session_name: str,
        *,
        reason: str = "manual",
        if_exists: bool = True,
    ) -> dict[str, Any]:
        lock = self._get_session_lock(session_name)
        async with lock:
            sess = self.sessions.get(session_name)
            if sess is None:
                remote_sessions = await self.colab_client.list_sessions()
                self.remote_sessions_cache = remote_sessions
                is_remote = any(r.session_name == session_name for r in remote_sessions)
                if not is_remote:
                    self.colab_client.cleanup_control_socket(session_name)
                    self.repo.delete_managed_session(session_name)
                    self.repo.record_session_end(None, session_name, reason, 0.0)
                    if not if_exists:
                        raise SessionNotFoundError(f"Sessão '{session_name}' não encontrada.")
                    return {
                        "stopped": session_name,
                        "already_stopped": True,
                        "reason": reason,
                        "rc": 0,
                        "output": "",
                    }

                rc, out, err = await self.colab_client.stop_session(session_name)
                self.colab_client.cleanup_control_socket(session_name)
                self.repo.record_session_end(
                    None, session_name, reason, self.usage_cache.usage_rate
                )
                await self.refresh_colab_state()
                return {
                    "stopped": session_name,
                    "already_stopped": False,
                    "reason": reason,
                    "rc": rc,
                    "output": (out or err).strip(),
                }

            rate = sess.rate_per_hour
            rec_id = sess.db_record_id
            sess.status = SessionStatus.STOPPING
            sess.set_stage(SessionStage.STOPPING)
            sess.log(f"Encerrando sessão (motivo: {reason})...")

            if sess.start_task and not sess.start_task.done():
                sess.start_task.cancel()
                with contextlib.suppress(BaseException):
                    await sess.start_task
            sess.ready_event.set()

            await self._cleanup_local_forwarding(sess)
            rc, out, err = await self.colab_client.stop_session(session_name)
            self.repo.record_session_end(rec_id, session_name, reason, rate)
            self.repo.delete_managed_session(session_name)
            self.sessions.pop(session_name, None)

            await self.refresh_colab_state()
            return {
                "stopped": session_name,
                "already_stopped": False,
                "reason": reason,
                "rc": rc,
                "output": (out or err).strip(),
            }

    def set_keep_alive(self, session_name: str, enabled: bool) -> dict[str, Any]:
        sess = self.get_session(session_name)
        sess.keep_alive = enabled
        sess.touch()
        sess.log(f"Keep-alive {'ATIVADO' if enabled else 'DESATIVADO'}.")
        self.repo.save_managed_session(sess)
        self.notify()
        return sess.to_dict()

    def set_idle_timeout(self, session_name: str, minutes: int) -> dict[str, Any]:
        sess = self.get_session(session_name)
        sess.idle_timeout_min = max(0, minutes)
        sess.touch()
        sess.log(f"Auto-stop ajustado para {sess.idle_timeout_min} min.")
        self.repo.save_managed_session(sess)
        self.notify()
        return sess.to_dict()

    def touch_session(self, session_name: str) -> dict[str, Any]:
        sess = self.get_session(session_name)
        sess.touch()
        self.repo.save_managed_session(sess)
        self.notify()
        return sess.to_dict()

    async def run_monitor_tick(self, *, sync_remote: bool = False) -> None:
        """Execute a single monitor cycle (exposed for deterministic testing)."""
        now = time.time()
        if sync_remote:
            await self.refresh_colab_state()

        for name, sess in list(self.sessions.items()):
            if sess.status != SessionStatus.RUNNING:
                continue

            # Hard cap max_runtime_min takes precedence even over keep_alive/active_connections
            if sess.max_runtime_min > 0 and (now - sess.started_at) >= sess.max_runtime_min * 60.0:
                sess.log(
                    f"Tempo máximo de execução ({sess.max_runtime_min} min) atingido. Encerrando..."
                )
                await self.stop_session(name, reason="max_runtime")
                continue

            if sess.keep_alive:
                if now - sess.last_ping_at >= sess.keep_alive_interval_min * 60.0:
                    sess.last_ping_at = now
                    sess.log("Keep-alive: enviando ping para manter VM ativa...")
                    rc, _, err = await self.colab_client.exec_python(
                        name, "print('keepalive')", timeout=20.0
                    )
                    if rc == 0:
                        sess.log("Keep-alive OK.")
                    else:
                        sess.log(f"Keep-alive falhou: {err.strip()[:120]}")
                    self.repo.save_managed_session(sess)
                continue

            if sess.idle_timeout_min > 0 and sess.active_connections == 0:
                idle_sec = now - sess.last_activity_at
                if idle_sec >= sess.idle_timeout_min * 60.0:
                    sess.log(
                        f"Inativa há {int(idle_sec // 60)} min "
                        f"(limite: {sess.idle_timeout_min} min). Encerrando..."
                    )
                    await self.stop_session(name, reason="idle_timeout")

    async def _monitor_loop(self) -> None:
        tick = 0
        while True:
            try:
                await asyncio.sleep(self.settings.monitor_interval_sec)
                tick += 1
                sync_remote = tick % self.settings.colab_sync_ticks == 0
                await self.run_monitor_tick(sync_remote=sync_remote)
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(min(5.0, self.settings.monitor_interval_sec))
