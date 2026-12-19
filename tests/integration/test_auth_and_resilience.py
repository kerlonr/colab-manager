from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.auth import SESSION_COOKIE_NAME
from app.core.config import PresetsStore, Settings
from app.domain.models import (
    ManagedSession,
    OllamaHealthResult,
    SessionStage,
    SessionStatus,
    UsageSnapshot,
)
from app.infra.proxy import allocate_ephemeral_port
from app.infra.runner import SubprocessCommandRunner
from app.infra.sqlite_repo import SQLiteRepository
from app.main import create_app
from app.services.session_manager import ColabManagerService, SessionProvisionError
from tests.fakes import FakeColabClient, FakeCommandRunner, FakeOllamaHealthChecker


def _set_preset_port(store: PresetsStore, preset_id: str, port: int) -> None:
    presets = store.load()
    cfg = presets[preset_id].model_copy(update={"local_port": port})
    store.upsert(preset_id, cfg)


def test_auth_cookie_login_logout_and_multiple_api_keys(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    secured = replace(
        tmp_settings,
        api_key="legacy-key",
        api_keys={"default": "legacy-key", "svc_a": "secret-a", "svc_b": "secret-b"},
        session_secret="test-hmac-secret",
        colab_auth_mode="adc",
    )
    app = create_app(
        settings=secured,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        # Unauthenticated status succeeds without 401
        st0 = client.get("/api/auth/status")
        assert st0.status_code == 200
        assert st0.json() == {
            "auth_enabled": True,
            "authenticated": False,
            "subject": None,
            "auth_method": None,
            "google_oauth_enabled": False,
            "colab_auth_mode": "adc",
        }

        assert client.get("/api/overview").status_code == 401

        # Invalid API key -> 401
        bad_login = client.post("/api/auth/login", json={"api_key": "wrong"})
        assert bad_login.status_code == 401

        # Login with named API key -> sets HttpOnly cookie
        ok_login = client.post("/api/auth/login", json={"api_key": "secret-a"})
        assert ok_login.status_code == 200
        assert ok_login.json() == {"ok": True, "subject": "svc_a", "auth_method": "api_key"}
        assert SESSION_COOKIE_NAME in client.cookies

        set_cookie = ok_login.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie
        assert "samesite=lax" in set_cookie

        # Cookie grants access to protected endpoints and identifies subject
        st1 = client.get("/api/auth/status")
        assert st1.status_code == 200
        assert st1.json()["authenticated"] is True
        assert st1.json()["subject"] == "svc_a"
        assert st1.json()["auth_method"] == "api_key"

        assert client.get("/api/overview").status_code == 200
        assert client.get("/api/sessions").status_code == 200
        assert client.get("/api/presets/ollama-l4-batch").status_code == 200

        # Logout clears cookie and revokes access
        out = client.post("/api/auth/logout")
        assert out.status_code == 200
        assert out.json() == {"ok": True}
        assert client.get("/api/overview").status_code == 401

        # Header auth with second key identifies svc_b
        st2 = client.get("/api/auth/status", headers={"X-API-Key": "secret-b"})
        assert st2.status_code == 200
        assert st2.json()["authenticated"] is True
        assert st2.json()["subject"] == "svc_b"


def test_google_oauth_login_and_callback_flow(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Disabled OAuth -> 404
    disabled_app = create_app(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(disabled_app) as client:
        assert client.get("/api/auth/google/login", follow_redirects=False).status_code == 404
        assert client.get("/api/auth/google/callback", follow_redirects=False).status_code == 404

    oauth_cfg = replace(
        tmp_settings,
        session_secret="oauth-secret-key",
        google_client_id="cid-test",
        google_client_secret="csec-test",
        google_redirect_uri="http://testserver/api/auth/google/callback",
        allowed_emails=("allowed@example.com",),
    )
    app = create_app(
        settings=oauth_cfg,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )

    mock_email = "Allowed@Example.com"

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "tok-123"})
        if str(request.url) == "https://openidconnect.googleapis.com/v1/userinfo":
            return httpx.Response(200, json={"email": mock_email, "email_verified": True})
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient

    def _patched_async_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_mock_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.api.routes.httpx.AsyncClient", _patched_async_client)

    with TestClient(app) as client:
        login_res = client.get("/api/auth/google/login", follow_redirects=False)
        assert login_res.status_code == 302
        loc = urlparse(login_res.headers["location"])
        assert loc.netloc == "accounts.google.com"
        qs = parse_qs(loc.query)
        assert qs["client_id"] == ["cid-test"]
        assert qs["redirect_uri"] == ["http://testserver/api/auth/google/callback"]
        assert qs["response_type"] == ["code"]
        assert qs["scope"] == ["openid email profile"]
        assert qs["prompt"] == ["select_account"]
        state = qs["state"][0]
        assert client.cookies.get("colab_oauth_state") == state

        # Invalid state -> 400 and clears oauth state cookie
        bad_cb = client.get(
            f"/api/auth/google/callback?code=c1&state={state}tamper",
            follow_redirects=False,
        )
        assert bad_cb.status_code == 400
        assert "colab_oauth_state=" in bad_cb.headers.get("set-cookie", "")
        assert "colab_oauth_state" not in client.cookies

        # Fresh state for disallowed email -> 403 and clears oauth state cookie
        login_res = client.get("/api/auth/google/login", follow_redirects=False)
        state = parse_qs(urlparse(login_res.headers["location"]).query)["state"][0]
        mock_email = "intruder@example.com"
        forbidden_cb = client.get(
            f"/api/auth/google/callback?code=c1&state={state}",
            follow_redirects=False,
        )
        assert forbidden_cb.status_code == 403
        assert "colab_oauth_state=" in forbidden_cb.headers.get("set-cookie", "")
        assert "colab_oauth_state" not in client.cookies

        # Fresh state for allowed email -> 302 to / and session cookie set
        login_res = client.get("/api/auth/google/login", follow_redirects=False)
        state = parse_qs(urlparse(login_res.headers["location"]).query)["state"][0]
        mock_email = "Allowed@Example.com"
        ok_cb = client.get(
            f"/api/auth/google/callback?code=c1&state={state}",
            follow_redirects=False,
        )
        assert ok_cb.status_code == 302
        assert ok_cb.headers["location"] == "/"
        assert SESSION_COOKIE_NAME in client.cookies
        assert "colab_oauth_state" not in client.cookies

        st = client.get("/api/auth/status")
        assert st.status_code == 200
        assert st.json()["authenticated"] is True
        assert st.json()["subject"] == "allowed@example.com"
        assert st.json()["auth_method"] == "google"


def test_google_oauth_callback_invalid_json_returns_502_and_clears_cookie(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oauth_cfg = replace(
        tmp_settings,
        session_secret="oauth-secret-key",
        google_client_id="cid-test",
        google_client_secret="csec-test",
        google_redirect_uri="http://testserver/api/auth/google/callback",
        allowed_emails=("allowed@example.com",),
    )
    application = create_app(
        settings=oauth_cfg,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )

    mode = "bad_token_json"

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://oauth2.googleapis.com/token":
            if mode == "bad_token_json":
                return httpx.Response(200, content=b"not-valid-json")
            return httpx.Response(200, json={"access_token": "tok-123"})
        if str(request.url) == "https://openidconnect.googleapis.com/v1/userinfo":
            if mode == "bad_user_json":
                return httpx.Response(200, content=b"{truncated")
            return httpx.Response(200, json=["unexpected-list"])
        return httpx.Response(404)

    real_async_client = httpx.AsyncClient

    def _patched_async_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_mock_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.api.routes.httpx.AsyncClient", _patched_async_client)

    with TestClient(application, base_url="https://testserver") as client:
        for current_mode in ("bad_token_json", "bad_user_json", "non_dict_user_json"):
            mode = current_mode
            login_res = client.get(
                "/api/auth/google/login",
                headers={"X-Forwarded-Proto": "https"},
                follow_redirects=False,
            )
            assert login_res.status_code == 302
            assert "secure" in login_res.headers.get("set-cookie", "").lower()
            state = parse_qs(urlparse(login_res.headers["location"]).query)["state"][0]

            cb = client.get(
                f"/api/auth/google/callback?code=c1&state={state}",
                headers={"X-Forwarded-Proto": "https"},
                follow_redirects=False,
            )
            assert cb.status_code == 502
            set_cookie = cb.headers.get("set-cookie", "").lower()
            assert "colab_oauth_state=" in set_cookie
            assert "max-age=0" in set_cookie
            assert "colab_oauth_state" not in client.cookies

        # OAuth error query param also clears state cookie
        login_res = client.get("/api/auth/google/login", follow_redirects=False)
        state = parse_qs(urlparse(login_res.headers["location"]).query)["state"][0]
        err_cb = client.get(
            f"/api/auth/google/callback?error=access_denied&state={state}",
            follow_redirects=False,
        )
        assert err_cb.status_code == 400
        assert "colab_oauth_state" not in client.cookies


def test_login_rate_limit_returns_429(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    secured = replace(
        tmp_settings,
        api_key="valid-key",
        session_secret="test-hmac-secret",
    )
    application = create_app(
        settings=secured,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(application) as client:
        for _ in range(10):
            resp = client.post(
                "/api/auth/login",
                json={"api_key": "wrong"},
                headers={"X-Forwarded-For": "203.0.113.10, 10.0.0.1"},
            )
            assert resp.status_code == 401

        # 11th attempt from same IP is blocked with 429 even with valid key
        blocked = client.post(
            "/api/auth/login",
            json={"api_key": "valid-key"},
            headers={"X-Forwarded-For": "203.0.113.10, 10.0.0.1"},
        )
        assert blocked.status_code == 429
        assert "retry-after" in blocked.headers

        # Different IP is unaffected
        allowed = client.post(
            "/api/auth/login",
            json={"api_key": "valid-key"},
            headers={"X-Forwarded-For": "203.0.113.20"},
        )
        assert allowed.status_code == 200


def test_colab_auth_status_refresh_and_logout(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    cfg = replace(tmp_settings, colab_auth_mode="adc")
    fake_client = FakeColabClient(auth_mode="adc")
    app = create_app(
        settings=cfg,
        presets_store=presets_store,
        colab_client=fake_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        ov = client.get("/api/overview").json()
        assert ov["colab_auth"]["status"] == "ok"
        assert ov["colab_auth"]["auth_mode"] == "adc"

        fake_client.usage = UsageSnapshot(updated_at=time.time(), error="Token expired (revoked)")
        cached = client.get("/api/colab/auth").json()
        assert cached["status"] == "ok"

        refreshed = client.get("/api/colab/auth?refresh=true").json()
        assert refreshed["status"] == "expired"
        assert refreshed["auth_mode"] == "adc"

        # Restore OK and then logout
        fake_client.usage = UsageSnapshot(balance=50.0, updated_at=time.time())
        assert client.get("/api/colab/auth?refresh=true").json()["status"] == "ok"

        logged_out = client.post("/api/colab/auth/logout")
        assert logged_out.status_code == 200
        body = logged_out.json()
        assert body["ok"] is True
        assert body["colab_auth"]["status"] == "missing"
        assert fake_client.logout_calls == 1


@pytest.mark.asyncio
async def test_colab_cli_error_preserves_sessions_on_refresh_and_startup(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)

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
        res = await service.start_preset("ollama-l4-batch", wait=True)
        sess = res.session
        assert sess.tunnel_alive is True
        assert len(sqlite_repo.list_managed_sessions()) == 1

        # Simulate colab status transient failure during refresh_colab_state
        fake_colab_client.fail_list_sessions = "colab status temporary timeout"
        overview = await service.refresh_colab_state()

        # Must preserve active session, SQLite managed_sessions, and local tunnel!
        assert "batch-l4" in service.sessions
        assert len(overview["managed_sessions"]) == 1
        assert len(sqlite_repo.list_managed_sessions()) == 1
        assert sess.tunnel_alive is True

        # Reconcile on startup with ColabCliError must preserve persisted managed_sessions
        service2 = ColabManagerService(
            settings=tmp_settings,
            presets_store=presets_store,
            colab_client=fake_colab_client,
            runner=fake_runner,
            health_checker=fake_health_checker,
            repo=sqlite_repo,
        )
        await service2.reconcile_on_startup()
        assert len(sqlite_repo.list_managed_sessions()) == 1
        await service2.shutdown()
    finally:
        await service.shutdown()


def test_stop_on_error_stops_orphan_vm_and_closes_history(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)
    fake_colab_client.fail_bootstrap = (1, "bootstrap error")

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
        # OpenAPI exposes StartPresetPayload schema
        openapi = client.get("/openapi.json").json()
        start_op = openapi["paths"]["/api/presets/{preset_id}/start"]["post"]
        assert "requestBody" in start_op

        # Default stop_on_error=True stops newly created VM and closes SQLite history
        r1 = client.post("/api/presets/ollama-l4-batch/start?wait=true")
        assert r1.status_code == 502
        assert r1.json()["failed_stage"] == "bootstrapping"
        assert fake_colab_client.stop_calls == ["batch-l4"]
        assert "batch-l4" not in fake_colab_client.remote_sessions
        hist = client.get("/api/history?limit=10").json()["items"]
        assert len(hist) == 1
        assert hist[0]["status"] == "stopped"
        assert hist[0]["stop_reason"] == "error_bootstrapping"

        # stop_on_error=False keeps newly created VM alive in Colab
        fake_colab_client.stop_calls.clear()
        r2 = client.post(
            "/api/presets/ollama-l4-batch/start",
            json={"wait": True, "stop_on_error": False},
        )
        assert r2.status_code == 502
        assert fake_colab_client.stop_calls == []
        assert "batch-l4" in fake_colab_client.remote_sessions


def test_stop_session_failure_returns_502_and_preserves_tracking(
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
        start = client.post("/api/presets/ollama-l4-batch/start?wait=true")
        assert start.status_code == 200

        # Simulate colab stop failing while remote session stays active
        fake_colab_client.fail_stop = (1, "colab API error")
        stop_fail = client.post("/api/sessions/batch-l4/stop")
        assert stop_fail.status_code == 502
        assert stop_fail.json()["ok"] is False

        # Tracking must still exist in memory and SQLite
        sessions = client.get("/api/sessions").json()
        assert len(sessions) == 1
        assert sessions[0]["session_name"] == "batch-l4"
        assert sessions[0]["status"] == "error"
        assert len(sqlite_repo.list_managed_sessions()) == 1

        # Retry succeeds once Colab recovers
        fake_colab_client.fail_stop = None
        stop_ok = client.post("/api/sessions/batch-l4/stop")
        assert stop_ok.status_code == 200
        assert stop_ok.json()["ok"] is True
        assert client.get("/api/sessions").json() == []
        assert sqlite_repo.list_managed_sessions() == []


@pytest.mark.asyncio
async def test_tunnel_liveness_recovery_in_monitor_and_reuse(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    sqlite_repo: SQLiteRepository,
) -> None:
    port = allocate_ephemeral_port("127.0.0.1")
    _set_preset_port(presets_store, "ollama-l4-batch", port)
    health_checker = FakeOllamaHealthChecker(default_ok=True)

    service = ColabManagerService(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=health_checker,
        repo=sqlite_repo,
    )
    await service.reconcile_on_startup()
    try:
        r1 = await service.start_preset("ollama-l4-batch", wait=True)
        sess = r1.session
        assert sess.tunnel_alive is True
        assert len(fake_colab_client.tunnel_calls) == 1

        # Crash tunnel -> monitor tick must reopen it
        assert sess.tunnel_proc is not None
        sess.tunnel_proc.crash(1, b"ssh broken pipe")
        assert sess.tunnel_alive is False

        await service.run_monitor_tick()
        assert sess.tunnel_alive is True
        assert len(fake_colab_client.tunnel_calls) == 2

        # Crash tunnel again -> reuse_if_running=True with wait=True must reopen and validate health
        assert sess.tunnel_proc is not None
        sess.tunnel_proc.crash(1, b"eof")
        r2 = await service.start_preset("ollama-l4-batch", wait=True, reuse_if_running=True)
        assert r2.reused is True
        assert r2.session.tunnel_alive is True
        assert len(fake_colab_client.tunnel_calls) == 3

        # If health fails on reuse with wait=True -> raises SessionProvisionError
        health_checker._queue.append(OllamaHealthResult(ok=False, detail="model unloaded"))
        with pytest.raises(SessionProvisionError) as exc_info:
            await service.start_preset("ollama-l4-batch", wait=True, reuse_if_running=True)
        assert exc_info.value.failed_stage == "healthcheck"
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_sse_shutdown_units_cache_and_stderr_drain(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ColabManagerService(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
    )
    await service.reconcile_on_startup()

    # Verify total_estimated_units cache avoids repeated SQLite queries and invalidates on stop
    calls = 0
    orig_get_total = sqlite_repo.get_total_estimated_units

    def _counted_total() -> float:
        nonlocal calls
        calls += 1
        return orig_get_total()

    monkeypatch.setattr(sqlite_repo, "get_total_estimated_units", _counted_total)
    service.get_overview()
    service.get_overview()
    service.get_overview()
    assert calls == 1

    rec_id = sqlite_repo.record_session_start("cache-sess", "sandbox-cpu", "none", 1.0)
    service._record_session_end(rec_id, "cache-sess", "manual", 1.0)
    service.get_overview()
    assert calls == 2

    # Verify stderr drain task consumes >64KB from real subprocess without hanging
    real_runner = SubprocessCommandRunner()
    proc = await real_runner.spawn_background(
        [
            "python3",
            "-c",
            "import sys, time; [sys.stderr.write('x' * 100 + '\\n') for _ in range(900)]; "
            "sys.stderr.flush(); time.sleep(0.05)",
        ]
    )
    sess = ManagedSession(
        session_name="drain-test",
        preset_id=None,
        preset_name="Drain Test",
        gpu="none",
        status=SessionStatus.RUNNING,
        stage=SessionStage.READY,
    )
    tail: deque[str] = deque(maxlen=40)
    await service._drain_tunnel_stderr(sess, proc, tail)
    await proc.wait()
    assert len(tail) == 40
    assert any("[ssh]" in line for line in sess.logs)

    # Verify SSE queue receives None sentinel immediately on shutdown
    q = service.subscribe()
    await service.shutdown()
    assert service.is_shutting_down is True
    assert await asyncio.wait_for(q.get(), timeout=1.0) is None


def test_websocket_rejects_invalid_session_and_foreign_origin(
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
    with TestClient(app) as client:
        with (
            pytest.raises(WebSocketDisconnect) as exc_invalid,
            client.websocket_connect("/ws/terminal/-bad_name"),
        ):
            pass
        assert exc_invalid.value.code == 1008

        with (
            pytest.raises(WebSocketDisconnect) as exc_origin,
            client.websocket_connect(
                "/ws/terminal/batch-l4",
                headers={"Origin": "https://evil.example.com"},
            ),
        ):
            pass
        assert exc_origin.value.code == 1008


@pytest.mark.asyncio
async def test_bootstrap_uses_custom_remote_port_and_sse_stream_exits_on_shutdown(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_colab_client: FakeColabClient,
    fake_runner: FakeCommandRunner,
    fake_health_checker: FakeOllamaHealthChecker,
    sqlite_repo: SQLiteRepository,
) -> None:
    local_port = allocate_ephemeral_port("127.0.0.1")
    presets = presets_store.load()
    custom_cfg = presets["ollama-l4-batch"].model_copy(
        update={"local_port": local_port, "remote_port": 11440}
    )
    presets_store.upsert("ollama-l4-batch", custom_cfg)

    app = create_app(
        settings=tmp_settings,
        presets_store=presets_store,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as api_client:
            res = await api_client.post("/api/presets/ollama-l4-batch/start?wait=true")
            assert res.status_code == 200
            assert "OLLAMA_HOST=127.0.0.1:11440" in fake_colab_client.bootstrap_calls[0]["script"]

            # Open /api/events SSE stream and trigger service.shutdown() in background
            # (ASGITransport buffers the full streaming body before yielding control).
            async def _trigger_shutdown() -> None:
                while not app.state.service._subscribers:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.02)
                await app.state.service.shutdown()

            shutdown_task = asyncio.create_task(_trigger_shutdown())
            try:
                resp = await asyncio.wait_for(api_client.get("/api/events"), timeout=3.0)
                assert resp.status_code == 200
                lines = [ln for ln in resp.text.splitlines() if ln.startswith("data: ")]
                assert len(lines) >= 1
            finally:
                await shutdown_task
