import datetime as dt
from pathlib import Path

from e2v.calendar_te import parse_calendar, parse_money
from e2v.collector import score_link
from e2v.selector import select_companies

HTML = (Path(__file__).parent / "te_sample.html").read_text(encoding="utf-8")


def test_parse_money():
    assert parse_money("$126.25B") == 126.25e9
    assert parse_money("678.6M") == 678.6e6
    assert parse_money(None) is None


def test_parse_calendar_and_select():
    day = dt.date(2026, 12, 4)
    events = parse_calendar(HTML, today=day)
    assert len(events) > 5
    na = next(e for e in events if e.symbol == "NA:CN")
    assert na.date == day and na.ticker == "NA" and na.session == "AM" and na.importance == 3
    sel = {"max_companies_per_run": 2, "min_importance": 3, "min_market_cap": 1e10, "symbol_suffix": ":CN"}
    picks = select_companies(events, day, sel, None, set())
    assert [p.ticker for p in picks] == ["NA"]


def test_score_link():
    years = ("2026", "2027", "26", "27")
    good = score_link("https://x.com/q4-2026-report-to-shareholders.pdf", "", "Q4", years)
    other_q = score_link("https://x.com/q3-2026-report-to-shareholders.pdf", "", "Q4", years)
    bad = score_link("https://x.com/2026-proxy-circular.pdf", "", "Q4", years)
    assert good > other_q > bad
