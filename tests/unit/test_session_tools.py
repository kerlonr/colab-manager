from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.domain.models import ManagedSession, SessionStatus
from app.main import create_app


class _Proc:
    returncode: int | None = None

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        return 0


class _Stub(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        out = json.dumps(
            {
                "choices": [{"message": {"content": "eco: " + body["messages"][0]["content"]}}],
                "usage": {"total_tokens": 3},
            }
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args: Any) -> None:
        return


@pytest.fixture
def stub_port() -> Any:
    srv = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture
def client_and_service(
    tmp_settings, fake_colab_client, fake_runner, fake_health_checker, sqlite_repo, stub_port
) -> Any:
    app = create_app(
        settings=tmp_settings,
        colab_client=fake_colab_client,
        runner=fake_runner,
        health_checker=fake_health_checker,
        repo=sqlite_repo,
        start_monitor=False,
    )
    with TestClient(app) as client:
        svc = app.state.service
        svc.sessions["s1"] = ManagedSession(
            session_name="s1",
            preset_id="p",
            preset_name="P",
            gpu="T4",
            status=SessionStatus.RUNNING,
            internal_tunnel_port=stub_port,
            ollama_model="m",
            tunnel_proc=_Proc(),
        )
        svc.sessions["starting"] = ManagedSession(
            session_name="starting", preset_id="p", preset_name="P", gpu="T4"
        )
        yield client, svc


def test_chat_test_returns_model_reply(client_and_service: Any) -> None:
    client, _ = client_and_service
    res = client.post("/api/sessions/s1/chat-test", json={"prompt": "oi"})
    assert res.status_code == 200
    assert res.json()["reply"] == "eco: oi"


def test_chat_test_rejects_empty_prompt_and_unknown_or_starting(client_and_service: Any) -> None:
    client, _ = client_and_service
    assert client.post("/api/sessions/s1/chat-test", json={"prompt": ""}).status_code == 422
    assert client.post("/api/sessions/nope/chat-test", json={"prompt": "x"}).status_code == 404
    assert client.post("/api/sessions/starting/chat-test", json={"prompt": "x"}).status_code == 409


def test_chat_test_without_tunnel_is_conflict(client_and_service: Any) -> None:
    client, svc = client_and_service
    svc.sessions["s1"].tunnel_proc = None
    assert client.post("/api/sessions/s1/chat-test", json={"prompt": "x"}).status_code == 409


def test_upload_list_download_roundtrip(client_and_service: Any) -> None:
    client, _ = client_and_service
    up = client.post(
        "/api/sessions/s1/files",
        params={"filename": "../../dados set.csv", "dest_dir": "/content"},
        content=b"a,b\n1,2\n",
    )
    assert up.status_code == 200
    assert up.json()["remote_path"] == "/content/dados_set.csv"

    items = client.get("/api/sessions/s1/files", params={"path": "/content"}).json()["items"]
    assert [i["name"] for i in items] == ["dados_set.csv"]

    down = client.get("/api/sessions/s1/files/download", params={"path": "/content/dados_set.csv"})
    assert down.status_code == 200
    assert down.content == b"a,b\n1,2\n"
    assert "dados_set.csv" in down.headers["content-disposition"]


def test_upload_empty_and_download_missing(client_and_service: Any) -> None:
    client, _ = client_and_service
    assert (
        client.post("/api/sessions/s1/files", params={"filename": "x"}, content=b"").status_code
        == 400
    )
    assert (
        client.get("/api/sessions/s1/files/download", params={"path": "/content/nao"}).status_code
        == 502
    )
    assert client.get("/api/sessions/starting/files").status_code == 409


async def test_cli_client_reads_py_files_directly(tmp_path) -> None:
    import base64

    from app.infra.colab_client import CliColabClient

    payload = b"print('oi')\n"
    calls: list[list[str]] = []

    class Runner:
        async def run(self, cmd, *, stdin_text=None, timeout=0.0):  # type: ignore[no-untyped-def]
            calls.append(cmd)
            return 0, "CM_B64:" + base64.b64encode(payload).decode() + "\n", ""

    client = CliColabClient(Runner())  # type: ignore[arg-type]
    dest = tmp_path / "a.py"
    rc, _, _ = await client.download_file("s", "/content/a.py", str(dest))
    assert rc == 0 and dest.read_bytes() == payload
    assert "download" not in calls[0]
