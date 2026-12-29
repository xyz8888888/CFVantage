"""SQLite-backed task history and result snapshots (WAL mode)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

MAX_HISTORY_TASKS = 20


class Storage:
    def __init__(self, app_dir: Path):
        self.app_dir = Path(app_dir)
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.app_dir / "history.db"
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                state TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                snapshot TEXT NOT NULL,
                result_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS results (
                task_id TEXT PRIMARY KEY,
                records TEXT NOT NULL
            )
        """)
        self._conn.commit()

    def save_task(self, snapshot: dict, records: list[dict]) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO tasks VALUES (?,?,?,?,?,?,?)",
                (
                    snapshot.get("task_id", ""),
                    snapshot.get("kind", ""),
                    snapshot.get("state", ""),
                    snapshot.get("started_at", ""),
                    snapshot.get("finished_at", ""),
                    json.dumps(snapshot, ensure_ascii=False),
                    len(records),
                ),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO results VALUES (?,?)",
                (snapshot.get("task_id", ""), json.dumps(records, ensure_ascii=False)),
            )
        self.prune()

    def get_recent_tasks(self, limit: int = 20) -> list[dict]:
        cur = self._conn.execute(
            "SELECT snapshot FROM tasks ORDER BY started_at DESC LIMIT ?", (limit,)
        )
        return [json.loads(row[0]) for row in cur.fetchall()]

    def get_results(self, task_id: str) -> list[dict]:
        cur = self._conn.execute("SELECT records FROM results WHERE task_id=?", (task_id,))
        row = cur.fetchone()
        return json.loads(row[0]) if row else []

    def prune(self) -> None:
        cur = self._conn.execute(
            "SELECT task_id FROM tasks ORDER BY started_at DESC LIMIT -1 OFFSET ?",
            (MAX_HISTORY_TASKS,),
        )
        old = [r[0] for r in cur.fetchall()]
        if not old:
            return
        with self._conn:
            for tid in old:
                self._conn.execute("DELETE FROM tasks WHERE task_id=?", (tid,))
                self._conn.execute("DELETE FROM results WHERE task_id=?", (tid,))

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass
