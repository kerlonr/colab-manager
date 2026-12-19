from __future__ import annotations

from pathlib import Path

import pytest

from app.domain.models import friendly_error_hint
from app.infra.sqlite_repo import SQLiteRepository


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Insufficient compute units to allocate GPU", "saldo"),
        ("Not authenticated. Run colab login.", "Login do Colab"),
        ("ssh: connect to host: Connection refused", "SSH"),
        ("operation timed out after 180s", "demorou"),
        ("ollama pull failed", "Ollama"),
        ("something totally unexpected", "Algo deu errado"),
    ],
)
def test_friendly_error_hint_maps_known_failures(message: str, expected: str) -> None:
    assert expected in friendly_error_hint(message)


def test_friendly_error_hint_empty_message() -> None:
    assert friendly_error_hint("") == ""


def test_average_rate_by_gpu_ignores_zero_rates(tmp_path: Path) -> None:
    repo = SQLiteRepository(tmp_path / "m.db")
    repo.init_db()
    repo.record_session_start("a", "p1", "T4", 1.5)
    repo.record_session_start("b", "p1", "T4", 2.5)
    repo.record_session_start("c", "p2", "L4", 4.0)
    repo.record_session_start("d", "p3", "none", 0.0)

    rates = repo.average_rate_by_gpu()

    assert rates == {"T4": 2.0, "L4": 4.0}


def test_presets_endpoint_exposes_rate_estimates(
    tmp_settings, fake_colab_client, fake_runner, fake_health_checker, sqlite_repo
) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    sqlite_repo.init_db()
    sqlite_repo.record_session_start("x", "ollama-l4-batch", "L4", 4.2)
    app = create_app(
        settings=tmp_settings,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        body = client.get("/api/presets").json()
    assert body["rate_estimates"] == {"L4": 4.2}
    assert "presets" in body and "raw_yaml" in body
