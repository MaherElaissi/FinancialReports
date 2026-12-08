"""YouTube title / description / tags, from the templates in config.yaml (youtube.*_template)."""
from __future__ import annotations

import re

from .calendar_te import EarningsEvent


def _sanitize(s: str, limit: int) -> str:
    s = re.sub(r"[<>]", "", s).strip()  # YouTube rejects < and >
    return s[:limit]


def build_metadata(event: EarningsEvent, kind: str, cfg, sources: list[str],
                   quarter: str | None, year: int) -> dict:
    ycfg = cfg.youtube
    values = {"company": event.name, "symbol": event.yahoo_ticker, "ticker": event.ticker,
              "quarter": quarter or "Quarterly", "year": year, "date": f"{event.date:%B %d, %Y}"}
    title = re.sub(r"\s+", " ", ycfg.title_template.format_map(values))
    if kind == "short":
        title = title[:91] + " #Shorts"
    title = _sanitize(title, 100)

    src_lines = "\n".join(f"- {s}" for s in sources[:8])
    hashtags = f"#{event.ticker} #TSX #earnings" + (" #Shorts" if kind == "short" else "")
    description = "\n\n".join(filter(None, [
        _sanitize(ycfg.description_template.format_map(values), 3500),
        f"Sources:\n{src_lines}" if src_lines else "",
        _sanitize(ycfg.get("disclaimer", ""), 600),
        hashtags,
    ]))[:4900]

    tags, total = [], 0
    for t in [event.name, event.ticker, event.yahoo_ticker] + list(ycfg.get("default_tags", [])):
        t = _sanitize(str(t), 60)
        if t and t.lower() not in {x.lower() for x in tags} and total + len(t) + 2 < 480:
            tags.append(t)
            total += len(t) + 2
    return {"title": title, "description": description, "tags": tags}
