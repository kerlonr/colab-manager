from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any

from fastapi import Header, HTTPException, Query, Request, WebSocket, status

from app.core.config import Settings

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "colab_manager_session"
OAUTH_STATE_TTL_SEC = 600


def is_https_request(request: Request) -> bool:
    """Return True if the request arrived over HTTPS directly or via reverse proxy."""
    if str(request.scope.get("scheme", "")).lower() == "https":
        return True
    if request.url.scheme.lower() == "https":
        return True
    forwarded_proto = request.headers.get("x-forwarded-proto", "")
    return forwarded_proto.strip().lower().startswith("https")


class LoginRateLimiter:
    """In-memory sliding-window rate limiter for failed login attempts."""

    def __init__(self, max_attempts: int = 10, window_sec: float = 60.0) -> None:
        self.max_attempts = max_attempts
        self.window_sec = window_sec
        self._attempts: dict[str, list[float]] = {}

    def _prune_key(self, key: str, now: float) -> list[float]:
        cutoff = now - self.window_sec
        entries = self._attempts.get(key)
        if not entries:
            return []
        fresh = [ts for ts in entries if ts > cutoff]
        if fresh:
            self._attempts[key] = fresh
        else:
            self._attempts.pop(key, None)
        return fresh

    def _prune_all(self, now: float) -> None:
        cutoff = now - self.window_sec
        for existing_key in list(self._attempts):
            fresh = [ts for ts in self._attempts[existing_key] if ts > cutoff]
            if fresh:
                self._attempts[existing_key] = fresh
            else:
                self._attempts.pop(existing_key, None)

    def is_limited(self, key: str, *, now: float | None = None) -> bool:
        """Return True if ``key`` has reached or exceeded the failure limit."""
        ts = time.monotonic() if now is None else now
        return len(self._prune_key(key, ts)) >= self.max_attempts

    def check_and_record(self, key: str, *, now: float | None = None) -> bool:
        """Check allowance and record a failed attempt, pruning expired entries.

        Returns:
            True when the attempt is within the limit and recorded; False when rate limited.
        """
        ts = time.monotonic() if now is None else now
        self._prune_all(ts)
        entries = self._attempts.get(key, [])
        if len(entries) >= self.max_attempts:
            return False
        entries.append(ts)
        self._attempts[key] = entries
        return True

    def reset(self, key: str) -> None:
        """Clear recorded failed attempts for ``key``."""
        self._attempts.pop(key, None)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _sign_bytes(secret: bytes, message: bytes) -> str:
    digest = hmac.new(secret, message, hashlib.sha256).digest()
    return _b64url_encode(digest)


def _verify_signed_token(
    secret: bytes,
    token: str | None,
    *,
    prefix: bytes = b"",
) -> dict[str, Any] | None:
    if not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    payload_b64, sig_b64 = parts
    try:
        payload_b64_bytes = payload_b64.encode("ascii")
        provided_sig_bytes = sig_b64.encode("ascii")
    except UnicodeEncodeError:
        return None

    expected_sig_b64 = _sign_bytes(secret, prefix + payload_b64_bytes)
    if not hmac.compare_digest(expected_sig_b64.encode("ascii"), provided_sig_bytes):
        return None

    try:
        raw_payload = _b64url_decode(payload_b64)
        payload = json.loads(raw_payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None

    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        return None
    if exp <= time.time():
        return None
    return payload


def extract_api_key(
    *,
    authorization: str | None = None,
    x_api_key: str | None = None,
    query_api_key: str | None = None,
) -> str | None:
    """Extract an API key from Authorization Bearer, X-API-Key, or query param.

    Args:
        authorization: Optional HTTP Authorization header value.
        x_api_key: Optional X-API-Key header value.
        query_api_key: Optional query string fallback API key.

    Returns:
        Extracted non-empty token string or None.
    """
    if authorization:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1].strip()
            if token:
                return token
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if query_api_key and query_api_key.strip():
        return query_api_key.strip()
    return None


def resolve_api_key_client(settings: Settings, token: str | None) -> str | None:
    """Resolve an API key token to its configured client identifier.

    Args:
        settings: Runtime settings containing ``api_key`` and ``api_keys``.
        token: Candidate API key supplied by the caller.

    Returns:
        Client identifier (e.g. ``"default"``, ``"app1"``) if matched, else None.
    """
    if not token:
        return None
    matched: str | None = None
    api_keys = settings.api_keys
    for client_id, expected in api_keys.items():
        if expected and secrets.compare_digest(expected, token) and matched is None:
            matched = client_id

    legacy_key = settings.api_key
    if (
        legacy_key
        and "default" not in api_keys
        and secrets.compare_digest(legacy_key, token)
        and matched is None
    ):
        matched = "default"
    return matched


def verify_api_key(expected_or_settings: Settings | str, provided_key: str | None) -> bool:
    """Verify an API key in constant time against a key string or Settings.

    Args:
        expected_or_settings: Legacy expected key string or a Settings object.
        provided_key: Candidate API key supplied by the caller.

    Returns:
        True when authentication is disabled or the key is valid; False otherwise.
    """
    if isinstance(expected_or_settings, str):
        if not expected_or_settings:
            return True
        if not provided_key:
            return False
        return secrets.compare_digest(expected_or_settings, provided_key)

    if not _is_auth_enabled(expected_or_settings):
        return True
    return resolve_api_key_client(expected_or_settings, provided_key) is not None


def derive_session_secret(settings: Settings) -> bytes:
    """Return explicit session secret bytes or derive one deterministically via SHA-256.

    Args:
        settings: Runtime settings containing session or authentication secrets.

    Returns:
        Secret key bytes suitable for HMAC-SHA256 signing.
    """
    explicit = settings.session_secret
    if explicit:
        return explicit.encode("utf-8")

    logger.warning(
        "COLAB_SESSION_SECRET não definido; derivando chave HMAC de sessão a partir dos "
        "segredos configurados (defina COLAB_SESSION_SECRET explicitamente em produção)."
    )
    parts = [
        "colab-manager-session-v1",
        settings.api_key,
        *(f"{client_id}:{secret}" for client_id, secret in sorted(settings.api_keys.items())),
        settings.google_client_secret,
    ]
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).digest()


def create_session_token(settings: Settings, subject: str, auth_method: str) -> str:
    """Create an HMAC-SHA256 signed session cookie token.

    Args:
        settings: Runtime settings used for secret derivation and session TTL.
        subject: Authenticated client identifier or user email.
        auth_method: Authentication mechanism (e.g. ``"api_key"`` or ``"google"``).

    Returns:
        Signed ``<base64url-payload>.<base64url-hmac>`` token string.

    Raises:
        ValueError: If subject or auth_method is empty.
    """
    if not subject or not auth_method:
        raise ValueError("Session subject and auth_method must be non-empty.")
    payload = {
        "sub": subject,
        "method": auth_method,
        "exp": time.time() + settings.session_ttl_sec,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig_b64 = _sign_bytes(derive_session_secret(settings), payload_b64.encode("ascii"))
    return f"{payload_b64}.{sig_b64}"


def verify_session_token(settings: Settings, token: str | None) -> dict[str, Any] | None:
    """Verify an HMAC-SHA256 session cookie token and check expiration.

    Args:
        settings: Runtime settings used to derive the signing key.
        token: Raw cookie token value.

    Returns:
        Decoded payload dictionary containing ``sub``, ``method``, and ``exp`` if valid,
        or None when missing, malformed, tampered, or expired.
    """
    payload = _verify_signed_token(derive_session_secret(settings), token)
    if payload is None or "purpose" in payload:
        return None
    sub = payload.get("sub")
    method = payload.get("method")
    if not isinstance(sub, str) or not sub or not isinstance(method, str) or not method:
        return None
    if method == "google":
        allowed = {e.strip().lower() for e in settings.allowed_emails if e.strip()}
        if not allowed or sub.strip().lower() not in allowed:
            return None
    return payload


def create_oauth_state(settings: Settings) -> str:
    """Create a short-lived HMAC-signed state token for OAuth CSRF protection.

    Args:
        settings: Runtime settings used to derive the signing key.

    Returns:
        Signed OAuth state token string.
    """
    payload = {
        "nonce": secrets.token_urlsafe(16),
        "exp": time.time() + OAUTH_STATE_TTL_SEC,
        "purpose": "oauth_state",
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig_b64 = _sign_bytes(
        derive_session_secret(settings),
        b"oauth-state:" + payload_b64.encode("ascii"),
    )
    return f"{payload_b64}.{sig_b64}"


def verify_oauth_state(settings: Settings, state: str | None) -> bool:
    """Verify an OAuth CSRF state token's signature, purpose, and expiration.

    Args:
        settings: Runtime settings used to derive the signing key.
        state: Candidate state query parameter returned from the OAuth callback.

    Returns:
        True when valid and unexpired; False otherwise.
    """
    payload = _verify_signed_token(
        derive_session_secret(settings),
        state,
        prefix=b"oauth-state:",
    )
    if payload is None:
        return False
    nonce = payload.get("nonce")
    return payload.get("purpose") == "oauth_state" and isinstance(nonce, str) and bool(nonce)


def _is_auth_enabled(settings: Settings | None) -> bool:
    if settings is None:
        return False
    return bool(settings.auth_enabled)


def _authenticate_credentials(
    settings: Settings,
    *,
    session_cookie: str | None,
    authorization: str | None,
    x_api_key: str | None,
    query_api_key: str | None,
) -> tuple[str, str] | None:
    session_payload = verify_session_token(settings, session_cookie)
    if session_payload is not None:
        return (str(session_payload["sub"]), str(session_payload["method"]))

    provided = extract_api_key(
        authorization=authorization,
        x_api_key=x_api_key,
        query_api_key=query_api_key,
    )
    client_id = resolve_api_key_client(settings, provided)
    if client_id is not None:
        return (client_id, "api_key")
    return None


async def require_http_auth(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    api_key: str | None = Query(default=None),
) -> None:
    """FastAPI dependency protecting HTTP endpoints via session cookie or API key.

    Args:
        request: Incoming FastAPI request.
        authorization: Optional Authorization Bearer header.
        x_api_key: Optional X-API-Key header.
        api_key: Optional legacy ``?api_key=`` query parameter fallback.

    Raises:
        HTTPException: With HTTP 401 when authentication is enabled and credentials fail.
    """
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if not _is_auth_enabled(settings):
        request.state.auth_subject = None
        request.state.auth_method = None
        return

    assert settings is not None
    authenticated = _authenticate_credentials(
        settings,
        session_cookie=request.cookies.get(SESSION_COOKIE_NAME),
        authorization=authorization,
        x_api_key=x_api_key,
        query_api_key=api_key,
    )
    if authenticated is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing credentials.",
        )
    subject, auth_method = authenticated
    request.state.auth_subject = subject
    request.state.auth_method = auth_method


async def authenticate_websocket(
    websocket: WebSocket,
    api_key: str | None = None,
) -> bool:
    """Validate WebSocket connection via session cookie or API key; closes with 1008 on failure.

    Args:
        websocket: Incoming FastAPI WebSocket connection.
        api_key: Optional legacy query parameter passed by the route handler.

    Returns:
        True when authorized or authentication is disabled; False after closing with 1008.
    """
    settings: Settings | None = getattr(websocket.app.state, "settings", None)
    if not _is_auth_enabled(settings):
        websocket.state.auth_subject = None
        websocket.state.auth_method = None
        return True

    assert settings is not None
    authenticated = _authenticate_credentials(
        settings,
        session_cookie=websocket.cookies.get(SESSION_COOKIE_NAME),
        authorization=websocket.headers.get("authorization"),
        x_api_key=websocket.headers.get("x-api-key"),
        query_api_key=api_key or websocket.query_params.get("api_key"),
    )
    if authenticated is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return False
    subject, auth_method = authenticated
    websocket.state.auth_subject = subject
    websocket.state.auth_method = auth_method
    return True
