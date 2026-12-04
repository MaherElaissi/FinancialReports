from __future__ import annotations

import datetime as dt

from .calendar_te import EarningsEvent


def select_companies(events: list[EarningsEvent], day: dt.date, sel_cfg, session: str | None,
                     already_done: set[str]) -> list[EarningsEvent]:
    """Pick the highest-impact Canadian companies reporting on `day`."""
    pool = [
        e for e in events
        if e.date == day
        and e.symbol.endswith(sel_cfg.get("symbol_suffix", ":CN"))
        and e.importance >= sel_cfg.get("min_importance", 1)
        and (e.market_cap or 0) >= sel_cfg.get("min_market_cap", 0)
        and (session is None or (e.session or "").upper() == session.upper())
        and f"{e.ticker}|{e.date}|{e.fiscal}" not in already_done
    ]
    pool.sort(key=lambda e: (e.importance, e.market_cap or 0), reverse=True)
    return pool[: sel_cfg.get("max_companies_per_run", 1)]
