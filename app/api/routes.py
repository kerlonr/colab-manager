from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import ValidationError

from app import __version__
from app.api.schemas import (
    HealthResponse,
    IdleTimeoutPayload,
    KeepAlivePayload,
    PresetsYamlPayload,
    StartPresetPayload,
)
from app.core.auth import require_http_auth
from app.core.config import PresetConfig, PresetsStore, Settings
from app.domain.models import SessionStatus
from app.services.session_manager import (
    ColabManagerService,
    PortConflictError,
    PresetNotFoundError,
    SessionConflictError,
    SessionNotFoundError,
    SessionProvisionError,
    SessionTimeoutError,
)

public_router = APIRouter()
api_router = APIRouter(dependencies=[Depends(require_http_auth)])


def _get_service(request: Request) -> ColabManagerService:
    return request.app.state.service


def _get_store(request: Request) -> PresetsStore:
    return request.app.state.presets_store


def _get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def _parse_optional_start_payload(
    request: Request,
) -> StartPresetPayload | None:
    raw = await request.body()
    if not raw or not raw.strip():
        return None
    try:
        return StartPresetPayload.model_validate_json(raw)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(),
        ) from exc


@public_router.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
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
    return HealthResponse(status="ok", version=__version__)


@api_router.get("/api/overview")
async def api_overview(request: Request, refresh: bool = False):
    service = _get_service(request)
    if refresh:
        return await service.refresh_colab_state()
    return service.get_overview()


@api_router.get("/api/events")
async def api_events(request: Request):
    service = _get_service(request)
    q = service.subscribe()

    async def event_stream():
        try:
            payload = json.dumps(service.get_overview())
            yield f"data: {payload}\n\n"
            while True:
                try:
                    await asyncio.wait_for(q.get(), timeout=20.0)
                    payload = json.dumps(service.get_overview())
                    yield f"data: {payload}\n\n"
                except TimeoutError:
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
async def api_presets(request: Request):
    store = _get_store(request)
    presets = store.load()
    return {
        "presets": {k: v.model_dump() for k, v in presets.items()},
        "raw_yaml": store.load_raw(),
    }


@api_router.put("/api/presets")
async def api_save_presets(request: Request, payload: PresetsYamlPayload):
    store = _get_store(request)
    try:
        presets = store.save_raw(payload.content)
        return {"ok": True, "count": len(presets)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"YAML inválido: {exc}") from exc


@api_router.post("/api/presets/{preset_id}")
async def api_upsert_preset(request: Request, preset_id: str, preset: PresetConfig):
    store = _get_store(request)
    try:
        presets = store.upsert(preset_id, preset)
        return {"ok": True, "count": len(presets)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@api_router.delete("/api/presets/{preset_id}")
async def api_delete_preset(request: Request, preset_id: str):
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
):
    service = _get_service(request)
    body = await _parse_optional_start_payload(request)

    eff_wait = body.wait if (body and body.wait is not None) else wait
    eff_timeout = body.timeout_sec if (body and body.timeout_sec is not None) else timeout_sec
    eff_reuse = (
        body.reuse_if_running if (body and body.reuse_if_running is not None) else reuse_if_running
    )
    eff_adopt = (
        body.adopt_existing if (body and body.adopt_existing is not None) else adopt_existing
    )
    eff_idle = (
        body.idle_timeout_min if (body and body.idle_timeout_min is not None) else idle_timeout_min
    )

    try:
        result = await service.start_preset(
            preset_id,
            wait=eff_wait,
            timeout_sec=eff_timeout,
            reuse_if_running=eff_reuse,
            adopt_existing=eff_adopt,
            idle_timeout_min=eff_idle,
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
    return JSONResponse(status_code=code, content=result.session.to_dict())


@api_router.get("/api/sessions/{session_name}")
async def api_get_session(request: Request, session_name: str):
    service = _get_service(request)
    try:
        return service.get_session(session_name).to_dict()
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.get("/api/sessions/{session_name}/health")
async def api_session_health(request: Request, session_name: str):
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
):
    service = _get_service(request)
    try:
        return await service.stop_session(session_name, reason="manual", if_exists=if_exists)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.post("/api/sessions/{session_name}/keepalive")
async def api_keepalive(request: Request, session_name: str, payload: KeepAlivePayload):
    service = _get_service(request)
    try:
        return service.set_keep_alive(session_name, payload.enabled)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.post("/api/sessions/{session_name}/idle-timeout")
async def api_idle_timeout(request: Request, session_name: str, payload: IdleTimeoutPayload):
    service = _get_service(request)
    try:
        return service.set_idle_timeout(session_name, payload.minutes)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.post("/api/sessions/{session_name}/touch")
async def api_touch(request: Request, session_name: str):
    service = _get_service(request)
    try:
        return service.touch_session(session_name)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@api_router.get("/api/history")
async def api_history(request: Request, limit: int = Query(default=30, ge=1, le=500)):
    service = _get_service(request)
    return {"items": service.repo.list_history(limit=limit)}
