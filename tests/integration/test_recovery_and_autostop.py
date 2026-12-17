from __future__ import annotations

import time

import pytest

from app.core.config import PresetsStore, Settings
from app.domain.models import ManagedSession, RemoteSession, SessionStage, SessionStatus
from app.infra.proxy import allocate_ephemeral_port
from app.infra.sqlite_repo import SQLiteRepository
from app.services.session_manager import ColabManagerService
from tests.fakes import (
    FakeColabClient,
    FakeCommandRunner,
    FakeOllamaHealthChecker,
)


@pytest.mark.asyncio
async def test_reconcile_on_startup_recovers_valid_and_stops_expired(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    now = time.time()
    live_port = allocate_ephemeral_port("127.0.0.1")

    # 1. Valid live session
    rec_valid = sqlite_repo.record_session_start("valid-sess", "ollama-l4-batch", "L4", 2.73)
    sqlite_repo.save_managed_session(
        ManagedSession(
            session_name="valid-sess",
            preset_id="ollama-l4-batch",
            preset_name="Valid",
            gpu="L4",
            status=SessionStatus.RUNNING,
            stage=SessionStage.READY,
            started_at=now - 60,
            last_activity_at=now - 10,
            idle_timeout_min=15,
            max_runtime_min=120,
            local_port=live_port,
            remote_port=11434,
            ollama_model="qwen3:14b",
            db_record_id=rec_valid,
        )
    )

    # 2. Idle-expired session
    rec_idle = sqlite_repo.record_session_start("idle-sess", "ollama-l4-batch", "L4", 2.73)
    sqlite_repo.save_managed_session(
        ManagedSession(
            session_name="idle-sess",
            preset_id="ollama-l4-batch",
            preset_name="Idle",
            gpu="L4",
            status=SessionStatus.RUNNING,
            stage=SessionStage.READY,
            started_at=now - 1200,
            last_activity_at=now - 1000,
            idle_timeout_min=10,
            max_runtime_min=0,
            db_record_id=rec_idle,
        )
    )

    # 3. Max-runtime-expired session (even with keep_alive=True!)
    rec_max = sqlite_repo.record_session_start("max-sess", "ollama-l4-batch", "L4", 2.73)
    sqlite_repo.save_managed_session(
        ManagedSession(
            session_name="max-sess",
            preset_id="ollama-l4-batch",
            preset_name="Max",
            gpu="L4",
            status=SessionStatus.RUNNING,
            stage=SessionStage.READY,
            started_at=now - 7500,
            last_activity_at=now,
            idle_timeout_min=0,
            max_runtime_min=120,
            keep_alive=True,
            db_record_id=rec_max,
        )
    )

    # 4. Gone remotely (orphan in managed_sessions)
    rec_gone = sqlite_repo.record_session_start("gone-sess", None, "T4", 1.32)
    sqlite_repo.save_managed_session(
        ManagedSession(
            session_name="gone-sess",
            preset_id=None,
            preset_name="Gone",
            gpu="T4",
            status=SessionStatus.RUNNING,
            stage=SessionStage.READY,
            db_record_id=rec_gone,
        )
    )

    for name in ("valid-sess", "idle-sess", "max-sess"):
        fake_colab_client.remote_sessions[name] = RemoteSession(
            session_name=name,
            runtime_id=f"rt-{name}",
            hardware="L4",
            shape="standard",
            variant="GPU",
            status="RUNNING",
        )

    service = ColabManagerService(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
    )
    await service.reconcile_on_startup()
    try:
        assert "valid-sess" in service.sessions
        assert service.sessions["valid-sess"].status == SessionStatus.RUNNING
        assert service.sessions["valid-sess"].ollama_ready is True
        assert "idle-sess" not in service.sessions
        assert "max-sess" not in service.sessions
        assert "gone-sess" not in service.sessions

        assert "idle-sess" in fake_colab_client.stop_calls
        assert "max-sess" in fake_colab_client.stop_calls

        hist = {h["session_name"]: h for h in sqlite_repo.list_history(limit=10)}
        assert hist["idle-sess"]["stop_reason"] == "idle_timeout_recovery"
        assert hist["max-sess"]["stop_reason"] == "max_runtime_recovery"
        assert hist["gone-sess"]["stop_reason"] == "external_or_restart"
        assert hist["valid-sess"]["status"] == "running"
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_monitor_autostop_active_connections_keepalive_and_max_runtime(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    service = ColabManagerService(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
    )
    result = await service.start_preset("sandbox-cpu", wait=True)
    sess = result.session

    # 1. Idle exceeded, but active_connections == 1 -> must NOT stop
    sess.idle_timeout_min = 1
    sess.last_activity_at = time.time() - 120
    sess.active_connections = 1
    await service.run_monitor_tick()
    assert "sandbox" in service.sessions

    # 2. Keep-alive enabled -> must NOT stop, sends keepalive ping when interval elapsed
    sess.active_connections = 0
    sess.keep_alive = True
    sess.keep_alive_interval_min = 1
    sess.last_ping_at = time.time() - 120
    await service.run_monitor_tick()
    assert "sandbox" in service.sessions
    assert len(fake_colab_client.exec_calls) == 1

    # 3. Hard cap max_runtime_min -> stops EVEN IF keep_alive=True and active_connections=1
    sess.active_connections = 1
    sess.max_runtime_min = 1
    sess.started_at = time.time() - 120
    await service.run_monitor_tick()
    assert "sandbox" not in service.sessions
    hist = sqlite_repo.list_history(limit=5)
    assert hist[0]["stop_reason"] == "max_runtime"
    await service.shutdown()


@pytest.mark.asyncio
async def test_monitor_autostop_idle_timeout(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    service = ColabManagerService(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
    )
    result = await service.start_preset("sandbox-cpu", wait=True)
    sess = result.session
    sess.idle_timeout_min = 1
    sess.last_activity_at = time.time() - 120
    sess.active_connections = 0
    sess.keep_alive = False

    await service.run_monitor_tick()
    assert "sandbox" not in service.sessions
    hist = sqlite_repo.list_history(limit=5)
    assert hist[0]["stop_reason"] == "idle_timeout"
    await service.shutdown()
