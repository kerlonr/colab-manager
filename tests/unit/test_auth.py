from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.auth import extract_api_key, verify_api_key
from app.core.config import Settings
from app.infra.sqlite_repo import SQLiteRepository
from app.main import create_app
from tests.fakes import (
    FakeColabClient,
    FakeCommandRunner,
    FakeOllamaHealthChecker,
)


def test_extract_and_verify_api_key() -> None:
    assert verify_api_key("", None) is True
    assert verify_api_key("secret", None) is False
    assert verify_api_key("secret", "wrong") is False
    assert verify_api_key("secret", "secret") is True

    assert extract_api_key(authorization="Bearer tok123") == "tok123"
    assert extract_api_key(x_api_key="xk123") == "xk123"
    assert extract_api_key(query_api_key="qk123") == "qk123"


def test_http_and_ws_auth_disabled(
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
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/overview").status_code == 200
        with client.websocket_connect("/ws/terminal/midas") as ws:
            ws.send_text('{"type": "input", "data": "ls\\n"}')


def test_http_and_ws_auth_enforced(
    tmp_settings: Settings,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    secured = replace(tmp_settings, api_key="top-secret-key")
    app = create_app(
        settings=secured,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        # Health endpoints remain public
        h1 = client.get("/healthz")
        assert h1.status_code == 200
        assert h1.json()["version"] == "0.1.0"
        assert client.get("/api/health").status_code == 200

        # Protected endpoints reject missing/wrong key
        assert client.get("/api/overview").status_code == 401
        assert (
            client.get("/api/overview", headers={"Authorization": "Bearer wrong"}).status_code
            == 401
        )
        assert client.get("/api/overview", headers={"X-API-Key": "wrong"}).status_code == 401

        # Accepted via Bearer, X-API-Key, and ?api_key=
        assert (
            client.get(
                "/api/overview",
                headers={"Authorization": "Bearer top-secret-key"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/presets",
                headers={"X-API-Key": "top-secret-key"},
            ).status_code
            == 200
        )
        assert client.get("/api/history?api_key=top-secret-key").status_code == 200

        # WebSocket rejects unauthorized with 1008
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect("/ws/terminal/midas"),
        ):
            pass
        assert exc_info.value.code == 1008

        with (
            pytest.raises(WebSocketDisconnect) as exc_info_bad,
            client.websocket_connect("/ws/terminal/midas?api_key=wrong"),
        ):
            pass
        assert exc_info_bad.value.code == 1008

        # WebSocket accepts valid ?api_key=
        with client.websocket_connect("/ws/terminal/midas?api_key=top-secret-key") as ws:
            ws.send_text('{"type": "input", "data": "pwd\\n"}')
