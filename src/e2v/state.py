"""SQLite copy of the IDs a resumed run depends on: notebook, video tasks and YouTube uploads.

report_status.csv is the visible job queue, but it can fail to save (e.g. open in Excel).
These IDs are also written here so a crash or a locked CSV never makes a run create a
second notebook, start a second video or upload a video twice.
"""
from __future__ import annotations

import datetime as dt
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
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(runs)")}
        if "tasks" not in cols:
            self.db.execute("ALTER TABLE runs ADD COLUMN tasks TEXT DEFAULT '{}'")
        if "thumbnails" not in cols:  # {explainer|short: thumbnail file set on YouTube}
            self.db.execute("ALTER TABLE runs ADD COLUMN thumbnails TEXT DEFAULT '{}'")
        if "playlist" not in cols:  # {explainer|short: "added" | "failed"}
            self.db.execute("ALTER TABLE runs ADD COLUMN playlist TEXT DEFAULT '{}'")
        if "generation_day" not in cols:  # day the report last started NotebookLM videos
            self.db.execute("ALTER TABLE runs ADD COLUMN generation_day TEXT")
        # Columns upsert() may set: names in SQL can't be passed as parameters, so only
        # the table's own column names are ever put into the statement.
        self._columns = {r[1] for r in self.db.execute("PRAGMA table_info(runs)")} - {"key"}
        self.db.execute("""CREATE TABLE IF NOT EXISTS job_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, command TEXT, started_at TEXT,
            finished_at TEXT, result TEXT, notes TEXT DEFAULT '[]')""")
        # Keys used to be TICKER|DATE|FISCAL; they are now TICKER|DATE.
        for (old,) in self.db.execute("SELECT key FROM runs WHERE key LIKE '%|%|%'").fetchall():
            new = "|".join(old.split("|")[:2])
            if self.db.execute("SELECT 1 FROM runs WHERE key=?", (new,)).fetchone():
                self.db.execute("DELETE FROM runs WHERE key=?", (old,))
            else:
                self.db.execute("UPDATE runs SET key=? WHERE key=?", (new, old))
        self.db.commit()

    def get(self, key: str) -> dict:
        cur = self.db.execute("SELECT * FROM runs WHERE key=?", (key,))
        row = cur.fetchone()
        if not row:
            return {"uploads": {}, "tasks": {}, "thumbnails": {}, "playlist": {}}
        d = dict(zip([c[0] for c in cur.description], row))
        d["uploads"] = json.loads(d.get("uploads") or "{}")
        d["tasks"] = json.loads(d.get("tasks") or "{}")
        d["thumbnails"] = json.loads(d.get("thumbnails") or "{}")
        d["playlist"] = json.loads(d.get("playlist") or "{}")
        return d

    def generated_on(self, day) -> set[str]:
        """Reports that started NotebookLM videos on `day` (counts toward the daily limit)."""
        return {r[0] for r in self.db.execute(
            "SELECT key FROM runs WHERE generation_day=?", (str(day),))}

    def uploads(self, key: str) -> dict:
        return self.get(key)["uploads"]

    # ---- job run history (shown on the dashboard)

    def start_job(self, command: str) -> int:
        cur = self.db.execute("INSERT INTO job_runs(command, started_at) VALUES (?, ?)",
                              (command, _now()))
        self.db.commit()
        return cur.lastrowid

    def note_job(self, job_id: int, key: str, outcome: str) -> None:
        """Record what a run did with one report (or `key` "*" for the run as a whole)."""
        row = self.db.execute("SELECT notes FROM job_runs WHERE id=?", (job_id,)).fetchone()
        notes = json.loads(row[0] or "[]") if row else []
        notes.append({"key": key, "outcome": outcome, "at": _now()})
        self.db.execute("UPDATE job_runs SET notes=? WHERE id=?", (json.dumps(notes), job_id))
        self.db.commit()

    def finish_job(self, job_id: int, result: str) -> None:
        self.db.execute("UPDATE job_runs SET finished_at=?, result=? WHERE id=?",
                        (_now(), result, job_id))
        self.db.commit()

    def jobs(self, limit: int = 50) -> list[dict]:
        cur = self.db.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT ?", (limit,))
        cols = [c[0] for c in cur.description]
        out = [dict(zip(cols, r)) for r in cur.fetchall()]
        for j in out:
            j["notes"] = json.loads(j["notes"] or "[]")
        return out

    def upsert(self, key: str, **fields) -> None:
        for name in ("uploads", "tasks", "thumbnails", "playlist"):
            if name in fields:
                fields[name] = json.dumps(fields[name])
        unknown = set(fields) - self._columns
        if unknown:
            raise ValueError(f"Not a column of the runs table: {', '.join(sorted(unknown))}")
        self.db.execute("INSERT OR IGNORE INTO runs(key) VALUES (?)", (key,))
        sets = ", ".join(f"{k}=?" for k in fields) + ", updated_at=CURRENT_TIMESTAMP"
        # Column names checked above; every value is a bound parameter.
        self.db.execute(f"UPDATE runs SET {sets} WHERE key=?",  # nosec B608
                        (*fields.values(), key))
        self.db.commit()


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")
