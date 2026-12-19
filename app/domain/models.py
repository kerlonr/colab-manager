from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


_ERROR_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("compute unit", "insufficient", "quota", "no gpu", "unavailable", "not available"),
        "Sem GPU disponível ou sem saldo. Tente outra GPU, aguarde ou recarregue as Compute Units.",
    ),
    (
        ("not authenticated", "login", "credentials", "token", "unauthorized", "invalid_grant"),
        "Login do Colab ausente ou expirado. Rode `colab usage` no host e clique em Reverificar.",
    ),
    (
        ("ssh", "permission denied", "connection refused", "proxy"),
        "Falha na conexão SSH com a VM. Verifique a chave SSH e tente novamente.",
    ),
    (
        ("timeout", "timed out"),
        "A VM demorou demais para ficar pronta. Tente de novo ou aumente o tempo limite do preset.",
    ),
    (
        ("ollama", "healthcheck", "pull"),
        "O Ollama não respondeu. Confira o nome do modelo no preset e tente novamente.",
    ),
)


def friendly_error_hint(message: str) -> str:
    """Return a short, actionable pt-BR hint for a raw provisioning error message."""
    low = (message or "").lower()
    if not low:
        return ""
    for keywords, hint in _ERROR_HINTS:
        if any(kw in low for kw in keywords):
            return hint
    return "Algo deu errado ao iniciar. Veja os detalhes e tente novamente."


class SessionStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


class SessionStage(StrEnum):
    PROVISIONING = "provisioning"
    BOOTSTRAPPING = "bootstrapping"
    TUNNELING = "tunneling"
    HEALTHCHECK = "healthcheck"
    READY = "ready"
    STOPPING = "stopping"
    ERROR = "error"


@dataclass
class UsageSnapshot:
    balance: float | None = None
    usage_rate: float = 0.0
    active_assignments: int = 0
    raw: str = ""
    updated_at: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "balance": self.balance,
            "usage_rate": self.usage_rate,
            "active_assignments": self.active_assignments,
            "raw": self.raw,
            "updated_at": self.updated_at,
            "error": self.error,
        }


@dataclass(frozen=True)
class RemoteSession:
    session_name: str
    runtime_id: str
    hardware: str
    shape: str
    variant: str
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_name": self.session_name,
            "runtime_id": self.runtime_id,
            "hardware": self.hardware,
            "shape": self.shape,
            "variant": self.variant,
            "status": self.status,
        }


@dataclass(frozen=True)
class OllamaHealthResult:
    ok: bool
    endpoint: str = ""
    expected_model: str = ""
    models: list[str] = field(default_factory=list)
    detail: str = ""
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "endpoint": self.endpoint,
            "expected_model": self.expected_model,
            "models": list(self.models),
            "detail": self.detail,
            "checked_at": self.checked_at,
        }


@dataclass(frozen=True)
class ColabAuthStatus:
    """Snapshot of Colab CLI and SSH authentication readiness."""

    status: str = "unknown"
    auth_mode: str = "oauth2"
    ssh_key_found: bool = True
    detail: str = ""
    checked_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize the Colab auth status snapshot to a JSON-compatible dict."""
        return {
            "status": self.status,
            "auth_mode": self.auth_mode,
            "ssh_key_found": self.ssh_key_found,
            "detail": self.detail,
            "checked_at": self.checked_at,
        }


@dataclass
class ManagedSession:
    session_name: str
    preset_id: str | None
    preset_name: str
    gpu: str
    status: str = SessionStatus.STARTING
    stage: str = SessionStage.PROVISIONING
    failed_stage: str | None = None
    started_at: float = field(default_factory=time.time)
    last_activity_at: float = field(default_factory=time.time)
    last_ping_at: float = field(default_factory=time.time)
    idle_timeout_min: int = 30
    max_runtime_min: int = 0
    keep_alive: bool = False
    keep_alive_interval_min: int = 10
    local_port: int = 0
    remote_port: int = 0
    internal_tunnel_port: int = 0
    ollama_model: str = ""
    rate_per_hour: float = 0.0
    db_record_id: int | None = None
    error_message: str = ""
    started_by: str = ""
    active_connections: int = 0
    ollama_ready: bool = False
    public_host: str = "127.0.0.1"
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=250))
    ready_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    tunnel_proc: Any | None = field(default=None, repr=False)
    proxy_server: Any | None = field(default=None, repr=False)
    start_task: asyncio.Task[Any] | None = field(default=None, repr=False)
    _on_change: Callable[[], None] | None = field(default=None, repr=False)

    @property
    def ollama_base_url(self) -> str | None:
        if self.local_port <= 0:
            return None
        return f"http://{self.public_host}:{self.local_port}"

    @property
    def openai_base_url(self) -> str | None:
        if self.local_port <= 0:
            return None
        return f"http://{self.public_host}:{self.local_port}/v1"

    @property
    def tunnel_alive(self) -> bool:
        return bool(self.tunnel_proc and self.tunnel_proc.returncode is None)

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

    def mark_ready(self) -> None:
        self.status = SessionStatus.RUNNING
        self.stage = SessionStage.READY
        self.failed_stage = None
        self.ready_event.set()
        if self._on_change:
            self._on_change()

    def mark_error(self, message: str, failed_stage: str | None = None) -> None:
        if failed_stage is not None:
            self.failed_stage = failed_stage
        elif self.stage != SessionStage.ERROR:
            self.failed_stage = self.stage
        self.status = SessionStatus.ERROR
        self.stage = SessionStage.ERROR
        self.error_message = message
        self.ready_event.set()
        if self._on_change:
            self._on_change()

    def to_dict(self) -> dict[str, Any]:
        now = time.time()
        elapsed_sec = max(0.0, now - self.started_at)
        idle_sec = max(0.0, now - self.last_activity_at)
        idle_remaining_sec: float | None = None
        if self.idle_timeout_min > 0 and self.status == SessionStatus.RUNNING:
            idle_remaining_sec = max(0.0, self.idle_timeout_min * 60.0 - idle_sec)

        max_runtime_remaining_sec: float | None = None
        if self.max_runtime_min > 0 and self.status == SessionStatus.RUNNING:
            max_runtime_remaining_sec = max(0.0, self.max_runtime_min * 60.0 - elapsed_sec)

        est_units = round((elapsed_sec / 3600.0) * self.rate_per_hour, 4)
        return {
            "session_name": self.session_name,
            "preset_id": self.preset_id,
            "preset_name": self.preset_name,
            "gpu": self.gpu,
            "status": str(self.status),
            "stage": str(self.stage),
            "failed_stage": self.failed_stage,
            "started_at": self.started_at,
            "elapsed_sec": round(elapsed_sec, 1),
            "last_activity_at": self.last_activity_at,
            "idle_sec": round(idle_sec, 1),
            "idle_timeout_min": self.idle_timeout_min,
            "idle_remaining_sec": (
                round(idle_remaining_sec, 1) if idle_remaining_sec is not None else None
            ),
            "max_runtime_min": self.max_runtime_min,
            "max_runtime_remaining_sec": (
                round(max_runtime_remaining_sec, 1)
                if max_runtime_remaining_sec is not None
                else None
            ),
            "keep_alive": self.keep_alive,
            "keep_alive_interval_min": self.keep_alive_interval_min,
            "local_port": self.local_port,
            "remote_port": self.remote_port,
            "internal_tunnel_port": self.internal_tunnel_port,
            "ollama_model": self.ollama_model,
            "ollama_ready": self.ollama_ready,
            "ollama_base_url": self.ollama_base_url,
            "openai_base_url": self.openai_base_url,
            "active_connections": self.active_connections,
            "rate_per_hour": self.rate_per_hour,
            "estimated_units": est_units,
            "error_message": self.error_message,
            "error_hint": friendly_error_hint(self.error_message) if self.error_message else "",
            "started_by": self.started_by,
            "tunnel_alive": self.tunnel_alive,
            "logs": list(self.logs),
        }
