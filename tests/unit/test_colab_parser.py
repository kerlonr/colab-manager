from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import WebSocketDisconnect

import app.infra.colab_client as colab_client_mod
import app.infra.runner as runner_mod
from app.domain.models import UsageSnapshot
from app.infra.colab_client import (
    CliColabClient,
    ColabCliError,
    build_bootstrap_script,
    parse_colab_status,
    parse_colab_usage,
)
from app.infra.runner import SubprocessCommandRunner, SubprocessPtyProcess, _is_progress_line
from app.services.terminal import PtyTerminalBridge
from tests.fakes import FakeCommandRunner, FakePtyProcess


def test_parse_colab_usage() -> None:
    raw = "\x1b[32mCurrent balance: 92.45\x1b[0m\nUsage rate: 2.73/hr\nActive assignments: 2\n"
    snap = parse_colab_usage(raw)
    assert snap.balance == 92.45
    assert snap.usage_rate == 2.73
    assert snap.active_assignments == 2
    assert snap.error is None


def test_parse_colab_status() -> None:
    raw = (
        "Active runtimes:\n"
        "\x1b[36m[worker]\x1b[0m abc-123 | Hardware: L4 | "
        "Shape: standard | Variant: GPU | Status: RUNNING\n"
        "[sandbox] def-456 | Hardware: CPU | Shape: standard | Variant: CPU | Status: RUNNING\n"
        "Some unrelated footer line\n"
    )
    sessions = parse_colab_status(raw)
    assert len(sessions) == 2
    assert sessions[0].session_name == "worker"
    assert sessions[0].runtime_id == "abc-123"
    assert sessions[0].hardware == "L4"
    assert sessions[0].status == "RUNNING"
    assert sessions[1].session_name == "sandbox"


def test_build_bootstrap_script_quotes_model() -> None:
    script = build_bootstrap_script(
        ollama_model="qwen3:14b",
        ollama_context_length=32768,
        custom_script="echo done",
    )
    assert "ollama pull qwen3:14b" in script
    assert "OLLAMA_CONTEXT_LENGTH=32768" in script
    assert "echo done" in script
    assert build_bootstrap_script() == ""


@pytest.mark.asyncio
async def test_cli_colab_client_tunnel_and_terminal_cmds(tmp_path: Path) -> None:
    runner = FakeCommandRunner()
    client = CliColabClient(runner, colab_bin="/usr/local/bin/colab", control_socket_dir=tmp_path)

    await client.open_tunnel("worker", local_port=21434, remote_port=11434)
    assert len(runner.background_calls) == 1
    cmd = runner.background_calls[0]
    assert "-F" in cmd and "/dev/null" in cmd
    assert "-M" in cmd
    assert "-S" in cmd
    assert "ControlPersist=no" in cmd
    assert "ExitOnForwardFailure=yes" in cmd
    assert "127.0.0.1:21434:localhost:11434" in cmd

    # Without socket file -> falls back to ProxyCommand
    term_no_sock = client.build_terminal_cmd("worker", force=False)
    assert any("ProxyCommand=" in part for part in term_no_sock)

    # With socket file -> reuses ControlMaster unless force=True
    sock_path = Path(client._ssh_control_path("worker"))
    sock_path.write_text("", encoding="utf-8")
    term_with_sock = client.build_terminal_cmd("worker", force=False)
    assert "-S" in term_with_sock
    assert str(sock_path) in term_with_sock

    term_forced = client.build_terminal_cmd("worker", force=True)
    assert any("--force" in part for part in term_forced)


def test_build_bootstrap_script_remote_port() -> None:
    default_script = build_bootstrap_script(ollama_model="qwen3:14b")
    assert "OLLAMA_HOST" not in default_script
    assert "http://127.0.0.1:11434/api/tags" in default_script

    custom_script = build_bootstrap_script(ollama_model="qwen3:14b", remote_port=11435)
    assert "export OLLAMA_HOST=127.0.0.1:11435" in custom_script
    assert "http://127.0.0.1:11435/api/tags" in custom_script
    assert "http://127.0.0.1:11435/v1/chat/completions" in custom_script


@pytest.mark.asyncio
async def test_cli_colab_client_list_sessions_raises_on_error(tmp_path: Path) -> None:
    class FailingRunner(FakeCommandRunner):
        async def run(
            self,
            args: Sequence[str],
            *,
            stdin_text: str | None = None,
            timeout: float = 120.0,
        ) -> tuple[int, str, str]:
            await super().run(args, stdin_text=stdin_text, timeout=timeout)
            return 1, "", "OAuth token expired"

    client = CliColabClient(FailingRunner(), colab_bin="colab", control_socket_dir=tmp_path)
    with pytest.raises(ColabCliError, match="OAuth token expired"):
        await client.list_sessions()


@pytest.mark.asyncio
async def test_cli_colab_client_auth_mode_and_logout(tmp_path: Path) -> None:
    runner = FakeCommandRunner()
    default_client = CliColabClient(runner, colab_bin="colab", control_socket_dir=tmp_path)
    rc, _ = await default_client.logout()
    assert rc == 0
    assert runner.run_calls[-1]["args"] == ["colab", "logout"]

    adc_client = CliColabClient(
        runner,
        colab_bin="colab",
        control_socket_dir=tmp_path,
        auth_mode="adc",
    )
    await adc_client.get_usage()
    assert runner.run_calls[-1]["args"] == ["colab", "--auth", "adc", "usage"]
    await adc_client.logout()
    assert runner.run_calls[-1]["args"] == ["colab", "--auth", "adc", "logout"]
    term_cmd = adc_client.build_terminal_cmd("worker")
    assert any("--auth adc" in part for part in term_cmd)


def test_classify_auth_status(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = CliColabClient(FakeCommandRunner(), colab_bin="colab", control_socket_dir=tmp_path)

    monkeypatch.setattr(colab_client_mod, "find_ssh_identity", lambda: "/home/u/.ssh/id_ed25519")
    ok_res = client.classify_auth_status(UsageSnapshot(balance=50.0, error=None))
    assert ok_res["status"] == "ok"
    assert ok_res["ssh_key_found"] is True
    assert ok_res["auth_mode"] == "oauth2"

    exp_res = client.classify_auth_status(UsageSnapshot(error="invalid_grant: token expired"))
    assert exp_res["status"] == "expired"

    miss_res = client.classify_auth_status(
        UsageSnapshot(error="Not authenticated. Run colab login")
    )
    assert miss_res["status"] == "missing"

    err_res = client.classify_auth_status(UsageSnapshot(error="Temporary DNS failure"))
    assert err_res["status"] == "error"

    monkeypatch.setattr(colab_client_mod, "find_ssh_identity", lambda: None)
    ssh_res = client.classify_auth_status(UsageSnapshot(balance=10.0, error=None))
    assert ssh_res["status"] == "ssh_missing"
    assert ssh_res["ssh_key_found"] is False


@pytest.mark.asyncio
async def test_subprocess_runner_cancellation_cleans_up_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = SubprocessCommandRunner()
    orig_exec = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def tracked_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await orig_exec(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_exec)

    task_run = asyncio.create_task(
        runner.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=30.0)
    )
    await asyncio.sleep(0.08)
    task_run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_run
    assert len(spawned) == 1
    assert spawned[0].returncode is not None

    task_stream = asyncio.create_task(
        runner.run_stream(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            on_line=lambda _l: None,
            timeout=30.0,
        )
    )
    await asyncio.sleep(0.08)
    task_stream.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_stream
    assert len(spawned) == 2
    assert spawned[1].returncode is not None


@pytest.mark.asyncio
async def test_pty_error_resilience_and_terminal_bridge_resize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = SubprocessCommandRunner()
    pty_proc = runner.spawn_pty([sys.executable, "-c", "import time; time.sleep(0.2)"])
    assert isinstance(pty_proc, SubprocessPtyProcess)
    try:

        def raise_blocking(*_args: Any, **_kwargs: Any) -> int:
            raise BlockingIOError("would block")

        def raise_oserror(*_args: Any, **_kwargs: Any) -> int:
            raise OSError("ioctl failed")

        monkeypatch.setattr("app.infra.runner.os.write", raise_blocking)
        monkeypatch.setattr("app.infra.runner.fcntl.ioctl", raise_oserror)
        await pty_proc.write(b"hello")
        pty_proc.resize(80, 24)
    finally:
        await asyncio.to_thread(pty_proc.close)

    # Terminal bridge validates resize bounds and ignores bad inputs
    class FakeWebSocket:
        def __init__(self, messages: list[str]) -> None:
            self._messages = list(messages)
            self.sent: list[str] = []

        async def receive_text(self) -> str:
            if self._messages:
                return self._messages.pop(0)
            raise WebSocketDisconnect()

        async def send_text(self, data: str) -> None:
            self.sent.append(data)

    fake_pty = FakePtyProcess()
    ws = FakeWebSocket(
        [
            json.dumps({"type": "resize", "cols": "bad", "rows": 30}),
            json.dumps({"type": "resize", "cols": None, "rows": 30}),
            json.dumps({"type": "resize", "cols": 5, "rows": 999}),
            json.dumps({"type": "input", "data": "ls\n"}),
        ]
    )
    bridge = PtyTerminalBridge()
    await bridge.run(ws, fake_pty)  # type: ignore[arg-type]
    assert fake_pty.resizes == [(10, 500)]
    assert fake_pty.written == [b"ls\n"]
    assert fake_pty.closed is True


@pytest.mark.asyncio
async def test_subprocess_runner_run_stream_caps_buffer_at_64kb() -> None:
    runner = SubprocessCommandRunner()

    no_newline_lines: list[str] = []
    rc, tail = await runner.run_stream(
        [sys.executable, "-c", "import sys; sys.stdout.write('A' * 150000)"],
        on_line=no_newline_lines.append,
        timeout=10.0,
    )
    assert rc == 0
    assert len(no_newline_lines) == 1
    assert len(no_newline_lines[0]) == 65536
    assert len(tail) == 65536

    with_trailing_lines: list[str] = []
    rc2, _ = await runner.run_stream(
        [sys.executable, "-c", "import sys; sys.stdout.write('B' * 150000 + '\\nafter\\n')"],
        on_line=with_trailing_lines.append,
        timeout=10.0,
    )
    assert rc2 == 0
    assert with_trailing_lines == ["B" * 65536, "after"]


@pytest.mark.asyncio
async def test_pty_process_queue_is_bounded_and_drops_oldest() -> None:
    runner = SubprocessCommandRunner()
    pty_proc = runner.spawn_pty([sys.executable, "-c", "import time; time.sleep(0.2)"])
    assert isinstance(pty_proc, SubprocessPtyProcess)
    try:
        assert pty_proc._queue.maxsize == 256
        for i in range(260):
            pty_proc._enqueue(str(i).encode("ascii"))
        assert pty_proc._queue.qsize() == 256
        first = pty_proc._queue.get_nowait()
        assert first == b"4"
    finally:
        await asyncio.to_thread(pty_proc.close)


@pytest.mark.asyncio
async def test_subprocess_runner_timeout_returns_124() -> None:
    runner = SubprocessCommandRunner()

    rc_run, out_run, err_run = await runner.run(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        timeout=0.05,
    )
    assert rc_run == 124
    assert out_run == ""
    assert "Timeout after 0.05s" in err_run

    stream_lines: list[str] = []
    rc_stream, tail_stream = await runner.run_stream(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        on_line=stream_lines.append,
        timeout=0.05,
    )
    assert rc_stream == 124
    assert "Timeout after 0.05s" in tail_stream


@pytest.mark.asyncio
async def test_subprocess_runner_progress_line_throttling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _is_progress_line("pulling manifest 45%") is True
    assert _is_progress_line("### downloading weights") is True
    assert _is_progress_line("downloading 45%") is False

    ticks = iter([100.0, 100.5, 101.0, 102.5])
    monkeypatch.setattr(
        runner_mod,
        "time",
        SimpleNamespace(monotonic=lambda: next(ticks, 105.0)),
    )

    runner = SubprocessCommandRunner()
    emitted: list[str] = []
    script = (
        "import sys; "
        "sys.stdout.write('pulling layer 10%\\n"
        "pulling layer 20%\\n"
        "### step 1\\n"
        "regular output\\n"
        "pulling layer 90%\\n')"
    )
    rc, tail = await runner.run_stream(
        [sys.executable, "-c", script],
        on_line=emitted.append,
        timeout=10.0,
    )
    assert rc == 0
    assert emitted == ["pulling layer 10%", "regular output", "pulling layer 90%"]
    assert tail == "pulling layer 10%\nregular output\npulling layer 90%"
