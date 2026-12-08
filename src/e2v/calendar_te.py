"""Parse the Trading Economics earnings calendar (server-rendered HTML table)."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, asdict

import requests
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


@dataclass
class EarningsEvent:
    date: dt.date
    name: str
    symbol: str            # Trading Economics symbol, e.g. "BMO:CN"
    eps_actual: str | None
    eps_consensus: str | None
    eps_previous: str | None
    revenue_actual: str | None
    revenue_consensus: str | None
    revenue_previous: str | None
    market_cap: float | None
    market_cap_text: str | None
    fiscal: str | None     # e.g. "Q4"
    session: str | None    # "AM" (before open) / "PM" (after close)
    importance: int        # 1..3, 3 = "High Market Impact"
    te_url: str | None
    source: str = "te"     # "te" (Trading Economics) or "yahoo"
    fiscal_year: int | None = None  # e.g. 2026 (Yahoo lists it for upcoming reports)

    @property
    def ticker(self) -> str:
        """TSX ticker, e.g. BMO:CN -> BMO."""
        return self.symbol.split(":")[0]

    @property
    def yahoo_ticker(self) -> str:
        return self.ticker.replace(".", "-") + ".TO"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["date"] = self.date.isoformat()
        d["ticker"] = self.ticker
        return d


def parse_money(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"([\d.,]+)\s*([KMBT]?)", text.replace("$", ""))
    if not m:
        return None
    mult = {"": 1, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[m.group(2)]
    try:
        return float(m.group(1).replace(",", "")) * mult
    except ValueError:
        return None


def _infer_date(header: str, today: dt.date) -> dt.date | None:
    m = re.search(r"([A-Z][a-z]{2})\w*\s+(\d{1,2})", header)
    if not m or m.group(1) not in MONTHS:
        return None
    month, day = MONTHS[m.group(1)], int(m.group(2))
    candidates = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            candidates.append(dt.date(year, month, day))
        except ValueError:
            pass
    return min(candidates, key=lambda d: abs((d - today).days)) if candidates else None


def _clean(td) -> str | None:
    if td is None:
        return None
    text = td.get_text(" ", strip=True)
    return text or None


def parse_calendar(html: str, today: dt.date | None = None) -> list[EarningsEvent]:
    today = today or dt.date.today()
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id="calendar")
    if table is None:
        raise ValueError("Calendar table not found - page layout may have changed")

    events: list[EarningsEvent] = []
    current: dt.date | None = None
    for el in table.find_all(["thead", "tr"]):
        if el.name == "thead":
            date_div = el.find(class_="te-date")
            current = _infer_date(date_div.get_text(" ", strip=True), today) if date_div else None
            continue
        classes = el.get("class") or []
        if "te-tr" not in classes or current is None:
            continue
        importance = next((int(c.rsplit("-", 1)[1]) for c in classes
                           if re.fullmatch(r"te-tr-\d", c)), 1)
        tds = el.find_all("td", recursive=False)
        if len(tds) < 11:
            continue
        name_a = tds[1].find("a")
        mcap_text = _clean(tds[8])
        events.append(EarningsEvent(
            date=current,
            name=name_a.get_text(strip=True) if name_a else _clean(tds[1]) or "",
            symbol=el.get("data-symbol", "").strip(),
            eps_actual=_clean(tds[2]), eps_consensus=_clean(tds[3]), eps_previous=_clean(tds[4]),
            revenue_actual=_clean(tds[5]), revenue_consensus=_clean(tds[6]),
            revenue_previous=_clean(tds[7]),
            market_cap=parse_money(mcap_text), market_cap_text=mcap_text,
            fiscal=_clean(tds[9]), session=_clean(tds[10]),
            importance=importance,
            te_url=name_a.get("href") if name_a else None,
        ))
    return events


def fetch_calendar(url: str, today: dt.date | None = None, timeout: int = 30) -> list[EarningsEvent]:
    resp = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=timeout)
    resp.raise_for_status()
    return parse_calendar(resp.text, today)
