from __future__ import annotations

import datetime as dt

from .calendar_te import EarningsEvent


def in_window(event: EarningsEvent, day: dt.date, window: str = "today") -> bool:
    """Is the event's report date inside the selection window ending on `day`?

    today: only `day`.
    month: from the 1st of `day`'s month up to `day`. Future dates are never
    included, because their results (and PDFs) are not published yet.
    """
    if window == "today":
        return event.date == day
    if window == "month":
        return day.replace(day=1) <= event.date <= day
    raise ValueError(f"Unknown selection window: {window!r} (use 'today' or 'month')")


def select_companies(events: list[EarningsEvent], day: dt.date, sel_cfg, session: str | None,
                     already_picked: set[str]) -> list[EarningsEvent]:
    """Pick the highest-impact Canadian companies reporting in the window, skipping earlier picks."""
    window = sel_cfg.get("window", "today")
    pool = [
        e for e in events
        if in_window(e, day, window)
        and e.symbol.endswith(sel_cfg.get("symbol_suffix", ":CN"))
        and e.importance >= sel_cfg.get("min_importance", 1)
        and (e.market_cap or 0) >= sel_cfg.get("min_market_cap", 0)
        # The AM/PM session only matters for today: earlier days have all been released.
        and (session is None or e.date < day or (e.session or "").upper() == session.upper())
        and f"{e.ticker}|{e.date}|{e.fiscal}" not in already_picked
    ]
    pool.sort(key=lambda e: (e.importance, e.market_cap or 0), reverse=True)
    return pool[: sel_cfg.get("max_companies_per_run", 1)]
