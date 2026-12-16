from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

import yaml
from pydantic import BaseModel, Field

BASE_DIR = Path(os.environ.get("COLAB_MANAGER_ROOT", Path(__file__).resolve().parent.parent))
PRESETS_PATH = Path(os.environ.get("COLAB_PRESETS_PATH", BASE_DIR / "presets.yaml"))
DATA_DIR = Path(os.environ.get("COLAB_DATA_DIR", BASE_DIR / "data"))
DB_PATH = DATA_DIR / "manager.db"


class PresetConfig(BaseModel):
    name: str
    description: str = ""
    session: str = "ia"
    gpu: str = "L4"  # T4, L4, G4, A100, H100, none
    high_mem: bool = False
    idle_timeout_min: int = Field(default=30, ge=0)
    keep_alive: bool = False
    keep_alive_interval_min: int = Field(default=10, ge=1)
    local_port: int = Field(default=11434, ge=0, le=65535)
    remote_port: int = Field(default=11434, ge=0, le=65535)
    ollama_model: str = ""
    ollama_context_length: int = Field(default=32768, ge=2048)
    bootstrap_script: str = ""


class PresetsFile(BaseModel):
    presets: Dict[str, PresetConfig] = Field(default_factory=dict)


def load_presets_raw() -> str:
    if not PRESETS_PATH.exists():
        return "presets: {}\n"
    return PRESETS_PATH.read_text(encoding="utf-8")


def load_presets() -> Dict[str, PresetConfig]:
    raw = load_presets_raw()
    data = yaml.safe_load(raw) or {}
    parsed = PresetsFile.model_validate(data)
    return parsed.presets


def save_presets_raw(content: str) -> Dict[str, PresetConfig]:
    data = yaml.safe_load(content) or {}
    parsed = PresetsFile.model_validate(data)
    PRESETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PRESETS_PATH.write_text(content, encoding="utf-8")
    return parsed.presets


def upsert_preset(preset_id: str, preset: PresetConfig) -> Dict[str, PresetConfig]:
    presets = load_presets()
    presets[preset_id] = preset
    payload = {"presets": {k: v.model_dump() for k, v in presets.items()}}
    PRESETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PRESETS_PATH.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return presets


def delete_preset(preset_id: str) -> Dict[str, PresetConfig]:
    presets = load_presets()
    if preset_id in presets:
        del presets[preset_id]
        payload = {"presets": {k: v.model_dump() for k, v in presets.items()}}
        PRESETS_PATH.write_text(
            yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    return presets
