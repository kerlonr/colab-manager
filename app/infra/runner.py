from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import pty
import struct
import subprocess
import termios
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

from app.domain.models import ANSI_RE


class ManagedProcess(Protocol):
    """Protocol for long-running background subprocesses (e.g. SSH tunnels)."""

    @property
    def returncode(self) -> int | None: ...

    async def wait(self) -> int: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def read_stderr(self) -> bytes: ...


class PtyProcess(Protocol):
    """Protocol for interactive PTY-backed processes."""

    async def read(self, n: int = 4096) -> bytes: ...

    async def write(self, data: bytes) -> None: ...

    def resize(self, cols: int, rows: int) -> None: ...

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...

    def close(self) -> None: ...


class CommandRunner(Protocol):
    """Abstraction over command execution for testability."""

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin_text: str | None = None,
        timeout: float = 120.0,
    ) -> tuple[int, str, str]: ...

    async def run_stream(
        self,
        args: Sequence[str],
        *,
        on_line: Callable[[str], None],
        stdin_text: str | None = None,
        timeout: float = 360.0,
    ) -> tuple[int, str]: ...

    async def spawn_background(self, args: Sequence[str]) -> ManagedProcess: ...

    def spawn_pty(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> PtyProcess: ...


class SubprocessManagedProcess:
    """ManagedProcess backed by an asyncio.subprocess.Process."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    async def wait(self) -> int:
        return await self._proc.wait()

    def terminate(self) -> None:
        self._proc.terminate()

    def kill(self) -> None:
        self._proc.kill()

    async def read_stderr(self) -> bytes:
        if self._proc.stderr is None:
            return b""
        return await self._proc.stderr.read()


class SubprocessPtyProcess:
    """PtyProcess backed by pty.openpty() + subprocess.Popen."""

    def __init__(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        master_fd, slave_fd = pty.openpty()
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        merged_env.setdefault("TERM", "xterm-256color")

        try:
            self._proc = subprocess.Popen(
                list(args),
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                preexec_fn=os.setsid,
                close_fds=True,
                env=merged_env,
            )
        except BaseException:
            os.close(slave_fd)
            os.close(master_fd)
            raise
        os.close(slave_fd)

        self._master_fd: int | None = master_fd
        self._loop = asyncio.get_running_loop()
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._eof = False
        self._closed = False
        self._loop.add_reader(master_fd, self._on_readable)

    def _on_readable(self) -> None:
        if self._master_fd is None:
            return
        try:
            data = os.read(self._master_fd, 4096)
            if not data:
                self._remove_reader()
                self._queue.put_nowait(None)
            else:
                self._queue.put_nowait(data)
        except OSError:
            self._remove_reader()
            self._queue.put_nowait(None)

    def _remove_reader(self) -> None:
        if self._master_fd is not None:
            with contextlib.suppress(Exception):
                self._loop.remove_reader(self._master_fd)

    async def read(self, n: int = 4096) -> bytes:
        del n
        if self._eof:
            return b""
        chunk = await self._queue.get()
        if chunk is None:
            self._eof = True
            return b""
        return chunk

    async def write(self, data: bytes) -> None:
        if self._master_fd is None or not data:
            return
        os.write(self._master_fd, data)

    def resize(self, cols: int, rows: int) -> None:
        if self._master_fd is None:
            return
        safe_cols = max(20, int(cols))
        safe_rows = max(5, int(rows))
        winsize = struct.pack("HHHH", safe_rows, safe_cols, 0, 0)
        fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, winsize)

    def poll(self) -> int | None:
        return self._proc.poll()

    def terminate(self) -> None:
        self._proc.terminate()

    def kill(self) -> None:
        self._proc.kill()

    async def wait(self) -> int:
        return await asyncio.to_thread(self._proc.wait)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._remove_reader()
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=2)
        if self._master_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._master_fd)
            self._master_fd = None


def _is_progress_line(text: str) -> bool:
    return ("pulling " in text and "%" in text) or text.startswith("###")


class SubprocessCommandRunner:
    """Real CommandRunner using asyncio subprocesses and PTYs."""

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin_text: str | None = None,
        timeout: float = 120.0,
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=(
                asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL
            ),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(stdin_bytes),
                timeout=timeout,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", f"Timeout after {timeout}s"

        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def run_stream(
        self,
        args: Sequence[str],
        *,
        on_line: Callable[[str], None],
        stdin_text: str | None = None,
        timeout: float = 360.0,
    ) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=(
                asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL
            ),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        if stdin_text is not None and proc.stdin is not None:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()

        tail: deque[str] = deque(maxlen=40)
        last_progress_ts = 0.0

        async def _reader() -> None:
            nonlocal last_progress_ts
            assert proc.stdout is not None
            buf = b""
            while True:
                chunk = await proc.stdout.read(2048)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf or b"\r" in buf:
                    idx_n = buf.find(b"\n")
                    idx_r = buf.find(b"\r")
                    if idx_n == -1:
                        sep = idx_r
                    elif idx_r == -1:
                        sep = idx_n
                    else:
                        sep = min(idx_n, idx_r)
                    line_b = buf[:sep]
                    buf = buf[sep + 1 :]
                    text = ANSI_RE.sub("", line_b.decode("utf-8", errors="replace")).strip()
                    if not text:
                        continue
                    now = time.monotonic()
                    if _is_progress_line(text):
                        if now - last_progress_ts < 2.0:
                            continue
                        last_progress_ts = now
                    tail.append(text)
                    on_line(text)

            if buf.strip():
                text = ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).strip()
                if text:
                    tail.append(text)
                    on_line(text)

        try:
            await asyncio.wait_for(
                asyncio.gather(_reader(), proc.wait()),
                timeout=timeout,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, f"Timeout after {timeout}s"

        return proc.returncode or 0, "\n".join(tail)

    async def spawn_background(self, args: Sequence[str]) -> ManagedProcess:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        return SubprocessManagedProcess(proc)

    def spawn_pty(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> PtyProcess:
        return SubprocessPtyProcess(args, env=env)
