from __future__ import annotations

from pathlib import Path

import pytest

from app.infra.colab_client import (
    CliColabClient,
    build_bootstrap_script,
    parse_colab_status,
    parse_colab_usage,
)
from tests.fakes import FakeCommandRunner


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
        "\x1b[36m[midas]\x1b[0m abc-123 | Hardware: L4 | "
        "Shape: standard | Variant: GPU | Status: RUNNING\n"
        "[sandbox] def-456 | Hardware: CPU | Shape: standard | Variant: CPU | Status: RUNNING\n"
        "Some unrelated footer line\n"
    )
    sessions = parse_colab_status(raw)
    assert len(sessions) == 2
    assert sessions[0].session_name == "midas"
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

    await client.open_tunnel("midas", local_port=21434, remote_port=11434)
    assert len(runner.background_calls) == 1
    cmd = runner.background_calls[0]
    assert "-F" in cmd and "/dev/null" in cmd
    assert "-M" in cmd
    assert "-S" in cmd
    assert "ControlPersist=no" in cmd
    assert "ExitOnForwardFailure=yes" in cmd
    assert "127.0.0.1:21434:localhost:11434" in cmd

    # Without socket file -> falls back to ProxyCommand
    term_no_sock = client.build_terminal_cmd("midas", force=False)
    assert any("ProxyCommand=" in part for part in term_no_sock)

    # With socket file -> reuses ControlMaster unless force=True
    sock_path = Path(client._ssh_control_path("midas"))
    sock_path.write_text("", encoding="utf-8")
    term_with_sock = client.build_terminal_cmd("midas", force=False)
    assert "-S" in term_with_sock
    assert str(sock_path) in term_with_sock

    term_forced = client.build_terminal_cmd("midas", force=True)
    assert any("--force" in part for part in term_forced)
