from __future__ import annotations

import httpx

from app.api.routers import api_router, public_router
from app.api.routers.auth import OAUTH_STATE_COOKIE_NAME
from app.infra.google_oauth import GOOGLE_AUTH_URL, GOOGLE_TOKEN_URL, GOOGLE_USERINFO_URL

__all__ = [
    "GOOGLE_AUTH_URL",
    "GOOGLE_TOKEN_URL",
    "GOOGLE_USERINFO_URL",
    "OAUTH_STATE_COOKIE_NAME",
    "api_router",
    "httpx",
    "public_router",
]
