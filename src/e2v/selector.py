from __future__ import annotations

from .calendar_te import EarningsEvent


def qualifies(event: EarningsEvent, sel_cfg) -> bool:
    """Canadian listing with enough market impact and size to be worth a video."""
    return (event.symbol.endswith(sel_cfg.get("symbol_suffix", ":CN"))
            and event.importance >= sel_cfg.get("min_importance", 1)
            and (event.market_cap or 0) >= sel_cfg.get("min_market_cap", 0))
