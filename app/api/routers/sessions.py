from __future__ import annotations

import asyncio
import csv
import io
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response

from app.api.schemas import IdleTimeoutPayload, KeepAlivePayload
from app.services.session_manager import (
    ColabManagerService,
    SessionNotFoundError,
    SessionStopError,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_service(request: Request) -> ColabManagerService:
    return request.app.state.service


@router.get("/api/sessions")
async def api_list_sessions(request: Request) -> list[dict[str, Any]]:
    """List all currently managed sessions."""
    service = _get_service(request)
    return [sess.to_dict() for sess in service.sessions.values()]


@router.get("/api/sessions/{session_name}")
async def api_get_session(request: Request, session_name: str) -> dict[str, Any]:
    """Return status and details for a single managed session."""
    service = _get_service(request)
    try:
        return service.get_session(session_name).to_dict()
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/sessions/{session_name}/health")
async def api_session_health(request: Request, session_name: str) -> dict[str, Any]:
    """Run an on-demand Ollama healthcheck without touching inactivity timers."""
    service = _get_service(request)
    try:
        res = await service.check_session_health(session_name)
        return res.to_dict()
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/sessions/{session_name}/stop")
async def api_stop_session(
    request: Request,
    session_name: str,
    if_exists: bool = Query(default=True),
) -> Any:
    """Stop a managed or remote Colab session and return 502 if termination is unconfirmed."""
    service = _get_service(request)
    actor = getattr(request.state, "auth_subject", "") or ""
    logger.info("Stop sessão '%s' solicitado por '%s'.", session_name, actor or "anonymous")
    try:
        return await service.stop_session(
            session_name,
            reason="manual",
            if_exists=if_exists,
            actor=actor,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionStopError as exc:
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"ok": False, "detail": str(exc), "session_name": session_name},
        )


@router.post("/api/sessions/{session_name}/keepalive")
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


@router.post("/api/sessions/{session_name}/idle-timeout")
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


@router.post("/api/sessions/{session_name}/touch")
async def api_touch(request: Request, session_name: str) -> dict[str, Any]:
    """Reset the inactivity timer for a managed session."""
    service = _get_service(request)
    try:
        return service.touch_session(session_name)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


HISTORY_CSV_FIELDS = (
    "id",
    "session_name",
    "preset_id",
    "gpu",
    "started_at",
    "ended_at",
    "duration_sec",
    "rate_per_hour",
    "estimated_units",
    "stop_reason",
    "status",
    "started_by",
    "stopped_by",
)


@router.get("/api/history")
async def api_history(
    request: Request,
    limit: int = Query(default=30, ge=1, le=500),
    preset_id: str | None = Query(default=None),
    gpu: str | None = Query(default=None),
    stop_reason: str | None = Query(default=None),
    actor: str | None = Query(default=None),
) -> dict[str, list[dict[str, Any]]]:
    """Return historical session records from SQLite."""
    service = _get_service(request)
    items = await asyncio.to_thread(
        service.repo.list_history,
        limit=limit,
        preset_id=preset_id,
        gpu=gpu,
        stop_reason=stop_reason,
        actor=actor,
    )
    return {"items": items}


@router.get("/api/history.csv")
async def api_history_csv(
    request: Request,
    limit: int = Query(default=500, ge=1, le=5000),
    preset_id: str | None = Query(default=None),
    gpu: str | None = Query(default=None),
    stop_reason: str | None = Query(default=None),
    actor: str | None = Query(default=None),
) -> Response:
    """Export filtered historical session records as a UTF-8 CSV download."""
    service = _get_service(request)
    items = await asyncio.to_thread(
        service.repo.list_history,
        limit=limit,
        preset_id=preset_id,
        gpu=gpu,
        stop_reason=stop_reason,
        actor=actor,
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=HISTORY_CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for item in items:
        row = {
            field: "" if item.get(field) is None else item[field] for field in HISTORY_CSV_FIELDS
        }
        writer.writerow(row)
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="colab-history.csv"'},
    )
