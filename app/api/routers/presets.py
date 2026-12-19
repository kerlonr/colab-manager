from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from app.api.schemas import PresetsYamlPayload, StartPresetPayload
from app.core.config import PresetConfig, PresetsStore
from app.domain.models import SessionStatus
from app.services.session_manager import (
    ColabManagerService,
    PortConflictError,
    PresetNotFoundError,
    SessionConflictError,
    SessionProvisionError,
    SessionTimeoutError,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_service(request: Request) -> ColabManagerService:
    return request.app.state.service


def _get_store(request: Request) -> PresetsStore:
    return request.app.state.presets_store


@router.get("/api/presets")
async def api_presets(request: Request) -> dict[str, Any]:
    """List all configured presets along with the raw YAML source."""
    store = _get_store(request)
    presets = await asyncio.to_thread(store.load)
    raw_yaml = await asyncio.to_thread(store.load_raw)
    repo = request.app.state.repo
    rate_estimates = await asyncio.to_thread(repo.average_rate_by_gpu)
    return {
        "presets": {k: v.model_dump() for k, v in presets.items()},
        "raw_yaml": raw_yaml,
        "rate_estimates": rate_estimates,
    }


@router.get("/api/presets/{preset_id}")
async def api_get_preset(request: Request, preset_id: str) -> dict[str, Any]:
    """Return a single preset configuration by ID or raise 404."""
    store = _get_store(request)
    presets = await asyncio.to_thread(store.load)
    preset = presets.get(preset_id)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"Preset '{preset_id}' não encontrado.")
    return preset.model_dump()


@router.put("/api/presets")
async def api_save_presets(request: Request, payload: PresetsYamlPayload) -> dict[str, Any]:
    """Validate and atomically overwrite ``presets.yaml``."""
    store = _get_store(request)
    try:
        presets = await asyncio.to_thread(store.save_raw, payload.content)
        return {"ok": True, "count": len(presets)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"YAML inválido: {exc}") from exc


@router.post("/api/presets/{preset_id}")
async def api_upsert_preset(
    request: Request,
    preset_id: str,
    preset: PresetConfig,
) -> dict[str, Any]:
    """Create or update a single preset entry."""
    store = _get_store(request)
    try:
        presets = await asyncio.to_thread(store.upsert, preset_id, preset)
        return {"ok": True, "count": len(presets)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/presets/{preset_id}")
async def api_delete_preset(request: Request, preset_id: str) -> dict[str, Any]:
    """Delete a preset entry by ID."""
    store = _get_store(request)
    presets = await asyncio.to_thread(store.delete, preset_id)
    return {"ok": True, "count": len(presets)}


@router.post("/api/presets/{preset_id}/start")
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

    actor = getattr(request.state, "auth_subject", "") or ""
    logger.info(
        "Start preset '%s' solicitado por '%s' (wait=%s, stop_on_error=%s).",
        preset_id,
        actor or "anonymous",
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
            actor=actor,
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
