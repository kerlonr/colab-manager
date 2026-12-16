from __future__ import annotations

from pydantic import BaseModel, Field


class KeepAlivePayload(BaseModel):
    enabled: bool


class IdleTimeoutPayload(BaseModel):
    minutes: int = Field(ge=0)


class PresetsYamlPayload(BaseModel):
    content: str


class StartPresetPayload(BaseModel):
    wait: bool | None = None
    timeout_sec: int | None = Field(default=None, ge=1)
    reuse_if_running: bool | None = None
    adopt_existing: bool | None = None
    idle_timeout_min: int | None = Field(default=None, ge=0)


class HealthResponse(BaseModel):
    status: str
    version: str
