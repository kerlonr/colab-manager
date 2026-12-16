from __future__ import annotations

import sqlite3
import time
from typing import Any, Dict, List, Optional

from .config import DATA_DIR, DB_PATH


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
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
        conn.commit()


def record_session_start(
    session_name: str,
    preset_id: Optional[str],
    gpu: str,
    rate_per_hour: float = 0.0,
) -> int:
    now = time.time()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO session_history (
                session_name, preset_id, gpu, started_at, rate_per_hour, status
            ) VALUES (?, ?, ?, ?, ?, 'running')
            """,
            (session_name, preset_id, gpu, now, rate_per_hour),
        )
        conn.commit()
        return int(cur.lastrowid)


def update_session_rate(record_id: int, rate_per_hour: float) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE session_history SET rate_per_hour = ? WHERE id = ?",
            (rate_per_hour, record_id),
        )
        conn.commit()


def record_session_end(
    record_id: Optional[int],
    session_name: str,
    stop_reason: str,
    rate_per_hour: float = 0.0,
) -> None:
    now = time.time()
    with sqlite3.connect(DB_PATH) as conn:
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
        # Fallback: close any still-running row for this session
        rows = conn.execute(
            "SELECT id, started_at, rate_per_hour FROM session_history WHERE session_name = ? AND status = 'running'",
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


def list_history(limit: int = 30) -> List[Dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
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


def get_total_estimated_units() -> float:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(estimated_units), 0.0) FROM session_history WHERE status = 'stopped'"
        ).fetchone()
        return round(float(row[0] if row else 0.0), 4)
