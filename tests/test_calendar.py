import datetime as dt
from pathlib import Path

from e2v.calendar_te import parse_calendar, parse_money
from e2v.calendar_yahoo import parse_yahoo
from e2v.collector import score_link
from e2v.selector import qualifies

HTML = (Path(__file__).parent / "te_sample.html").read_text(encoding="utf-8")
SEL = {"window": "month", "lookahead_days": 7, "max_companies_per_run": 1, "max_attempts": 3,
       "min_importance": 3, "min_market_cap": 1e10, "symbol_suffix": ":CN"}


def test_parse_money():
    assert parse_money("$126.25B") == 126.25e9
    assert parse_money("678.6M") == 678.6e6
    assert parse_money(None) is None


def test_parse_calendar_and_qualifies():
    day = dt.date(2026, 12, 4)
    events = parse_calendar(HTML, today=day)
    assert len(events) > 5
    na = next(e for e in events if e.symbol == "NA:CN")
    assert na.date == day and na.ticker == "NA" and na.session == "AM" and na.importance == 3
    assert [e.ticker for e in events if e.date == day and qualifies(e, SEL)] == ["NA"]


def test_score_link():
    years = ("2026", "2027", "26", "27")
    good = score_link("https://x.com/q4-2026-report-to-shareholders.pdf", "", "Q4", years)
    other_q = score_link("https://x.com/q3-2026-report-to-shareholders.pdf", "", "Q4", years)
    bad = score_link("https://x.com/2026-proxy-circular.pdf", "", "Q4", years)
    assert good > other_q > bad


# ---------------------------------------------------------------- status-driven runs

def _cfg(tmp_path, **sel):
    from e2v.config import load_config

    cfg = load_config(None)
    cfg["selection"] = {**SEL, **sel}
    cfg["storage"] = {"runs_dir": str(tmp_path / "runs"), "state_db": str(tmp_path / "state.db"),
                      "status_file": str(tmp_path / "status.csv")}
    cfg["notify"] = {"method": "none"}
    cfg["video"] = {**cfg["video"], "max_usage_percent": None}  # no live NotebookLM call
    cfg["youtube"] = {**cfg["youtube"], "playlist_id": ""}  # no live YouTube call
    return cfg


def _synced(tmp_path, monkeypatch, day, **sel):
    from e2v import pipeline

    events = parse_calendar(HTML, today=day)
    monkeypatch.setattr(pipeline, "fetch_events", lambda cfg, d, until=None: events)
    cfg = _cfg(tmp_path, **sel)
    status = pipeline._status(cfg)
    pipeline.sync_calendar(cfg, day, status)
    return cfg, status


def _args(**kw):
    from e2v import pipeline

    base = {"date": "2026-12-04", "session": None, "ticker": None, "first": False, "label": None,
            "dry_run": False}
    return pipeline.argparse.Namespace(**{**base, **kw})


def test_sync_adds_window_and_lookahead(tmp_path, monkeypatch):
    from e2v import pipeline

    day = dt.date(2026, 12, 4)
    cfg, status = _synced(tmp_path, monkeypatch, day)
    rows = {r["key"]: r for r in status.rows()}
    # $1B+ only. DOL (Dec 10) is inside the 7-day lookahead: added, but waits for its date.
    assert rows["DOL|2026-12-10"]["stage"] == "scheduled"
    assert rows["NA|2026-12-04"]["stage"] == "pending" and rows["NA|2026-12-04"]["session"] == "AM"
    due = [r["key"].split("|")[0] for r in pipeline.queue(cfg, day, None, status)]
    assert due == ["RY", "TD", "BMO", "BNS", "CM", "NA"]  # biggest first
    # A second sync keeps the progress of existing rows.
    status.update("RY|2026-12-03", stage="notebook")
    pipeline.sync_calendar(cfg, day, status)
    assert status.get("RY|2026-12-03")["stage"] == "notebook"
    # Reports already under way come first; finished ones drop out.
    status.update("TD|2026-12-03", stage="done")
    status.update("NA|2026-12-04", stage="ready")
    due = [r["key"].split("|")[0] for r in pipeline.queue(cfg, day, None, status)]
    assert due[:2] == ["RY", "NA"] and "TD" not in due
    # On its date DOL becomes due.
    assert "DOL|2026-12-10" in [r["key"] for r in pipeline.queue(cfg, dt.date(2026, 12, 10),
                                                                 None, status)]


def _unc(day, fiscal="Q4"):
    from e2v.calendar_te import EarningsEvent

    return EarningsEvent(
        date=day, name="United Corporations Ord", symbol="UNC:CN", eps_actual=None,
        eps_consensus=None, eps_previous=None, revenue_actual=None, revenue_consensus=None,
        revenue_previous=None, market_cap=1.6e9, market_cap_text="1.6B", fiscal=fiscal,
        session="PM", importance=1, te_url=None, source="yahoo", fiscal_year=2026)


def _unc_sync(tmp_path, monkeypatch):
    """(status, state, sync): sync(n) reads a calendar that lists UNC on Dec n, on that day."""
    from e2v import pipeline
    from e2v.state import State

    cfg = _cfg(tmp_path, min_importance=1, min_market_cap=1e9)
    status = pipeline._status(cfg)

    def sync(n, **kw):
        day = dt.date(2026, 12, n)
        monkeypatch.setattr(pipeline, "fetch_events", lambda *a, **k: [_unc(day, **kw)])
        pipeline.sync_calendar(cfg, day, status)
        return [r["key"] for r in status.rows()]

    return status, State(tmp_path / "state.db"), sync


def test_report_that_moves_every_day_stays_one_row(tmp_path, monkeypatch):
    status, _, sync = _unc_sync(tmp_path, monkeypatch)
    assert sync(7) == ["UNC|2026-12-07"]
    assert status.get("UNC|2026-12-07")["stage"] == "pending"  # added on its own date
    status.update("UNC|2026-12-07", last_error="waiting: NotebookLM usage is 61%")
    assert sync(8) == ["UNC|2026-12-08"]
    assert sync(9) == ["UNC|2026-12-09"]


def test_moved_report_is_not_made_twice(tmp_path, monkeypatch):
    status, state, sync = _unc_sync(tmp_path, monkeypatch)
    sync(7)
    # Work started, known only to the state db (the CSV was open in Excel).
    state.upsert("UNC|2026-12-07", notebook_id="nb1")
    assert sync(8) == ["UNC|2026-12-07"]
    status.update("UNC|2026-12-07", stage="done")
    assert sync(9) == ["UNC|2026-12-07"]
    # Another quarter is another report.
    assert sync(10, fiscal="Q1") == ["UNC|2026-12-07", "UNC|2026-12-10"]


def test_updated_at_only_moves_when_the_report_changes(tmp_path, monkeypatch):
    from e2v import pipeline, report_status

    day = dt.date(2026, 12, 4)
    monkeypatch.setattr(report_status, "_now", lambda: "t1")
    cfg, status = _synced(tmp_path, monkeypatch, day)
    ry, td = "RY|2026-12-03", "TD|2026-12-03"
    status.update(ry, stage="done", market_cap="1B")  # the calendar now shows another value
    monkeypatch.setattr(report_status, "_now", lambda: "t2")
    pipeline.sync_calendar(cfg, day, status)
    assert status.get(ry)["updated_at"] == "t1" and status.get(ry)["market_cap"] == "1B"
    assert status.get(td)["updated_at"] == "t1"  # same values again
    status.update(td, stage="documents")
    assert status.get(td)["updated_at"] == "t2"


def test_session_filter_only_applies_to_today(tmp_path, monkeypatch):
    from e2v import pipeline

    day = dt.date(2026, 12, 4)
    cfg, status = _synced(tmp_path, monkeypatch, day)
    # PM run: earlier days are all due, but today's AM company (NA) is not.
    pm = [r["key"].split("|")[0] for r in pipeline.queue(cfg, day, "PM", status)]
    assert "NA" not in pm and "RY" in pm


def test_state_rekeys_and_keeps_ids(tmp_path):
    import sqlite3
    from e2v.state import State

    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("CREATE TABLE runs (key TEXT PRIMARY KEY, ticker TEXT, report_date TEXT, "
               "status TEXT, notebook_id TEXT, uploads TEXT DEFAULT '{}', error TEXT, "
               "updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    db.execute("INSERT INTO runs(key, notebook_id, uploads) VALUES (?, ?, ?)",
               ("RY|2026-12-03|None", "nb1", '{"explainer": "abc"}'))
    db.commit()
    db.close()
    s = State(tmp_path / "state.db")
    assert s.get("RY|2026-12-03")["notebook_id"] == "nb1"
    assert s.uploads("RY|2026-12-03") == {"explainer": "abc"}
    s.upsert("RY|2026-12-03", tasks={"SHORT": "t1"})
    assert s.get("RY|2026-12-03")["tasks"] == {"SHORT": "t1"}


def test_run_uploads_ready_videos_beyond_the_budget(tmp_path, monkeypatch):
    from e2v import pipeline

    cfg, status = _synced(tmp_path, monkeypatch, dt.date(2026, 12, 4))
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])
    # TD has both videos: it only needs uploading, which does not use the budget (1) that
    # goes to RY, the biggest report still needing videos.
    td_dir = tmp_path / "runs" / "2026-12-03_TD"
    td_dir.mkdir(parents=True)
    (td_dir / "explainer.mp4").write_bytes(b"x")
    (td_dir / "short.mp4").write_bytes(b"x")
    status.update("BMO|2026-12-03", stage="done")
    done = []
    monkeypatch.setattr(pipeline, "process_report", lambda row, *a, **k: done.append(row["key"]))
    assert pipeline.cmd_run(cfg, _args()) == 0
    assert done == ["RY|2026-12-03", "TD|2026-12-03"]


def test_failures_retry_then_give_up(tmp_path, monkeypatch):
    from e2v import pipeline

    day = dt.date(2026, 12, 4)
    cfg, status = _synced(tmp_path, monkeypatch, day, max_attempts=2)
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])

    def boom(row, *a, **k):
        raise RuntimeError("no PDFs yet")
    monkeypatch.setattr(pipeline, "process_report", boom)
    assert pipeline.cmd_run(cfg, _args()) == 1
    ry = status.get("RY|2026-12-03")
    assert ry["attempts"] == "1" and ry["stage"] == "pending" and ry["last_error"] == "no PDFs yet"
    pipeline.cmd_run(cfg, _args())
    assert status.get("RY|2026-12-03")["stage"] == "failed"
    assert "RY|2026-12-03" not in [r["key"] for r in pipeline.queue(cfg, day, None, status)]
    # --ticker retries a report that was given up on
    seen = []
    monkeypatch.setattr(pipeline, "process_report", lambda row, *a, **k: seen.append(row["key"]))
    assert pipeline.cmd_run(cfg, _args(ticker="RY")) == 0
    assert seen == ["RY|2026-12-03"] and status.get("RY|2026-12-03")["attempts"] == "0"


def test_process_report_resumes(tmp_path, monkeypatch):
    """Documents, the notebook and finished videos of an earlier run are reused, not redone."""
    import json
    from e2v import pipeline
    from e2v import videogen_notebooklm as vg
    from e2v.state import State

    cfg = _cfg(tmp_path)
    status, state = pipeline._status(cfg), State(tmp_path / "state.db")
    key = "RY|2026-12-03"
    status.update(key, symbol="RY.TO", company="Royal Bank of Canada", earnings_date="2026-12-03",
                  stage="notebook", notebook_url="https://notebooklm.google.com/notebook/nb1")
    run_dir = tmp_path / "runs" / "2026-12-03_RY"
    run_dir.mkdir(parents=True)
    (run_dir / "sources.json").write_text(json.dumps(
        {"ir_url": "https://rbc.com/ir", "pdfs": ["a.pdf"], "pdf_urls": [], "news": [],
         "quarter": "Q4", "year": 2026}), encoding="utf-8")
    (run_dir / "explainer.mp4").write_bytes(b"x")
    state.upsert(key, tasks={"SHORT": "t9"})

    def no_docs(*a):
        raise AssertionError("documents collected again")
    monkeypatch.setattr(pipeline.collector, "collect_documents", no_docs)
    calls = {}

    def fake_generate(title, pdfs, urls, prompt, vcfg, out_dir, formats, notebook_id, tasks,
                      want_facts, on_status, on_save, on_started):
        calls.update(formats=formats, notebook_id=notebook_id, tasks=tasks)
        (out_dir / "short.mp4").write_bytes(b"x")
        return vg.VideoResult(notebook_id=notebook_id)
    monkeypatch.setattr(vg, "generate_videos", lambda *a, **k: fake_generate(*a, **k))
    uploaded = []
    monkeypatch.setattr(pipeline.video_tools, "ensure_vertical", lambda p: p)
    monkeypatch.setattr(pipeline.youtube, "get_service", lambda *a: None)
    monkeypatch.setattr(pipeline.youtube, "check_channel", lambda *a: None)
    monkeypatch.setattr(pipeline.youtube, "upload_video",
                        lambda svc, path, meta, y: uploaded.append(path.name) or f"id{len(uploaded)}")

    pipeline.process_report(status.get(key), cfg, state, status, dry_run=False)
    assert calls == {"formats": ["SHORT"], "notebook_id": "nb1", "tasks": {"SHORT": "t9"}}
    assert uploaded == ["explainer.mp4", "short.mp4"]
    row = status.get(key)
    assert row["stage"] == "done" and row["youtube_short"] == "https://youtube.com/shorts/id2"
    # Run it again (e.g. the stage was reset by hand): nothing is generated or uploaded twice.
    status.update(key, stage="pending")
    assert pipeline.process_report(status.get(key), cfg, state, status, dry_run=False) is None
    assert uploaded == ["explainer.mp4", "short.mp4"] and status.get(key)["stage"] == "done"


def test_notebooklm_limits(tmp_path, monkeypatch):
    """Max 2 reports a day, and only while NotebookLM usage is under 30%."""
    from e2v import pipeline
    from e2v import videogen_notebooklm as vg

    day = dt.date(2026, 12, 4)
    cfg, status = _synced(tmp_path, monkeypatch, day, max_companies_per_run=5,
                          max_companies_per_day=2)
    cfg["video"]["max_usage_percent"] = 30
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])
    usage = {"used": 10.0}
    monkeypatch.setattr(vg, "get_usage", lambda vcfg, formats=None: vg.Usage(
        used_percent=usage["used"], weekly_used_percent=5, resets_at=dt.datetime(2026, 12, 4, 15, 0),
        video_cost_percent=73, sufficient=True))
    done = []

    def fake_process(row, cfg, state, status, dry_run, allow_generate, day, hold):
        done.append(row["key"])
        state.upsert(row["key"], generation_day=str(day))  # NotebookLM started its videos
    monkeypatch.setattr(pipeline, "process_report", fake_process)
    assert pipeline.cmd_run(cfg, _args()) == 0
    assert done == ["RY|2026-12-03", "TD|2026-12-03"]  # daily limit reached
    assert "max_companies_per_day" in status.get("BMO|2026-12-02")["last_error"]
    # Same day, later run: RY resumes (already counted), nothing new starts.
    done.clear()
    pipeline.cmd_run(cfg, _args())
    assert done == ["RY|2026-12-03", "TD|2026-12-03"]
    # Next day: usage too high -> wait.
    done.clear()
    usage["used"] = 45.0
    pipeline.cmd_run(cfg, _args(date="2026-12-05"))
    assert "RY|2026-12-03" not in done and "BMO|2026-12-02" not in done
    assert "usage is 45%" in status.get("BMO|2026-12-02")["last_error"]
    # A report whose videos are already generating does not need quota.
    pipeline.State(tmp_path / "state.db").upsert("BMO|2026-12-02",
                                                 tasks={"EXPLAINER": "t1", "SHORT": "t2"})
    pipeline.cmd_run(cfg, _args(date="2026-12-05"))
    assert "BMO|2026-12-02" in done


def test_run_first_picks_first_calendar_row(tmp_path, monkeypatch):
    from e2v import pipeline

    events = parse_calendar(HTML, today=dt.date(2026, 12, 4))
    processed = []
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: events)
    monkeypatch.setattr(pipeline, "process_report",
                        lambda row, *a, **k: processed.append(row["key"]) or "ok")
    assert pipeline.cmd_run(_cfg(tmp_path), _args(first=True, dry_run=True)) == 0
    assert processed == [f"{events[0].ticker}|{events[0].date}"]


# ---------------------------------------------------------------- calendars, documents, metadata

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
    asked.clear()
    pipeline.fetch_events(cfg, day, until=day + dt.timedelta(days=7))
    assert asked == [day + dt.timedelta(n) for n in (0, 1, 4, 5, 6, 7)]  # weekdays only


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


RBC_HTML = """
<a href="/pdf/2026q3release.pdf">View</a><a href="/pdf/2026q4release.pdf">View</a>
<a href="/pdf/2026q4speech.pdf">View</a><a href="/pdf/2026q3_report.pdf">View</a>
<a href="/pdf/ar_2026_e.pdf">View Annual Report</a><a href="/pdf/ar_2025_e.pdf">View Annual Report</a>
<a href="/pdf/2026q4slides.pdf">View</a><a href="/pdf/2026q4pillar3.pdf">View</a>
<a href="/pdf/irdeck2026q4.pdf">Read the Presentation</a>
<a href="/pdf/2026q4release-fr.pdf">Voir</a><a href="/pdf/2026-proxy-circular.pdf">Proxy</a>
"""


def test_find_period_links_takes_every_document_of_the_quarter():
    from e2v.collector import find_period_links, link_period

    assert link_period("https://x.com/Q4-F26-report.pdf") == (2026, "Q4")
    assert link_period("https://x.com/a.pdf", "Fourth Quarter 2026 Results") == (2026, "Q4")
    base, day = "https://www.rbc.com/ir/", dt.date(2026, 12, 3)
    period, links = find_period_links(RBC_HTML, base, None, None, day)  # latest on the page
    names = sorted(u.rsplit("/", 1)[1] for u in links)
    assert period == (2026, "Q4")
    assert names == sorted(["2026q4release.pdf", "2026q4speech.pdf", "ar_2026_e.pdf",
                            "2026q4slides.pdf", "2026q4pillar3.pdf", "irdeck2026q4.pdf"])
    period, links = find_period_links(RBC_HTML, base, "Q3", 2026, day)
    assert period == (2026, "Q3") and len(links) == 2  # no annual report for Q3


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

    path = tmp_path / "status.csv"
    # An old-format key and a row added by hand (no key) are both understood.
    path.write_text("key,symbol,earnings_date,youtube_short\n"
                    "RY|2026-12-03|None,RY.TO,2026-12-03,https://youtube.com/shorts/x\n"
                    ",RCI-B.TO,2026-12-05,\n", encoding="utf-8")
    s = ReportStatus(path)
    assert [r["key"] for r in s.rows()] == ["RY|2026-12-03", "RCI.B|2026-12-05"]
    s.update("RY|2026-12-03", pdfs_found=1)
    s.update("TD|2026-12-03", symbol="TD.TO", earnings_date="2026-12-03")
    s.update("RY|2026-12-03", explainer_status="done", last_error=None)
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert list(rows[0]) == ["key", *COLUMNS]
    assert [r["symbol"] for r in rows] == ["RY.TO", "RCI-B.TO", "TD.TO"]
    assert rows[0]["pdfs_found"] == "1" and rows[0]["explainer_status"] == "done"
    assert rows[0]["youtube_short"] == "https://youtube.com/shorts/x"
    s.remove("TD|2026-12-03")
    assert [r["key"] for r in s.rows()] == ["RY|2026-12-03", "RCI.B|2026-12-05"]


def test_runs_are_recorded_on_the_dashboard(tmp_path, monkeypatch):
    from e2v import pipeline

    cfg, status = _synced(tmp_path, monkeypatch, dt.date(2026, 12, 4))
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])
    status.update("RY|2026-12-03", stage="done", youtube_explainer="https://youtu.be/abc",
                  notebook_url="https://notebooklm.google.com/notebook/nb1")
    status.update("TD|2026-12-03", last_error="waiting: NotebookLM usage is 53%")

    def fake(row, *a, **k):
        if row["key"].startswith("TD"):
            raise RuntimeError("no PDFs <yet>")
        return "ok\nhttps://youtu.be/xyz"
    monkeypatch.setattr(pipeline, "process_report", fake)
    assert pipeline.cmd_run(cfg, _args(session="AM")) == 1
    job = pipeline.State(tmp_path / "state.db").jobs()[0]
    assert job["command"] == "run --date 2026-12-04 --session AM" and job["result"] == "errors"
    outcomes = {n["key"]: n["outcome"] for n in job["notes"]}
    assert outcomes["TD|2026-12-03"].startswith("error: attempt 1/3")
    page = (tmp_path / "dashboard.html").read_text(encoding="utf-8")
    assert "Royal Bank of Canada" in page and "https://youtu.be/abc" in page
    assert "no PDFs &lt;yet&gt;" in page and "<yet>" not in page  # escaped
    assert "run --date 2026-12-04 --session AM" in page and "Published" in page


def test_retry_is_scheduled_when_usage_resets(tmp_path, monkeypatch):
    from e2v import pipeline, scheduler
    from e2v import videogen_notebooklm as vg

    day = dt.date(2026, 12, 4)
    cfg, status = _synced(tmp_path, monkeypatch, day)
    cfg["video"]["max_usage_percent"] = 30
    state = pipeline.State(tmp_path / "state.db")
    job = pipeline.Job(cfg, state, "run")
    usage = {"used": 53.0}
    monkeypatch.setattr(vg, "get_usage", lambda vcfg, formats=None: vg.Usage(
        used_percent=usage["used"], weekly_used_percent=3, resets_at=dt.datetime(2026, 12, 4, 13, 9),
        video_cost_percent=73, sufficient=True))
    scheduled = []
    monkeypatch.setattr(scheduler, "schedule_retry", lambda at: scheduled.append(at) or True)

    pipeline.schedule_after_reset(cfg, day, None, state, status, job)
    assert scheduled == [dt.datetime(2026, 12, 4, 13, 14)]
    assert "Next run scheduled for Fri Dec 4, 13:14" in state.jobs(1)[0]["notes"][-1]["outcome"]
    # Usage already fine: the regular runs pick the reports up, no extra task.
    usage["used"] = 10.0
    pipeline.schedule_after_reset(cfg, day, None, state, status, job)
    # Daily limit reached: nothing until tomorrow's AM run.
    usage["used"] = 80.0
    state.upsert("RY|2026-12-03", generation_day=str(day))
    state.upsert("TD|2026-12-03", generation_day=str(day))
    pipeline.schedule_after_reset(cfg, day, None, state, status, job)
    assert len(scheduled) == 1


def test_runs_without_session_wait_for_todays_release(tmp_path, monkeypatch):
    from e2v import pipeline

    day = dt.date(2026, 12, 4)
    cfg, status = _synced(tmp_path, monkeypatch, day)
    early = [r["key"] for r in pipeline.queue(cfg, day, None, status, dt.datetime(2026, 12, 4, 4, 14))]
    later = [r["key"] for r in pipeline.queue(cfg, day, None, status, dt.datetime(2026, 12, 4, 9, 0))]
    assert "NA|2026-12-04" not in early and "RY|2026-12-03" in early  # NA (AM) not out at 04:14
    assert "NA|2026-12-04" in later


def test_only_one_run_at_a_time(tmp_path, monkeypatch):
    from e2v import pipeline

    cfg, status = _synced(tmp_path, monkeypatch, dt.date(2026, 12, 4))
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])
    monkeypatch.setattr(pipeline, "process_report", lambda row, *a, **k: None)
    held = pipeline._lock(cfg)  # another run is going
    assert held is not None and pipeline._lock(cfg) is None
    assert pipeline.cmd_run(cfg, _args(label="Every5h")) == 0
    job = pipeline.State(tmp_path / "state.db").jobs(1)[0]
    assert job["result"] == "skipped" and job["command"].endswith("--label Every5h")
    held.close()  # that run ended: the next one works
    assert pipeline.cmd_run(cfg, _args(label="Every5h")) == 0
    assert pipeline.State(tmp_path / "state.db").jobs(1)[0]["result"] != "skipped"


def test_ir_source_user_agent_and_render(tmp_path, monkeypatch):
    """ir_sources.yaml user_agent / render reach the page fetch and the PDF downloads."""
    from e2v import collector

    cfg = _cfg(tmp_path)
    src = tmp_path / "ir_sources.yaml"
    src.write_text("BMO:\n  name: Bank of Montreal\n  ir_url: https://bmo.example/ir\n"
                   "  user_agent: Mozilla/5.0\n  render: true\n", encoding="utf-8")
    cfg["documents"] = {**cfg["documents"], "ir_sources_file": str(src)}
    seen = {}
    page = ('<a href="/q/2026-q4/Q426-EarningsRelease-en.pdf">Q4 2026 release</a>'
            '<a href="/q/2026-q4/Q4_26_Invite.pdf">Q4 2026 call invitation</a>')

    def fake_html(url, fallback, ua, render):
        seen.update(page_ua=ua, render=render)
        return page

    def fake_download(url, dest, max_mb, ua, text):
        seen.setdefault("downloads", []).append((url.rsplit("/", 1)[1], ua))
        p = dest / url.rsplit("/", 1)[1]
        p.write_bytes(b"%PDF-")
        return p
    monkeypatch.setattr(collector, "_get_html", fake_html)
    monkeypatch.setattr(collector, "download_pdf", fake_download)
    from e2v import pipeline

    event = pipeline.event_from_row({"key": "BMO|2026-12-02", "symbol": "BMO.TO",
                                     "company": "Bank of Montreal", "earnings_date": "2026-12-02",
                                     "period": "Q4 2026"})
    pdfs, url, _ = collector.collect_documents(event, cfg, tmp_path)
    assert seen["page_ua"] == "Mozilla/5.0" and seen["render"] is True
    assert seen["downloads"] == [("Q426-EarningsRelease-en.pdf", "Mozilla/5.0")]  # no invitation


# As on news.brp.com: the links are ids, only their title names the file and the quarter.
BRP_HTML = """
<a href="/events/event-details/brp-inc-fy27-third-quarter-results">Webcast</a>
<a href="/static-files/fbb7" type="application/pdf" title="BRP_Q3FY27_Press_Release_Final.pdf">Press Release</a>
<a href="/static-files/24e2" type="application/pdf" title="BRP_Q3FY27_MDA_Final.pdf">MD&amp;A</a>
<a href="/static-files/876f" type="application/pdf" title="BRP - FY27Q3 Earnings Presentation vF.pdf">Webcast Presentation</a>
<a href="/static-files/aacd" type="application/pdf" title="Q2FY27_BRP Press Release.pdf">Press Release</a>
<a href="/system/files/2026/09/02/BRP%20-%20FY27Q2%20Earnings%20Presentation%20vF.pdf" type="application/pdf">Webcast Presentation</a>
"""
BRP_URL = "https://news.brp.com/investors/financial-documents/quarterly-results"


def _brp(tmp_path, monkeypatch, sources: str, html: str, discovered=None):
    """Collect BRP's documents with the IR page and PDF downloads faked."""
    from e2v import collector, pipeline

    cfg = _cfg(tmp_path)
    src = tmp_path / "ir_sources.yaml"
    src.write_text(sources, encoding="utf-8")
    cfg["documents"] = {**cfg["documents"], "ir_sources_file": str(src)}

    def fake_download(url, dest, max_mb, ua, text):
        p = dest / collector._file_name(url, text)
        p.write_bytes(b"%PDF-")
        return p
    monkeypatch.setattr(collector, "_get_html", lambda *a: html if a[0] == BRP_URL else "")
    monkeypatch.setattr(collector, "download_pdf", fake_download)
    monkeypatch.setattr(collector, "last_modified", lambda *a: None)
    monkeypatch.setattr(collector.llm, "discover_ir_page", lambda *a: discovered)
    event = pipeline.event_from_row({"key": "DOO|2026-12-03", "symbol": "DOO.TO",
                                     "company": "BRP Inc.", "earnings_date": "2026-12-03"})
    pdfs, url, urls = collector.collect_documents(event, cfg, tmp_path)
    names = [p.name for p in pdfs]
    return names, url, collector.infer_period(event, urls + names), collector.load_sources(src)


def test_pdf_links_without_a_file_name_and_page_saved_for_next_quarter(tmp_path, monkeypatch):
    names, url, period, saved = _brp(tmp_path, monkeypatch, "", BRP_HTML, discovered=BRP_URL)
    assert len(set(names)) == 3 and all("Q3" in n and n.endswith(".pdf") for n in names)
    assert url == BRP_URL and period == ("Q3", 2027)
    assert saved["DOO"] == {"name": "BRP Inc.", "ir_url": BRP_URL, "verified": False}


def test_configured_page_is_kept_when_it_gives_nothing(tmp_path, monkeypatch):
    sources = f"DOO:\n  name: BRP Inc.\n  ir_url: {BRP_URL}\n  verified: true\n"
    names, url, _, saved = _brp(tmp_path, monkeypatch, sources, "", discovered="https://x.com/ir")
    assert names == [] and url == BRP_URL and saved["DOO"]["ir_url"] == BRP_URL


def test_verified_page_is_not_replaced_by_a_discovered_one(tmp_path, monkeypatch):
    sources = "DOO:\n  name: BRP\n  ir_url: https://brp.example/ir\n  verified: true\n"
    names, url, _, saved = _brp(tmp_path, monkeypatch, sources, BRP_HTML, discovered=BRP_URL)
    assert len(names) == 3 and url == BRP_URL
    assert saved["DOO"]["ir_url"] == "https://brp.example/ir"


def test_link_period_in_folders_and_plus_signs():
    from e2v.collector import link_period

    assert link_period("https://x.com/docs/2026/Q3/report-to-shareholders.pdf") == (2026, "Q3")
    assert link_period("https://x.com/26Q4+-+EQB+Earnings+Presentation+vF.pdf") == (2026, "Q4")
    assert link_period("https://x.com/EQB+Release+-+Q3+2026+SEDAR.pdf") == (2026, "Q3")
    assert link_period("https://x.com/BB-08.31.2026-10Q.pdf", "Q2") is None


def test_annual_report_year_is_not_the_upload_folder():
    from e2v.collector import find_period_links

    html = ('<a href="/files/2026-09/2016ANNUALREPORT.pdf">Annual report, March 31, 2016</a>'
            '<a href="/files/2026-09/2026AnnualReport.pdf">Annual report</a>')
    _, links = find_period_links(html, "https://x.com/", "Q4", 2026, dt.date(2026, 12, 10))
    assert links == ["https://x.com/files/2026-09/2026AnnualReport.pdf"]


def test_fallback_never_takes_another_quarter():
    from e2v.collector import find_pdf_links

    html = ('<a href="/MDA_2026_Q3.pdf">Q3 2026 results MD&A</a>'
            '<a href="/MDA_2026_results.pdf">Annual MD&A</a>')
    links = [h for _, h in find_pdf_links(html, "https://x.com/", "Q4", dt.date(2026, 12, 10))]
    assert links == ["https://x.com/MDA_2026_results.pdf"]


def test_year_placeholder_in_a_saved_page():
    from e2v import pipeline
    from e2v.collector import source_urls

    event = pipeline.event_from_row({"key": "EQB|2027-02-25", "symbol": "EQB.TO", "company": "EQB",
                                     "earnings_date": "2027-02-25"})
    assert source_urls({"ir_url": "https://x.com/{year}"}, event) == [
        "https://x.com/2027", "https://x.com/2026"]
    assert source_urls({"ir_url": "https://x.com/ir"}, event) == ["https://x.com/ir"]
    assert source_urls({}, event) == []


def _no_pdfs(tmp_path, monkeypatch, day, **sel):
    """A queue where RY's PDFs are nowhere and every other report has one."""
    from e2v import pipeline
    from e2v import videogen_notebooklm as vg

    cfg, status = _synced(tmp_path, monkeypatch, day, **sel)
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])

    def collect(event, cfg, run_dir, attempts):
        if event.ticker == "RY":
            return [], "https://rbc.com/ir", []
        pdf = run_dir / "q4-2026.pdf"
        pdf.write_bytes(b"%PDF-")
        return [pdf], "https://x.com/ir", ["https://x.com/q4-2026.pdf"]
    made, notes = [], []
    monkeypatch.setattr(pipeline.collector, "collect_documents", collect)
    monkeypatch.setattr(pipeline.collector, "search_documents", lambda *a: ([], None, []))
    monkeypatch.setattr(pipeline.llm, "find_news_links", lambda *a: ["https://news.com/ry"])
    monkeypatch.setattr(pipeline.notify, "notify", lambda m, title, msg: notes.append(title))
    monkeypatch.setattr(vg, "generate_videos", lambda title, pdfs, *a, **k: made.append(
        (title.split(" Q")[0], [p.name for p in pdfs])) or vg.VideoResult(notebook_id="nb"))
    monkeypatch.setattr(pipeline, "upload_videos", lambda *a: ["uploaded"])
    return pipeline, cfg, status, made, notes


def test_report_without_pdfs_waits_and_frees_its_slot(tmp_path, monkeypatch):
    pipeline, cfg, status, made, notes = _no_pdfs(tmp_path, monkeypatch, dt.date(2026, 12, 4),
                                                  max_companies_per_run=1)
    assert pipeline.cmd_run(cfg, _args()) == 0
    row = status.get("RY|2026-12-03")
    assert row["stage"] == "pending" and row["last_error"].startswith("waiting: no report PDFs")
    assert (row.get("attempts") or "0") == "0"
    assert len(made) == 1 and "Royal Bank" not in made[0][0]  # the next report got the slot
    assert sum(n.startswith("Waiting for PDFs") for n in notes) == 1
    pipeline.cmd_run(cfg, _args())
    assert sum(n.startswith("Waiting for PDFs") for n in notes) == 1  # told only once


def test_pdfs_saved_by_hand_are_used(tmp_path, monkeypatch):
    pipeline, cfg, status, made, _ = _no_pdfs(tmp_path, monkeypatch, dt.date(2026, 12, 4))
    run_dir = tmp_path / "runs" / "2026-12-03_RY"
    run_dir.mkdir(parents=True)
    (run_dir / "RY_Q4FY26_Report.pdf").write_bytes(b"%PDF-1.7")
    (run_dir / "broken.pdf").write_bytes(b"<html>")
    assert pipeline.cmd_run(cfg, _args(ticker="RY")) == 0
    assert [pdfs for _, pdfs in made] == [["RY_Q4FY26_Report.pdf"]]
    assert status.get("RY|2026-12-03")["stage"] == "done"


def test_waiting_for_pdfs_ends(tmp_path, monkeypatch):
    pipeline, cfg, status, made, notes = _no_pdfs(tmp_path, monkeypatch, dt.date(2026, 12, 4))
    ok, outcome = pipeline._attempt(status.get("RY|2026-12-03"), cfg,
                                    pipeline.State(tmp_path / "state.db"), status, False,
                                    day=dt.date(2026, 12, 18))
    assert not ok and outcome.startswith("gave up") and made == []
    assert status.get("RY|2026-12-03")["stage"] == "failed" and notes == ["FAILED: Royal Bank of Canada"]
def test_state_upsert_only_sets_known_columns(tmp_path):
    import pytest
    from e2v.state import State

    state = State(tmp_path / "state.db")
    state.upsert("RY|2026-12-03", notebook_id="nb1", generation_day="2026-12-03")
    assert state.get("RY|2026-12-03")["notebook_id"] == "nb1"
    with pytest.raises(ValueError):
        state.upsert("RY|2026-12-03", **{"notebook_id=1; DROP TABLE runs; --": "x"})

