from __future__ import annotations

import secrets

from fastapi import Header, HTTPException, Query, Request, WebSocket, status


def extract_api_key(
    *,
    authorization: str | None = None,
    x_api_key: str | None = None,
    query_api_key: str | None = None,
) -> str | None:
    """Extract an API key from Authorization Bearer, X-API-Key, or query param."""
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


def verify_api_key(expected_key: str, provided_key: str | None) -> bool:
    """Verify API key in constant time; returns True when auth is disabled."""
    if not expected_key:
        return True
    if not provided_key:
        return False
    return secrets.compare_digest(expected_key, provided_key)


async def require_http_auth(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    api_key: str | None = Query(default=None),
) -> None:
    """FastAPI dependency protecting HTTP endpoints when API key is configured."""
    expected = getattr(request.app.state.settings, "api_key", "")
    if not expected:
        return
    provided = extract_api_key(
        authorization=authorization,
        x_api_key=x_api_key,
        query_api_key=api_key,
    )
    if not verify_api_key(expected, provided):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key.",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def authenticate_websocket(
    websocket: WebSocket,
    api_key: str | None = None,
) -> bool:
    """Validate WebSocket connection; closes with 1008 on failure."""
    expected = getattr(websocket.app.state.settings, "api_key", "")
    if not expected:
        return True
    provided = extract_api_key(
        authorization=websocket.headers.get("authorization"),
        x_api_key=websocket.headers.get("x-api-key"),
        query_api_key=api_key or websocket.query_params.get("api_key"),
    )
    if not verify_api_key(expected, provided):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return False
    return True
