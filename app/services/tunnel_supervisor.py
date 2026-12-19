from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable

from app.core.config import PresetConfig, Settings
from app.domain.models import ANSI_RE, ManagedSession, SessionStage
from app.infra.colab_client import ColabClient
from app.infra.health import OllamaHealthChecker
from app.infra.proxy import ActivityTcpProxy, allocate_ephemeral_port
from app.infra.runner import ManagedProcess

logger = logging.getLogger(__name__)


def _find_line_sep(buf: bytes) -> int:
    idx_n = buf.find(b"\n")
    idx_r = buf.find(b"\r")
    if idx_n == -1:
        return idx_r
    if idx_r == -1:
        return idx_n
    return min(idx_n, idx_r)


class TunnelSupervisor:
    """Supervises SSH tunnel processes, stderr draining, health polling, and local proxies."""

    def __init__(
        self,
        *,
        settings: Settings,
        colab_client: ColabClient,
        health_checker: OllamaHealthChecker,
        check_port_free: Callable[[str, int], None],
    ) -> None:
        self.settings = settings
        self.colab_client = colab_client
        self.health_checker = health_checker
        self._check_port_free = check_port_free
        self._stderr_tasks: dict[str, asyncio.Task[None]] = {}
        self._stderr_tails: dict[str, deque[str]] = {}

    async def drain_stderr(
        self,
        sess: ManagedSession,
        proc: ManagedProcess,
        tail: deque[str],
    ) -> None:
        """Continuously drain stderr chunks from a tunnel process into session logs.

        Args:
            sess: Managed session receiving ``[ssh]`` log entries.
            proc: Tunnel process implementing ``ManagedProcess``.
            tail: Bounded buffer retaining the most recent stderr lines.
        """
        buf = b""
        try:
            while True:
                chunk = await proc.read_stderr_chunk(4096)
                if not chunk:
                    break
                buf += chunk
                while (sep := _find_line_sep(buf)) != -1:
                    line_b = buf[:sep]
                    buf = buf[sep + 1 :]
                    text = ANSI_RE.sub("", line_b.decode("utf-8", errors="replace")).strip()
                    if text:
                        tail.append(text)
                        sess.log(f"[ssh] {text}")
            if buf.strip():
                text = ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).strip()
                if text:
                    tail.append(text)
                    sess.log(f"[ssh] {text}")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Erro ao drenar stderr do túnel '%s': %s", sess.session_name, exc)

    async def open_and_proxy(self, sess: ManagedSession) -> None:
        """Open the SSH tunnel, attach stderr draining, and start the local TCP proxy.

        Args:
            sess: Managed session configured with ``local_port`` and ``remote_port``.

        Raises:
            RuntimeError: If the SSH tunnel process exits during startup.
        """
        if sess.internal_tunnel_port <= 0:
            sess.internal_tunnel_port = allocate_ephemeral_port()

        sess.log(
            f"Abrindo túnel SSH (localhost:{sess.local_port} -> "
            f"127.0.0.1:{sess.internal_tunnel_port} -> VM:{sess.remote_port})..."
        )
        sess.tunnel_proc = await self.colab_client.open_tunnel(
            sess.session_name,
            local_port=sess.internal_tunnel_port,
            remote_port=sess.remote_port,
        )
        tail: deque[str] = deque(maxlen=40)
        self._stderr_tails[sess.session_name] = tail
        drain_task = asyncio.create_task(self.drain_stderr(sess, sess.tunnel_proc, tail))
        self._stderr_tasks[sess.session_name] = drain_task

        if self.settings.tunnel_startup_delay_sec > 0:
            await asyncio.sleep(self.settings.tunnel_startup_delay_sec)

        if sess.tunnel_proc.returncode is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(drain_task), timeout=0.5)
            err_detail = "\n".join(tail)
            if not err_detail:
                err_b = await sess.tunnel_proc.read_stderr()
                err_detail = err_b.decode(errors="replace").strip()
            raise RuntimeError(f"Túnel SSH caiu ao abrir: {err_detail}")

        def _on_conns(count: int) -> None:
            sess.active_connections = count

        proxy = ActivityTcpProxy(
            listen_host=self.settings.proxy_bind_host,
            listen_port=sess.local_port,
            target_host="127.0.0.1",
            target_port=sess.internal_tunnel_port,
            on_activity=sess.touch,
            on_connections_change=_on_conns,
        )
        await proxy.start()
        sess.proxy_server = proxy
        sess.log(f"Proxy ativo em {sess.ollama_base_url}.")

    async def cleanup(self, sess: ManagedSession) -> None:
        """Close local proxy, stop SSH tunnel process, cancel stderr drain, and remove socket."""
        if sess.proxy_server is not None:
            await sess.proxy_server.close()
            sess.proxy_server = None
        sess.active_connections = 0

        if sess.tunnel_proc is not None:
            if sess.tunnel_proc.returncode is None:
                sess.tunnel_proc.terminate()
                try:
                    await asyncio.wait_for(sess.tunnel_proc.wait(), timeout=5.0)
                except TimeoutError:
                    sess.tunnel_proc.kill()
                    await sess.tunnel_proc.wait()
            sess.tunnel_proc = None

        drain_task = self._stderr_tasks.pop(sess.session_name, None)
        if drain_task is not None and not drain_task.done():
            drain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await drain_task
        self._stderr_tails.pop(sess.session_name, None)

        self.colab_client.cleanup_control_socket(sess.session_name)

    async def ensure_tunnel_alive(
        self,
        sess: ManagedSession,
        *,
        log_message: str = "Túnel SSH caiu; tentando reabrir...",
        check_health: bool = False,
    ) -> bool:
        """Reopen a dead SSH tunnel and local proxy if port forwarding is configured.

        Args:
            sess: Target managed session.
            log_message: Message recorded before attempting to reopen.
            check_health: Probe Ollama health immediately after reopening when True.

        Returns:
            True if the tunnel was dead and successfully reopened; False if no action was needed.

        Raises:
            Exception: Re-raises any failure after cleaning up and marking the session in error.
        """
        if sess.local_port <= 0 or sess.remote_port <= 0 or sess.tunnel_alive:
            return False

        sess.log(log_message)
        await self.cleanup(sess)
        try:
            self._check_port_free(sess.session_name, sess.local_port)
            sess.internal_tunnel_port = allocate_ephemeral_port()
            await self.open_and_proxy(sess)
            if check_health and sess.ollama_model:
                health = await self.health_checker.check(
                    port=sess.internal_tunnel_port,
                    expected_model=sess.ollama_model,
                    timeout=self.settings.health_probe_timeout_sec,
                )
                sess.ollama_ready = health.ok
            if check_health:
                sess.log("Túnel SSH reaberto com sucesso.")
            return True
        except Exception as exc:
            await self.cleanup(sess)
            sess.ollama_ready = False
            sess.mark_error(
                f"Túnel SSH caiu e falhou ao reabrir: {exc}",
                failed_stage=SessionStage.TUNNELING,
            )
            sess.log(f"ERRO (tunneling): {exc}")
            raise

    async def wait_for_ollama_health(self, sess: ManagedSession, cfg: PresetConfig) -> None:
        """Poll Ollama health via the internal tunnel port until ready or timed out.

        Args:
            sess: Managed session with an active tunnel.
            cfg: Preset configuration specifying ``ollama_model`` and ``ready_timeout_sec``.

        Raises:
            RuntimeError: If the tunnel dies or Ollama fails to become healthy before timeout.
        """
        deadline = time.monotonic() + min(
            float(cfg.ready_timeout_sec),
            self.settings.healthcheck_timeout_sec,
        )
        last_detail = "Ollama did not become healthy before timeout."
        while True:
            if not sess.tunnel_alive:
                raise RuntimeError("Túnel SSH caiu durante o healthcheck do Ollama.")
            res = await self.health_checker.check(
                port=sess.internal_tunnel_port,
                expected_model=cfg.ollama_model,
                timeout=self.settings.health_probe_timeout_sec,
            )
            if res.ok:
                sess.ollama_ready = True
                sess.log(f"Healthcheck Ollama OK ({res.endpoint}).")
                return
            last_detail = res.detail or "Healthcheck failed"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"Ollama healthcheck falhou após timeout: {last_detail}")
            await asyncio.sleep(min(self.settings.health_poll_interval_sec, remaining))
