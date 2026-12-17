from __future__ import annotations

import asyncio
import hmac
import json
import logging
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
from fastapi import (
    APIRouter,
    Body,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from app import __version__
from app.api.schemas import (
    AuthLoginPayload,
    AuthStatusResponse,
    ColabAuthResponse,
    HealthResponse,
    IdleTimeoutPayload,
    KeepAlivePayload,
    PresetsYamlPayload,
    StartPresetPayload,
)
from app.core.auth import (
    OAUTH_STATE_TTL_SEC,
    SESSION_COOKIE_NAME,
    create_oauth_state,
    create_session_token,
    extract_api_key,
    require_http_auth,
    resolve_api_key_client,
    verify_oauth_state,
    verify_session_token,
)
from app.core.config import PresetConfig, PresetsStore, Settings
from app.domain.models import SessionStatus
from app.services.session_manager import (
    ColabManagerService,
    PortConflictError,
    PresetNotFoundError,
    SessionConflictError,
    SessionNotFoundError,
    SessionProvisionError,
    SessionStopError,
    SessionTimeoutError,
)

logger = logging.getLogger(__name__)

OAUTH_STATE_COOKIE_NAME = "colab_oauth_state"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/userinfo"

public_router = APIRouter()
api_router = APIRouter(dependencies=[Depends(require_http_auth)])


def _get_service(request: Request) -> ColabManagerService:
    return request.app.state.service


def _get_store(request: Request) -> PresetsStore:
    return request.app.state.presets_store


def _get_settings(request: Request) -> Settings:
    return request.app.state.settings


@public_router.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    """Serve the single-page web dashboard."""
    settings = _get_settings(request)
    index_path = settings.static_dir / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return HTMLResponse(
        content=index_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-cache"},
    )


@public_router.get("/healthz", response_model=HealthResponse)
@public_router.get("/api/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Return service health and version without authentication."""
    return HealthResponse(status="ok", version=__version__)


@public_router.get("/api/auth/status", response_model=AuthStatusResponse)
async def api_auth_status(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    api_key: str | None = Query(default=None),
) -> AuthStatusResponse:
    """Report authentication configuration and active caller identity without raising 401."""
    settings = _get_settings(request)
    if not settings.auth_enabled:
        return AuthStatusResponse(
            auth_enabled=False,
            authenticated=True,
            subject=None,
            auth_method=None,
            google_oauth_enabled=settings.google_oauth_enabled,
            colab_auth_mode=settings.colab_auth_mode,
        )

    subject: str | None = None
    auth_method: str | None = None

    session_payload = verify_session_token(settings, request.cookies.get(SESSION_COOKIE_NAME))
    if session_payload is not None:
        subject = str(session_payload["sub"])
        auth_method = str(session_payload["method"])
    else:
        provided = extract_api_key(
            authorization=authorization,
            x_api_key=x_api_key,
            query_api_key=api_key,
        )
        client_id = resolve_api_key_client(settings, provided)
        if client_id is not None:
            subject = client_id
            auth_method = "api_key"

    return AuthStatusResponse(
        auth_enabled=True,
        authenticated=subject is not None,
        subject=subject,
        auth_method=auth_method,
        google_oauth_enabled=settings.google_oauth_enabled,
        colab_auth_mode=settings.colab_auth_mode,
    )


@public_router.post("/api/auth/login")
async def api_auth_login(
    request: Request,
    response: Response,
    payload: AuthLoginPayload,
) -> dict[str, Any]:
    """Authenticate an API key and issue an HttpOnly signed session cookie."""
    settings = _get_settings(request)
    client_id = resolve_api_key_client(settings, payload.api_key.strip())
    if client_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key inválida.",
        )

    token = create_session_token(settings, subject=client_id, auth_method="api_key")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=settings.session_ttl_sec,
    )
    return {"ok": True, "subject": client_id, "auth_method": "api_key"}


@public_router.post("/api/auth/logout")
async def api_auth_logout(response: Response) -> dict[str, bool]:
    """Clear the signed HttpOnly session cookie."""
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@public_router.get("/api/auth/google/login")
async def api_google_login(request: Request) -> RedirectResponse:
    """Start the Google OAuth2 authorization code flow with CSRF state cookie."""
    settings = _get_settings(request)
    if not settings.google_oauth_enabled:
        raise HTTPException(status_code=404, detail="Google OAuth2 não está habilitado.")

    state = create_oauth_state(settings)
    redirect_uri = settings.google_redirect_uri or str(request.url_for("api_google_callback"))
    params = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "prompt": "select_account",
        }
    )
    redirect = RedirectResponse(
        url=f"{GOOGLE_AUTH_URL}?{params}",
        status_code=status.HTTP_302_FOUND,
    )
    redirect.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=state,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=OAUTH_STATE_TTL_SEC,
    )
    return redirect


@public_router.get("/api/auth/google/callback")
async def api_google_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> RedirectResponse:
    """Validate OAuth state, exchange Google auth code, verify email, and set cookie."""
    settings = _get_settings(request)
    if not settings.google_oauth_enabled:
        raise HTTPException(status_code=404, detail="Google OAuth2 não está habilitado.")
    if error:
        raise HTTPException(status_code=400, detail=f"Erro no Google OAuth2: {error}")

    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
    if (
        not state
        or not cookie_state
        or not hmac.compare_digest(cookie_state, state)
        or not verify_oauth_state(settings, state)
    ):
        raise HTTPException(status_code=400, detail="Estado OAuth inválido ou expirado.")

    if not code:
        raise HTTPException(status_code=400, detail="Código de autorização OAuth ausente.")

    redirect_uri = settings.google_redirect_uri or str(request.url_for("api_google_callback"))

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            token_resp = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
            if token_resp.status_code != 200:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Falha ao trocar código OAuth no Google.",
                )
            access_token = token_resp.json().get("access_token")
            if not isinstance(access_token, str) or not access_token:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Resposta OAuth do Google sem access_token.",
                )

            user_resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if user_resp.status_code != 200:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Falha ao consultar perfil do usuário no Google.",
                )
            user_info = user_resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Erro de comunicação com Google OAuth2: {exc}",
        ) from exc

    email = str(user_info.get("email") or "").strip().lower()
    if not email or user_info.get("email_verified") is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Conta Google sem e-mail verificado.",
        )

    if not settings.allowed_emails or email not in settings.allowed_emails:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "E-mail não autorizado. Configure COLAB_ALLOWED_EMAILS com os e-mails permitidos."
            ),
        )

    session_token = create_session_token(settings, subject=email, auth_method="google")
    redirect = RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    redirect.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=settings.session_ttl_sec,
    )
    redirect.delete_cookie(key=OAUTH_STATE_COOKIE_NAME, path="/")
    return redirect


@api_router.get("/api/colab/auth", response_model=ColabAuthResponse)
async def api_colab_auth(request: Request, refresh: bool = False) -> ColabAuthResponse:
    """Return Colab CLI and SSH authentication status, optionally refreshing."""
    service = _get_service(request)
    auth_status = await service.get_colab_auth(refresh=refresh)
    return ColabAuthResponse(**auth_status.to_dict())


@api_router.post("/api/colab/auth/logout")
async def api_colab_auth_logout(request: Request) -> dict[str, Any]:
    """Run ``colab logout`` and return updated Colab authentication status."""
    service = _get_service(request)
    ok, output, auth_status = await service.logout_colab()
    return {
        "ok": ok,
        "output": output,
        "colab_auth": auth_status.to_dict(),
    }


@api_router.get("/api/overview")
async def api_overview(request: Request, refresh: bool = False) -> dict[str, Any]:
    """Return current usage, Colab auth status, active sessions, and unit totals."""
    service = _get_service(request)
    if refresh:
        return await service.refresh_colab_state()
    return service.get_overview()


@api_router.get("/api/events")
async def api_events(request: Request) -> StreamingResponse:
    """Stream real-time Server-Sent Events for dashboard overview updates."""
    service = _get_service(request)
    q = service.subscribe()

    async def event_stream():
        try:
            if service.is_shutting_down:
                return
            payload = json.dumps(service.get_overview())
            yield f"data: {payload}\n\n"
            while not service.is_shutting_down:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=20.0)
                    if item is None or service.is_shutting_down:
                        break
                    payload = json.dumps(service.get_overview())
                    yield f"data: {payload}\n\n"
                except TimeoutError:
                    if service.is_shutting_down:
                        break
                    yield ": heartbeat\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            service.unsubscribe(q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@api_router.get("/api/presets")
async def api_presets(request: Request) -> dict[str, Any]:
    """List all configured presets along with the raw YAML source."""
    store = _get_store(request)
    presets = store.load()
    return {
        "presets": {k: v.model_dump() for k, v in presets.items()},
        "raw_yaml": store.load_raw(),
    }


@api_router.get("/api/presets/{preset_id}")
async def api_get_preset(request: Request, preset_id: str) -> dict[str, Any]:
    """Return a single preset configuration by ID or raise 404."""
    store = _get_store(request)
    presets = store.load()
    preset = presets.get(preset_id)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"Preset '{preset_id}' não encontrado.")
    return preset.model_dump()


@api_router.put("/api/presets")
async def api_save_presets(request: Request, payload: PresetsYamlPayload) -> dict[str, Any]:
    """Validate and atomically overwrite ``presets.yaml``."""
    store = _get_store(request)
    try:
        presets = store.save_raw(payload.content)
        return {"ok": True, "count": len(presets)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"YAML inválido: {exc}") from exc


@api_router.post("/api/presets/{preset_id}")
async def api_upsert_preset(
    request: Request,
    preset_id: str,
    preset: PresetConfig,
) -> dict[str, Any]:
    """Create or update a single preset entry."""
    store = _get_store(request)
    try:
        presets = store.upsert(preset_id, preset)
        return {"ok": True, "count": len(presets)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@api_router.delete("/api/presets/{preset_id}")
async def api_delete_preset(request: Request, preset_id: str) -> dict[str, Any]:
    """Delete a preset entry by ID."""
    store = _get_store(request)
    presets = store.delete(preset_id)
    return {"ok": True, "count": len(presets)}


@api_router.post("/api/presets/{preset_id}/start")
async def api_start_preset(
    request: Request,
    preset_id: str,
    wait: bool = Query(default=False),
    timeout_sec: int | None = Query(default=None, ge=1),
    reuse_if_running: bool = Query(default=True),
    adopt_existing: bool = Query(default=True),
    idle_timeout_min: int | None = Query(default=None, ge=0),
    stop_on_error: bool = Query(default=True),
    payload: Annotated[StartPresetPayload | None, Body()] = None,
) -> JSONResponse:
    """Start or reuse a Colab runtime session for the given preset."""
    service = _get_service(request)

    eff_wait = payload.wait if (payload and payload.wait is not None) else wait
    eff_timeout = (
        payload.timeout_sec if (payload and payload.timeout_sec is not None) else timeout_sec
    )
    eff_reuse = (
        payload.reuse_if_running
        if (payload and payload.reuse_if_running is not None)
        else reuse_if_running
    )
    eff_adopt = (
        payload.adopt_existing
        if (payload and payload.adopt_existing is not None)
        else adopt_existing
    )
    eff_idle = (
        payload.idle_timeout_min
        if (payload and payload.idle_timeout_min is not None)
        else idle_timeout_min
    )
    eff_stop_on_error = (
        payload.stop_on_error
        if (payload and "stop_on_error" in payload.model_fields_set)
        else stop_on_error
    )

    actor = getattr(request.state, "auth_subject", None) or "anonymous"
    logger.info(
        "Start preset '%s' solicitado por '%s' (wait=%s, stop_on_error=%s).",
        preset_id,
        actor,
        eff_wait,
        eff_stop_on_error,
    )

    try:
        result = await service.start_preset(
            preset_id,
            wait=eff_wait,
            timeout_sec=eff_timeout,
            reuse_if_running=eff_reuse,
            adopt_existing=eff_adopt,
            idle_timeout_min=eff_idle,
            stop_on_error=eff_stop_on_error,
        )
    except PresetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PortConflictError, SessionConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SessionProvisionError as exc:
        return JSONResponse(
            status_code=502,
            content={"detail": str(exc), "failed_stage": exc.failed_stage},
        )
    except SessionTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc

    code = (
        status.HTTP_200_OK
        if result.session.status == SessionStatus.RUNNING
        else status.HTTP_202_ACCEPTED
    )
    content = {**result.session.to_dict(), "reused": result.reused}
    return JSONResponse(status_code=code, content=content)


@api_router.get("/api/sessions")
async def api_list_sessions(request: Request) -> list[dict[str, Any]]:
    """List all currently managed sessions."""
    service = _get_service(request)
    return [sess.to_dict() for sess in service.sessions.values()]


@api_router.get("/api/sessions/{session_name}")
async def api_get_session(request: Request, session_name: str) -> dict[str, Any]:
    """Return status and details for a single managed session."""
    service = _get_service(request)
    try:
        return service.get_session(session_name).to_dict()
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.get("/api/sessions/{session_name}/health")
async def api_session_health(request: Request, session_name: str) -> dict[str, Any]:
    """Run an on-demand Ollama healthcheck without touching inactivity timers."""
    service = _get_service(request)
    try:
        res = await service.check_session_health(session_name)
        return res.to_dict()
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.post("/api/sessions/{session_name}/stop")
async def api_stop_session(
    request: Request,
    session_name: str,
    if_exists: bool = Query(default=True),
) -> Any:
    """Stop a managed or remote Colab session and return 502 if termination is unconfirmed."""
    service = _get_service(request)
    actor = getattr(request.state, "auth_subject", None) or "anonymous"
    logger.info("Stop sessão '%s' solicitado por '%s'.", session_name, actor)
    try:
        return await service.stop_session(session_name, reason="manual", if_exists=if_exists)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionStopError as exc:
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"ok": False, "detail": str(exc), "session_name": session_name},
        )


@api_router.post("/api/sessions/{session_name}/keepalive")
async def api_keepalive(
    request: Request,
    session_name: str,
    payload: KeepAlivePayload,
) -> dict[str, Any]:
    """Enable or disable keep-alive pings for a managed session."""
    service = _get_service(request)
    try:
        return service.set_keep_alive(session_name, payload.enabled)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.post("/api/sessions/{session_name}/idle-timeout")
async def api_idle_timeout(
    request: Request,
    session_name: str,
    payload: IdleTimeoutPayload,
) -> dict[str, Any]:
    """Update idle auto-stop timeout for a managed session."""
    service = _get_service(request)
    try:
        return service.set_idle_timeout(session_name, payload.minutes)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.post("/api/sessions/{session_name}/touch")
async def api_touch(request: Request, session_name: str) -> dict[str, Any]:
    """Reset the inactivity timer for a managed session."""
    service = _get_service(request)
    try:
        return service.touch_session(session_name)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.get("/api/history")
async def api_history(
    request: Request,
    limit: int = Query(default=30, ge=1, le=500),
) -> dict[str, list[dict[str, Any]]]:
    """Return historical session records from SQLite."""
    service = _get_service(request)
    return {"items": service.repo.list_history(limit=limit)}
