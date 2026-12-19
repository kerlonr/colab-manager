from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app import __version__
from app.api.schemas import HealthResponse
from app.core.config import Settings

router = APIRouter()


def _get_settings(request: Request) -> Settings:
    return request.app.state.settings


@router.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    """Serve the single-page web dashboard."""
    settings = _get_settings(request)
    index_path = settings.static_dir / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    html = (await asyncio.to_thread(index_path.read_text, encoding="utf-8")).replace(
        "__APP_VERSION__",
        __version__,
    )
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/healthz", response_model=HealthResponse)
@router.get("/api/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Return service health and version without authentication."""
    return HealthResponse(status="ok", version=__version__)
