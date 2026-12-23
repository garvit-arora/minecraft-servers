"""SQLite persistence for desired state, jobs, crash history, and backups.

Only the controller process writes to this database. The uploader writes atomic
receipt JSON files into the receipts directory, which the controller ingests.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
import json
import sqlite3
import threading
import uuid


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


class StateStore:
    """Thread-safe SQLite state store with explicit transactions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
        with self._tx() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    detail TEXT,
                    error TEXT,
                    result_json TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS backups (
                    backup_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    paper_build TEXT,
                    world_name TEXT,
                    archive_name TEXT NOT NULL,
                    archive_size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    local_present INTEGER NOT NULL DEFAULT 1,
                    upload_status TEXT NOT NULL DEFAULT 'pending',
                    remote_path TEXT,
                    verified_at TEXT,
                    last_error TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS restart_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )
            # Default desired state is 'stopped' until explicitly started.
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('desired_state', 'stopped')"
            )

    # --- Desired state & meta ---

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_desired_state(self) -> str:
        return self.get_meta("desired_state", "stopped") or "stopped"

    def set_desired_state(self, state: str) -> None:
        if state not in {"running", "stopped"}:
            raise ValueError(f"Invalid desired state: {state}")
        self.set_meta("desired_state", state)

    def get_hold_reason(self) -> str | None:
        val = self.get_meta("hold_reason", "")
        return val or None

    def set_hold_reason(self, reason: str | None) -> None:
        self.set_meta("hold_reason", reason or "")

    # --- Restart / crash rate limiting ---

    def record_restart(self, reason: str, ts: float | None = None) -> None:
        now = utc_now_ts() if ts is None else ts
        with self._tx() as conn:
            conn.execute("INSERT INTO restart_events (ts, reason) VALUES (?, ?)", (now, reason))

    def count_recent_restarts(self, window_sec: int, now_ts: float | None = None) -> int:
        now = utc_now_ts() if now_ts is None else now_ts
        cutoff = now - window_sec
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM restart_events WHERE ts >= ?",
                (cutoff,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def clear_restart_events(self) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM restart_events")

    # --- Jobs ---

    def create_job(self, kind: str, detail: str = "") -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        now = utc_now_iso()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO jobs (id, kind, status, created_at, updated_at, detail)
                VALUES (?, ?, 'queued', ?, ?, ?)
                """,
                (job_id, kind, now, now, detail),
            )
        return self.get_job(job_id)  # type: ignore[return-value]

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        detail: str | None = None,
        error: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, updated_at = ?, detail = ?, error = ?, result_json = ?
                WHERE id = ?
                """,
                (
                    status if status is not None else row["status"],
                    now,
                    detail if detail is not None else row["detail"],
                    error if error is not None else row["error"],
                    json.dumps(result) if result is not None else row["result_json"],
                    job_id,
                ),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return None
            return self._row_to_job(row)

    def get_active_job(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return self._row_to_job(row) if row else None

    def mark_stale_jobs_failed(self) -> int:
        now = utc_now_iso()
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'failed', updated_at = ?, error = 'Interrupted by controller restart'
                WHERE status IN ('queued', 'running')
                """,
                (now,),
            )
            return cur.rowcount

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "kind": row["kind"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "detail": row["detail"] or "",
            "error": row["error"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
        }

    # --- Backups ---

    def record_backup(
        self,
        *,
        backup_id: str,
        created_at: str,
        reason: str,
        paper_build: str,
        world_name: str,
        archive_name: str,
        archive_size: int,
        sha256: str,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO backups (
                    backup_id, created_at, reason, paper_build, world_name,
                    archive_name, archive_size, sha256, local_present, upload_status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'pending')
                ON CONFLICT(backup_id) DO UPDATE SET
                    archive_size = excluded.archive_size,
                    sha256 = excluded.sha256,
                    local_present = 1
                """,
                (
                    backup_id,
                    created_at,
                    reason,
                    paper_build,
                    world_name,
                    archive_name,
                    archive_size,
                    sha256,
                ),
            )

    def apply_upload_receipt(self, receipt: dict[str, Any]) -> bool:
        backup_id = receipt.get("backup_id")
        if not backup_id:
            return False
        status = str(receipt.get("status", "failed"))
        if status not in {"verified", "failed", "pending"}:
            status = "failed"
        remote_path = receipt.get("remote_path")
        verified_at = receipt.get("verified_at")
        last_error = receipt.get("error")
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE backups
                SET upload_status = ?,
                    remote_path = COALESCE(?, remote_path),
                    verified_at = COALESCE(?, verified_at),
                    last_error = ?
                WHERE backup_id = ?
                """,
                (status, remote_path, verified_at, last_error, backup_id),
            )
            return cur.rowcount > 0

    def list_backups(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM backups ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_last_verified_backup(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM backups
                WHERE upload_status = 'verified' AND verified_at IS NOT NULL
                ORDER BY verified_at DESC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row else None

    def get_last_local_backup(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM backups ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def mark_local_removed(self, backup_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE backups SET local_present = 0 WHERE backup_id = ?",
                (backup_id,),
            )
