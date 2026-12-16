from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Set

from .config import PresetConfig, load_presets
from . import db

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _find_colab_bin() -> str:
    found = shutil.which("colab")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "colab"
    if candidate.exists():
        return str(candidate)
    return "colab"


def _find_ssh_identity() -> Optional[str]:
    for name in ("id_ed25519", "id_ecdsa", "id_rsa"):
        p = Path.home() / ".ssh" / name
        if p.exists():
            return str(p)
    return None


@dataclass
class ManagedSession:
    session_name: str
    preset_id: Optional[str]
    preset_name: str
    gpu: str
    status: str = "starting"  # starting, running, stopping, error
    stage: str = "provisioning"  # provisioning, bootstrapping, tunneling, ready, stopping, error
    started_at: float = field(default_factory=time.time)
    last_activity_at: float = field(default_factory=time.time)
    last_ping_at: float = field(default_factory=time.time)
    idle_timeout_min: int = 30
    keep_alive: bool = False
    keep_alive_interval_min: int = 10
    local_port: int = 0
    remote_port: int = 0
    internal_tunnel_port: int = 0
    ollama_model: str = ""
    rate_per_hour: float = 0.0
    db_record_id: Optional[int] = None
    error_message: str = ""
    logs: Deque[str] = field(default_factory=lambda: deque(maxlen=250))
    tunnel_proc: Optional[asyncio.subprocess.Process] = None
    proxy_server: Optional[asyncio.AbstractServer] = None
    start_task: Optional[asyncio.Task] = None
    _on_change: Optional[Callable[[], None]] = field(default=None, repr=False)

    def log(self, msg: str) -> None:
        clean = ANSI_RE.sub("", msg).strip()
        if not clean:
            return
        ts = time.strftime("%H:%M:%S")
        self.logs.append(f"[{ts}] {clean}")
        if self._on_change:
            self._on_change()

    def set_stage(self, stage: str) -> None:
        self.stage = stage
        if self._on_change:
            self._on_change()

    def touch(self) -> None:
        self.last_activity_at = time.time()

    def to_dict(self) -> Dict[str, Any]:
        now = time.time()
        elapsed_sec = max(0.0, now - self.started_at)
        idle_sec = max(0.0, now - self.last_activity_at)
        idle_remaining_sec: Optional[float] = None
        if not self.keep_alive and self.idle_timeout_min > 0 and self.status == "running":
            idle_remaining_sec = max(0.0, self.idle_timeout_min * 60.0 - idle_sec)
        est_units = round((elapsed_sec / 3600.0) * self.rate_per_hour, 4)
        return {
            "session_name": self.session_name,
            "preset_id": self.preset_id,
            "preset_name": self.preset_name,
            "gpu": self.gpu,
            "status": self.status,
            "stage": self.stage,
            "started_at": self.started_at,
            "elapsed_sec": round(elapsed_sec, 1),
            "last_activity_at": self.last_activity_at,
            "idle_sec": round(idle_sec, 1),
            "idle_timeout_min": self.idle_timeout_min,
            "idle_remaining_sec": round(idle_remaining_sec, 1) if idle_remaining_sec is not None else None,
            "keep_alive": self.keep_alive,
            "keep_alive_interval_min": self.keep_alive_interval_min,
            "local_port": self.local_port,
            "remote_port": self.remote_port,
            "ollama_model": self.ollama_model,
            "rate_per_hour": self.rate_per_hour,
            "estimated_units": est_units,
            "error_message": self.error_message,
            "tunnel_alive": bool(self.tunnel_proc and self.tunnel_proc.returncode is None),
            "logs": list(self.logs),
        }


class ColabManagerService:
    def __init__(self) -> None:
        self.colab_bin = _find_colab_bin()
        self.sessions: Dict[str, ManagedSession] = {}
        self.usage_cache: Dict[str, Any] = {
            "balance": None,
            "usage_rate": 0.0,
            "active_assignments": 0,
            "raw": "",
            "updated_at": 0.0,
            "error": None,
        }
        self.remote_sessions_cache: List[Dict[str, Any]] = []
        self._monitor_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._subscribers: Set[asyncio.Queue[str]] = set()
        self._notify_pending = False

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=20)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def notify(self) -> None:
        if not self._subscribers or self._notify_pending:
            return
        self._notify_pending = True

        def _flush() -> None:
            self._notify_pending = False
            for q in list(self._subscribers):
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait("update")
                except asyncio.QueueFull:
                    pass

        try:
            loop = asyncio.get_running_loop()
            loop.call_later(0.25, _flush)
        except RuntimeError:
            self._notify_pending = False

    async def start_background_monitor(self) -> None:
        await self.refresh_colab_state()
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def shutdown(self) -> None:
        if self._monitor_task:
            self._monitor_task.cancel()
        for sess in list(self.sessions.values()):
            await self._cleanup_local_forwarding(sess)

    async def _run_cmd(
        self,
        args: List[str],
        stdin_text: Optional[str] = None,
        timeout: float = 120.0,
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(stdin_text.encode("utf-8") if stdin_text is not None else None),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", f"Timeout after {timeout}s"
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def _run_cmd_stream(
        self,
        args: List[str],
        sess: ManagedSession,
        stdin_text: Optional[str] = None,
        timeout: float = 360.0,
    ) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        if stdin_text is not None and proc.stdin is not None:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()

        tail: Deque[str] = deque(maxlen=40)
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
                    # Throttle noisy progress bars (e.g. ollama pull / curl)
                    is_progress = ("pulling " in text and "%" in text) or text.startswith("###")
                    now = time.time()
                    if is_progress:
                        if now - last_progress_ts < 2.0:
                            continue
                        last_progress_ts = now
                    tail.append(text)
                    sess.log(text)
            if buf.strip():
                text = ANSI_RE.sub("", buf.decode("utf-8", errors="replace")).strip()
                if text:
                    tail.append(text)
                    sess.log(text)

        try:
            await asyncio.wait_for(asyncio.gather(_reader(), proc.wait()), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, f"Timeout after {timeout}s"

        return proc.returncode or 0, "\n".join(tail)

    def _ssh_control_path(self, session_name: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9_-]", "_", session_name)
        return f"/tmp/colab-ssh-{safe}.sock"

    def _ssh_base_args(self, session_name: str, force: bool = False) -> List[str]:
        force_flag = " --force" if force else ""
        proxy_cmd = f"{self.colab_bin} ssh --proxy-mode{force_flag} -s {session_name}"
        args = [
            "ssh",
            "-F", "/dev/null",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", f"ProxyCommand={proxy_cmd}",
        ]
        ident = _find_ssh_identity()
        if ident:
            args.extend(["-i", ident])
        return args

    def build_terminal_ssh_cmd(self, session_name: str, force: bool = False) -> List[str]:
        ctl = self._ssh_control_path(session_name)
        if not force and os.path.exists(ctl):
            return ["ssh", "-F", "/dev/null", "-S", ctl, "-tt", "root@colab"]
        return self._ssh_base_args(session_name, force=force) + ["-tt", "root@colab"]

    async def refresh_colab_state(self) -> Dict[str, Any]:
        rc_u, out_u, err_u = await self._run_cmd([self.colab_bin, "usage"], timeout=20.0)
        if rc_u == 0:
            bal_m = re.search(r"Current balance:\s*([0-9.]+)", out_u)
            rate_m = re.search(r"Usage rate:\s*([0-9.]+)/hr", out_u)
            act_m = re.search(r"Active assignments:\s*(\d+)", out_u)
            self.usage_cache = {
                "balance": float(bal_m.group(1)) if bal_m else None,
                "usage_rate": float(rate_m.group(1)) if rate_m else 0.0,
                "active_assignments": int(act_m.group(1)) if act_m else 0,
                "raw": out_u.strip(),
                "updated_at": time.time(),
                "error": None,
            }
        else:
            self.usage_cache["error"] = (err_u or out_u).strip()
            self.usage_cache["updated_at"] = time.time()

        rc_s, out_s, _ = await self._run_cmd([self.colab_bin, "status"], timeout=20.0)
        parsed_remote: List[Dict[str, Any]] = []
        if rc_s == 0:
            for line in out_s.splitlines():
                m = re.match(
                    r"^\[(?P<name>[^\]]+)\]\s+(?P<id>\S+)\s+\|\s+Hardware:\s*(?P<hw>[^|]+)\|\s+Shape:\s*(?P<shape>[^|]+)\|\s+Variant:\s*(?P<var>[^|]+)\|\s+Status:\s*(?P<st>\S+)",
                    line.strip(),
                )
                if m:
                    parsed_remote.append(
                        {
                            "session_name": m.group("name").strip(),
                            "runtime_id": m.group("id").strip(),
                            "hardware": m.group("hw").strip(),
                            "shape": m.group("shape").strip(),
                            "variant": m.group("var").strip(),
                            "status": m.group("st").strip(),
                        }
                    )
        self.remote_sessions_cache = parsed_remote

        active_names = {r["session_name"] for r in parsed_remote}
        total_rate = self.usage_cache.get("usage_rate") or 0.0
        n_active = max(1, len(active_names))

        for name, sess in list(self.sessions.items()):
            if sess.status == "running" and name not in active_names:
                sess.log("Sessão encerrada externamente no Colab.")
                await self._cleanup_local_forwarding(sess)
                db.record_session_end(sess.db_record_id, name, "external", sess.rate_per_hour)
                del self.sessions[name]
            elif sess.status == "running" and sess.rate_per_hour == 0.0 and total_rate > 0:
                sess.rate_per_hour = round(total_rate / n_active, 2)
                if sess.db_record_id:
                    db.update_session_rate(sess.db_record_id, sess.rate_per_hour)

        self.notify()
        return self.get_overview()

    def get_overview(self) -> Dict[str, Any]:
        managed_names = set(self.sessions.keys())
        unmanaged = [r for r in self.remote_sessions_cache if r["session_name"] not in managed_names]
        return {
            "usage": self.usage_cache,
            "managed_sessions": [s.to_dict() for s in self.sessions.values()],
            "unmanaged_sessions": unmanaged,
            "total_estimated_units_history": db.get_total_estimated_units(),
        }

    async def start_preset(self, preset_id: str) -> Dict[str, Any]:
        presets = load_presets()
        if preset_id not in presets:
            raise ValueError(f"Preset '{preset_id}' não encontrado.")
        cfg = presets[preset_id]

        async with self._lock:
            existing = self.sessions.get(cfg.session)
            if existing and existing.status in ("starting", "running"):
                raise ValueError(f"Sessão '{cfg.session}' já está em estado '{existing.status}'.")

            sess = ManagedSession(
                session_name=cfg.session,
                preset_id=preset_id,
                preset_name=cfg.name,
                gpu=cfg.gpu,
                status="starting",
                stage="provisioning",
                idle_timeout_min=cfg.idle_timeout_min,
                keep_alive=cfg.keep_alive,
                keep_alive_interval_min=cfg.keep_alive_interval_min,
                local_port=cfg.local_port,
                remote_port=cfg.remote_port,
                internal_tunnel_port=(cfg.local_port + 10000) if cfg.local_port > 0 else 0,
                ollama_model=cfg.ollama_model,
                _on_change=self.notify,
            )
            sess.log(f"Iniciando preset '{cfg.name}' (sessão='{cfg.session}', GPU='{cfg.gpu}')...")
            self.sessions[cfg.session] = sess
            sess.start_task = asyncio.create_task(self._provision_session(sess, cfg))
            self.notify()
            return sess.to_dict()

    async def _provision_session(self, sess: ManagedSession, cfg: PresetConfig) -> None:
        try:
            # 1. Provision Colab runtime
            sess.set_stage("provisioning")
            args = [self.colab_bin, "new", "-s", cfg.session]
            if cfg.gpu and cfg.gpu.lower() != "none":
                args.extend(["--gpu", cfg.gpu.upper()])
            if cfg.high_mem:
                args.append("--high-mem")

            sess.log(f"$ {' '.join(args)}")
            rc, tail = await self._run_cmd_stream(args, sess, timeout=180.0)
            if rc != 0:
                raise RuntimeError(tail or f"colab new falhou (rc={rc})")

            await self.refresh_colab_state()
            rate = self.usage_cache.get("usage_rate") or 0.0
            n_active = max(1, self.usage_cache.get("active_assignments") or 1)
            sess.rate_per_hour = round(rate / n_active, 2)
            sess.db_record_id = db.record_session_start(
                sess.session_name, sess.preset_id, sess.gpu, sess.rate_per_hour
            )

            # 2. Bootstrap VM via SSH
            bootstrap_parts: List[str] = ["set -euo pipefail"]
            if cfg.ollama_model:
                bootstrap_parts.append(
                    f"""
echo "[bootstrap] Verificando Ollama..."
if ! command -v ollama >/dev/null 2>&1; then
  echo "[bootstrap] Instalando zstd e Ollama..."
  apt-get update -qq && apt-get install -y -qq zstd
  curl -fsSL https://ollama.com/install.sh | sh
fi
if ! pgrep -x ollama >/dev/null 2>&1; then
  echo "[bootstrap] Iniciando servidor Ollama (ctx={cfg.ollama_context_length})..."
  OLLAMA_CONTEXT_LENGTH={cfg.ollama_context_length} OLLAMA_KEEP_ALIVE=-1 setsid ollama serve >/tmp/ollama.log 2>&1 </dev/null &
  sleep 3
fi
echo "[bootstrap] Baixando modelo {cfg.ollama_model}..."
ollama pull '{cfg.ollama_model}'
echo "[bootstrap] Pré-carregando modelo na GPU (warmup)..."
curl -fsS http://127.0.0.1:11434/v1/chat/completions -H 'Content-Type: application/json' -d '{{"model":"{cfg.ollama_model}","messages":[{{"role":"user","content":"OK"}}],"max_tokens":1}}' >/dev/null
echo "[bootstrap] Modelo pronto na GPU!"
"""
                )
            if cfg.bootstrap_script.strip():
                bootstrap_parts.append(cfg.bootstrap_script.strip())

            if len(bootstrap_parts) > 1:
                sess.set_stage("bootstrapping")
                ssh_cmd = self._ssh_base_args(cfg.session) + ["root@colab", "bash -s"]
                rc_b, tail_b = await self._run_cmd_stream(
                    ssh_cmd,
                    sess,
                    stdin_text="\n".join(bootstrap_parts),
                    timeout=420.0,
                )
                if rc_b != 0:
                    raise RuntimeError(f"Bootstrap falhou (rc={rc_b}): {tail_b[-400:]}")

            # 3. Open SSH tunnel + local TCP activity proxy
            if cfg.local_port > 0 and cfg.remote_port > 0:
                sess.set_stage("tunneling")
                await self._start_tunnel_and_proxy(sess)

            sess.status = "running"
            sess.set_stage("ready")
            sess.touch()
            sess.last_ping_at = time.time()
            sess.log("Sessão pronta para uso!")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            sess.status = "error"
            sess.set_stage("error")
            sess.error_message = str(exc)
            sess.log(f"ERRO: {exc}")

    async def _start_tunnel_and_proxy(self, sess: ManagedSession) -> None:
        ctl = self._ssh_control_path(sess.session_name)
        if os.path.exists(ctl):
            try:
                os.unlink(ctl)
            except OSError:
                pass
        tunnel_cmd = self._ssh_base_args(sess.session_name) + [
            "-M",
            "-S",
            ctl,
            "-o",
            "ControlPersist=no",
            "-N",
            "-L",
            f"127.0.0.1:{sess.internal_tunnel_port}:localhost:{sess.remote_port}",
            "root@colab",
        ]
        sess.log(
            f"Abrindo túnel SSH (localhost:{sess.local_port} -> VM:{sess.remote_port})..."
        )
        sess.tunnel_proc = await asyncio.create_subprocess_exec(
            *tunnel_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.sleep(2.0)
        if sess.tunnel_proc.returncode is not None:
            err_b = await sess.tunnel_proc.stderr.read() if sess.tunnel_proc.stderr else b""
            raise RuntimeError(f"Túnel SSH caiu ao abrir: {err_b.decode(errors='replace')}")

        async def handle_client(
            client_reader: asyncio.StreamReader,
            client_writer: asyncio.StreamWriter,
        ) -> None:
            sess.touch()
            try:
                remote_reader, remote_writer = await asyncio.open_connection(
                    "127.0.0.1", sess.internal_tunnel_port
                )
            except Exception:
                client_writer.close()
                return

            async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                try:
                    while True:
                        data = await src.read(65536)
                        if not data:
                            break
                        sess.touch()
                        dst.write(data)
                        await dst.drain()
                except Exception:
                    pass
                finally:
                    try:
                        dst.close()
                    except Exception:
                        pass

            await asyncio.gather(
                pipe(client_reader, remote_writer),
                pipe(remote_reader, client_writer),
                return_exceptions=True,
            )

        sess.proxy_server = await asyncio.start_server(
            handle_client, host="0.0.0.0", port=sess.local_port
        )
        sess.log(f"Proxy ativo em http://localhost:{sess.local_port}.")

    async def _cleanup_local_forwarding(self, sess: ManagedSession) -> None:
        if sess.proxy_server is not None:
            sess.proxy_server.close()
            try:
                await sess.proxy_server.wait_closed()
            except Exception:
                pass
            sess.proxy_server = None
        if sess.tunnel_proc is not None:
            if sess.tunnel_proc.returncode is None:
                sess.tunnel_proc.terminate()
                try:
                    await asyncio.wait_for(sess.tunnel_proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    sess.tunnel_proc.kill()
            sess.tunnel_proc = None
        ctl = self._ssh_control_path(sess.session_name)
        if os.path.exists(ctl):
            try:
                os.unlink(ctl)
            except OSError:
                pass

    async def stop_session(self, session_name: str, reason: str = "manual") -> Dict[str, Any]:
        sess = self.sessions.get(session_name)
        rate = sess.rate_per_hour if sess else (self.usage_cache.get("usage_rate") or 0.0)
        rec_id = sess.db_record_id if sess else None

        if sess:
            sess.status = "stopping"
            sess.set_stage("stopping")
            sess.log(f"Encerrando sessão (motivo: {reason})...")
            if sess.start_task and not sess.start_task.done():
                sess.start_task.cancel()
            await self._cleanup_local_forwarding(sess)

        rc, out, err = await self._run_cmd([self.colab_bin, "stop", "-s", session_name], timeout=30.0)
        db.record_session_end(rec_id, session_name, reason, rate)
        if session_name in self.sessions:
            del self.sessions[session_name]

        await self.refresh_colab_state()
        return {
            "stopped": session_name,
            "reason": reason,
            "rc": rc,
            "output": (out or err).strip(),
        }

    def set_keep_alive(self, session_name: str, enabled: bool) -> Dict[str, Any]:
        sess = self.sessions.get(session_name)
        if not sess:
            raise ValueError(f"Sessão '{session_name}' não está gerenciada pelo painel.")
        sess.keep_alive = enabled
        sess.touch()
        sess.log(f"Keep-alive {'ATIVADO' if enabled else 'DESATIVADO'}.")
        return sess.to_dict()

    def set_idle_timeout(self, session_name: str, minutes: int) -> Dict[str, Any]:
        sess = self.sessions.get(session_name)
        if not sess:
            raise ValueError(f"Sessão '{session_name}' não está gerenciada pelo painel.")
        sess.idle_timeout_min = max(0, minutes)
        sess.touch()
        sess.log(f"Auto-stop ajustado para {sess.idle_timeout_min} min.")
        return sess.to_dict()

    def touch_session(self, session_name: str) -> Dict[str, Any]:
        sess = self.sessions.get(session_name)
        if not sess:
            raise ValueError(f"Sessão '{session_name}' não está gerenciada pelo painel.")
        sess.touch()
        self.notify()
        return sess.to_dict()

    async def _monitor_loop(self) -> None:
        tick = 0
        while True:
            try:
                await asyncio.sleep(15.0)
                tick += 1
                now = time.time()

                if tick % 3 == 0:
                    await self.refresh_colab_state()

                for name, sess in list(self.sessions.items()):
                    if sess.status != "running":
                        continue

                    if sess.keep_alive:
                        if now - sess.last_ping_at >= sess.keep_alive_interval_min * 60.0:
                            sess.last_ping_at = now
                            sess.log("Keep-alive: enviando ping para manter VM ativa...")
                            rc, _, err = await self._run_cmd(
                                [self.colab_bin, "exec", "-s", name],
                                stdin_text="print('keepalive')",
                                timeout=20.0,
                            )
                            if rc == 0:
                                sess.log("Keep-alive OK.")
                            else:
                                sess.log(f"Keep-alive falhou: {err.strip()[:120]}")
                    elif sess.idle_timeout_min > 0:
                        idle_sec = now - sess.last_activity_at
                        if idle_sec >= sess.idle_timeout_min * 60.0:
                            sess.log(
                                f"Inativa há {int(idle_sec // 60)} min "
                                f"(limite: {sess.idle_timeout_min} min). Encerrando..."
                            )
                            await self.stop_session(name, reason="idle_timeout")
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(5.0)
