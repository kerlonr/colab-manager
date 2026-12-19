from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.config import Settings
from app.domain.models import ManagedSession, RemoteSession, SessionStage, SessionStatus
from app.infra.colab_client import ColabClient, ColabCliError
from app.infra.health import OllamaHealthChecker
from app.infra.proxy import allocate_ephemeral_port, check_port_available
from app.infra.sqlite_repo import SQLiteRepository
from app.services.errors import SessionNotFoundError, SessionStopError
from app.services.tunnel_supervisor import TunnelSupervisor


async def _retire_saved_row(
    *,
    name: str,
    db_record_id: int | None,
    rate: float,
    reason: str,
    stop_remote: bool,
    colab_client: ColabClient,
    repo: SQLiteRepository,
    record_session_end: Callable[[int | None, str, str, float], Awaitable[None]],
) -> None:
    if stop_remote:
        await colab_client.stop_session(name)
    colab_client.cleanup_control_socket(name)
    await record_session_end(db_record_id, name, reason, rate)
    await asyncio.to_thread(repo.delete_managed_session, name)


async def reconcile_persisted_row(
    row: dict[str, Any],
    remote_map: dict[str, RemoteSession],
    *,
    settings: Settings,
    colab_client: ColabClient,
    repo: SQLiteRepository,
    tunnel_supervisor: TunnelSupervisor,
    health_checker: OllamaHealthChecker,
    record_session_end: Callable[[int | None, str, str, float], Awaitable[None]],
    notify: Callable[[], None],
    now: float,
) -> ManagedSession | None:
    """Reconcile a single persisted session row against live Colab state.

    Args:
        row: Database row loaded from ``managed_sessions``.
        remote_map: Mapping of live remote session names to ``RemoteSession``.
        settings: Runtime settings.
        colab_client: Colab CLI client adapter.
        repo: SQLite repository instance.
        tunnel_supervisor: Supervisor used to restore tunnel/proxy forwarding.
        health_checker: Ollama health probe client.
        record_session_end: Async callback closing SQLite history records and invalidating cache.
        notify: Change notification callback for SSE subscribers.
        now: Current UNIX timestamp used consistently across startup reconciliation.

    Returns:
        Rehydrated ``ManagedSession`` if retained, or ``None`` if retired/cleaned up.
    """
    name = row["session_name"]
    remote = remote_map.get(name)
    db_record_id = row.get("db_record_id")
    rate = float(row.get("rate_per_hour") or 0.0)

    retire_kwargs = {
        "name": name,
        "db_record_id": db_record_id,
        "rate": rate,
        "colab_client": colab_client,
        "repo": repo,
        "record_session_end": record_session_end,
    }
    if remote is None:
        await _retire_saved_row(reason="external_or_restart", stop_remote=False, **retire_kwargs)
        return None

    status = row.get("status", "")
    if status == SessionStatus.STOPPING:
        await _retire_saved_row(reason="restart_cleanup", stop_remote=True, **retire_kwargs)
        return None

    if status == SessionStatus.ERROR:
        await _retire_saved_row(reason="error_recovery", stop_remote=False, **retire_kwargs)
        return None

    max_runtime_min = int(row.get("max_runtime_min") or 0)
    started_at = float(row.get("started_at") or now)
    if max_runtime_min > 0 and (now - started_at) >= max_runtime_min * 60.0:
        await _retire_saved_row(reason="max_runtime_recovery", stop_remote=True, **retire_kwargs)
        return None

    idle_timeout_min = int(row.get("idle_timeout_min") or 0)
    last_activity_at = float(row.get("last_activity_at") or now)
    if idle_timeout_min > 0 and (now - last_activity_at) >= idle_timeout_min * 60.0:
        await _retire_saved_row(reason="idle_timeout_recovery", stop_remote=True, **retire_kwargs)
        return None

    sess = ManagedSession(
        session_name=name,
        preset_id=row.get("preset_id"),
        preset_name=row.get("preset_name") or name,
        gpu=row.get("gpu") or "none",
        status=SessionStatus.STARTING,
        stage=SessionStage.TUNNELING,
        failed_stage=row.get("failed_stage") or None,
        started_at=started_at,
        last_activity_at=last_activity_at,
        last_ping_at=float(row.get("last_ping_at") or now),
        idle_timeout_min=idle_timeout_min,
        max_runtime_min=max_runtime_min,
        keep_alive=bool(row.get("keep_alive")),
        keep_alive_interval_min=int(row.get("keep_alive_interval_min") or 10),
        local_port=int(row.get("local_port") or 0),
        remote_port=int(row.get("remote_port") or 0),
        internal_tunnel_port=0,
        ollama_model=row.get("ollama_model") or "",
        rate_per_hour=rate,
        db_record_id=db_record_id,
        error_message=row.get("error_message") or "",
        started_by=row.get("started_by") or "",
        public_host=settings.public_host,
        _on_change=notify,
    )
    sess.log("Sessão reidratada após reinício do manager.")

    if sess.local_port > 0 and sess.remote_port > 0:
        if not check_port_available(settings.proxy_bind_host, sess.local_port):
            sess.mark_error(
                f"Porta local {sess.local_port} ocupada durante recovery.",
                failed_stage=SessionStage.TUNNELING,
            )
            await asyncio.to_thread(repo.save_managed_session, sess)
            return sess
        try:
            sess.internal_tunnel_port = allocate_ephemeral_port()
            await tunnel_supervisor.open_and_proxy(sess)
            if sess.ollama_model:
                health = await health_checker.check(
                    port=sess.internal_tunnel_port,
                    expected_model=sess.ollama_model,
                    timeout=settings.health_probe_timeout_sec,
                )
                sess.ollama_ready = health.ok
                if not health.ok:
                    await tunnel_supervisor.cleanup(sess)
                    sess.mark_error(
                        health.detail or "Ollama indisponível após reinício.",
                        failed_stage=SessionStage.HEALTHCHECK,
                    )
                    await asyncio.to_thread(repo.save_managed_session, sess)
                    return sess
        except Exception as exc:
            await tunnel_supervisor.cleanup(sess)
            sess.mark_error(
                f"Falha ao restaurar túnel: {exc}",
                failed_stage=SessionStage.TUNNELING,
            )
            await asyncio.to_thread(repo.save_managed_session, sess)
            return sess

    sess.mark_ready()
    await asyncio.to_thread(repo.save_managed_session, sess)
    return sess


async def sync_sessions_with_remote(
    *,
    sessions: dict[str, ManagedSession],
    active_names: set[str],
    usage_rate: float,
    repo: SQLiteRepository,
    tunnel_supervisor: TunnelSupervisor,
    session_lock: Callable[[str], Any],
    record_session_end: Callable[[int | None, str, str, float], Awaitable[None]],
) -> None:
    """Reconcile active local sessions against the latest remote Colab session set."""
    n_active = max(1, len(active_names))
    for name in list(sessions.keys()):
        async with session_lock(name):
            sess = sessions.get(name)
            if sess is None:
                continue
            if (
                sess.status in (SessionStatus.RUNNING, SessionStatus.ERROR)
                and name not in active_names
            ):
                sess.log("Sessão encerrada externamente no Colab.")
                await tunnel_supervisor.cleanup(sess)
                await record_session_end(sess.db_record_id, name, "external", sess.rate_per_hour)
                await asyncio.to_thread(repo.delete_managed_session, name)
                sessions.pop(name, None)
            elif (
                sess.status == SessionStatus.RUNNING
                and sess.rate_per_hour == 0.0
                and usage_rate > 0
            ):
                sess.rate_per_hour = round(usage_rate / n_active, 2)
                if sess.db_record_id is not None:
                    await asyncio.to_thread(
                        repo.update_session_rate, sess.db_record_id, sess.rate_per_hour
                    )
                await asyncio.to_thread(repo.save_managed_session, sess)


async def confirm_session_stopped(
    colab_client: ColabClient,
    session_name: str,
    *,
    set_remote_sessions: Callable[[list[RemoteSession]], None],
) -> tuple[bool, str]:
    """Check live Colab sessions to verify whether ``session_name`` has stopped."""
    try:
        remote_sessions = await colab_client.list_sessions()
    except ColabCliError as exc:
        return False, f"não foi possível confirmar encerramento ({exc})"
    set_remote_sessions(remote_sessions)
    if any(r.session_name == session_name for r in remote_sessions):
        return False, f"sessão '{session_name}' continua ativa no Colab"
    return True, ""


async def stop_remote_only_session(
    session_name: str,
    *,
    reason: str,
    if_exists: bool,
    colab_client: ColabClient,
    repo: SQLiteRepository,
    usage_rate: float,
    set_remote_sessions: Callable[[list[RemoteSession]], None],
    record_session_end: Callable[[int | None, str, str, float, str], Awaitable[None]],
    actor: str = "",
) -> dict[str, Any]:
    """Stop an unmanaged remote Colab session after checking live presence."""
    try:
        remote_sessions = await colab_client.list_sessions()
    except ColabCliError as exc:
        raise SessionStopError(
            f"Falha ao consultar sessões no Colab para encerrar '{session_name}': {exc}"
        ) from exc

    set_remote_sessions(remote_sessions)
    if not any(r.session_name == session_name for r in remote_sessions):
        colab_client.cleanup_control_socket(session_name)
        await asyncio.to_thread(repo.delete_managed_session, session_name)
        await record_session_end(None, session_name, reason, 0.0, actor)
        if not if_exists:
            raise SessionNotFoundError(f"Sessão '{session_name}' não encontrada.")
        return {
            "ok": True,
            "stopped": session_name,
            "already_stopped": True,
            "reason": reason,
            "rc": 0,
            "output": "",
        }

    rc, out, err = await colab_client.stop_session(session_name)
    if rc != 0:
        is_gone, confirm_detail = await confirm_session_stopped(
            colab_client,
            session_name,
            set_remote_sessions=set_remote_sessions,
        )
        if not is_gone:
            cli_detail = (err or out).strip() or f"colab stop failed (rc={rc})"
            raise SessionStopError(
                f"Falha ao encerrar sessão '{session_name}' ({cli_detail}); {confirm_detail}."
            )

    colab_client.cleanup_control_socket(session_name)
    await record_session_end(None, session_name, reason, usage_rate, actor)
    return {
        "ok": True,
        "stopped": session_name,
        "already_stopped": False,
        "reason": reason,
        "rc": rc,
        "output": (out or err).strip(),
    }


async def stop_managed_session_locked(
    sess: ManagedSession,
    *,
    reason: str,
    sessions: dict[str, ManagedSession],
    colab_client: ColabClient,
    repo: SQLiteRepository,
    tunnel_supervisor: TunnelSupervisor,
    set_remote_sessions: Callable[[list[RemoteSession]], None],
    record_session_end: Callable[[int | None, str, str, float, str], Awaitable[None]],
    notify: Callable[[], None],
    actor: str = "",
) -> dict[str, Any]:
    """Stop an actively managed session while the caller holds its session lock."""
    session_name = sess.session_name
    rate, rec_id = sess.rate_per_hour, sess.db_record_id
    sess.status = SessionStatus.STOPPING
    sess.set_stage(SessionStage.STOPPING)
    sess.log(f"Encerrando sessão (motivo: {reason})...")

    if sess.start_task and not sess.start_task.done():
        sess.start_task.cancel()
        with contextlib.suppress(BaseException):
            await sess.start_task
    sess.ready_event.set()

    await tunnel_supervisor.cleanup(sess)
    rc, out, err = await colab_client.stop_session(session_name)
    if rc != 0:
        is_gone, confirm_detail = await confirm_session_stopped(
            colab_client,
            session_name,
            set_remote_sessions=set_remote_sessions,
        )
        if not is_gone:
            cli_detail = (err or out).strip() or f"colab stop failed (rc={rc})"
            err_msg = f"Falha ao encerrar sessão '{session_name}' ({cli_detail}); {confirm_detail}."
            sess.mark_error(err_msg, failed_stage=SessionStage.STOPPING)
            sess.log(err_msg)
            await asyncio.to_thread(repo.save_managed_session, sess)
            notify()
            raise SessionStopError(err_msg)

    await record_session_end(rec_id, session_name, reason, rate, actor)
    await asyncio.to_thread(repo.delete_managed_session, session_name)
    sessions.pop(session_name, None)
    return {
        "ok": True,
        "stopped": session_name,
        "already_stopped": False,
        "reason": reason,
        "rc": rc,
        "output": (out or err).strip(),
    }
