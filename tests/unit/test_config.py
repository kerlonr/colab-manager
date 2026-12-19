from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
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
    assert cfg.api_keys == {"default": "my-secret"}
    assert cfg.auth_enabled is True
    assert cfg.google_oauth_enabled is False
    assert cfg.colab_auth_mode == "oauth2"
    assert cfg.session_ttl_sec == 86400
    assert cfg.default_ready_timeout_sec == 300


def test_settings_multiple_api_keys_and_oauth_from_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("COLAB_MANAGER_ROOT", str(tmp_path))
    monkeypatch.setenv("COLAB_MANAGER_API_KEY", "legacy-key")
    monkeypatch.setenv(
        "COLAB_MANAGER_API_KEYS",
        "  worker : sec-worker , maestri:sec:with:colons , malformed , :no_name , no_secret: , ",
    )
    monkeypatch.setenv("COLAB_SESSION_SECRET", "  super-session-secret  ")
    monkeypatch.setenv("COLAB_SESSION_TTL_SEC", "3600")
    monkeypatch.setenv("COLAB_AUTH_MODE", " ADC ")
    monkeypatch.setenv("COLAB_GOOGLE_CLIENT_ID", "  cid-123  ")
    monkeypatch.setenv("COLAB_GOOGLE_CLIENT_SECRET", "  csec-456  ")
    monkeypatch.setenv("COLAB_GOOGLE_REDIRECT_URI", " https://colab.local/auth/callback ")
    monkeypatch.setenv(
        "COLAB_ALLOWED_EMAILS", " Alice@Example.com , bob@example.com, alice@example.com "
    )

    cfg = Settings.from_env()
    assert cfg.api_key == "legacy-key"
    assert cfg.api_keys == {
        "default": "legacy-key",
        "worker": "sec-worker",
        "maestri": "sec:with:colons",
    }
    assert cfg.session_secret == "super-session-secret"
    assert cfg.session_ttl_sec == 3600
    assert cfg.colab_auth_mode == "adc"
    assert cfg.google_client_id == "cid-123"
    assert cfg.google_client_secret == "csec-456"
    assert cfg.google_redirect_uri == "https://colab.local/auth/callback"
    assert cfg.allowed_emails == ("alice@example.com", "bob@example.com")
    assert cfg.google_oauth_enabled is True
    assert cfg.auth_enabled is True


def test_settings_auth_enabled_google_only_and_invalid_auth_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("COLAB_MANAGER_ROOT", str(tmp_path))
    monkeypatch.delenv("COLAB_MANAGER_API_KEY", raising=False)
    monkeypatch.delenv("COLAB_MANAGER_API_KEYS", raising=False)
    monkeypatch.setenv("COLAB_GOOGLE_CLIENT_ID", "cid-only")
    monkeypatch.delenv("COLAB_GOOGLE_CLIENT_SECRET", raising=False)

    partial_oauth = Settings.from_env()
    assert partial_oauth.google_oauth_enabled is False
    assert partial_oauth.auth_enabled is False

    monkeypatch.setenv("COLAB_GOOGLE_CLIENT_SECRET", "csec-ok")
    full_oauth = Settings.from_env()
    assert full_oauth.google_oauth_enabled is True
    assert full_oauth.auth_enabled is True

    monkeypatch.setenv("COLAB_AUTH_MODE", "kerberos")
    with pytest.raises(ValueError, match="colab_auth_mode"):
        Settings.from_env()

    with pytest.raises(ValueError, match="colab_auth_mode"):
        Settings(
            root_dir=tmp_path,
            presets_path=tmp_path / "presets.yaml",
            data_dir=tmp_path / "data",
            db_path=tmp_path / "data" / "manager.db",
            static_dir=tmp_path / "static",
            colab_auth_mode="invalid-mode",
        )


def test_preset_config_validation_and_gpu_normalization() -> None:
    preset = PresetConfig(
        name="My Preset",
        session="worker_batch-01",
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
        name="Worker",
        session="worker",
        gpu="L4",
        max_runtime_min=120,
        ollama_model="qwen3:14b",
    )
    presets = store.upsert("ollama-l4-batch", p1)
    assert "ollama-l4-batch" in presets
    assert presets["ollama-l4-batch"].max_runtime_min == 120

    # Invalid save_raw must not corrupt existing presets.yaml
    with pytest.raises(ValidationError):
        store.save_raw("presets:\n  bad:\n    session: 'invalid space'\n")
    assert "ollama-l4-batch" in store.load()

    # No leftover temp files in directory
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".presets-")]
    assert leftovers == []

    remaining = store.delete("ollama-l4-batch")
    assert remaining == {}


def test_presets_store_concurrent_writes_preserve_all_updates(tmp_path: Path) -> None:
    store = PresetsStore(tmp_path / "presets.yaml")
    total = 20

    def _write_one(idx: int) -> None:
        preset = PresetConfig(
            name=f"Preset {idx}",
            session=f"sess_{idx}",
            gpu="T4",
        )
        store.upsert(f"preset-{idx}", preset)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_write_one, range(total)))

    loaded = store.load()
    assert len(loaded) == total
    for idx in range(total):
        assert f"preset-{idx}" in loaded
        assert loaded[f"preset-{idx}"].session == f"sess_{idx}"

    def _delete_even(idx: int) -> None:
        if idx % 2 == 0:
            store.delete(f"preset-{idx}")
        else:
            store.load()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_delete_even, range(total)))

    remaining = store.load()
    assert sorted(remaining.keys()) == sorted(f"preset-{i}" for i in range(1, total, 2))


def test_repo_presets_yaml_loads_valid_presets() -> None:
    repo_presets = Path(__file__).resolve().parents[2] / "presets.yaml"
    presets = PresetsStore(repo_presets).load()
    assert presets["ollama-l4-batch"].max_runtime_min == 180
    assert presets["ollama-t4-interactive"].max_runtime_min == 240
    assert presets["cpu-shell"].max_runtime_min == 120
    assert presets["cpu-shell"].gpu == "none"


def test_settings_default_proxy_host_and_env_example_open_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for key in list(os.environ):
        if key.startswith("COLAB_"):
            monkeypatch.delenv(key, raising=False)

    default_settings = Settings(
        root_dir=tmp_path,
        presets_path=tmp_path / "presets.yaml",
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "manager.db",
        static_dir=tmp_path / "static",
    )
    assert default_settings.proxy_bind_host == "127.0.0.1"

    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    for raw_line in env_example.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        monkeypatch.setenv(key.strip(), value.strip())

    cfg = Settings.from_env()
    assert cfg.proxy_bind_host == "127.0.0.1"
    assert cfg.api_key == ""
    assert cfg.api_keys == {}
    assert cfg.session_secret == ""
    assert cfg.auth_enabled is False
