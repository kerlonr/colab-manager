from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .colab_service import ColabManagerService
from .config import load_presets, load_presets_raw, save_presets_raw
from . import db

service = ColabManagerService()
STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    await service.start_background_monitor()
    yield
    await service.shutdown()


app = FastAPI(title="Colab Local AI Manager", version="0.1.0", lifespan=lifespan)


class KeepAlivePayload(BaseModel):
    enabled: bool


class IdleTimeoutPayload(BaseModel):
    minutes: int


class PresetsYamlPayload(BaseModel):
    content: str


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/overview")
async def api_overview(refresh: bool = False):
    if refresh:
        return await service.refresh_colab_state()
    return service.get_overview()


@app.get("/api/presets")
async def api_presets():
    presets = load_presets()
    return {
        "presets": {k: v.model_dump() for k, v in presets.items()},
        "raw_yaml": load_presets_raw(),
    }


@app.put("/api/presets")
async def api_save_presets(payload: PresetsYamlPayload):
    try:
        presets = save_presets_raw(payload.content)
        return {"ok": True, "count": len(presets)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"YAML inválido: {exc}")


@app.post("/api/presets/{preset_id}/start")
async def api_start_preset(preset_id: str):
    try:
        return await service.start_preset(preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/sessions/{session_name}/stop")
async def api_stop_session(session_name: str):
    return await service.stop_session(session_name, reason="manual")


@app.post("/api/sessions/{session_name}/keepalive")
async def api_keepalive(session_name: str, payload: KeepAlivePayload):
    try:
        return service.set_keep_alive(session_name, payload.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/sessions/{session_name}/idle-timeout")
async def api_idle_timeout(session_name: str, payload: IdleTimeoutPayload):
    try:
        return service.set_idle_timeout(session_name, payload.minutes)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/sessions/{session_name}/touch")
async def api_touch(session_name: str):
    try:
        return service.touch_session(session_name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/history")
async def api_history(limit: int = 30):
    return {"items": db.list_history(limit=limit)}
