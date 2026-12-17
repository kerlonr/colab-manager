from __future__ import annotations

import contextlib
import sqlite3
import time
from pathlib import Path
from typing import Any

from app.domain.models import ManagedSession


class SQLiteRepository:
    """SQLite persistence for session history and managed session state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_name TEXT NOT NULL,
                    preset_id TEXT,
                    gpu TEXT,
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    duration_sec REAL,
                    rate_per_hour REAL DEFAULT 0.0,
                    estimated_units REAL DEFAULT 0.0,
                    stop_reason TEXT,
                    status TEXT NOT NULL DEFAULT 'running'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS managed_sessions (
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
            conn.commit()

    def record_session_start(
        self,
        session_name: str,
        preset_id: str | None,
        gpu: str,
        rate_per_hour: float = 0.0,
    ) -> int:
        now = time.time()
        with contextlib.closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO session_history (
                    session_name, preset_id, gpu, started_at, rate_per_hour, status
                ) VALUES (?, ?, ?, ?, ?, 'running')
                """,
                (session_name, preset_id, gpu, now, rate_per_hour),
            )
            conn.commit()
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def update_session_rate(self, record_id: int, rate_per_hour: float) -> None:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE session_history SET rate_per_hour = ? WHERE id = ?",
                (rate_per_hour, record_id),
            )
            conn.commit()

    def record_session_end(
        self,
        record_id: int | None,
        session_name: str,
        stop_reason: str,
        rate_per_hour: float = 0.0,
    ) -> None:
        now = time.time()
        with contextlib.closing(self._connect()) as conn, conn:
            if record_id is not None:
                row = conn.execute(
                    "SELECT started_at, rate_per_hour FROM session_history WHERE id = ?",
                    (record_id,),
                ).fetchone()
                if row:
                    started_at, saved_rate = row
                    eff_rate = rate_per_hour or saved_rate or 0.0
                    duration = max(0.0, now - started_at)
                    est_units = round((duration / 3600.0) * eff_rate, 4)
                    conn.execute(
                        """
                        UPDATE session_history
                        SET ended_at = ?, duration_sec = ?, rate_per_hour = ?,
                            estimated_units = ?, stop_reason = ?, status = 'stopped'
                        WHERE id = ?
                        """,
                        (now, duration, eff_rate, est_units, stop_reason, record_id),
                    )
                    conn.commit()
                    return

            rows = conn.execute(
                "SELECT id, started_at, rate_per_hour FROM session_history "
                "WHERE session_name = ? AND status = 'running'",
                (session_name,),
            ).fetchall()
            for rid, started_at, saved_rate in rows:
                eff_rate = rate_per_hour or saved_rate or 0.0
                duration = max(0.0, now - started_at)
                est_units = round((duration / 3600.0) * eff_rate, 4)
                conn.execute(
                    """
                    UPDATE session_history
                    SET ended_at = ?, duration_sec = ?, rate_per_hour = ?,
                        estimated_units = ?, stop_reason = ?, status = 'stopped'
                    WHERE id = ?
                    """,
                    (now, duration, eff_rate, est_units, stop_reason, rid),
                )
            conn.commit()

    def close_orphan_history_records(
        self, active_session_names: set[str], stop_reason: str = "orphan_recovery"
    ) -> int:
        now = time.time()
        closed = 0
        with contextlib.closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT id, session_name, started_at, rate_per_hour "
                "FROM session_history WHERE status = 'running'"
            ).fetchall()
            for rid, sname, started_at, saved_rate in rows:
                if sname in active_session_names:
                    continue
                eff_rate = saved_rate or 0.0
                duration = max(0.0, now - started_at)
                est_units = round((duration / 3600.0) * eff_rate, 4)
                conn.execute(
                    """
                    UPDATE session_history
                    SET ended_at = ?, duration_sec = ?, rate_per_hour = ?,
                        estimated_units = ?, stop_reason = ?, status = 'stopped'
                    WHERE id = ?
                    """,
                    (now, duration, eff_rate, est_units, stop_reason, rid),
                )
                closed += 1
            conn.commit()
        return closed

    def list_history(self, limit: int = 30) -> list[dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT * FROM session_history
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_total_estimated_units(self) -> float:
        with contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(estimated_units), 0.0) "
                "FROM session_history WHERE status = 'stopped'"
            ).fetchone()
            return round(float(row[0] if row else 0.0), 4)

    def save_managed_session(self, session: ManagedSession) -> None:
        now = time.time()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO managed_sessions (
                    session_name, preset_id, preset_name, gpu, status, stage,
                    started_at, last_activity_at, last_ping_at, idle_timeout_min,
                    max_runtime_min, keep_alive, keep_alive_interval_min,
                    local_port, remote_port, internal_tunnel_port, ollama_model,
                    rate_per_hour, db_record_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_name) DO UPDATE SET
                    preset_id = excluded.preset_id,
                    preset_name = excluded.preset_name,
                    gpu = excluded.gpu,
                    status = excluded.status,
                    stage = excluded.stage,
                    started_at = excluded.started_at,
                    last_activity_at = excluded.last_activity_at,
                    last_ping_at = excluded.last_ping_at,
                    idle_timeout_min = excluded.idle_timeout_min,
                    max_runtime_min = excluded.max_runtime_min,
                    keep_alive = excluded.keep_alive,
                    keep_alive_interval_min = excluded.keep_alive_interval_min,
                    local_port = excluded.local_port,
                    remote_port = excluded.remote_port,
                    internal_tunnel_port = excluded.internal_tunnel_port,
                    ollama_model = excluded.ollama_model,
                    rate_per_hour = excluded.rate_per_hour,
                    db_record_id = excluded.db_record_id,
                    updated_at = excluded.updated_at
                """,
                (
                    session.session_name,
                    session.preset_id,
                    session.preset_name,
                    session.gpu,
                    str(session.status),
                    str(session.stage),
                    session.started_at,
                    session.last_activity_at,
                    session.last_ping_at,
                    session.idle_timeout_min,
                    session.max_runtime_min,
                    1 if session.keep_alive else 0,
                    session.keep_alive_interval_min,
                    session.local_port,
                    session.remote_port,
                    session.internal_tunnel_port,
                    session.ollama_model,
                    session.rate_per_hour,
                    session.db_record_id,
                    now,
                ),
            )
            conn.commit()

    def delete_managed_session(self, session_name: str) -> None:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "DELETE FROM managed_sessions WHERE session_name = ?",
                (session_name,),
            )
            conn.commit()

    def list_managed_sessions(self) -> list[dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM managed_sessions ORDER BY started_at ASC").fetchall()
            return [dict(r) for r in rows]
