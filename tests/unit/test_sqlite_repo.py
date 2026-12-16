from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from app.domain.models import ManagedSession
from app.infra.sqlite_repo import SQLiteRepository


def test_sqlite_wal_history_and_managed_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "manager.db"
    repo = SQLiteRepository(db_path)
    repo.init_db()

    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"

    rec_id = repo.record_session_start("midas", "midas-batch-l4", "L4", 2.73)
    repo.update_session_rate(rec_id, 3.0)

    sess = ManagedSession(
        session_name="midas",
        preset_id="midas-batch-l4",
        preset_name="Midas Batch",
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
    )
    repo.save_managed_session(sess)
    rows = repo.list_managed_sessions()
    assert len(rows) == 1
    assert rows[0]["session_name"] == "midas"
    assert rows[0]["max_runtime_min"] == 120

    repo.record_session_end(rec_id, "midas", "manual", 3.0)
    history = repo.list_history(limit=10)
    assert len(history) == 1
    assert history[0]["status"] == "stopped"
    assert history[0]["stop_reason"] == "manual"
    assert repo.get_total_estimated_units() >= 0.0

    repo.delete_managed_session("midas")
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
