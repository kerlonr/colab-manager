from __future__ import annotations

import contextlib
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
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
ALLOWED_COLAB_AUTH_MODES = frozenset({"oauth2", "adc"})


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


def _parse_api_keys(raw_keys: str, legacy_key: str = "") -> dict[str, str]:
    """Parse named API keys from ``name:secret,...`` and merge legacy key."""
    parsed: dict[str, str] = {}
    if legacy_key:
        parsed["default"] = legacy_key
    for entry in raw_keys.split(","):
        cleaned = entry.strip()
        if not cleaned or ":" not in cleaned:
            continue
        name, secret = cleaned.split(":", 1)
        client_id = name.strip()
        secret_val = secret.strip()
        if client_id and secret_val:
            parsed[client_id] = secret_val
    return parsed


def _parse_allowed_emails(raw_emails: str) -> tuple[str, ...]:
    """Parse comma-separated allowed emails into a deduplicated lowercase tuple."""
    if not raw_emails.strip():
        return ()
    return tuple(dict.fromkeys(e.strip().lower() for e in raw_emails.split(",") if e.strip()))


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
    proxy_bind_host: str = "127.0.0.1"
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
    api_keys: dict[str, str] = field(default_factory=dict)
    session_secret: str = ""
    session_ttl_sec: int = 86400
    colab_auth_mode: str = "oauth2"
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    allowed_emails: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized_mode = self.colab_auth_mode.strip().lower()
        if normalized_mode not in ALLOWED_COLAB_AUTH_MODES:
            raise ValueError(
                f"Invalid colab_auth_mode {self.colab_auth_mode!r}. Expected 'oauth2' or 'adc'."
            )
        object.__setattr__(self, "colab_auth_mode", normalized_mode)
        normalized_emails = tuple(
            dict.fromkeys(e.strip().lower() for e in self.allowed_emails if e.strip())
        )
        object.__setattr__(self, "allowed_emails", normalized_emails)

    @property
    def google_oauth_enabled(self) -> bool:
        """Return True when Google OAuth client ID and secret are configured."""
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def auth_enabled(self) -> bool:
        """Return True when API key or Google OAuth authentication is enabled."""
        return bool(self.api_key or self.api_keys or self.google_oauth_enabled)

    @classmethod
    def from_env(cls) -> Settings:
        """Load runtime settings from process environment variables.

        Returns:
            Populated and validated Settings instance.

        Raises:
            ValueError: If COLAB_AUTH_MODE or numeric environment variables are invalid.
        """
        default_root = Path(__file__).resolve().parent.parent.parent
        root_dir = Path(os.environ.get("COLAB_MANAGER_ROOT", str(default_root)))
        presets_path = Path(os.environ.get("COLAB_PRESETS_PATH", str(root_dir / "presets.yaml")))
        data_dir = Path(os.environ.get("COLAB_DATA_DIR", str(root_dir / "data")))
        db_path = Path(os.environ.get("COLAB_DB_PATH", str(data_dir / "manager.db")))
        default_static = Path(__file__).resolve().parent.parent / "web" / "static"
        static_dir = Path(os.environ.get("COLAB_STATIC_DIR", str(default_static)))
        control_dir = Path(os.environ.get("COLAB_SSH_CONTROL_DIR", "/tmp"))

        api_key = os.environ.get("COLAB_MANAGER_API_KEY", "").strip()
        api_keys = _parse_api_keys(
            os.environ.get("COLAB_MANAGER_API_KEYS", ""),
            legacy_key=api_key,
        )
        raw_auth_mode = os.environ.get("COLAB_AUTH_MODE", "").strip()
        colab_auth_mode = raw_auth_mode.lower() if raw_auth_mode else "oauth2"
        allowed_emails = _parse_allowed_emails(os.environ.get("COLAB_ALLOWED_EMAILS", ""))

        return cls(
            root_dir=root_dir,
            presets_path=presets_path,
            data_dir=data_dir,
            db_path=db_path,
            static_dir=static_dir,
            api_key=api_key,
            colab_bin=(
                os.environ.get("COLAB_BIN", "").strip()
                or os.environ.get("COLAB_CLI_BIN", "").strip()
            ),
            public_host=os.environ.get("COLAB_PUBLIC_HOST", "127.0.0.1").strip() or "127.0.0.1",
            proxy_bind_host=(
                os.environ.get("COLAB_PROXY_HOST", "127.0.0.1").strip() or "127.0.0.1"
            ),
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
            api_keys=api_keys,
            session_secret=os.environ.get("COLAB_SESSION_SECRET", "").strip(),
            session_ttl_sec=max(1, _env_int("COLAB_SESSION_TTL_SEC", 86400)),
            colab_auth_mode=colab_auth_mode,
            google_client_id=os.environ.get("COLAB_GOOGLE_CLIENT_ID", "").strip(),
            google_client_secret=os.environ.get("COLAB_GOOGLE_CLIENT_SECRET", "").strip(),
            google_redirect_uri=os.environ.get("COLAB_GOOGLE_REDIRECT_URI", "").strip(),
            allowed_emails=allowed_emails,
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
        self._lock = threading.Lock()

    def _load_raw_unlocked(self) -> str:
        if not self.path.exists():
            return "presets: {}\n"
        return self.path.read_text(encoding="utf-8")

    def _load_unlocked(self) -> dict[str, PresetConfig]:
        raw = self._load_raw_unlocked()
        data = yaml.safe_load(raw)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("presets.yaml root must be a YAML mapping.")
        parsed = PresetsFile.model_validate(data)
        return parsed.presets

    def load_raw(self) -> str:
        """Read raw YAML contents from the presets file."""
        with self._lock:
            return self._load_raw_unlocked()

    def load(self) -> dict[str, PresetConfig]:
        """Load and validate all presets from disk."""
        with self._lock:
            return self._load_unlocked()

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
        """Validate and atomically persist raw YAML preset content.

        Args:
            content: Full YAML document content to validate and save.

        Returns:
            Validated mapping of preset identifiers to PresetConfig objects.

        Raises:
            ValueError: If the YAML root is not a mapping or validation fails.
        """
        with self._lock:
            data = yaml.safe_load(content)
            if data is None:
                data = {}
            if not isinstance(data, dict):
                raise ValueError("presets.yaml root must be a YAML mapping.")
            parsed = PresetsFile.model_validate(data)
            self._atomic_write(content)
            return parsed.presets

    def upsert(self, preset_id: str, preset: PresetConfig) -> dict[str, PresetConfig]:
        """Insert or update a preset atomically under a thread lock.

        Args:
            preset_id: Preset identifier slug.
            preset: Validated PresetConfig object to store.

        Returns:
            Updated mapping of all presets.

        Raises:
            ValueError: If preset_id does not match the allowed identifier pattern.
        """
        cleaned_id = preset_id.strip()
        if not PRESET_ID_RE.match(cleaned_id):
            raise ValueError("Invalid preset_id. Must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$.")
        with self._lock:
            presets = self._load_unlocked()
            presets[cleaned_id] = preset
            payload = {"presets": {k: v.model_dump() for k, v in presets.items()}}
            self._atomic_write(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))
            return presets

    def delete(self, preset_id: str) -> dict[str, PresetConfig]:
        """Delete a preset by identifier atomically under a thread lock.

        Args:
            preset_id: Preset identifier to remove if present.

        Returns:
            Updated mapping of remaining presets.
        """
        with self._lock:
            presets = self._load_unlocked()
            if preset_id in presets:
                del presets[preset_id]
                payload = {"presets": {k: v.model_dump() for k, v in presets.items()}}
                self._atomic_write(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))
            return presets
