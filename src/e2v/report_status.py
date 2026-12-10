"""data/report_status.csv: one row per financial report. It is the job queue.

Each run adds upcoming reports from the earnings calendars (`stage` = scheduled) and then
works through every row that is not finished, starting at its first unfinished step.
You can add a row by hand (only `symbol` and `earnings_date` are needed), set `stage` to
`skip` to leave a report out, or clear `stage`/`attempts` to retry a failed one.
"""
from __future__ import annotations

import csv
import datetime as dt
import logging
from pathlib import Path

log = logging.getLogger(__name__)

COLUMNS = [
    "symbol", "company", "earnings_date", "session", "market_cap", "period",
    "stage", "attempts",
    "ir_page", "report_links", "pdfs_found", "news_links_found",
    "notebook", "notebook_url", "sources_uploaded",
    "explainer_status", "short_status", "youtube_explainer", "youtube_short",
    # The saved results page gave no PDFs: shown as an alert on the dashboard until it is fixed.
    "link_alert", "link_suggestion", "news_links", "searched_on",
    "last_error", "updated_at",
]

# Pipeline stages, in order. `failed` and `skip` are terminal like `done`.
SCHEDULED, PENDING, DOCUMENTS, NOTEBOOK, READY, UPLOADING, DONE = (
    "scheduled", "pending", "documents", "notebook", "ready", "uploading", "done")
FAILED, SKIP = "failed", "skip"
FINISHED = {DONE, FAILED, SKIP}


def ticker_of(symbol: str) -> str:
    """RY.TO / RY:CN / RY -> RY;  RCI-B.TO -> RCI.B."""
    s = symbol.strip().upper()
    for suffix in (".TO", ":CN"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    return s.replace("-", ".")


def make_key(ticker: str, date: dt.date | str) -> str:
    return f"{ticker.upper()}|{date}"


def row_key(row: dict) -> str:
    """Key of a row. Hand-added rows have no key; old keys carried the fiscal quarter."""
    if row.get("symbol") and row.get("earnings_date"):
        return make_key(ticker_of(row["symbol"]), row["earnings_date"].strip())
    return "|".join((row.get("key") or "").split("|")[:2])


class ReportStatus:
    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        rows: dict[str, dict] = {}
        with open(self.path, encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                r = {k: (v or "").strip() for k, v in r.items() if k}
                key = row_key(r)
                if key:
                    r["key"] = key
                    rows.setdefault(key, {}).update({k: v for k, v in r.items() if v})
        return rows

    def rows(self) -> list[dict]:
        return list(self._read().values())

    def get(self, key: str) -> dict:
        return self._read().get(key, {})

    def update(self, key: str, **fields) -> None:
        """Merge `fields` into the row for `key`. Never fails the pipeline (e.g. file open in Excel).
        `updated_at` only moves when a value really changes, not on every calendar sync."""
        new = {k: "" if v is None else str(v) for k, v in fields.items()}

        def change(rows: dict[str, dict]) -> None:
            row = rows.get(key)
            if row is None or any(row.get(k, "") != v for k, v in new.items()):
                rows.setdefault(key, {"key": key}).update(new, updated_at=_now())

        self._write(change)

    def remove(self, key: str) -> None:
        self._write(lambda rows: rows.pop(key, None))

    def _write(self, change) -> None:
        try:
            rows = self._read()
            change(rows)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "w", encoding="utf-8-sig", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["key", *COLUMNS], extrasaction="ignore")
                w.writeheader()
                w.writerows(rows.values())
        except OSError as exc:
            log.warning("Could not update %s (open in Excel?): %s", self.path, exc)


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")
