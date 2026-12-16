from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import fcntl
import json
import os
from pathlib import Path
import pty
import struct
import subprocess
import termios

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from .colab_service import ColabManagerService
from .config import (
    PresetConfig,
    delete_preset,
    load_presets,
    load_presets_raw,
    save_presets_raw,
    upsert_preset,
)
from . import db

service = ColabManagerService()
STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    await service.start_background_monitor()
    yield
    await service.shutdown()


app = FastAPI(title="Colab Local AI Manager", version="0.2.0", lifespan=lifespan)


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


@app.get("/api/events")
async def api_events():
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
                except asyncio.TimeoutError:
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


@app.post("/api/presets/{preset_id}")
async def api_upsert_preset(preset_id: str, preset: PresetConfig):
    try:
        presets = upsert_preset(preset_id, preset)
        return {"ok": True, "count": len(presets)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/presets/{preset_id}")
async def api_delete_preset(preset_id: str):
    presets = delete_preset(preset_id)
    return {"ok": True, "count": len(presets)}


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


@app.websocket("/ws/terminal/{session_name}")
async def ws_terminal(websocket: WebSocket, session_name: str, force: bool = False):
    await websocket.accept()
    master_fd, slave_fd = pty.openpty()
    cmd = service.build_terminal_ssh_cmd(session_name, force=force)
    env = os.environ.copy()
    env["TERM"] = "xterm-256color"

    proc = subprocess.Popen(
        cmd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        preexec_fn=os.setsid,
        close_fds=True,
        env=env,
    )
    os.close(slave_fd)

    loop = asyncio.get_running_loop()
    out_queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    def on_pty_read() -> None:
        try:
            data = os.read(master_fd, 4096)
            if not data:
                loop.remove_reader(master_fd)
                out_queue.put_nowait(None)
            else:
                out_queue.put_nowait(data)
        except OSError:
            try:
                loop.remove_reader(master_fd)
            except Exception:
                pass
            out_queue.put_nowait(None)

    loop.add_reader(master_fd, on_pty_read)

    async def send_output() -> None:
        while True:
            chunk = await out_queue.get()
            if chunk is None:
                break
            await websocket.send_text(chunk.decode("utf-8", errors="replace"))

    sender_task = asyncio.create_task(send_output())

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                msg = {"type": "input", "data": raw}

            mtype = msg.get("type")
            if mtype == "resize":
                cols = max(20, int(msg.get("cols", 100)))
                rows = max(5, int(msg.get("rows", 30)))
                winsize = struct.pack("HHHH", rows, cols, 0, 0)
                fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
            elif mtype == "input":
                data = msg.get("data", "")
                if data:
                    os.write(master_fd, data.encode("utf-8"))
                    if session_name in service.sessions:
                        service.sessions[session_name].touch()
    except WebSocketDisconnect:
        pass
    finally:
        try:
            loop.remove_reader(master_fd)
        except Exception:
            pass
        sender_task.cancel()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        try:
            os.close(master_fd)
        except OSError:
            pass
