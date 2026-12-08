import datetime as dt
from pathlib import Path

from e2v.calendar_te import parse_calendar, parse_money
from e2v.calendar_yahoo import parse_yahoo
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


def test_select_month_window_skips_future_and_picked():
    day = dt.date(2026, 12, 4)
    events = parse_calendar(HTML, today=day)
    sel = {"window": "month", "max_companies_per_run": 10, "min_importance": 3,
           "min_market_cap": 1e10, "symbol_suffix": ":CN"}
    picks = select_companies(events, day, sel, None, set())
    # Dec 2-4 big banks, biggest first; DOL (Dec 10, future) is not picked
    assert [p.ticker for p in picks] == ["RY", "TD", "BMO", "BNS", "CM", "NA"]
    picked = {"RY|2026-12-03|Q4", "TD|2026-12-03|Q4"}
    picks = select_companies(events, day, sel, None, picked)
    assert [p.ticker for p in picks][:2] == ["BMO", "BNS"]


def test_session_filter_only_applies_to_today():
    day = dt.date(2026, 12, 4)
    events = parse_calendar(HTML, today=day)
    sel = {"window": "month", "max_companies_per_run": 10, "min_importance": 3,
           "min_market_cap": 1e10, "symbol_suffix": ":CN"}
    # PM run: earlier days are all eligible, but today's AM company (NA) is excluded.
    pm = [p.ticker for p in select_companies(events, day, sel, "PM", set())]
    assert "NA" not in pm and "RY" in pm


def test_state_picked_keys(tmp_path):
    from e2v.state import State
    s = State(tmp_path / "state.db")
    s.upsert("A|2026-12-01|Q4", status="done")
    s.upsert("B|2026-12-01|Q4", status="failed")
    s.upsert("C|2026-12-01|Q4", status="dry-run")
    s.upsert("D|2026-12-01|Q4", status="running")
    assert s.picked_keys() == {"A|2026-12-01|Q4", "B|2026-12-01|Q4"}


def test_run_first_picks_first_calendar_row(monkeypatch):
    from e2v import pipeline

    events = parse_calendar(HTML, today=dt.date(2026, 12, 4))
    processed = []
    monkeypatch.setattr(pipeline, "fetch_events", lambda cfg, day: events)
    monkeypatch.setattr(pipeline, "process_company",
                        lambda event, cfg, state, dry_run: processed.append(event) or "ok")
    monkeypatch.setattr(pipeline.notify, "notify", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "State", lambda path: type("S", (), {"picked_keys": lambda self: set()})())
    cfg = pipeline.load_config(None)
    args = pipeline.argparse.Namespace(date="2026-12-04", session=None, ticker=None, first=True,
                                       dry_run=True)
    assert pipeline.cmd_run(cfg, args) == 0
    assert processed == [events[0]]


def test_parse_yahoo():
    day = dt.date(2026, 12, 3)
    html = (Path(__file__).parent / "yahoo_sample.html").read_text(encoding="utf-8")
    events = parse_yahoo(html, day)
    # .TO only: TSXV (.V) and Cboe Canada (.NE) rows are dropped
    assert [e.symbol for e in events] == ["RY:CN", "TD:CN", "DOO:CN", "MDI:CN", "RUA:CN"]
    ry = events[0]
    assert ry.date == day and ry.ticker == "RY" and ry.source == "yahoo"
    assert ry.market_cap == 368.83e9 and ry.importance == 3 and ry.session is None
    assert events[2].importance == 2 and events[4].fiscal == "Q4"
    try:
        parse_yahoo(html, dt.date(2026, 12, 4))  # page shows a different day
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_fetch_events_merges_te_first(monkeypatch):
    from e2v import pipeline

    day = dt.date(2026, 12, 3)
    te = parse_calendar(HTML, today=day)
    yahoo = parse_yahoo((Path(__file__).parent / "yahoo_sample.html").read_text(encoding="utf-8"), day)
    asked = []
    monkeypatch.setattr(pipeline, "fetch_calendar", lambda url, today=None: te)
    monkeypatch.setattr(pipeline, "fetch_yahoo", lambda url, days: asked.extend(days) or yahoo)
    cfg = pipeline.load_config(None)
    cfg["selection"] = {**cfg["selection"], "window": "today"}
    events = pipeline.fetch_events(cfg, day)
    assert asked == [day]
    assert events[: len(te)] == te
    added = [e.ticker for e in events[len(te):]]
    assert "RY" not in added and "TD" not in added  # already on Trading Economics that day
    assert "DOO" in added or any(e.ticker == "DOO" and e.date == day for e in te)


def _ry(fiscal=None, fiscal_year=None):
    events = parse_yahoo((Path(__file__).parent / "yahoo_sample.html").read_text(encoding="utf-8"),
                         dt.date(2026, 12, 3))
    ry = events[0]
    ry.fiscal, ry.fiscal_year = fiscal, fiscal_year
    return ry


def test_infer_period_from_pdf_links():
    from e2v.collector import infer_period

    ry = _ry()
    urls = ["https://www.rbc.com/investor-relations/_assets-custom/pdf/irdeck2026q4.pdf"]
    assert infer_period(ry, urls) == ("Q4", 2026)
    assert infer_period(ry, ["https://x.com/fourth-quarter-2025-report.pdf"]) == ("Q4", 2025)
    assert infer_period(ry, []) == (None, 2026)            # nothing found: report date's year
    assert infer_period(_ry("Q3", 2027), urls) == ("Q3", 2027)  # calendar data wins


def test_youtube_metadata_templates():
    from e2v import metadata
    from e2v.config import load_config

    meta = metadata.build_metadata(_ry(), "explainer", load_config(None), ["https://rbc.com/ir"],
                                   "Q4", 2026)
    assert meta["title"] == "Royal Bank of Canada (TSX: RY.TO) - Financial Report Q4 - 2026"
    assert meta["description"].startswith(
        "Royal Bank of Canada (TSX: RY.TO) Quarterly Report (Q4 2026) presents")
    assert "- https://rbc.com/ir" in meta["description"]
    short = metadata.build_metadata(_ry(), "short", load_config(None), [], "Q4", 2026)
    assert short["title"].endswith(" - 2026 #Shorts") and "#Shorts" in short["description"]


def test_report_status_csv(tmp_path):
    import csv
    from e2v.report_status import COLUMNS, ReportStatus

    s = ReportStatus(tmp_path / "status.csv")
    s.update("RY|2026-12-03|None", symbol="RY.TO", pdfs_found=1)
    s.update("TD|2026-12-03|None", symbol="TD.TO")
    s.update("RY|2026-12-03|None", explainer_status="done", last_error=None)
    with open(tmp_path / "status.csv", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0]) == ["key", *COLUMNS]
    assert [r["symbol"] for r in rows] == ["RY.TO", "TD.TO"]
    assert rows[0]["pdfs_found"] == "1" and rows[0]["explainer_status"] == "done"
