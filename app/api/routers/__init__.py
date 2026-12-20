from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api.routers import auth, events, presets, public, session_tools, sessions
from app.core.auth import require_http_auth

public_router = APIRouter()
public_router.include_router(public.router)
public_router.include_router(auth.public_router)

api_router = APIRouter(dependencies=[Depends(require_http_auth)])
api_router.include_router(auth.api_router)
api_router.include_router(events.router)
api_router.include_router(presets.router)
api_router.include_router(sessions.router)
api_router.include_router(session_tools.router)

__all__ = ["api_router", "public_router"]
