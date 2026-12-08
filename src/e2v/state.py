"""SQLite run state so a company/quarter is never processed (or uploaded) twice."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS runs (
            key TEXT PRIMARY KEY, ticker TEXT, report_date TEXT, status TEXT,
            notebook_id TEXT, uploads TEXT DEFAULT '{}', error TEXT,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        self.db.commit()

    def done_keys(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT key FROM runs WHERE status='done'")}

    def picked_keys(self) -> set[str]:
        """Companies that must not be picked again: finished runs, successful or failed.

        'running' (crashed mid-run) and 'dry-run' rows can be picked again.
        Retry a failed one by hand with `run --ticker X --date YYYY-MM-DD`.
        """
        return {r[0] for r in self.db.execute(
            "SELECT key FROM runs WHERE status IN ('done', 'failed')")}

    def uploads(self, key: str) -> dict:
        row = self.db.execute("SELECT uploads FROM runs WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else {}

    def upsert(self, key: str, **fields) -> None:
        if "uploads" in fields:
            fields["uploads"] = json.dumps(fields["uploads"])
        self.db.execute("INSERT OR IGNORE INTO runs(key) VALUES (?)", (key,))
        sets = ", ".join(f"{k}=?" for k in fields) + ", updated_at=CURRENT_TIMESTAMP"
        self.db.execute(f"UPDATE runs SET {sets} WHERE key=?", (*fields.values(), key))
        self.db.commit()
