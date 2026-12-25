"""SQLite paper journal: immutable forecast snapshots and official resolutions."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at TEXT NOT NULL,
    event_slug TEXT NOT NULL,
    city TEXT NOT NULL,
    station TEXT NOT NULL,
    market_date TEXT NOT NULL,
    market_title TEXT,
    local_timezone TEXT,
    lead TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_event_time
    ON snapshots(event_slug, fetched_at);
CREATE INDEX IF NOT EXISTS idx_snapshots_fetched
    ON snapshots(fetched_at);

CREATE TABLE IF NOT EXISTS resolutions (
    event_slug TEXT PRIMARY KEY,
    resolved_at TEXT NOT NULL,
    winning_market_id TEXT,
    winning_bracket TEXT,
    outcomes_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    summary_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_runs_job_time
    ON job_runs(job, finished_at);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on error, and always close on Windows."""
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path) -> None:
    with _connection(db_path) as conn:
        conn.executescript(SCHEMA)


def insert_snapshot(db_path: Path, payload: dict[str, Any]) -> int:
    event = payload["event"]
    with _connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO snapshots
                (fetched_at, event_slug, city, station, market_date,
                 market_title, local_timezone, lead, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["fetched_at"],
                event["slug"],
                event["city_name"],
                event["station"],
                event["market_date"],
                event["title"],
                event["timezone"],
                payload["distribution"]["lead"],
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            ),
        )
        return int(cursor.lastrowid)


def latest_snapshots(db_path: Path) -> list[dict[str, Any]]:
    with _connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT s.payload
            FROM snapshots s
            JOIN (
                SELECT event_slug, MAX(id) AS max_id
                FROM snapshots
                GROUP BY event_slug
            ) latest ON latest.max_id = s.id
            ORDER BY s.market_date, s.city
            """
        ).fetchall()
    return [json.loads(row["payload"]) for row in rows]


def get_snapshots_for_event(db_path: Path, event_slug: str) -> list[dict[str, Any]]:
    with _connection(db_path) as conn:
        rows = conn.execute(
            "SELECT payload FROM snapshots WHERE event_slug = ? ORDER BY fetched_at, id",
            (event_slug,),
        ).fetchall()
    return [json.loads(row["payload"]) for row in rows]


def recent_snapshots(db_path: Path, limit: int = 40) -> list[dict[str, Any]]:
    with _connection(db_path) as conn:
        rows = conn.execute(
            "SELECT id, payload FROM snapshots ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    result = []
    for row in rows:
        payload = json.loads(row["payload"])
        result.append({"id": row["id"], "payload": payload})
    return result


def snapshot_stats(db_path: Path) -> dict[str, Any]:
    with _connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS snapshots,
                   COUNT(DISTINCT event_slug) AS events,
                   MIN(fetched_at) AS first_fetch,
                   MAX(fetched_at) AS last_fetch
            FROM snapshots
            """
        ).fetchone()
        resolved = conn.execute("SELECT COUNT(*) AS n FROM resolutions").fetchone()["n"]
    return {
        "snapshots": int(row["snapshots"] or 0),
        "events": int(row["events"] or 0),
        "first_fetch": row["first_fetch"],
        "last_fetch": row["last_fetch"],
        "resolved": int(resolved or 0),
    }


def list_unresolved_slugs(db_path: Path) -> list[dict[str, Any]]:
    with _connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT s.event_slug, s.market_date, s.local_timezone
            FROM snapshots s
            LEFT JOIN resolutions r ON r.event_slug = s.event_slug
            WHERE r.event_slug IS NULL
            ORDER BY s.market_date
            """
        ).fetchall()
    return [dict(row) for row in rows]


def upsert_resolution(
    db_path: Path,
    *,
    event_slug: str,
    resolved_at: str,
    winning_market_id: str | None,
    winning_bracket: str | None,
    outcomes: dict[str, int],
) -> None:
    with _connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO resolutions
                (event_slug, resolved_at, winning_market_id, winning_bracket, outcomes_json)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(event_slug) DO UPDATE SET
                resolved_at=excluded.resolved_at,
                winning_market_id=excluded.winning_market_id,
                winning_bracket=excluded.winning_bracket,
                outcomes_json=excluded.outcomes_json
            """,
            (
                event_slug,
                resolved_at,
                winning_market_id,
                winning_bracket,
                json.dumps(outcomes, separators=(",", ":")),
            ),
        )


def get_resolutions(db_path: Path) -> dict[str, dict[str, Any]]:
    with _connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM resolutions ORDER BY resolved_at").fetchall()
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        item["outcomes"] = json.loads(item.pop("outcomes_json") or "{}")
        result[row["event_slug"]] = item
    return result


def get_latest_snapshot_for_event(db_path: Path, event_slug: str) -> dict | None:
    snapshots = get_snapshots_for_event(db_path, event_slug)
    return snapshots[-1] if snapshots else None


def record_job_run(
    db_path: Path,
    *,
    job: str,
    started_at: str,
    finished_at: str,
    ok: bool,
    summary: dict[str, Any],
) -> int:
    with _connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO job_runs (job, started_at, finished_at, ok, summary_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                job,
                started_at,
                finished_at,
                1 if ok else 0,
                json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
            ),
        )
        return int(cursor.lastrowid)


def _job_run_from_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["ok"] = bool(item.get("ok"))
    try:
        item["summary"] = json.loads(item.pop("summary_json") or "{}")
    except ValueError:
        item["summary"] = {}
    return item


def get_recent_job_runs(db_path: Path, limit: int = 20) -> list[dict[str, Any]]:
    with _connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM job_runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_job_run_from_row(row) for row in rows]


def get_latest_job_run(db_path: Path, job: str | None = None) -> dict[str, Any] | None:
    with _connection(db_path) as conn:
        if job:
            row = conn.execute(
                "SELECT * FROM job_runs WHERE job = ? ORDER BY id DESC LIMIT 1", (job,)
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()
    return _job_run_from_row(row) if row else None


def snapshot_index(db_path: Path) -> list[dict[str, Any]]:
    """Lightweight snapshot index used by journal compaction."""
    with _connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, event_slug, fetched_at, market_date, local_timezone
            FROM snapshots
            ORDER BY event_slug, fetched_at, id
            """
        ).fetchall()
    return [dict(row) for row in rows]


def delete_snapshots(db_path: Path, ids: list[int]) -> int:
    if not ids:
        return 0
    with _connection(db_path) as conn:
        before = conn.total_changes
        conn.executemany("DELETE FROM snapshots WHERE id = ?", [(int(i),) for i in ids])
        return conn.total_changes - before


def prune_job_runs(db_path: Path, keep: int = 200) -> int:
    """Keep only the newest `keep` job_runs rows; return rows removed."""
    if keep < 0:
        keep = 0
    with _connection(db_path) as conn:
        rows = conn.execute(
            "SELECT id FROM job_runs ORDER BY id DESC LIMIT -1 OFFSET ?", (keep,)
        ).fetchall()
        ids = [row["id"] for row in rows]
        if ids:
            conn.executemany("DELETE FROM job_runs WHERE id = ?", [(i,) for i in ids])
        return len(ids)


def compact_database_file(db_path: Path) -> None:
    """Reclaim free SQLite pages and checkpoint WAL before committing the DB to git."""
    conn = sqlite3.connect(str(db_path), timeout=20)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
