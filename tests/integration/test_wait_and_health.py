from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from app.core.config import PresetsStore, Settings
from app.domain.models import OllamaHealthResult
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


def test_wait_polls_health_and_health_endpoint_does_not_touch_activity(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)

    # First two probes fail, third succeeds
    health_checker = FakeOllamaHealthChecker(
        results=[
            OllamaHealthResult(ok=False, detail="starting"),
            OllamaHealthResult(ok=False, detail="loading model"),
            OllamaHealthResult(
                ok=True,
                endpoint="http://127.0.0.1:0/api/tags",
                expected_model="qwen3:14b",
                models=["qwen3:14b"],
                detail="OK",
            ),
        ]
    )

    app = create_app(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/presets/ollama-l4-batch/start",
            json={"wait": True, "timeout_sec": 10},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["stage"] == "ready"
        assert body["ollama_ready"] is True
        assert body["openai_base_url"] == f"http://127.0.0.1:{port}/v1"
        assert body["ollama_base_url"] == f"http://127.0.0.1:{port}"
        assert len(health_checker.checks) == 3

        before_activity = body["last_activity_at"]
        health_resp = client.get("/api/sessions/batch-l4/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["ok"] is True

        after_sess = client.get("/api/sessions/batch-l4").json()
        assert after_sess["last_activity_at"] == before_activity
        client.post("/api/sessions/batch-l4/stop")


def test_wait_bootstrap_failure_returns_502_with_failed_stage(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)
    fake_colab_client.fail_bootstrap = (1, "curl failed")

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
        resp = client.post("/api/presets/ollama-l4-batch/start?wait=true")
        assert resp.status_code == 502
        data = resp.json()
        assert data["failed_stage"] == "bootstrapping"
        assert "Bootstrap falhou" in data["detail"]


def test_wait_healthcheck_failure_returns_502_and_cleans_tunnel(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)
    short_settings = replace(tmp_settings, healthcheck_timeout_sec=0.08)
    health_checker = FakeOllamaHealthChecker(default_ok=False)

    app = create_app(
        settings=short_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        resp = client.post("/api/presets/ollama-l4-batch/start?wait=true")
        assert resp.status_code == 502
        assert resp.json()["failed_stage"] == "healthcheck"
        assert "batch-l4" in fake_colab_client.cleaned_sockets


def test_wait_timeout_returns_504(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    fake_colab_client.create_delay_sec = 1.5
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
        resp = client.post("/api/presets/sandbox-cpu/start?wait=true&timeout_sec=1")
        assert resp.status_code == 504
        client.post("/api/sessions/sandbox/stop")
