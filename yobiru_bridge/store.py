"""One scheduler and one durable dispatch journal per Yobiru home."""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time


@contextmanager
def exclusive(directory: Path):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "worker.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Bridge lock unavailable for this inbox") from exc
        yield  # Closing the handle also releases the lock on process exit.


class Journal:
    def __init__(self, directory: Path):
        self.db = sqlite3.connect(directory / "jobs.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, project TEXT NOT NULL,
                phase TEXT NOT NULL, updated INTEGER NOT NULL, project_id TEXT,
                thread_id TEXT, turn_id TEXT, outcome TEXT, result TEXT
            )
        """)

    def get(self, mid):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (mid,)).fetchone()

    def claim(self, mid, fingerprint, project, *, classifying=False):
        with self.db:
            self.db.execute("""
                INSERT INTO jobs(id,fingerprint,project,phase,updated)
                VALUES(?,?,?,?,?)
            """, (mid, fingerprint, project, "classifying" if classifying else "preparing",
                  int(time.time())))

    def select_project(self, mid, project):
        with self.db:
            cursor = self.db.execute("""
                UPDATE jobs SET project=?, phase='preparing', updated=?
                WHERE id=? AND phase='classifying'
            """, (project, int(time.time()), mid))
            if cursor.rowcount != 1:
                raise RuntimeError("No pending project selection")

    def save(self, mid, phase, **fields):
        if not fields.keys() <= {"project_id", "thread_id", "turn_id", "outcome", "result"}:
            raise ValueError("Invalid journal field")
        assignments = "".join(f", {name}=?" for name in fields)
        with self.db:
            cursor = self.db.execute(
                f"UPDATE jobs SET phase=?, updated=?{assignments} WHERE id=?",
                (phase, int(time.time()), *fields.values(), mid),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Missing journal entry")

    def close(self):
        self.db.close()


def recent(directory: Path):
    path = directory / "jobs.sqlite3"
    if not path.is_file():
        return []
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in db.execute("""
            SELECT id,project,phase,updated,project_id,thread_id,turn_id,outcome
            FROM jobs ORDER BY updated DESC, rowid DESC LIMIT 50
        """)]
    finally:
        db.close()
