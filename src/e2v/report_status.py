"""One CSV row per financial report, updated at each pipeline step (open it in Excel)."""
from __future__ import annotations

import csv
import datetime as dt
import logging
from pathlib import Path

log = logging.getLogger(__name__)

COLUMNS = [
    "symbol", "company", "earnings_date", "period",
    "ir_page", "report_links", "pdfs_found", "news_links_found",
    "notebook", "notebook_url", "sources_uploaded",
    "explainer_status", "short_status", "youtube_explainer", "youtube_short",
    "last_error", "updated_at",
]


class ReportStatus:
    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        with open(self.path, encoding="utf-8-sig", newline="") as fh:
            return {r["key"]: r for r in csv.DictReader(fh)}

    def update(self, key: str, **fields) -> None:
        """Merge `fields` into the row for `key`. Never fails the pipeline (e.g. file open in Excel)."""
        try:
            rows = self._read()
            row = rows.setdefault(key, {"key": key})
            row.update({k: "" if v is None else str(v) for k, v in fields.items()})
            row["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "w", encoding="utf-8-sig", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["key", *COLUMNS], extrasaction="ignore")
                w.writeheader()
                w.writerows(rows.values())
        except OSError as exc:
            log.warning("Could not update %s (open in Excel?): %s", self.path, exc)
