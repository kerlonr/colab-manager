"""Per-session tools used by the detail view: quick model test and file transfer."""

from __future__ import annotations

import logging
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.domain.models import ManagedSession, SessionStatus
from app.infra.colab_client import ColabCliError
from app.services.session_manager import ColabManagerService, SessionNotFoundError

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_PROMPT_CHARS = 4000
MAX_REPLY_TOKENS = 512
CHAT_TIMEOUT_SEC = 120.0
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ChatTestPayload(BaseModel):
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    max_tokens: int = Field(default=256, ge=1, le=MAX_REPLY_TOKENS)


def _service(request: Request) -> ColabManagerService:
    svc: ColabManagerService = request.app.state.service
    return svc


def _running_session(request: Request, name: str) -> ManagedSession:
    try:
        sess = _service(request).get_session(name)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if sess.status != SessionStatus.RUNNING:
        raise HTTPException(status_code=409, detail="A sessão ainda não está em execução.")
    return sess


def _transfer_dir(request: Request) -> Path:
    d: Path = _service(request).settings.data_dir / "transfers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_filename(name: str) -> str:
    base = _SAFE_NAME_RE.sub("_", Path(name).name).strip("._")
    return base or "arquivo"


@router.post("/api/sessions/{session_name}/chat-test")
async def api_chat_test(
    request: Request, session_name: str, payload: ChatTestPayload
) -> dict[str, Any]:
    """Send one prompt to the session's model through the local tunnel."""
    sess = _running_session(request, session_name)
    if sess.internal_tunnel_port <= 0 or not sess.tunnel_alive:
        raise HTTPException(status_code=409, detail="Esta sessão não tem um modelo acessível.")
    body = {
        "model": sess.ollama_model or "default",
        "messages": [{"role": "user", "content": payload.prompt}],
        "max_tokens": payload.max_tokens,
        "stream": False,
    }
    url = f"http://127.0.0.1:{sess.internal_tunnel_port}/v1/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=CHAT_TIMEOUT_SEC) as client:
            resp = await client.post(url, json=body)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Modelo não respondeu: {exc}") from exc
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=502, detail=f"Modelo respondeu {resp.status_code}: {resp.text[:200]}"
        )
    try:
        data = resp.json()
        reply = str(data["choices"][0]["message"]["content"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(status_code=502, detail="Resposta inesperada do modelo.") from exc
    return {"reply": reply, "model": sess.ollama_model, "usage": data.get("usage") or {}}


@router.get("/api/sessions/{session_name}/files")
async def api_list_files(
    request: Request, session_name: str, path: str = Query(default="/content", max_length=500)
) -> dict[str, Any]:
    sess = _running_session(request, session_name)
    try:
        items = await _service(request).colab_client.list_files(sess.session_name, path)
    except ColabCliError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"path": path, "items": items}


@router.post("/api/sessions/{session_name}/files")
async def api_upload_file(
    request: Request,
    session_name: str,
    filename: str = Query(min_length=1, max_length=255),
    dest_dir: str = Query(default="/content", max_length=500),
) -> dict[str, Any]:
    """Upload the raw request body to ``dest_dir/filename`` inside the session."""
    sess = _running_session(request, session_name)
    safe = _safe_filename(filename)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Arquivo acima do limite de 512 MB.")
    tmp_dir = _transfer_dir(request)
    tmp_path = tmp_dir / f"up-{uuid.uuid4().hex}-{safe}"
    size = 0
    try:
        with tmp_path.open("wb") as fh:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413, detail="Arquivo acima do limite de 512 MB."
                    )
                fh.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="Arquivo vazio.")
        remote = f"{dest_dir.rstrip('/')}/{safe}"
        rc, out, err = await _service(request).colab_client.upload_file(
            sess.session_name, str(tmp_path), remote
        )
        if rc != 0:
            raise HTTPException(
                status_code=502, detail=(err or out).strip() or "Falha ao enviar o arquivo."
            )
        logger.info("Upload de %d bytes para '%s:%s'.", size, session_name, remote)
        return {"ok": True, "remote_path": remote, "size": size}
    finally:
        tmp_path.unlink(missing_ok=True)


@router.get("/api/sessions/{session_name}/files/download")
async def api_download_file(
    request: Request, session_name: str, path: str = Query(min_length=1, max_length=500)
) -> FileResponse:
    sess = _running_session(request, session_name)
    name = _safe_filename(Path(path).name)
    local = Path(tempfile.mkdtemp(dir=_transfer_dir(request))) / name
    rc, out, err = await _service(request).colab_client.download_file(
        sess.session_name, path, str(local)
    )
    if rc != 0 or not local.exists():
        local.unlink(missing_ok=True)
        local.parent.rmdir()
        raise HTTPException(
            status_code=502, detail=(err or out).strip() or "Falha ao baixar o arquivo."
        )

    def _cleanup() -> None:
        local.unlink(missing_ok=True)
        local.parent.rmdir()

    return FileResponse(local, filename=name, background=BackgroundTask(_cleanup))
