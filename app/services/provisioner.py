from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.config import PresetConfig, Settings
from app.domain.models import (
    ManagedSession,
    OllamaHealthResult,
    SessionStage,
    SessionStatus,
)
from app.infra.colab_client import ColabClient, ColabCliError, build_bootstrap_script
from app.infra.proxy import allocate_ephemeral_port
from app.infra.sqlite_repo import SQLiteRepository
from app.services.errors import (
    SessionConflictError,
    SessionProvisionError,
    SessionTimeoutError,
)
from app.services.tunnel_supervisor import TunnelSupervisor

logger = logging.getLogger(__name__)


def build_managed_session(
    preset_id: str,
    cfg: PresetConfig,
    *,
    settings: Settings,
    remote_exists: bool,
    idle_timeout_min: int | None,
    notify: Callable[[], None],
    actor: str = "",
) -> ManagedSession:
    """Create and initialize a starting ``ManagedSession`` for a preset."""
    eff_idle = max(0, idle_timeout_min) if idle_timeout_min is not None else cfg.idle_timeout_min
    internal_port = allocate_ephemeral_port() if cfg.local_port > 0 and cfg.remote_port > 0 else 0
    sess = ManagedSession(
        session_name=cfg.session,
        preset_id=preset_id,
        preset_name=cfg.name,
        gpu=cfg.gpu,
        status=SessionStatus.STARTING,
        stage=SessionStage.BOOTSTRAPPING if remote_exists else SessionStage.PROVISIONING,
        idle_timeout_min=eff_idle,
        max_runtime_min=cfg.max_runtime_min,
        keep_alive=cfg.keep_alive,
        keep_alive_interval_min=cfg.keep_alive_interval_min,
        local_port=cfg.local_port,
        remote_port=cfg.remote_port,
        internal_tunnel_port=internal_port,
        ollama_model=cfg.ollama_model,
        started_by=actor,
        public_host=settings.public_host,
        _on_change=notify,
    )
    if remote_exists:
        sess.log(f"Adotando sessão remota '{cfg.session}' para preset '{cfg.name}'...")
    else:
        sess.log(f"Iniciando preset '{cfg.name}' (sessão='{cfg.session}', GPU='{cfg.gpu}')...")
    return sess


async def await_session_ready(
    sess: ManagedSession,
    cfg: PresetConfig,
    *,
    timeout_sec: int | None,
) -> None:
    """Wait until ``sess`` reaches RUNNING or raise timeout/provision errors."""
    eff_timeout = float(timeout_sec if timeout_sec is not None else cfg.ready_timeout_sec)
    try:
        await asyncio.wait_for(sess.ready_event.wait(), timeout=eff_timeout)
    except TimeoutError as exc:
        raise SessionTimeoutError(
            f"Timeout ({eff_timeout}s) aguardando sessão '{cfg.session}' ficar pronta "
            f"(stage={sess.stage})."
        ) from exc

    if sess.status == SessionStatus.RUNNING:
        return
    if sess.status == SessionStatus.ERROR:
        raise SessionProvisionError(
            sess.error_message or "Falha ao provisionar sessão.",
            failed_stage=sess.failed_stage,
        )
    raise SessionProvisionError(
        f"Sessão '{cfg.session}' não está pronta (status={sess.status}).",
        failed_stage=sess.failed_stage,
    )


async def validate_reused_running(
    sess: ManagedSession,
    *,
    sessions: dict[str, ManagedSession],
    repo: SQLiteRepository,
    session_lock: Callable[[str], Any],
    check_health: Callable[[str], Awaitable[OllamaHealthResult]],
    notify: Callable[[], None],
    wait: bool,
) -> None:
    """Run an on-demand healthcheck when reusing a running Ollama session with ``wait=True``."""
    if not (wait and sess.local_port > 0 and sess.ollama_model):
        return
    res = await check_health(sess.session_name)
    if res.ok:
        return
    async with session_lock(sess.session_name):
        if sess.session_name in sessions:
            sess.ollama_ready = False
            sess.mark_error(
                f"Healthcheck falhou ao reutilizar sessão: {res.detail}",
                failed_stage=SessionStage.HEALTHCHECK,
            )
            sess.log(f"ERRO (healthcheck): {sess.error_message}")
            await asyncio.to_thread(repo.save_managed_session, sess)
            notify()
    raise SessionProvisionError(
        sess.error_message,
        failed_stage=SessionStage.HEALTHCHECK,
    )


async def provision_session(
    sess: ManagedSession,
    cfg: PresetConfig,
    *,
    settings: Settings,
    colab_client: ColabClient,
    repo: SQLiteRepository,
    tunnel_supervisor: TunnelSupervisor,
    refresh_colab_state: Callable[[], Awaitable[dict[str, Any]]],
    get_usage_rate: Callable[[], float],
    get_active_remote_count: Callable[[], int],
    record_session_end: Callable[[int | None, str, str, float], Awaitable[None]],
    notify: Callable[[], None],
    skip_provision: bool = False,
    stop_on_error: bool = True,
) -> None:
    """Provision a Colab runtime, run bootstrap, open tunnel/proxy, and verify health.

    Args:
        sess: Target ``ManagedSession`` updated throughout lifecycle stages.
        cfg: Validated preset configuration to apply.
        settings: Runtime settings providing timeouts.
        colab_client: Colab CLI client adapter.
        repo: SQLite repository instance.
        tunnel_supervisor: Supervisor for SSH tunnel opening, cleanup, and health polling.
        refresh_colab_state: Async callback refreshing usage and remote session caches.
        get_usage_rate: Callable returning the latest Colab unit burn rate per hour.
        get_active_remote_count: Callable returning active remote runtime count.
        record_session_end: Async callback closing SQLite history records and invalidating cache.
        notify: Change notification callback for SSE subscribers.
        skip_provision: Skip VM creation when adopting an existing remote runtime.
        stop_on_error: Stop newly provisioned VMs if a subsequent stage fails.
    """
    vm_created = False
    try:
        if not skip_provision:
            sess.set_stage(SessionStage.PROVISIONING)
            await asyncio.to_thread(repo.save_managed_session, sess)
            rc, tail = await colab_client.create_session(
                cfg.session,
                gpu=cfg.gpu,
                high_mem=cfg.high_mem,
                on_log=sess.log,
                timeout=settings.provision_timeout_sec,
            )
            if rc != 0:
                raise RuntimeError(tail or f"colab new falhou (rc={rc})")
            vm_created = True

        await refresh_colab_state()
        rate = get_usage_rate()
        n_active = max(1, get_active_remote_count())
        sess.rate_per_hour = round(rate / n_active, 2)
        sess.db_record_id = await asyncio.to_thread(
            repo.record_session_start,
            sess.session_name,
            sess.preset_id,
            sess.gpu,
            sess.rate_per_hour,
            sess.started_by,
        )
        await asyncio.to_thread(repo.save_managed_session, sess)

        bootstrap_script = build_bootstrap_script(
            ollama_model=cfg.ollama_model,
            ollama_context_length=cfg.ollama_context_length,
            custom_script=cfg.bootstrap_script,
            remote_port=sess.remote_port,
        )
        if bootstrap_script:
            sess.set_stage(SessionStage.BOOTSTRAPPING)
            await asyncio.to_thread(repo.save_managed_session, sess)
            rc_b, tail_b = await colab_client.run_bootstrap(
                cfg.session,
                bootstrap_script,
                on_log=sess.log,
                timeout=settings.bootstrap_timeout_sec,
            )
            if rc_b != 0:
                raise RuntimeError(f"Bootstrap falhou (rc={rc_b}): {tail_b[-400:]}")

        if cfg.local_port > 0 and cfg.remote_port > 0:
            sess.set_stage(SessionStage.TUNNELING)
            await asyncio.to_thread(repo.save_managed_session, sess)
            await tunnel_supervisor.open_and_proxy(sess)

        if cfg.local_port > 0 and cfg.ollama_model:
            sess.set_stage(SessionStage.HEALTHCHECK)
            await asyncio.to_thread(repo.save_managed_session, sess)
            await tunnel_supervisor.wait_for_ollama_health(sess, cfg)

        sess.touch()
        sess.last_ping_at = time.time()
        sess.mark_ready()
        await asyncio.to_thread(repo.save_managed_session, sess)
        sess.log("Sessão pronta para uso!")
    except asyncio.CancelledError:
        sess.ready_event.set()
    except Exception as exc:
        failed_stage = str(sess.stage)
        await tunnel_supervisor.cleanup(sess)
        sess.status = SessionStatus.ERROR
        sess.stage = SessionStage.ERROR
        sess.failed_stage = failed_stage
        sess.error_message = str(exc)
        sess.log(f"ERRO ({failed_stage}): {exc}")

        if vm_created and stop_on_error:
            sess.log(
                f"Encerrando VM '{sess.session_name}' após falha ({failed_stage}) "
                "(stop_on_error=True)."
            )
            try:
                rc_stop, _, err_stop = await colab_client.stop_session(sess.session_name)
                if rc_stop != 0:
                    sess.log(f"Aviso ao encerrar VM após falha: {err_stop.strip()}")
            except Exception as stop_exc:
                logger.warning(
                    "Falha ao encerrar VM '%s' em stop_on_error: %s",
                    sess.session_name,
                    stop_exc,
                )
            colab_client.cleanup_control_socket(sess.session_name)
            if sess.db_record_id is not None:
                await record_session_end(
                    sess.db_record_id,
                    sess.session_name,
                    f"error_{failed_stage}",
                    sess.rate_per_hour,
                )
                sess.db_record_id = None
        elif not vm_created and sess.db_record_id is not None:
            await record_session_end(
                sess.db_record_id,
                sess.session_name,
                f"error_{failed_stage}",
                sess.rate_per_hour,
            )
            sess.db_record_id = None

        await asyncio.to_thread(repo.save_managed_session, sess)
        sess.ready_event.set()
        notify()


async def resolve_existing_session(
    existing: ManagedSession,
    cfg: PresetConfig,
    *,
    sessions: dict[str, ManagedSession],
    repo: SQLiteRepository,
    tunnel_supervisor: TunnelSupervisor,
    notify: Callable[[], None],
    reuse_if_running: bool,
    idle_timeout_min: int | None,
    wait: bool,
) -> tuple[ManagedSession | None, bool, bool]:
    """Handle an existing managed session entry before starting a preset.

    Returns:
        Tuple ``(session, reused, reused_running)``. When ``session`` is ``None``,
        a previous errored entry was cleaned up and a fresh launch should proceed.
    """
    if existing.status == SessionStatus.RUNNING:
        if not reuse_if_running:
            raise SessionConflictError(f"Sessão '{cfg.session}' já está em execução.")
        existing.touch()
        if idle_timeout_min is not None:
            existing.idle_timeout_min = max(0, idle_timeout_min)
        try:
            await tunnel_supervisor.ensure_tunnel_alive(
                existing,
                log_message="Túnel SSH inativo ao reutilizar sessão; tentando reabrir...",
                check_health=False,
            )
        except Exception as exc:
            await asyncio.to_thread(repo.save_managed_session, existing)
            notify()
            if wait:
                raise SessionProvisionError(
                    existing.error_message,
                    failed_stage=SessionStage.TUNNELING,
                ) from exc
            return existing, True, False
        await asyncio.to_thread(repo.save_managed_session, existing)
        notify()
        return existing, True, True
    if existing.status == SessionStatus.STARTING:
        if not reuse_if_running:
            raise SessionConflictError(f"Sessão '{cfg.session}' já está iniciando.")
        return existing, True, False
    if existing.status == SessionStatus.STOPPING:
        raise SessionConflictError(f"Sessão '{cfg.session}' está sendo encerrada.")

    await tunnel_supervisor.cleanup(existing)
    await asyncio.to_thread(repo.delete_managed_session, cfg.session)
    sessions.pop(cfg.session, None)
    return None, False, False


async def create_and_launch_session(
    preset_id: str,
    cfg: PresetConfig,
    *,
    settings: Settings,
    sessions: dict[str, ManagedSession],
    colab_client: ColabClient,
    repo: SQLiteRepository,
    tunnel_supervisor: TunnelSupervisor,
    check_port_free: Callable[[str, int], None],
    set_remote_sessions: Callable[[list[Any]], None],
    refresh_colab_state: Callable[[], Awaitable[dict[str, Any]]],
    get_usage_rate: Callable[[], float],
    get_active_remote_count: Callable[[], int],
    record_session_end: Callable[[int | None, str, str, float], Awaitable[None]],
    notify: Callable[[], None],
    adopt_existing: bool,
    idle_timeout_min: int | None,
    stop_on_error: bool,
    actor: str = "",
) -> ManagedSession:
    """Check remote conflicts, preflight port, register session, and spawn provisioning task."""
    try:
        remote_sessions = await colab_client.list_sessions()
    except ColabCliError as exc:
        raise SessionProvisionError(
            f"Falha ao consultar sessões do Colab: {exc}",
            failed_stage=SessionStage.PROVISIONING,
        ) from exc
    set_remote_sessions(remote_sessions)
    remote_exists = any(r.session_name == cfg.session for r in remote_sessions)
    if remote_exists and not adopt_existing:
        raise SessionConflictError(f"Sessão '{cfg.session}' já existe no Colab.")
    check_port_free(cfg.session, cfg.local_port)
    sess = build_managed_session(
        preset_id,
        cfg,
        settings=settings,
        remote_exists=remote_exists,
        idle_timeout_min=idle_timeout_min,
        notify=notify,
        actor=actor,
    )
    sessions[cfg.session] = sess
    await asyncio.to_thread(repo.save_managed_session, sess)
    sess.start_task = asyncio.create_task(
        provision_session(
            sess,
            cfg,
            settings=settings,
            colab_client=colab_client,
            repo=repo,
            tunnel_supervisor=tunnel_supervisor,
            refresh_colab_state=refresh_colab_state,
            get_usage_rate=get_usage_rate,
            get_active_remote_count=get_active_remote_count,
            record_session_end=record_session_end,
            notify=notify,
            skip_provision=remote_exists,
            stop_on_error=stop_on_error,
        )
    )
    notify()
    return sess
