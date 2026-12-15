from __future__ import annotations

import fcntl
import os
import sqlite3
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional


class JobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    REPLIED = "REPLIED"
    ACKED = "ACKED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class JobRecord:
    message_id: str
    conversation_id: str
    sender: str
    status: JobStatus
    reply_message_id: str
    reply_text: str
    error: str
    updated_at: int


class StateLockError(RuntimeError):
    pass


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    message_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    status TEXT NOT NULL,
    reply_message_id TEXT NOT NULL DEFAULT '',
    reply_text TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    hub_conversation_id TEXT PRIMARY KEY,
    agy_conversation_id TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""


def _now_ts() -> int:
    return int(time.time())


class StateStore:
    def __init__(self, db_path: str | Path, acquire_lock: bool = True) -> None:
        self._db_path = Path(os.path.expanduser(str(db_path)))
        parent = self._db_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(parent, 0o700)

        self._lock_fd: Optional[int] = None
        if acquire_lock:
            lock_path = f"{self._db_path}.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                os.close(fd)
                raise StateLockError(
                    f"another bridge instance already holds lock {lock_path}"
                ) from exc
            self._lock_fd = fd

        self._conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        if getattr(self, "_conn", None) is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    def _row_to_job(self, row: sqlite3.Row) -> JobRecord:
        return JobRecord(
            message_id=row["message_id"],
            conversation_id=row["conversation_id"],
            sender=row["sender"],
            status=JobStatus(row["status"]),
            reply_message_id=row["reply_message_id"],
            reply_text=row["reply_text"],
            error=row["error"],
            updated_at=row["updated_at"],
        )

    def claim_or_get(self, message_id: str, conversation_id: str, sender: str) -> JobRecord:
        now = _now_ts()
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO jobs (
                    message_id, conversation_id, sender, status,
                    reply_message_id, reply_text, error, updated_at
                ) VALUES (?, ?, ?, ?, '', '', '', ?)
                """,
                (message_id, conversation_id, sender, JobStatus.PENDING.value, now),
            )
        row = self._conn.execute(
            "SELECT * FROM jobs WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        assert row is not None
        return self._row_to_job(row)

    def mark_running(self, message_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE message_id = ?",
                (JobStatus.RUNNING.value, _now_ts(), message_id),
            )

    def mark_replied(self, message_id: str, reply_message_id: str, reply_text: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE jobs
                SET status = ?, reply_message_id = ?, reply_text = ?, error = '', updated_at = ?
                WHERE message_id = ?
                """,
                (JobStatus.REPLIED.value, reply_message_id, reply_text, _now_ts(), message_id),
            )

    def mark_acked(self, message_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE message_id = ?",
                (JobStatus.ACKED.value, _now_ts(), message_id),
            )

    def mark_skipped(self, message_id: str, reason: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE jobs SET status = ?, error = ?, updated_at = ? WHERE message_id = ?",
                (JobStatus.SKIPPED.value, reason, _now_ts(), message_id),
            )

    def mark_failed(self, message_id: str, error: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE jobs SET status = ?, error = ?, updated_at = ? WHERE message_id = ?",
                (JobStatus.FAILED.value, error, _now_ts(), message_id),
            )

    def list_pending_acks(self) -> list[str]:
        rows = self._conn.execute(
            """
            SELECT message_id FROM jobs
            WHERE status IN (?, ?)
            ORDER BY updated_at ASC
            """,
            (JobStatus.REPLIED.value, JobStatus.SKIPPED.value),
        ).fetchall()
        return [row["message_id"] for row in rows]

    def get_agy_conversation_id(self, hub_conversation_id: str) -> str:
        row = self._conn.execute(
            "SELECT agy_conversation_id FROM conversations WHERE hub_conversation_id = ?",
            (hub_conversation_id,),
        ).fetchone()
        return str(row["agy_conversation_id"]) if row is not None else ""

    def set_agy_conversation_id(
        self,
        hub_conversation_id: str,
        agy_conversation_id: str,
    ) -> None:
        if not agy_conversation_id:
            return
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO conversations (hub_conversation_id, agy_conversation_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(hub_conversation_id) DO UPDATE SET
                    agy_conversation_id = excluded.agy_conversation_id,
                    updated_at = excluded.updated_at
                """,
                (hub_conversation_id, agy_conversation_id, _now_ts()),
            )
