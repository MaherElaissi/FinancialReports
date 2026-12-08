"""Parse the Yahoo Finance Canada earnings calendar (ca.finance.yahoo.com/calendar/earnings).

The server ignores `?day=` and always sends today's list; the page only switches to the
requested day in the browser. So each day is rendered with Playwright (headless Chromium).
Rows are sorted by market cap, so the first 100 (`size=100`) always include the big names.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

from bs4 import BeautifulSoup

from .calendar_te import EarningsEvent, parse_money

log = logging.getLogger(__name__)

SESSIONS = {"BMO": "AM", "AMC": "PM"}  # before market open / after market close


def _heading(day: dt.date) -> str:
    return f"Earnings On {day:%a, %b} {day.day}"  # e.g. "Earnings On Thu, Dec 3"


def _importance(market_cap: float | None) -> int:
    """Yahoo has no impact stars; approximate Trading Economics' 1-3 scale from market cap."""
    if (market_cap or 0) >= 10e9:
        return 3
    if (market_cap or 0) >= 1e9:
        return 2
    return 1


def parse_yahoo(html: str, day: dt.date) -> list[EarningsEvent]:
    """TSX (.TO) rows of a rendered Yahoo calendar page for `day`, as ':CN' events."""
    soup = BeautifulSoup(html, "html.parser")
    if _heading(day) not in soup.get_text(" ", strip=True):
        raise ValueError(f"Yahoo page is not showing {day} - page layout may have changed")
    events: list[EarningsEvent] = []
    for tr in soup.select("table tbody tr"):
        cells = {td.get("data-testid-cell"): td.get_text(" ", strip=True) or None
                 for td in tr.find_all("td")}
        symbol = cells.get("ticker") or ""
        if not symbol.endswith(".TO"):  # skip TSXV (.V), Cboe Canada (.NE) duplicates, etc.
            continue
        fiscal = re.match(r"(Q[1-4])(?:\s+(\d{4}))?\b", cells.get("eventname") or "")
        mcap_text = cells.get("intradaymarketcap")
        mcap = parse_money(mcap_text)
        events.append(EarningsEvent(
            date=day,
            name=cells.get("companyshortname") or "",
            symbol=symbol[:-3].replace("-", ".") + ":CN",  # RCI-B.TO -> RCI.B:CN
            eps_actual=cells.get("epsactual"), eps_consensus=cells.get("epsestimate"),
            eps_previous=None, revenue_actual=None, revenue_consensus=None, revenue_previous=None,
            market_cap=mcap, market_cap_text=mcap_text,
            fiscal=fiscal.group(1) if fiscal else None,
            session=SESSIONS.get(cells.get("startdatetimetype") or ""),
            importance=_importance(mcap),
            te_url=None,
            source="yahoo",
            fiscal_year=int(fiscal.group(2)) if fiscal and fiscal.group(2) else None,
        ))
    return events


def fetch_yahoo(url: str, days: list[dt.date], timeout: int = 60) -> list[EarningsEvent]:
    """Render `url` (with a `{date}` placeholder) once per day and parse it."""
    from playwright.sync_api import sync_playwright  # lazy: heavy import

    events: list[EarningsEvent] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="en-CA")
        for day in days:
            page.goto(url.format(date=day.isoformat()), wait_until="domcontentloaded",
                      timeout=timeout * 1000)
            try:  # wait until the browser has swapped today's list for the requested day
                page.wait_for_function("t => document.body.innerText.includes(t)",
                                       arg=_heading(day), timeout=timeout * 1000)
                page.wait_for_timeout(2000)  # let the rows finish rendering
            except Exception as exc:  # noqa: BLE001
                log.warning("Yahoo calendar for %s did not load: %s", day, exc)
                continue
            events += parse_yahoo(page.content(), day)
        browser.close()
    return events
