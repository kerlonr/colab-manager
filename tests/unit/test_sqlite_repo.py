from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from app.domain.models import ManagedSession
from app.infra.sqlite_repo import SQLiteRepository


def test_sqlite_wal_history_and_managed_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "manager.db"
    repo = SQLiteRepository(db_path)
    repo.init_db()

    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"

    rec_id = repo.record_session_start("worker", "ollama-l4-batch", "L4", 2.73)
    repo.update_session_rate(rec_id, 3.0)

    sess = ManagedSession(
        session_name="worker",
        preset_id="ollama-l4-batch",
        preset_name="Batch L4",
        gpu="L4",
        status="running",
        stage="ready",
        idle_timeout_min=15,
        max_runtime_min=120,
        local_port=11434,
        remote_port=11434,
        internal_tunnel_port=21434,
        ollama_model="qwen3:14b",
        rate_per_hour=3.0,
        db_record_id=rec_id,
        failed_stage="healthcheck",
        error_message="Ollama down",
    )
    repo.save_managed_session(sess)
    rows = repo.list_managed_sessions()
    assert len(rows) == 1
    assert rows[0]["session_name"] == "worker"
    assert rows[0]["max_runtime_min"] == 120
    assert rows[0]["failed_stage"] == "healthcheck"
    assert rows[0]["error_message"] == "Ollama down"

    repo.record_session_end(rec_id, "worker", "manual", 3.0)
    history = repo.list_history(limit=10)
    assert len(history) == 1
    assert history[0]["status"] == "stopped"
    assert history[0]["stop_reason"] == "manual"
    assert repo.get_total_estimated_units() >= 0.0

    repo.delete_managed_session("worker")
    assert repo.list_managed_sessions() == []


def test_close_orphan_history_records(tmp_path: Path) -> None:
    repo = SQLiteRepository(tmp_path / "manager.db")
    repo.init_db()
    repo.record_session_start("orphan-a", None, "T4", 1.32)
    repo.record_session_start("alive-b", None, "L4", 2.73)
    time.sleep(0.01)

    closed = repo.close_orphan_history_records({"alive-b"})
    assert closed == 1
    items = repo.list_history(limit=10)
    by_name = {item["session_name"]: item for item in items}
    assert by_name["orphan-a"]["status"] == "stopped"
    assert by_name["orphan-a"]["stop_reason"] == "orphan_recovery"
    assert by_name["alive-b"]["status"] == "running"


def test_sqlite_connections_are_deterministically_closed(tmp_path: Path) -> None:
    repo = SQLiteRepository(tmp_path / "closing.db")
    opened: list[sqlite3.Connection] = []
    orig_connect = repo._connect

    def tracked_connect() -> sqlite3.Connection:
        conn = orig_connect()
        opened.append(conn)
        return conn

    repo._connect = tracked_connect  # type: ignore[method-assign]

    repo.init_db()
    rec_id = repo.record_session_start("s1", None, "L4", 2.0)
    repo.update_session_rate(rec_id, 2.5)
    sess = ManagedSession(
        session_name="s1",
        preset_id=None,
        preset_name="Custom",
        gpu="L4",
        db_record_id=rec_id,
    )
    repo.save_managed_session(sess)
    assert len(repo.list_managed_sessions()) == 1
    repo.record_session_end(rec_id, "s1", "manual", 2.5)
    assert len(repo.list_history()) == 1
    assert repo.get_total_estimated_units() >= 0.0
    assert repo.close_orphan_history_records(set()) == 0
    repo.delete_managed_session("s1")

    assert len(opened) == 10
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_sqlite_init_db_migrates_legacy_managed_sessions_idempotently(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE managed_sessions (
                session_name TEXT PRIMARY KEY,
                preset_id TEXT,
                preset_name TEXT NOT NULL,
                gpu TEXT NOT NULL,
                status TEXT NOT NULL,
                stage TEXT NOT NULL,
                started_at REAL NOT NULL,
                last_activity_at REAL NOT NULL,
                last_ping_at REAL NOT NULL,
                idle_timeout_min INTEGER NOT NULL DEFAULT 30,
                max_runtime_min INTEGER NOT NULL DEFAULT 0,
                keep_alive INTEGER NOT NULL DEFAULT 0,
                keep_alive_interval_min INTEGER NOT NULL DEFAULT 10,
                local_port INTEGER NOT NULL DEFAULT 0,
                remote_port INTEGER NOT NULL DEFAULT 0,
                internal_tunnel_port INTEGER NOT NULL DEFAULT 0,
                ollama_model TEXT NOT NULL DEFAULT '',
                rate_per_hour REAL NOT NULL DEFAULT 0.0,
                db_record_id INTEGER,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO managed_sessions (
                session_name, preset_id, preset_name, gpu, status, stage,
                started_at, last_activity_at, last_ping_at, updated_at
            ) VALUES ('legacy-1', NULL, 'Legacy', 'T4', 'running', 'ready', 1.0, 1.0, 1.0, 1.0)
            """
        )
        conn.commit()

    repo = SQLiteRepository(db_path)
    repo.init_db()
    repo.init_db()

    rows = repo.list_managed_sessions()
    assert len(rows) == 1
    assert rows[0]["session_name"] == "legacy-1"
    assert rows[0]["failed_stage"] == ""
    assert rows[0]["error_message"] == ""

    repo.save_managed_session(
        ManagedSession(
            session_name="legacy-1",
            preset_id=None,
            preset_name="Legacy",
            gpu="T4",
            status="error",
            stage="error",
            failed_stage="tunneling",
            error_message="SSH failed",
        )
    )
    updated = repo.list_managed_sessions()
    assert updated[0]["failed_stage"] == "tunneling"
    assert updated[0]["error_message"] == "SSH failed"
