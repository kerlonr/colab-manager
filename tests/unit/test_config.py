from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import PresetConfig, PresetsStore, Settings


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COLAB_MANAGER_ROOT", str(tmp_path))
    monkeypatch.setenv("COLAB_MANAGER_API_KEY", "  my-secret  ")
    monkeypatch.setenv("COLAB_PUBLIC_HOST", "127.0.0.1")
    monkeypatch.setenv("COLAB_READY_TIMEOUT_SEC", "300")

    cfg = Settings.from_env()
    assert cfg.root_dir == tmp_path
    assert cfg.presets_path == tmp_path / "presets.yaml"
    assert cfg.data_dir == tmp_path / "data"
    assert cfg.db_path == tmp_path / "data" / "manager.db"
    assert cfg.api_key == "my-secret"
    assert cfg.default_ready_timeout_sec == 300


def test_preset_config_validation_and_gpu_normalization() -> None:
    preset = PresetConfig(
        name="My Preset",
        session="midas_batch-01",
        gpu="l4",
        ollama_model="qwen3-coder:30b",
    )
    assert preset.gpu == "L4"
    assert preset.max_runtime_min == 0
    assert preset.ready_timeout_sec == 420
    assert preset.keep_alive_interval_min == 10

    cpu = PresetConfig(name="CPU", session="cpu1", gpu="NONE", ollama_model="")
    assert cpu.gpu == "none"

    with pytest.raises(ValidationError):
        PresetConfig(name="Bad GPU", session="ok", gpu="RTX4090")

    with pytest.raises(ValidationError):
        PresetConfig(name="Bad Session", session="-invalid")

    with pytest.raises(ValidationError):
        PresetConfig(name="Bad Session Space", session="has space")

    with pytest.raises(ValidationError):
        PresetConfig(
            name="Injection",
            session="ok",
            ollama_model="qwen3; rm -rf /",
        )


def test_presets_store_atomic_crud(tmp_path: Path) -> None:
    store = PresetsStore(tmp_path / "presets.yaml")
    assert store.load() == {}
    assert store.load_raw() == "presets: {}\n"

    p1 = PresetConfig(
        name="Midas",
        session="midas",
        gpu="L4",
        max_runtime_min=120,
        ollama_model="qwen3:14b",
    )
    presets = store.upsert("midas-batch-l4", p1)
    assert "midas-batch-l4" in presets
    assert presets["midas-batch-l4"].max_runtime_min == 120

    # Invalid save_raw must not corrupt existing presets.yaml
    with pytest.raises(ValidationError):
        store.save_raw("presets:\n  bad:\n    session: 'invalid space'\n")
    assert "midas-batch-l4" in store.load()

    # No leftover temp files in directory
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".presets-")]
    assert leftovers == []

    remaining = store.delete("midas-batch-l4")
    assert remaining == {}


def test_repo_presets_yaml_has_midas_max_runtime() -> None:
    repo_presets = Path(__file__).resolve().parents[2] / "presets.yaml"
    presets = PresetsStore(repo_presets).load()
    assert presets["midas-batch-l4"].max_runtime_min == 120
    assert presets["ollama-l4-coder"].max_runtime_min == 0
    assert presets["ollama-t4-economico"].max_runtime_min == 0
    assert presets["sandbox-cpu"].max_runtime_min == 0
