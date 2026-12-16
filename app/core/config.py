from __future__ import annotations

import contextlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator

SESSION_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
PRESET_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
OLLAMA_MODEL_RE = re.compile(r"^[a-zA-Z0-9._:/@-]{1,128}$")
ALLOWED_GPUS = {
    "t4": "T4",
    "l4": "L4",
    "g4": "G4",
    "a100": "A100",
    "h100": "H100",
    "none": "none",
}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


@dataclass(frozen=True)
class Settings:
    """Runtime configuration loaded from environment variables."""

    root_dir: Path
    presets_path: Path
    data_dir: Path
    db_path: Path
    static_dir: Path
    api_key: str = ""
    colab_bin: str = ""
    public_host: str = "127.0.0.1"
    proxy_bind_host: str = "0.0.0.0"
    control_socket_dir: Path = Path("/tmp")
    monitor_interval_sec: float = 15.0
    colab_sync_ticks: int = 3
    provision_timeout_sec: float = 180.0
    bootstrap_timeout_sec: float = 420.0
    default_ready_timeout_sec: int = 420
    healthcheck_timeout_sec: float = 60.0
    health_poll_interval_sec: float = 2.0
    health_probe_timeout_sec: float = 5.0
    tunnel_startup_delay_sec: float = 1.5

    @classmethod
    def from_env(cls) -> Settings:
        default_root = Path(__file__).resolve().parent.parent.parent
        root_dir = Path(os.environ.get("COLAB_MANAGER_ROOT", str(default_root)))
        presets_path = Path(os.environ.get("COLAB_PRESETS_PATH", str(root_dir / "presets.yaml")))
        data_dir = Path(os.environ.get("COLAB_DATA_DIR", str(root_dir / "data")))
        db_path = Path(os.environ.get("COLAB_DB_PATH", str(data_dir / "manager.db")))
        default_static = Path(__file__).resolve().parent.parent / "web" / "static"
        static_dir = Path(os.environ.get("COLAB_STATIC_DIR", str(default_static)))
        control_dir = Path(os.environ.get("COLAB_SSH_CONTROL_DIR", "/tmp"))

        return cls(
            root_dir=root_dir,
            presets_path=presets_path,
            data_dir=data_dir,
            db_path=db_path,
            static_dir=static_dir,
            api_key=os.environ.get("COLAB_MANAGER_API_KEY", "").strip(),
            colab_bin=os.environ.get("COLAB_BIN", "").strip(),
            public_host=os.environ.get("COLAB_PUBLIC_HOST", "127.0.0.1").strip() or "127.0.0.1",
            proxy_bind_host=os.environ.get("COLAB_PROXY_HOST", "0.0.0.0").strip() or "0.0.0.0",
            control_socket_dir=control_dir,
            monitor_interval_sec=max(0.05, _env_float("COLAB_MONITOR_INTERVAL_SEC", 15.0)),
            colab_sync_ticks=max(1, _env_int("COLAB_SYNC_TICKS", 3)),
            provision_timeout_sec=max(1.0, _env_float("COLAB_PROVISION_TIMEOUT_SEC", 180.0)),
            bootstrap_timeout_sec=max(1.0, _env_float("COLAB_BOOTSTRAP_TIMEOUT_SEC", 420.0)),
            default_ready_timeout_sec=max(1, _env_int("COLAB_READY_TIMEOUT_SEC", 420)),
            healthcheck_timeout_sec=max(0.5, _env_float("COLAB_HEALTHCHECK_TIMEOUT_SEC", 60.0)),
            health_poll_interval_sec=max(0.05, _env_float("COLAB_HEALTH_POLL_INTERVAL_SEC", 2.0)),
            health_probe_timeout_sec=max(0.5, _env_float("COLAB_HEALTH_PROBE_TIMEOUT_SEC", 5.0)),
            tunnel_startup_delay_sec=max(0.0, _env_float("COLAB_TUNNEL_STARTUP_DELAY_SEC", 1.5)),
        )


class PresetConfig(BaseModel):
    """Validated preset definition for a Colab runtime."""

    name: str
    description: str = ""
    session: str = "ia"
    gpu: str = "L4"
    high_mem: bool = False
    idle_timeout_min: int = Field(default=30, ge=0)
    max_runtime_min: int = Field(default=0, ge=0)
    keep_alive: bool = False
    keep_alive_interval_min: int = Field(default=10, ge=1)
    local_port: int = Field(default=11434, ge=0, le=65535)
    remote_port: int = Field(default=11434, ge=0, le=65535)
    ollama_model: str = ""
    ollama_context_length: int = Field(default=32768, ge=2048)
    bootstrap_script: str = ""
    ready_timeout_sec: int = Field(default=420, ge=1)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Preset name cannot be empty.")
        return cleaned

    @field_validator("session")
    @classmethod
    def validate_session(cls, value: str) -> str:
        cleaned = value.strip()
        if not SESSION_NAME_RE.match(cleaned):
            raise ValueError("Invalid session name. Must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$.")
        return cleaned

    @field_validator("gpu")
    @classmethod
    def normalize_gpu(cls, value: str) -> str:
        normalized = ALLOWED_GPUS.get(value.strip().lower())
        if normalized is None:
            raise ValueError("Invalid GPU. Expected one of: T4, L4, G4, A100, H100, none.")
        return normalized

    @field_validator("ollama_model")
    @classmethod
    def validate_ollama_model(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not OLLAMA_MODEL_RE.match(cleaned):
            raise ValueError("Invalid ollama_model. Must match ^[a-zA-Z0-9._:/@-]{1,128}$.")
        return cleaned


class PresetsFile(BaseModel):
    """Top-level schema of presets.yaml."""

    presets: dict[str, PresetConfig] = Field(default_factory=dict)


class PresetsStore:
    """Thread/process-safe atomic YAML storage for presets."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load_raw(self) -> str:
        if not self.path.exists():
            return "presets: {}\n"
        return self.path.read_text(encoding="utf-8")

    def load(self) -> dict[str, PresetConfig]:
        raw = self.load_raw()
        data = yaml.safe_load(raw)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("presets.yaml root must be a YAML mapping.")
        parsed = PresetsFile.model_validate(data)
        return parsed.presets

    def _atomic_write(self, content: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".presets-",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
            raise

    def save_raw(self, content: str) -> dict[str, PresetConfig]:
        data = yaml.safe_load(content)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("presets.yaml root must be a YAML mapping.")
        parsed = PresetsFile.model_validate(data)
        self._atomic_write(content)
        return parsed.presets

    def upsert(self, preset_id: str, preset: PresetConfig) -> dict[str, PresetConfig]:
        cleaned_id = preset_id.strip()
        if not PRESET_ID_RE.match(cleaned_id):
            raise ValueError("Invalid preset_id. Must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$.")
        presets = self.load()
        presets[cleaned_id] = preset
        payload = {"presets": {k: v.model_dump() for k, v in presets.items()}}
        self._atomic_write(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))
        return presets

    def delete(self, preset_id: str) -> dict[str, PresetConfig]:
        presets = self.load()
        if preset_id in presets:
            del presets[preset_id]
            payload = {"presets": {k: v.model_dump() for k, v in presets.items()}}
            self._atomic_write(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))
        return presets
