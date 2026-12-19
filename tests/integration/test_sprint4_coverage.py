from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.core.config import PresetsStore, Settings
from app.domain.models import SessionStatus
from app.infra.proxy import allocate_ephemeral_port
from app.infra.sqlite_repo import SQLiteRepository
from app.main import create_app
from app.services.session_manager import ColabManagerService
from tests.fakes import (
    FakeColabClient,
    FakeCommandRunner,
    FakeOllamaHealthChecker,
)


def _set_preset_port(store: PresetsStore, preset_id: str, port: int) -> None:
    presets = store.load()
    cfg = presets[preset_id].model_copy(update={"local_port": port})
    store.upsert(preset_id, cfg)


@pytest.mark.asyncio
async def test_concurrent_start_preset_creates_vm_only_once(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)
    fake_colab_client.create_delay_sec = 0.08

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
        res1, res2 = await asyncio.gather(
            service.start_preset("ollama-l4-batch", wait=True),
            service.start_preset("ollama-l4-batch", wait=True),
        )
        assert len(fake_colab_client.create_calls) == 1
        assert res1.session is res2.session
        assert res1.session.status == SessionStatus.RUNNING
        assert res2.session.status == SessionStatus.RUNNING
        assert {res1.reused, res2.reused} == {False, True}
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_stop_session_cancels_inflight_provisioning(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    fake_colab_client.create_delay_sec = 2.0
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
        started = await service.start_preset("sandbox-cpu", wait=False)
        sess = started.session
        assert sess.status == SessionStatus.STARTING
        await asyncio.sleep(0.05)
        assert sess.start_task is not None
        assert not sess.start_task.done()

        stop_res = await service.stop_session("sandbox", reason="cancelled_by_user")
        assert stop_res["ok"] is True
        assert stop_res["already_stopped"] is False
        assert sess.start_task.done()
        assert sess.ready_event.is_set()
        assert "sandbox" not in service.sessions
        assert sqlite_repo.list_managed_sessions() == []
        assert "sandbox" in fake_colab_client.stop_calls
    finally:
        await service.shutdown()


def test_stop_session_clears_tracking_when_remote_already_gone_despite_nonzero_rc(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)

    app = create_app(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        start_res = client.post("/api/presets/ollama-l4-batch/start?wait=true")
        assert start_res.status_code == 200

        fake_colab_client.fail_stop = (1, "runtime already terminated")
        fake_colab_client.remove_remote_on_fail_stop = True

        stop_res = client.post("/api/sessions/batch-l4/stop")
        assert stop_res.status_code == 200
        body = stop_res.json()
        assert body["ok"] is True
        assert body["already_stopped"] is False
        assert body["rc"] == 1

        assert client.get("/api/sessions").json() == []
        assert sqlite_repo.list_managed_sessions() == []
        hist = client.get("/api/history?limit=10").json()["items"]
        assert len(hist) == 1
        assert hist[0]["status"] == "stopped"


def test_put_presets_success_and_invalid_yaml_returns_400(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    app = create_app(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    valid_yaml = (
        "presets:\n"
        "  updated-t4:\n"
        '    name: "Updated T4"\n'
        '    session: "updated-t4"\n'
        '    gpu: "t4"\n'
        "    local_port: 0\n"
        "    remote_port: 0\n"
    )
    with TestClient(app) as client:
        ok_resp = client.put("/api/presets", json={"content": valid_yaml})
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"ok": True, "count": 1}

        listed = client.get("/api/presets").json()
        assert list(listed["presets"].keys()) == ["updated-t4"]
        assert listed["presets"]["updated-t4"]["gpu"] == "T4"

        bad_syntax = client.put("/api/presets", json={"content": "presets: [\nunclosed"})
        assert bad_syntax.status_code == 400
        assert "YAML inválido" in bad_syntax.json()["detail"]

        bad_root = client.put("/api/presets", json={"content": "- item1\n- item2\n"})
        assert bad_root.status_code == 400
        assert "YAML inválido" in bad_root.json()["detail"]

        bad_schema = client.put(
            "/api/presets",
            json={
                "content": ('presets:\n  invalid:\n    name: "Bad"\n    session: "invalid space"\n')
            },
        )
        assert bad_schema.status_code == 400
        assert "YAML inválido" in bad_schema.json()["detail"]

        # Existing valid presets remain intact after failed PUTs
        after = client.get("/api/presets").json()
        assert list(after["presets"].keys()) == ["updated-t4"]
