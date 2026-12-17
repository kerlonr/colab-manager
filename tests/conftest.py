from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import PresetsStore, Settings
from app.infra.sqlite_repo import SQLiteRepository
from tests.fakes import (
    FakeColabClient,
    FakeCommandRunner,
    FakeOllamaHealthChecker,
)


@pytest.fixture(autouse=True)
def _bypass_proxy_for_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    presets_path = tmp_path / "presets.yaml"
    presets_path.write_text(
        """presets:
  ollama-l4-batch:
    name: "Ollama L4 Batch"
    description: "Test preset"
    session: "batch-l4"
    gpu: "L4"
    high_mem: false
    idle_timeout_min: 15
    max_runtime_min: 120
    keep_alive: false
    keep_alive_interval_min: 10
    local_port: 0
    remote_port: 11434
    ollama_model: "qwen3:14b"
    ollama_context_length: 32768
    ready_timeout_sec: 10
  sandbox-cpu:
    name: "Sandbox CPU"
    description: "No ports"
    session: "sandbox"
    gpu: "none"
    high_mem: false
    idle_timeout_min: 30
    max_runtime_min: 0
    keep_alive: false
    keep_alive_interval_min: 10
    local_port: 0
    remote_port: 0
    ollama_model: ""
    bootstrap_script: "echo hi"
    ready_timeout_sec: 10
""",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    static_dir = tmp_path / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    (static_dir / "index.html").write_text(
        "<html><body>Colab Manager</body></html>", encoding="utf-8"
    )
    return Settings(
        root_dir=tmp_path,
        presets_path=presets_path,
        data_dir=data_dir,
        db_path=data_dir / "manager.db",
        static_dir=static_dir,
        api_key="",
        public_host="127.0.0.1",
        proxy_bind_host="127.0.0.1",
        control_socket_dir=tmp_path / "ctl",
        monitor_interval_sec=0.05,
        colab_sync_ticks=3,
        provision_timeout_sec=10.0,
        bootstrap_timeout_sec=10.0,
        default_ready_timeout_sec=10,
        healthcheck_timeout_sec=5.0,
        health_poll_interval_sec=0.02,
        health_probe_timeout_sec=1.0,
        tunnel_startup_delay_sec=0.01,
    )


@pytest.fixture
def fake_runner() -> FakeCommandRunner:
    return FakeCommandRunner()


@pytest.fixture
def fake_colab_client() -> FakeColabClient:
    return FakeColabClient()


@pytest.fixture
def fake_health_checker() -> FakeOllamaHealthChecker:
    return FakeOllamaHealthChecker()


@pytest.fixture
def sqlite_repo(tmp_settings: Settings) -> SQLiteRepository:
    repo = SQLiteRepository(tmp_settings.db_path)
    repo.init_db()
    return repo


@pytest.fixture
def presets_store(tmp_settings: Settings) -> PresetsStore:
    return PresetsStore(tmp_settings.presets_path)
