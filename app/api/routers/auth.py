from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.schemas import AuthLoginPayload, AuthStatusResponse, ColabAuthResponse
from app.core.auth import (
    OAUTH_STATE_TTL_SEC,
    SESSION_COOKIE_NAME,
    LoginRateLimiter,
    create_oauth_state,
    create_session_token,
    extract_api_key,
    is_https_request,
    resolve_api_key_client,
    verify_oauth_state,
    verify_session_token,
)
from app.core.config import Settings
from app.infra.google_oauth import (
    GoogleOAuthError,
    build_google_auth_url,
    exchange_code_for_userinfo,
)
from app.services.session_manager import ColabManagerService

OAUTH_STATE_COOKIE_NAME = "colab_oauth_state"

public_router = APIRouter()
api_router = APIRouter()
_fallback_login_rate_limiter = LoginRateLimiter()


def _get_service(request: Request) -> ColabManagerService:
    return request.app.state.service


def _get_settings(request: Request) -> Settings:
    return request.app.state.settings


def _get_login_rate_limiter(request: Request) -> LoginRateLimiter:
    limiter: LoginRateLimiter | None = getattr(request.app.state, "login_rate_limiter", None)
    return limiter if limiter is not None else _fallback_login_rate_limiter


def _get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        first_ip = forwarded.split(",", 1)[0].strip()
        if first_ip:
            return first_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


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
    limiter = _get_login_rate_limiter(request)
    client_ip = _get_client_ip(request)
    if limiter.is_limited(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Muitas tentativas de login. Tente novamente em instantes.",
            headers={"Retry-After": str(int(limiter.window_sec))},
        )

    client_id = resolve_api_key_client(settings, payload.api_key.strip())
    if client_id is None:
        if not limiter.check_and_record(client_ip):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Muitas tentativas de login. Tente novamente em instantes.",
                headers={"Retry-After": str(int(limiter.window_sec))},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key inválida.",
        )

    limiter.reset(client_ip)
    token = create_session_token(settings, subject=client_id, auth_method="api_key")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=settings.session_ttl_sec,
        secure=is_https_request(request),
    )
    return {"ok": True, "subject": client_id, "auth_method": "api_key"}


@public_router.post("/api/auth/logout")
async def api_auth_logout(request: Request, response: Response) -> dict[str, bool]:
    """Clear the signed HttpOnly session cookie."""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )
    return {"ok": True}


@public_router.get("/api/auth/google/login")
async def api_google_login(request: Request) -> RedirectResponse:
    """Start the Google OAuth2 authorization code flow with CSRF state cookie."""
    settings = _get_settings(request)
    if not settings.google_oauth_enabled:
        raise HTTPException(status_code=404, detail="Google OAuth2 não está habilitado.")

    state = create_oauth_state(settings)
    redirect_uri = settings.google_redirect_uri or str(request.url_for("api_google_callback"))
    redirect = RedirectResponse(
        url=build_google_auth_url(
            client_id=settings.google_client_id,
            redirect_uri=redirect_uri,
            state=state,
        ),
        status_code=status.HTTP_302_FOUND,
    )
    redirect.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=state,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=OAUTH_STATE_TTL_SEC,
        secure=is_https_request(request),
    )
    return redirect


@public_router.get("/api/auth/google/callback")
async def api_google_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> Response:
    """Validate OAuth state, exchange Google auth code, verify email, and set cookie."""
    settings = _get_settings(request)
    secure = is_https_request(request)

    def _oauth_error(status_code: int, detail: str) -> JSONResponse:
        resp = JSONResponse(status_code=status_code, content={"detail": detail})
        resp.delete_cookie(
            key=OAUTH_STATE_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=secure,
        )
        return resp

    if not settings.google_oauth_enabled:
        return _oauth_error(
            status.HTTP_404_NOT_FOUND,
            "Google OAuth2 não está habilitado.",
        )
    if error:
        return _oauth_error(
            status.HTTP_400_BAD_REQUEST,
            f"Erro no Google OAuth2: {error}",
        )

    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
    if (
        not state
        or not cookie_state
        or not hmac.compare_digest(cookie_state, state)
        or not verify_oauth_state(settings, state)
    ):
        return _oauth_error(
            status.HTTP_400_BAD_REQUEST,
            "Estado OAuth inválido ou expirado.",
        )

    if not code:
        return _oauth_error(
            status.HTTP_400_BAD_REQUEST,
            "Código de autorização OAuth ausente.",
        )

    redirect_uri = settings.google_redirect_uri or str(request.url_for("api_google_callback"))
    try:
        user_info = await exchange_code_for_userinfo(
            code=code,
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            redirect_uri=redirect_uri,
        )
    except GoogleOAuthError as exc:
        return _oauth_error(status.HTTP_502_BAD_GATEWAY, str(exc))

    email = str(user_info.get("email") or "").strip().lower()
    if not email or user_info.get("email_verified") is not True:
        return _oauth_error(
            status.HTTP_403_FORBIDDEN,
            "Conta Google sem e-mail verificado.",
        )

    if not settings.allowed_emails or email not in settings.allowed_emails:
        return _oauth_error(
            status.HTTP_403_FORBIDDEN,
            "E-mail não autorizado. Configure COLAB_ALLOWED_EMAILS com os e-mails permitidos.",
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
        secure=secure,
    )
    redirect.delete_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=secure,
    )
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
