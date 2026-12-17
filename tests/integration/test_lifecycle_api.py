from __future__ import annotations

import socket

from fastapi.testclient import TestClient

from app.core.config import PresetsStore, Settings
from app.domain.models import RemoteSession
from app.infra.proxy import allocate_ephemeral_port
from app.infra.sqlite_repo import SQLiteRepository
from app.main import create_app
from tests.fakes import (
    FakeColabClient,
    FakeCommandRunner,
    FakeOllamaHealthChecker,
)


def _set_preset_port(store: PresetsStore, preset_id: str, port: int) -> None:
    presets = store.load()
    cfg = presets[preset_id].model_copy(update={"local_port": port})
    store.upsert(preset_id, cfg)


def test_presets_crud_and_index(
    tmp_settings: Settings,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    app = create_app(
        settings=tmp_settings,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert root_resp.headers["cache-control"] == "no-cache"

        res = client.get("/api/presets")
        assert res.status_code == 200
        assert "ollama-l4-batch" in res.json()["presets"]

        single = client.get("/api/presets/ollama-l4-batch")
        assert single.status_code == 200
        assert single.json()["session"] == "batch-l4"
        assert single.json()["gpu"] == "L4"
        assert client.get("/api/presets/does-not-exist").status_code == 404

        up = client.post(
            "/api/presets/custom-t4",
            json={
                "name": "Custom T4",
                "session": "custom-t4",
                "gpu": "t4",
                "local_port": 0,
                "remote_port": 0,
            },
        )
        assert up.status_code == 200
        assert "custom-t4" in client.get("/api/presets").json()["presets"]

        deleted = client.delete("/api/presets/custom-t4")
        assert deleted.status_code == 200
        assert "custom-t4" not in client.get("/api/presets").json()["presets"]


def test_start_port_conflict_preflight_blocks_colab_new(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    busy_port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", busy_port)

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", busy_port))
    blocker.listen(1)
    try:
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
            resp = client.post("/api/presets/ollama-l4-batch/start")
            assert resp.status_code == 409
            # Must fail before calling `colab new`!
            assert fake_colab_client.create_calls == []
    finally:
        blocker.close()


def test_async_start_reuse_and_idempotent_stop(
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
        # Unknown preset -> 404
        assert client.post("/api/presets/does-not-exist/start").status_code == 404

        # Async start (wait=false) -> 202
        start_resp = client.post("/api/presets/ollama-l4-batch/start")
        assert start_resp.status_code == 202
        assert start_resp.json()["session_name"] == "batch-l4"
        assert start_resp.json()["reused"] is False

        # Wait via synchronous call with reuse_if_running=true -> 200
        reuse_resp = client.post(
            "/api/presets/ollama-l4-batch/start?wait=true&reuse_if_running=true"
        )
        assert reuse_resp.status_code == 200
        assert reuse_resp.json()["status"] == "running"
        assert reuse_resp.json()["reused"] is True
        assert len(fake_colab_client.create_calls) == 1

        # GET /api/sessions lists active managed session
        sessions_list = client.get("/api/sessions")
        assert sessions_list.status_code == 200
        assert len(sessions_list.json()) == 1
        assert sessions_list.json()[0]["session_name"] == "batch-l4"

        # reuse_if_running=false -> 409
        conflict = client.post("/api/presets/ollama-l4-batch/start?reuse_if_running=false")
        assert conflict.status_code == 409

        # Keepalive, idle-timeout, touch
        ka = client.post("/api/sessions/batch-l4/keepalive", json={"enabled": True})
        assert ka.status_code == 200
        assert ka.json()["keep_alive"] is True

        it = client.post("/api/sessions/batch-l4/idle-timeout", json={"minutes": 45})
        assert it.status_code == 200
        assert it.json()["idle_timeout_min"] == 45

        assert client.post("/api/sessions/batch-l4/touch").status_code == 200

        # Stop -> stopped, second stop -> already_stopped=True
        s1 = client.post("/api/sessions/batch-l4/stop")
        assert s1.status_code == 200
        assert s1.json()["already_stopped"] is False

        s2 = client.post("/api/sessions/batch-l4/stop")
        assert s2.status_code == 200
        assert s2.json()["already_stopped"] is True

        s3 = client.post("/api/sessions/batch-l4/stop?if_exists=false")
        assert s3.status_code == 404

        hist = client.get("/api/history?limit=10").json()["items"]
        assert len(hist) == 1
        assert hist[0]["status"] == "stopped"


def test_adopt_existing_remote_session(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)
    fake_colab_client.remote_sessions["batch-l4"] = RemoteSession(
        session_name="batch-l4",
        runtime_id="rt-existing",
        hardware="L4",
        shape="standard",
        variant="GPU",
        status="RUNNING",
    )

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
        # adopt_existing=false -> 409
        r_reject = client.post("/api/presets/ollama-l4-batch/start?adopt_existing=false")
        assert r_reject.status_code == 409

        # adopt_existing=true -> adopts without calling colab new
        r_adopt = client.post("/api/presets/ollama-l4-batch/start?wait=true&adopt_existing=true")
        assert r_adopt.status_code == 200
        assert r_adopt.json()["status"] == "running"
        assert fake_colab_client.create_calls == []
        assert len(fake_colab_client.tunnel_calls) == 1
        client.post("/api/sessions/batch-l4/stop")
