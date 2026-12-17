from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.core.config import PresetsStore, Settings
from app.infra.health import HttpOllamaHealthChecker
from app.infra.proxy import allocate_ephemeral_port
from app.infra.sqlite_repo import SQLiteRepository
from app.main import create_app
from tests.fakes import FakeColabClient, FakeCommandRunner


async def _mock_tags(_request):
    return JSONResponse({"models": [{"name": "qwen3:14b"}]})


async def _mock_chat(request):
    body = await request.json()
    return JSONResponse(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": body.get("model", "qwen3:14b"),
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"summary": "BATCH OK"}),
                    },
                    "finish_reason": "stop",
                }
            ],
        }
    )


@pytest.mark.asyncio
async def test_batch_flow_e2e(
    tmp_settings: Settings,
    presets_store: PresetsStore,
    fake_runner: FakeCommandRunner,
    sqlite_repo: SQLiteRepository,
) -> None:
    """Verify full E2E flow: start -> healthcheck -> OpenAI proxy inference -> stop -> history."""
    mock_ollama = Starlette(
        routes=[
            Route("/api/tags", _mock_tags, methods=["GET"]),
            Route("/v1/chat/completions", _mock_chat, methods=["POST"]),
        ]
    )
    ollama_port = allocate_ephemeral_port("127.0.0.1")
    uv_config = uvicorn.Config(
        mock_ollama,
        host="127.0.0.1",
        port=ollama_port,
        log_level="warning",
    )
    uv_server = uvicorn.Server(uv_config)

    server_task = asyncio.create_task(uv_server.serve())
    while not uv_server.started:
        await asyncio.sleep(0.01)

    try:
        proxy_port = allocate_ephemeral_port("127.0.0.1")
        presets = presets_store.load()
        batch_cfg = presets["ollama-l4-batch"].model_copy(update={"local_port": proxy_port})
        presets_store.upsert("ollama-l4-batch", batch_cfg)

        fake_client = FakeColabClient(backend_port=ollama_port)
        real_health = HttpOllamaHealthChecker(host="127.0.0.1")
        app = create_app(
            settings=tmp_settings,
            presets_store=presets_store,
            colab_client=fake_client,
            runner=fake_runner,
            health_checker=real_health,
            repo=sqlite_repo,
            start_monitor=False,
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as api_client:
                start_res = await api_client.post(
                    "/api/presets/ollama-l4-batch/start",
                    json={"wait": True, "timeout_sec": 15},
                )
                assert start_res.status_code == 200
                sess_data = start_res.json()
                assert sess_data["status"] == "running"
                assert sess_data["stage"] == "ready"
                assert sess_data["ollama_ready"] is True
                assert sess_data["reused"] is False
                assert sess_data["openai_base_url"] == f"http://127.0.0.1:{proxy_port}/v1"
                t0 = sess_data["last_activity_at"]

                # Health check does not touch last_activity_at
                h_res = await api_client.get("/api/sessions/batch-l4/health")
                assert h_res.status_code == 200
                assert h_res.json()["ok"] is True
                s_after_health = (await api_client.get("/api/sessions/batch-l4")).json()
                assert s_after_health["last_activity_at"] == t0

                # Real OpenAI-compatible inference through ActivityTcpProxy -> tunnel -> mock Ollama
                await asyncio.sleep(0.02)
                async with httpx.AsyncClient(timeout=5.0, trust_env=False) as llm_client:
                    chat_res = await llm_client.post(
                        f"{sess_data['openai_base_url']}/chat/completions",
                        json={
                            "model": "qwen3:14b",
                            "messages": [{"role": "user", "content": "Resuma os dados"}],
                        },
                    )
                    assert chat_res.status_code == 200
                    chat_json = chat_res.json()
                    assert (
                        chat_json["choices"][0]["message"]["content"] == '{"summary": "BATCH OK"}'
                    )

                s_after_infer = (await api_client.get("/api/sessions/batch-l4")).json()
                assert s_after_infer["last_activity_at"] > t0

                # Stop session idempotently and check history
                stop1 = await api_client.post("/api/sessions/batch-l4/stop")
                assert stop1.status_code == 200
                assert stop1.json()["already_stopped"] is False

                stop2 = await api_client.post("/api/sessions/batch-l4/stop")
                assert stop2.status_code == 200
                assert stop2.json()["already_stopped"] is True

                hist = (await api_client.get("/api/history?limit=10")).json()["items"]
                assert len(hist) == 1
                assert hist[0]["session_name"] == "batch-l4"
                assert hist[0]["status"] == "stopped"
    finally:
        uv_server.should_exit = True
        await server_task
