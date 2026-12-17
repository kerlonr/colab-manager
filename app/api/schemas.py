from __future__ import annotations

from pydantic import BaseModel, Field


class KeepAlivePayload(BaseModel):
    enabled: bool


class IdleTimeoutPayload(BaseModel):
    minutes: int = Field(ge=0)


class PresetsYamlPayload(BaseModel):
    content: str


class StartPresetPayload(BaseModel):
    """Optional configuration overrides when starting a Colab preset."""

    wait: bool | None = None
    timeout_sec: int | None = Field(default=None, ge=1)
    reuse_if_running: bool | None = None
    adopt_existing: bool | None = None
    idle_timeout_min: int | None = Field(default=None, ge=0)
    stop_on_error: bool = True


class AuthLoginPayload(BaseModel):
    """Payload for API-key session login."""

    api_key: str


class AuthStatusResponse(BaseModel):
    """Authentication status and active caller identity response."""

    auth_enabled: bool
    authenticated: bool
    subject: str | None = None
    auth_method: str | None = None
    google_oauth_enabled: bool
    colab_auth_mode: str


class ColabAuthResponse(BaseModel):
    """Colab CLI and SSH authentication diagnostic response."""

    status: str
    auth_mode: str
    ssh_key_found: bool = True
    detail: str = ""
    checked_at: float = 0.0


class HealthResponse(BaseModel):
    status: str
    version: str
