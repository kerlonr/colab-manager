from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.schemas import (
    AuthLoginPayload,
    AuthStatusResponse,
    ColabAuthResponse,
    StartPresetPayload,
)
from app.core.auth import (
    SESSION_COOKIE_NAME,
    create_oauth_state,
    create_session_token,
    derive_session_secret,
    extract_api_key,
    require_http_auth,
    resolve_api_key_client,
    verify_api_key,
    verify_oauth_state,
    verify_session_token,
)
from app.core.config import Settings
from app.domain.models import ColabAuthStatus
from app.infra.sqlite_repo import SQLiteRepository
from app.main import create_app
from tests.fakes import (
    FakeColabClient,
    FakeCommandRunner,
    FakeOllamaHealthChecker,
)


def test_extract_and_verify_api_key(tmp_settings: Settings) -> None:
    assert verify_api_key("", None) is True
    assert verify_api_key("secret", None) is False
    assert verify_api_key("secret", "wrong") is False
    assert verify_api_key("secret", "secret") is True

    assert verify_api_key(tmp_settings, None) is True
    secured = replace(
        tmp_settings,
        api_key="legacy-secret",
        api_keys={"worker": "worker-secret", "maestri": "maestri-secret"},
    )
    assert resolve_api_key_client(secured, "legacy-secret") == "default"
    assert resolve_api_key_client(secured, "worker-secret") == "worker"
    assert resolve_api_key_client(secured, "maestri-secret") == "maestri"
    assert resolve_api_key_client(secured, "unknown") is None
    assert resolve_api_key_client(secured, None) is None
    assert resolve_api_key_client(secured, "") is None

    assert verify_api_key(secured, "worker-secret") is True
    assert verify_api_key(secured, "legacy-secret") is True
    assert verify_api_key(secured, "wrong") is False

    oauth_only = replace(
        tmp_settings,
        google_client_id="cid",
        google_client_secret="csecret",
    )
    assert verify_api_key(oauth_only, None) is False
    assert verify_api_key(oauth_only, "any-key") is False

    assert extract_api_key(authorization="Bearer tok123") == "tok123"
    assert extract_api_key(x_api_key="xk123") == "xk123"
    assert extract_api_key(query_api_key="qk123") == "qk123"


def test_session_secret_and_token_lifecycle(
    tmp_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    explicit = replace(tmp_settings, session_secret="my-explicit-secret")
    assert derive_session_secret(explicit) == b"my-explicit-secret"

    derived_a = replace(
        tmp_settings,
        api_key="k1",
        api_keys={"b": "vb", "a": "va"},
        google_client_secret="gsec",
    )
    derived_b = replace(
        tmp_settings,
        api_key="k1",
        api_keys={"a": "va", "b": "vb"},
        google_client_secret="gsec",
    )
    secret_a = derive_session_secret(derived_a)
    assert len(secret_a) == 32
    assert secret_a == derive_session_secret(derived_b)

    token = create_session_token(derived_a, "alice@example.com", "google")
    payload = verify_session_token(derived_a, token)
    assert payload is not None
    assert payload["sub"] == "alice@example.com"
    assert payload["method"] == "google"
    assert payload["exp"] > 0

    # Tampered payload or signature must fail
    payload_part, sig_part = token.split(".")
    tampered_sig = sig_part[:-1] + ("A" if sig_part[-1] != "A" else "B")
    assert verify_session_token(derived_a, f"{payload_part}.{tampered_sig}") is None
    assert verify_session_token(derived_a, f"e30.{sig_part}") is None
    assert verify_session_token(explicit, token) is None
    assert verify_session_token(derived_a, None) is None
    assert verify_session_token(derived_a, "") is None
    assert verify_session_token(derived_a, "not-a-token") is None
    assert verify_session_token(derived_a, "a.b.c") is None

    # Expired token must fail
    expired_cfg = replace(derived_a, session_ttl_sec=-10)
    expired_tok = create_session_token(expired_cfg, "worker", "api_key")
    assert verify_session_token(expired_cfg, expired_tok) is None

    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.auth.time.time", lambda: now)
    short_cfg = replace(derived_a, session_ttl_sec=60)
    short_tok = create_session_token(short_cfg, "worker", "api_key")
    assert verify_session_token(short_cfg, short_tok) is not None
    monkeypatch.setattr("app.core.auth.time.time", lambda: now + 61.0)
    assert verify_session_token(short_cfg, short_tok) is None


def test_oauth_state_csrf_and_domain_separation(
    tmp_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = replace(tmp_settings, session_secret="oauth-signing-key")
    state1 = create_oauth_state(cfg)
    state2 = create_oauth_state(cfg)
    assert state1 != state2
    assert verify_oauth_state(cfg, state1) is True
    assert verify_oauth_state(cfg, state2) is True

    # Reject invalid / tampered / mismatched secret
    assert verify_oauth_state(cfg, None) is False
    assert verify_oauth_state(cfg, "") is False
    assert verify_oauth_state(cfg, f"{state1}x") is False
    assert verify_oauth_state(replace(cfg, session_secret="other"), state1) is False

    # Domain separation: session cookie != oauth state
    session_tok = create_session_token(cfg, "user@example.com", "google")
    assert verify_oauth_state(cfg, session_tok) is False
    assert verify_session_token(cfg, state1) is None

    # Expired oauth state must fail
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.auth.time.time", lambda: now)
    timed_state = create_oauth_state(cfg)
    assert verify_oauth_state(cfg, timed_state) is True
    monkeypatch.setattr("app.core.auth.time.time", lambda: now + 601.0)
    assert verify_oauth_state(cfg, timed_state) is False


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
        with client.websocket_connect("/ws/terminal/worker") as ws:
            ws.send_text('{"type": "input", "data": "ls\\n"}')


def test_http_and_ws_auth_enforced(
    tmp_settings: Settings,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    secured = replace(
        tmp_settings,
        api_key="top-secret-key",
        api_keys={"worker": "worker-key", "maestri": "maestri-key"},
        session_secret="test-session-secret",
    )
    app = create_app(
        settings=secured,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )

    @app.get("/api/_test_subject", dependencies=[Depends(require_http_auth)])
    async def _test_subject(request: Request) -> dict[str, str | None]:
        return {
            "subject": getattr(request.state, "auth_subject", None),
            "method": getattr(request.state, "auth_method", None),
        }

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

        # Accepted via Bearer, X-API-Key, and ?api_key= (backward compatible)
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
                headers={"X-API-Key": "worker-key"},
            ).status_code
            == 200
        )
        assert client.get("/api/history?api_key=maestri-key").status_code == 200

        # Audit subject tracking for each auth client and cookie session
        subj_default = client.get(
            "/api/_test_subject",
            headers={"Authorization": "Bearer top-secret-key"},
        )
        assert subj_default.status_code == 200
        assert subj_default.json() == {"subject": "default", "method": "api_key"}

        subj_worker = client.get(
            "/api/_test_subject",
            headers={"X-API-Key": "worker-key"},
        )
        assert subj_worker.status_code == 200
        assert subj_worker.json() == {"subject": "worker", "method": "api_key"}

        # Valid session cookie authorizes HTTP & WebSocket and records user subject
        cookie_token = create_session_token(secured, "alice@example.com", "google")
        client.cookies.set(SESSION_COOKIE_NAME, cookie_token)
        subj_cookie = client.get("/api/_test_subject")
        assert subj_cookie.status_code == 200
        assert subj_cookie.json() == {"subject": "alice@example.com", "method": "google"}

        with client.websocket_connect("/ws/terminal/worker") as ws:
            ws.send_text('{"type": "input", "data": "pwd\\n"}')

        # Tampered cookie is rejected unless valid API key header is sent
        client.cookies.set(SESSION_COOKIE_NAME, f"{cookie_token}tamper")
        assert client.get("/api/overview").status_code == 401
        assert (
            client.get(
                "/api/overview",
                headers={"Authorization": "Bearer worker-key"},
            ).status_code
            == 200
        )
        client.cookies.clear()

        # WebSocket rejects unauthorized with 1008
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect("/ws/terminal/worker"),
        ):
            pass
        assert exc_info.value.code == 1008

        with (
            pytest.raises(WebSocketDisconnect) as exc_info_bad,
            client.websocket_connect("/ws/terminal/worker?api_key=wrong"),
        ):
            pass
        assert exc_info_bad.value.code == 1008

        # WebSocket accepts valid ?api_key=
        with client.websocket_connect("/ws/terminal/worker?api_key=top-secret-key") as ws:
            ws.send_text('{"type": "input", "data": "pwd\\n"}')


def test_google_oauth_only_enforces_http_and_cookie_auth(
    tmp_settings: Settings,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    oauth_cfg = replace(
        tmp_settings,
        api_key="",
        api_keys={},
        google_client_id="client-id",
        google_client_secret="client-secret",
    )
    app = create_app(
        settings=oauth_cfg,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        assert client.get("/api/overview").status_code == 401
        token = create_session_token(oauth_cfg, "owner@example.com", "google")
        client.cookies.set(SESSION_COOKIE_NAME, token)
        assert client.get("/api/overview").status_code == 200


def test_auth_models_and_schemas() -> None:
    auth_status = ColabAuthStatus(
        status="ok",
        auth_mode="adc",
        ssh_key_found=True,
        detail="ADC credentials active",
        checked_at=123.5,
    )
    assert auth_status.to_dict() == {
        "status": "ok",
        "auth_mode": "adc",
        "ssh_key_found": True,
        "detail": "ADC credentials active",
        "checked_at": 123.5,
    }

    start_payload = StartPresetPayload()
    assert start_payload.stop_on_error is True
    assert StartPresetPayload(stop_on_error=False).stop_on_error is False

    login = AuthLoginPayload(api_key="sec")
    assert login.api_key == "sec"

    status_resp = AuthStatusResponse(
        auth_enabled=True,
        authenticated=True,
        subject="worker",
        auth_method="api_key",
        google_oauth_enabled=False,
        colab_auth_mode="oauth2",
    )
    assert status_resp.subject == "worker"

    colab_resp = ColabAuthResponse(**auth_status.to_dict())
    assert colab_resp.status == "ok"
    assert colab_resp.auth_mode == "adc"
