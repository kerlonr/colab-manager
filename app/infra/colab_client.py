from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shlex
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from app.domain.models import ANSI_RE, RemoteSession, UsageSnapshot
from app.infra.runner import CommandRunner, ManagedProcess


class ColabCliError(RuntimeError):
    """Raised when a `colab` CLI invocation fails unexpectedly."""


USAGE_BALANCE_RE = re.compile(r"Current balance:\s*([0-9]+(?:\.[0-9]+)?)")
USAGE_RATE_RE = re.compile(r"Usage rate:\s*([0-9]+(?:\.[0-9]+)?)/hr")
USAGE_ACTIVE_RE = re.compile(r"Active assignments:\s*(\d+)")
STATUS_LINE_RE = re.compile(
    r"^\[(?P<name>[^\]]+)\]\s+(?P<id>\S+)\s+\|\s+Hardware:\s*(?P<hw>[^|]+)\|\s+"
    r"Shape:\s*(?P<shape>[^|]+)\|\s+Variant:\s*(?P<var>[^|]+)\|\s+Status:\s*(?P<st>\S+)"
)


def find_colab_bin(explicit: str = "") -> str:
    if explicit:
        return explicit
    found = shutil.which("colab")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "colab"
    if candidate.exists():
        return str(candidate)
    return "colab"


def find_ssh_identity() -> str | None:
    for name in ("id_ed25519", "id_ecdsa", "id_rsa"):
        path = Path.home() / ".ssh" / name
        if path.exists():
            return str(path)
    return None


def parse_colab_usage(raw_output: str) -> UsageSnapshot:
    """Parse `colab usage` stdout into a UsageSnapshot."""
    clean = ANSI_RE.sub("", raw_output)
    bal_m = USAGE_BALANCE_RE.search(clean)
    rate_m = USAGE_RATE_RE.search(clean)
    act_m = USAGE_ACTIVE_RE.search(clean)
    return UsageSnapshot(
        balance=float(bal_m.group(1)) if bal_m else None,
        usage_rate=float(rate_m.group(1)) if rate_m else 0.0,
        active_assignments=int(act_m.group(1)) if act_m else 0,
        raw=clean.strip(),
        updated_at=time.time(),
        error=None,
    )


def parse_colab_status(raw_output: str) -> list[RemoteSession]:
    """Parse `colab status` stdout into RemoteSession records."""
    clean = ANSI_RE.sub("", raw_output)
    sessions: list[RemoteSession] = []
    for line in clean.splitlines():
        match = STATUS_LINE_RE.match(line.strip())
        if not match:
            continue
        sessions.append(
            RemoteSession(
                session_name=match.group("name").strip(),
                runtime_id=match.group("id").strip(),
                hardware=match.group("hw").strip(),
                shape=match.group("shape").strip(),
                variant=match.group("var").strip(),
                status=match.group("st").strip(),
            )
        )
    return sessions


def classify_auth_status_from_probe(
    usage: UsageSnapshot,
    auth_mode: str = "oauth2",
    ssh_key_found: bool = True,
) -> dict[str, Any]:
    """Classify Colab CLI and SSH authentication health from a usage probe."""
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
            "auth_mode": auth_mode,
            "ssh_key_found": ssh_key_found,
            "detail": err,
        }

    if not ssh_key_found:
        return {
            "status": "ssh_missing",
            "auth_mode": auth_mode,
            "ssh_key_found": False,
            "detail": "Nenhuma chave SSH encontrada em ~/.ssh (id_ed25519, id_ecdsa, id_rsa).",
        }

    return {
        "status": "ok",
        "auth_mode": auth_mode,
        "ssh_key_found": True,
        "detail": "Autenticacao Colab e chave SSH OK.",
    }


def build_bootstrap_script(
    *,
    ollama_model: str = "",
    ollama_context_length: int = 32768,
    custom_script: str = "",
    remote_port: int = 11434,
) -> str:
    """Build the remote bash bootstrap script safely quoting user-controlled values."""
    parts: list[str] = ["set -euo pipefail"]
    model = ollama_model.strip()
    if model:
        quoted_model = shlex.quote(model)
        warmup_payload = json.dumps(
            {
                "model": model,
                "messages": [{"role": "user", "content": "OK"}],
                "max_tokens": 1,
            }
        )
        quoted_payload = shlex.quote(warmup_payload)
        ctx = max(2048, int(ollama_context_length))
        port = int(remote_port)
        if port <= 0 or port > 65535:
            port = 11434
        ollama_lines: list[str] = ['echo "[bootstrap] Verificando Ollama..."']
        if port != 11434:
            ollama_lines.append(f"export OLLAMA_HOST=127.0.0.1:{port}")
        ollama_lines.extend(
            [
                "if ! command -v ollama >/dev/null 2>&1; then",
                '  echo "[bootstrap] Instalando zstd e Ollama..."',
                "  apt-get update -qq && apt-get install -y -qq zstd",
                "  curl -fsSL https://ollama.com/install.sh | sh",
                "fi",
                "if ! pgrep -x ollama >/dev/null 2>&1; then",
                f'  echo "[bootstrap] Iniciando servidor Ollama (ctx={ctx})..."',
                (
                    f"  OLLAMA_CONTEXT_LENGTH={ctx} OLLAMA_KEEP_ALIVE=-1 "
                    "OLLAMA_ORIGINS='*' "
                    "setsid ollama serve >/tmp/ollama.log 2>&1 </dev/null &"
                ),
                "  for _ in $(seq 1 15); do",
                f"    if curl -fsS http://127.0.0.1:{port}/api/tags >/dev/null 2>&1; then",
                "      break",
                "    fi",
                "    sleep 1",
                "  done",
                "fi",
                f'echo "[bootstrap] Baixando modelo "{quoted_model}"..."',
                f"ollama pull {quoted_model}",
                'echo "[bootstrap] Pré-carregando modelo na GPU (warmup)..."',
                (
                    f"curl -fsS http://127.0.0.1:{port}/v1/chat/completions "
                    "-H 'Content-Type: application/json' "
                    f"-d {quoted_payload} >/dev/null"
                ),
                'echo "[bootstrap] Modelo pronto na GPU!"',
            ]
        )
        parts.append("\n".join(ollama_lines))

    if custom_script.strip():
        parts.append(custom_script.strip())

    if len(parts) == 1:
        return ""
    return "\n".join(parts)


class ColabClient(Protocol):
    """Protocol abstracting google-colab-cli and SSH interactions."""

    async def get_usage(self) -> UsageSnapshot: ...

    async def list_sessions(self) -> list[RemoteSession]: ...

    async def create_session(
        self,
        session_name: str,
        *,
        gpu: str = "none",
        high_mem: bool = False,
        on_log: Callable[[str], None],
        timeout: float = 180.0,
    ) -> tuple[int, str]: ...

    async def stop_session(
        self,
        session_name: str,
        *,
        timeout: float = 30.0,
    ) -> tuple[int, str, str]: ...

    async def exec_python(
        self,
        session_name: str,
        code: str,
        *,
        timeout: float = 20.0,
    ) -> tuple[int, str, str]: ...

    async def run_bootstrap(
        self,
        session_name: str,
        script: str,
        *,
        on_log: Callable[[str], None],
        timeout: float = 420.0,
    ) -> tuple[int, str]: ...

    async def open_tunnel(
        self,
        session_name: str,
        *,
        local_port: int,
        remote_port: int,
    ) -> ManagedProcess: ...

    def cleanup_control_socket(self, session_name: str) -> None: ...

    def build_terminal_cmd(self, session_name: str, force: bool = False) -> list[str]: ...

    async def logout(self) -> tuple[int, str]: ...

    def classify_auth_status(self, usage: UsageSnapshot) -> dict[str, Any]: ...

    async def list_files(
        self, session_name: str, remote_path: str, *, timeout: float = 30.0
    ) -> list[dict[str, Any]]: ...

    async def upload_file(
        self,
        session_name: str,
        local_path: str,
        remote_path: str,
        *,
        timeout: float = 600.0,
    ) -> tuple[int, str, str]: ...

    async def download_file(
        self,
        session_name: str,
        remote_path: str,
        local_path: str,
        *,
        timeout: float = 600.0,
    ) -> tuple[int, str, str]: ...


_LIST_FILES_CODE = """
import json, os
path = {path!r}
try:
    out = []
    for e in os.scandir(path):
        try:
            st = e.stat()
            out.append({{"name": e.name, "is_dir": e.is_dir(), "size": st.st_size,
                        "mtime": st.st_mtime}})
        except OSError:
            continue
    out.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    print("CM_FILES:" + json.dumps(out))
except Exception as exc:
    print("CM_ERROR:" + str(exc))
"""


_READ_B64_CODE = """
import base64
with open({path!r}, "rb") as f:
    print("CM_B64:" + base64.b64encode(f.read()).decode())
"""


class CliColabClient:
    """ColabClient backed by the `colab` CLI and OpenSSH."""

    def __init__(
        self,
        runner: CommandRunner,
        *,
        colab_bin: str = "",
        control_socket_dir: Path = Path("/tmp"),
        auth_mode: str = "oauth2",
    ) -> None:
        self.runner = runner
        self.colab_bin = find_colab_bin(colab_bin)
        self.control_socket_dir = control_socket_dir
        self.auth_mode = auth_mode.strip() or "oauth2"

    def _auth_args(self) -> list[str]:
        if self.auth_mode != "oauth2":
            return ["--auth", self.auth_mode]
        return []

    def _ssh_control_path(self, session_name: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9_-]", "_", session_name)
        return str(self.control_socket_dir / f"colab-ssh-{safe}.sock")

    def _ssh_base_args(self, session_name: str, *, force: bool = False) -> list[str]:
        force_flag = " --force" if force else ""
        auth_flag = f" --auth {shlex.quote(self.auth_mode)}" if self._auth_args() else ""
        proxy_cmd = (
            f"{shlex.quote(self.colab_bin)}{auth_flag} ssh --proxy-mode{force_flag} "
            f"-s {shlex.quote(session_name)}"
        )
        args = [
            "ssh",
            "-F",
            "/dev/null",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            f"ProxyCommand={proxy_cmd}",
        ]
        ident = find_ssh_identity()
        if ident:
            args.extend(["-i", ident])
        return args

    def cleanup_control_socket(self, session_name: str) -> None:
        ctl = self._ssh_control_path(session_name)
        if os.path.exists(ctl):
            with contextlib.suppress(OSError):
                os.unlink(ctl)

    def build_terminal_cmd(self, session_name: str, force: bool = False) -> list[str]:
        ctl = self._ssh_control_path(session_name)
        if not force and os.path.exists(ctl):
            return ["ssh", "-F", "/dev/null", "-S", ctl, "-tt", "root@colab"]
        return self._ssh_base_args(session_name, force=force) + [
            "-tt",
            "root@colab",
        ]

    async def get_usage(self) -> UsageSnapshot:
        rc, out, err = await self.runner.run(
            [self.colab_bin, *self._auth_args(), "usage"],
            timeout=20.0,
        )
        if rc == 0:
            return parse_colab_usage(out)
        return UsageSnapshot(
            updated_at=time.time(),
            error=(err or out).strip() or f"colab usage failed (rc={rc})",
        )

    async def list_sessions(self) -> list[RemoteSession]:
        rc, out, err = await self.runner.run(
            [self.colab_bin, *self._auth_args(), "status"],
            timeout=20.0,
        )
        if rc != 0:
            err_msg = (err or out).strip() or f"colab status failed (rc={rc})"
            raise ColabCliError(err_msg)
        return parse_colab_status(out)

    async def logout(self) -> tuple[int, str]:
        rc, out, err = await self.runner.run(
            [self.colab_bin, *self._auth_args(), "logout"],
            timeout=20.0,
        )
        if rc == 0:
            return rc, (out or err).strip() or "Logged out."
        return rc, (err or out).strip() or f"colab logout failed (rc={rc})"

    def classify_auth_status(self, usage: UsageSnapshot) -> dict[str, Any]:
        """Classify Colab CLI and SSH authentication health from a UsageSnapshot."""
        return classify_auth_status_from_probe(
            usage,
            auth_mode=self.auth_mode,
            ssh_key_found=find_ssh_identity() is not None,
        )

    async def create_session(
        self,
        session_name: str,
        *,
        gpu: str = "none",
        high_mem: bool = False,
        on_log: Callable[[str], None],
        timeout: float = 180.0,
    ) -> tuple[int, str]:
        args = [self.colab_bin, *self._auth_args(), "new", "-s", session_name]
        if gpu and gpu.lower() != "none":
            args.extend(["--gpu", gpu.upper()])
        if high_mem:
            args.append("--high-mem")
        on_log(f"$ {' '.join(args)}")
        return await self.runner.run_stream(args, on_line=on_log, timeout=timeout)

    async def stop_session(
        self,
        session_name: str,
        *,
        timeout: float = 30.0,
    ) -> tuple[int, str, str]:
        return await self.runner.run(
            [self.colab_bin, *self._auth_args(), "stop", "-s", session_name],
            timeout=timeout,
        )

    async def exec_python(
        self,
        session_name: str,
        code: str,
        *,
        timeout: float = 20.0,
    ) -> tuple[int, str, str]:
        return await self.runner.run(
            [self.colab_bin, *self._auth_args(), "exec", "-s", session_name],
            stdin_text=code,
            timeout=timeout,
        )

    async def list_files(
        self, session_name: str, remote_path: str, *, timeout: float = 30.0
    ) -> list[dict[str, Any]]:
        rc, out, err = await self.exec_python(
            session_name, _LIST_FILES_CODE.format(path=remote_path), timeout=timeout
        )
        if rc != 0:
            raise ColabCliError(err.strip() or out.strip() or "Falha ao listar arquivos.")
        for line in out.splitlines():
            if line.startswith("CM_ERROR:"):
                raise ColabCliError(line.removeprefix("CM_ERROR:").strip())
            if line.startswith("CM_FILES:"):
                items = json.loads(line.removeprefix("CM_FILES:"))
                return [dict(i) for i in items]
        raise ColabCliError("Resposta inesperada ao listar arquivos.")

    async def upload_file(
        self,
        session_name: str,
        local_path: str,
        remote_path: str,
        *,
        timeout: float = 600.0,
    ) -> tuple[int, str, str]:
        return await self.runner.run(
            [
                self.colab_bin,
                *self._auth_args(),
                "upload",
                "-s",
                session_name,
                local_path,
                remote_path,
            ],
            timeout=timeout,
        )

    async def download_file(
        self,
        session_name: str,
        remote_path: str,
        local_path: str,
        *,
        timeout: float = 600.0,
    ) -> tuple[int, str, str]:
        if remote_path.lower().endswith(".py"):
            # `colab download` converts .py files into Jupyter notebooks; read the bytes directly.
            code = _READ_B64_CODE.format(path=remote_path)
            rc, out, err = await self.exec_python(session_name, code, timeout=timeout)
            for line in out.splitlines():
                if line.startswith("CM_B64:"):
                    Path(local_path).write_bytes(base64.b64decode(line.removeprefix("CM_B64:")))
                    return 0, "ok", ""
            return (rc or 1), out, err or "Falha ao ler o arquivo."
        return await self.runner.run(
            [
                self.colab_bin,
                *self._auth_args(),
                "download",
                "-s",
                session_name,
                remote_path,
                local_path,
            ],
            timeout=timeout,
        )

    async def run_bootstrap(
        self,
        session_name: str,
        script: str,
        *,
        on_log: Callable[[str], None],
        timeout: float = 420.0,
    ) -> tuple[int, str]:
        ssh_cmd = self._ssh_base_args(session_name) + ["root@colab", "bash -s"]
        return await self.runner.run_stream(
            ssh_cmd,
            on_line=on_log,
            stdin_text=script,
            timeout=timeout,
        )

    async def open_tunnel(
        self,
        session_name: str,
        *,
        local_port: int,
        remote_port: int,
    ) -> ManagedProcess:
        self.cleanup_control_socket(session_name)
        ctl = self._ssh_control_path(session_name)
        tunnel_cmd = self._ssh_base_args(session_name) + [
            "-M",
            "-S",
            ctl,
            "-o",
            "ControlPersist=no",
            "-o",
            "ExitOnForwardFailure=yes",
            "-N",
            "-L",
            f"127.0.0.1:{local_port}:localhost:{remote_port}",
            "root@colab",
        ]
        return await self.runner.spawn_background(tunnel_cmd)
