from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.domain.models import OllamaHealthResult, RemoteSession, UsageSnapshot
from app.infra.colab_client import ColabCliError


class FakeManagedProcess:
    """In-memory ManagedProcess for testing SSH tunnels without real subprocesses."""

    def __init__(
        self,
        *,
        exit_immediately: int | None = None,
        stderr: bytes = b"",
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._returncode: int | None = exit_immediately
        self._stderr = stderr
        self._stderr_offset = 0
        self._wait_event = asyncio.Event()
        if exit_immediately is not None:
            self._wait_event.set()
        self._on_close = on_close
        self.terminated = False
        self.killed = False

    @property
    def returncode(self) -> int | None:
        return self._returncode

    def crash(self, code: int = 1, stderr: bytes = b"tunnel crashed") -> None:
        self._stderr = stderr
        self._stderr_offset = 0
        self._returncode = code
        self._wait_event.set()
        if self._on_close:
            self._on_close()

    async def wait(self) -> int:
        await self._wait_event.wait()
        return self._returncode if self._returncode is not None else 0

    def terminate(self) -> None:
        self.terminated = True
        if self._returncode is None:
            self._returncode = 0
        self._wait_event.set()
        if self._on_close:
            self._on_close()

    def kill(self) -> None:
        self.killed = True
        if self._returncode is None:
            self._returncode = -9
        self._wait_event.set()
        if self._on_close:
            self._on_close()

    async def read_stderr(self) -> bytes:
        return self._stderr

    async def read_stderr_chunk(self, size: int = 4096) -> bytes:
        """Read up to ``size`` bytes from buffered stderr, waiting until exit if still alive."""
        if self._stderr_offset >= len(self._stderr):
            if self._returncode is None:
                await self._wait_event.wait()
            if self._stderr_offset >= len(self._stderr):
                return b""
        chunk = self._stderr[self._stderr_offset : self._stderr_offset + size]
        self._stderr_offset += len(chunk)
        return chunk


class FakePtyProcess:
    """In-memory PtyProcess for testing WebSocket terminal bridging."""

    def __init__(self) -> None:
        self.out_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.written: list[bytes] = []
        self.resizes: list[tuple[int, int]] = []
        self.closed = False
        self.terminated = False
        self.killed = False
        self._returncode: int | None = None

    def push_output(self, data: bytes) -> None:
        self.out_queue.put_nowait(data)

    def push_eof(self) -> None:
        self.out_queue.put_nowait(None)

    async def read(self, n: int = 4096) -> bytes:
        del n
        chunk = await self.out_queue.get()
        if chunk is None:
            return b""
        return chunk

    async def write(self, data: bytes) -> None:
        self.written.append(data)

    def resize(self, cols: int, rows: int) -> None:
        self.resizes.append((cols, rows))

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        self._returncode = 0

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9

    async def wait(self) -> int:
        return self._returncode if self._returncode is not None else 0

    def close(self) -> None:
        self.closed = True
        if self._returncode is None:
            self._returncode = 0
        self.out_queue.put_nowait(None)


class FakeCommandRunner:
    """Recorded fake CommandRunner for unit/WS tests."""

    def __init__(self) -> None:
        self.run_calls: list[dict[str, Any]] = []
        self.stream_calls: list[dict[str, Any]] = []
        self.background_calls: list[list[str]] = []
        self.pty_calls: list[dict[str, Any]] = []
        self.pty_instances: list[FakePtyProcess] = []
        self.next_pty: FakePtyProcess | None = None

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin_text: str | None = None,
        timeout: float = 120.0,
    ) -> tuple[int, str, str]:
        self.run_calls.append({"args": list(args), "stdin_text": stdin_text, "timeout": timeout})
        return 0, "", ""

    async def run_stream(
        self,
        args: Sequence[str],
        *,
        on_line: Callable[[str], None],
        stdin_text: str | None = None,
        timeout: float = 360.0,
    ) -> tuple[int, str]:
        self.stream_calls.append({"args": list(args), "stdin_text": stdin_text, "timeout": timeout})
        on_line("ok")
        return 0, "ok"

    async def spawn_background(self, args: Sequence[str]) -> FakeManagedProcess:
        self.background_calls.append(list(args))
        return FakeManagedProcess()

    def spawn_pty(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> FakePtyProcess:
        proc = self.next_pty or FakePtyProcess()
        self.next_pty = None
        self.pty_calls.append({"args": list(args), "env": dict(env or {})})
        self.pty_instances.append(proc)
        return proc


@dataclass
class FakeColabClient:
    """In-memory ColabClient simulating remote Colab runtimes and tunnels."""

    usage: UsageSnapshot = field(
        default_factory=lambda: UsageSnapshot(
            balance=85.5,
            usage_rate=2.73,
            active_assignments=1,
            raw="Current balance: 85.50\nUsage rate: 2.73/hr\nActive assignments: 1",
            updated_at=1000.0,
        )
    )
    remote_sessions: dict[str, RemoteSession] = field(default_factory=dict)
    create_calls: list[dict[str, Any]] = field(default_factory=list)
    stop_calls: list[str] = field(default_factory=list)
    bootstrap_calls: list[dict[str, Any]] = field(default_factory=list)
    exec_calls: list[dict[str, Any]] = field(default_factory=list)
    tunnel_calls: list[dict[str, Any]] = field(default_factory=list)
    cleaned_sockets: list[str] = field(default_factory=list)

    fail_create: tuple[int, str] | None = None
    fail_bootstrap: tuple[int, str] | None = None
    fail_tunnel_on_start: bool = False
    fail_exec: tuple[int, str] | None = None
    remote_files: dict[str, dict[str, bytes]] = field(default_factory=dict)
    fail_list_sessions: str | None = None
    fail_stop: tuple[int, str] | None = None
    remove_remote_on_fail_stop: bool = False
    fail_logout: tuple[int, str] | None = None
    auth_mode: str = "oauth2"
    ssh_key_found: bool = True
    logout_calls: int = 0
    create_delay_sec: float = 0.0
    bootstrap_delay_sec: float = 0.0
    backend_port: int | None = None
    _relay_servers: list[asyncio.AbstractServer] = field(default_factory=list, repr=False)

    async def get_usage(self) -> UsageSnapshot:
        return self.usage

    async def list_sessions(self) -> list[RemoteSession]:
        if self.fail_list_sessions is not None:
            raise ColabCliError(self.fail_list_sessions)
        return list(self.remote_sessions.values())

    async def logout(self) -> tuple[int, str]:
        self.logout_calls += 1
        if self.fail_logout is not None:
            return self.fail_logout
        self.usage = UsageSnapshot(
            updated_at=time.time(),
            error="Not authenticated. Run colab login.",
        )
        return 0, "Logged out."

    def classify_auth_status(self, usage: UsageSnapshot) -> dict[str, Any]:
        if usage.error:
            err = usage.error.strip()
            err_low = err.lower()
            expired_kw = ("expired", "refresh", "invalid_grant", "revoked")
            missing_kw = (
                "not authenticated",
                "not logged in",
                "login",
                "credentials",
                "missing",
                "no token",
                "unauthorized",
            )
            if any(kw in err_low for kw in expired_kw):
                status = "expired"
            elif any(kw in err_low for kw in missing_kw):
                status = "missing"
            elif "token" in err_low:
                status = "expired"
            else:
                status = "error"
            return {
                "status": status,
                "auth_mode": self.auth_mode,
                "ssh_key_found": self.ssh_key_found,
                "detail": err,
            }
        if not self.ssh_key_found:
            return {
                "status": "ssh_missing",
                "auth_mode": self.auth_mode,
                "ssh_key_found": False,
                "detail": "SSH key not found.",
            }
        return {
            "status": "ok",
            "auth_mode": self.auth_mode,
            "ssh_key_found": True,
            "detail": "Autenticacao Colab e chave SSH OK.",
        }

    async def create_session(
        self,
        session_name: str,
        *,
        gpu: str = "none",
        high_mem: bool = False,
        on_log: Callable[[str], None],
        timeout: float = 180.0,
    ) -> tuple[int, str]:
        self.create_calls.append(
            {
                "session_name": session_name,
                "gpu": gpu,
                "high_mem": high_mem,
                "timeout": timeout,
            }
        )
        on_log(f"Provisioning {session_name} ({gpu})...")
        if self.create_delay_sec > 0:
            await asyncio.sleep(self.create_delay_sec)
        if self.fail_create is not None:
            return self.fail_create
        self.remote_sessions[session_name] = RemoteSession(
            session_name=session_name,
            runtime_id=f"rt-{session_name}",
            hardware=gpu,
            shape="highmem" if high_mem else "standard",
            variant="GPU" if gpu.lower() != "none" else "CPU",
            status="RUNNING",
        )
        return 0, f"Created {session_name}"

    async def stop_session(
        self,
        session_name: str,
        *,
        timeout: float = 30.0,
    ) -> tuple[int, str, str]:
        del timeout
        self.stop_calls.append(session_name)
        if self.fail_stop is not None:
            if self.remove_remote_on_fail_stop:
                self.remote_sessions.pop(session_name, None)
            return self.fail_stop[0], "", self.fail_stop[1]
        self.remote_sessions.pop(session_name, None)
        return 0, f"Stopped {session_name}", ""

    async def exec_python(
        self,
        session_name: str,
        code: str,
        *,
        timeout: float = 20.0,
    ) -> tuple[int, str, str]:
        del timeout
        self.exec_calls.append({"session_name": session_name, "code": code})
        if self.fail_exec is not None:
            return self.fail_exec[0], "", self.fail_exec[1]
        return 0, "keepalive", ""

    async def list_files(
        self, session_name: str, remote_path: str, *, timeout: float = 30.0
    ) -> list[dict[str, Any]]:
        del timeout
        base = remote_path.rstrip("/") or "/"
        prefix = base if base.endswith("/") else base + "/"
        out = []
        for path, data in sorted(self.remote_files.get(session_name, {}).items()):
            if path.startswith(prefix) and "/" not in path[len(prefix) :]:
                out.append(
                    {"name": path[len(prefix) :], "is_dir": False, "size": len(data), "mtime": 0.0}
                )
        return out

    async def upload_file(
        self,
        session_name: str,
        local_path: str,
        remote_path: str,
        *,
        timeout: float = 600.0,
    ) -> tuple[int, str, str]:
        del timeout
        with open(local_path, "rb") as fh:
            self.remote_files.setdefault(session_name, {})[remote_path] = fh.read()
        return 0, "ok", ""

    async def download_file(
        self,
        session_name: str,
        remote_path: str,
        local_path: str,
        *,
        timeout: float = 600.0,
    ) -> tuple[int, str, str]:
        del timeout
        data = self.remote_files.get(session_name, {}).get(remote_path)
        if data is None:
            return 1, "", "No such file"
        with open(local_path, "wb") as fh:
            fh.write(data)
        return 0, "ok", ""

    async def run_bootstrap(
        self,
        session_name: str,
        script: str,
        *,
        on_log: Callable[[str], None],
        timeout: float = 420.0,
    ) -> tuple[int, str]:
        self.bootstrap_calls.append(
            {
                "session_name": session_name,
                "script": script,
                "timeout": timeout,
            }
        )
        on_log("Running bootstrap...")
        if self.bootstrap_delay_sec > 0:
            await asyncio.sleep(self.bootstrap_delay_sec)
        if self.fail_bootstrap is not None:
            return self.fail_bootstrap
        return 0, "Bootstrap OK"

    async def open_tunnel(
        self,
        session_name: str,
        *,
        local_port: int,
        remote_port: int,
    ) -> FakeManagedProcess:
        self.tunnel_calls.append(
            {
                "session_name": session_name,
                "local_port": local_port,
                "remote_port": remote_port,
            }
        )
        if self.fail_tunnel_on_start:
            return FakeManagedProcess(exit_immediately=255, stderr=b"ssh tunnel failed")

        relay_server: asyncio.AbstractServer | None = None
        if self.backend_port is not None:
            target_port = self.backend_port

            async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                remote_writer: asyncio.StreamWriter | None = None
                try:
                    remote_reader, remote_writer = await asyncio.open_connection(
                        "127.0.0.1", target_port
                    )

                    async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                        while True:
                            chunk = await src.read(65536)
                            if not chunk:
                                break
                            dst.write(chunk)
                            await dst.drain()
                        if dst.can_write_eof() and not dst.is_closing():
                            dst.write_eof()
                            await dst.drain()

                    await asyncio.gather(
                        _pipe(reader, remote_writer),
                        _pipe(remote_reader, writer),
                        return_exceptions=True,
                    )
                finally:
                    for w in (remote_writer, writer):
                        if w is not None and not w.is_closing():
                            w.close()

            relay_server = await asyncio.start_server(_relay, host="127.0.0.1", port=local_port)
            self._relay_servers.append(relay_server)

        def _cleanup() -> None:
            if relay_server is not None:
                relay_server.close()

        return FakeManagedProcess(on_close=_cleanup)

    def cleanup_control_socket(self, session_name: str) -> None:
        self.cleaned_sockets.append(session_name)

    def build_terminal_cmd(self, session_name: str, force: bool = False) -> list[str]:
        return [
            "ssh",
            "-tt",
            f"{session_name}{':force' if force else ''}",
            "root@colab",
        ]


class FakeOllamaHealthChecker:
    """In-memory OllamaHealthChecker with programmable probe sequence."""

    def __init__(
        self,
        *,
        results: list[OllamaHealthResult] | None = None,
        default_ok: bool = True,
        default_models: list[str] | None = None,
    ) -> None:
        self._queue = list(results or [])
        self.default_ok = default_ok
        self.default_models = default_models or ["qwen3:14b"]
        self.checks: list[dict[str, Any]] = []

    async def check(
        self,
        *,
        port: int,
        expected_model: str = "",
        timeout: float = 5.0,
    ) -> OllamaHealthResult:
        self.checks.append({"port": port, "expected_model": expected_model, "timeout": timeout})
        if self._queue:
            return self._queue.pop(0)
        models = list(self.default_models)
        if expected_model and expected_model not in models and self.default_ok:
            models.append(expected_model)
        return OllamaHealthResult(
            ok=self.default_ok,
            endpoint=f"http://127.0.0.1:{port}/api/tags",
            expected_model=expected_model,
            models=models,
            detail="OK" if self.default_ok else "unhealthy",
        )
