from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.services.session_manager import ColabManagerService

router = APIRouter()


def _get_service(request: Request) -> ColabManagerService:
    return request.app.state.service


@router.get("/api/overview")
async def api_overview(request: Request, refresh: bool = False) -> dict[str, Any]:
    """Return current usage, Colab auth status, active sessions, and unit totals."""
    service = _get_service(request)
    if refresh:
        return await service.refresh_colab_state()
    return service.get_overview()


@router.get("/api/events")
async def api_events(request: Request) -> StreamingResponse:
    """Stream real-time Server-Sent Events for dashboard overview updates."""
    service = _get_service(request)
    q = service.subscribe()

    async def event_stream():
        try:
            if service.is_shutting_down:
                return
            payload = json.dumps(service.get_overview())
            yield f"data: {payload}\n\n"
            while not service.is_shutting_down:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=20.0)
                    if item is None or service.is_shutting_down:
                        break
                    payload = json.dumps(service.get_overview())
                    yield f"data: {payload}\n\n"
                except TimeoutError:
                    if service.is_shutting_down:
                        break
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
