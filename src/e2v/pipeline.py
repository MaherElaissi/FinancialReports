"""Daily pipeline driven by data/report_status.csv (one row per report).

Each run:
  1. sync  - reads the earnings calendars and adds every qualifying TSX report from the
             selection window up to `selection.lookahead_days` ahead (stage `scheduled`).
  2. work  - every row whose earnings date has come and that is not done is picked up at
             its first unfinished step: documents -> notebook -> videos -> YouTube upload.
             Nothing finished is redone: downloaded PDFs, the notebook, videos that are
             generating or downloaded, and uploads are all reused.

Usage (from project root, with PYTHONPATH=src or `pip install -e .`):
    python -m e2v.pipeline calendar                 # calendars + the queue (read-only)
    python -m e2v.pipeline sync                     # only update report_status.csv
    python -m e2v.pipeline auth-youtube             # one-time OAuth login
    python -m e2v.pipeline run --session AM         # morning run (pre-market releases)
    python -m e2v.pipeline run --session PM         # evening run (after-close releases)
    python -m e2v.pipeline run --dry-run            # everything except the YouTube upload
    python -m e2v.pipeline run --ticker NA --date 2026-12-04   # force one report (also retries)
    python -m e2v.pipeline run --first --dry-run    # test: first company listed on the calendar
    python -m e2v.pipeline upload --ticker RY --date 2026-12-03   # upload videos already in data/runs
    python -m e2v.pipeline dashboard                # open data/dashboard.html (runs + reports)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
import traceback
from pathlib import Path
from zoneinfo import ZoneInfo

from . import (check, collector, dashboard, llm, metadata, notify, scheduler, thumbnail, video_tools,
               youtube)
from .calendar_te import EarningsEvent, fetch_calendar, parse_money
from .calendar_yahoo import fetch_yahoo
from .config import load_config
from .report_status import (DOCUMENTS, DONE, FAILED, FINISHED, NOTEBOOK, PENDING, READY, SCHEDULED,
                            SKIP, UPLOADING, ReportStatus, make_key, ticker_of)
from .selector import qualifies
from .state import State

log = logging.getLogger("e2v")
KINDS = {"EXPLAINER": "explainer", "SHORT": "short"}   # NotebookLM format -> file / column name
STARTED = {DOCUMENTS, NOTEBOOK, READY, UPLOADING}


def _today(cfg) -> dt.date:
    return dt.datetime.now(ZoneInfo(cfg.get("timezone", "America/Toronto"))).date()


def _window_start(cfg, day: dt.date) -> dt.date:
    return day.replace(day=1) if cfg.selection.get("window", "today") == "month" else day


def fetch_events(cfg, day: dt.date, until: dt.date | None = None) -> list:
    """Trading Economics + Yahoo Finance calendars, merged.

    Trading Economics comes first (so `--first` is its first row) and wins when both list
    the same ticker on the same day. Yahoo is read for each weekday from the start of the
    selection window up to `until` (default: `day`).
    """
    events = []
    try:
        events = fetch_calendar(cfg.calendar_url, today=day)
    except Exception as exc:  # noqa: BLE001
        log.warning("Trading Economics calendar failed: %s", exc)
    yahoo_url = cfg.get("yahoo_calendar_url")
    if yahoo_url:
        start, until = _window_start(cfg, day), until or day
        days = [start + dt.timedelta(n) for n in range((until - start).days + 1)]
        days = [d for d in days if d.weekday() < 5 or d == day]
        try:
            # Trading Economics drops the class dot (EMPA); Yahoo keeps it (EMP.A = EMP-A.TO).
            seen = {(e.ticker.replace(".", ""), e.date): e for e in events}
            for y in fetch_yahoo(yahoo_url, days):
                te = seen.get((y.ticker.replace(".", ""), y.date))
                if te is None:
                    events.append(y)
                elif "." in y.ticker and "." not in te.ticker:
                    te.symbol = y.symbol
        except Exception as exc:  # noqa: BLE001
            log.warning("Yahoo calendar failed: %s", exc)
    if not events:
        raise RuntimeError("Both earnings calendars failed - see warnings above")
    return events


def _status(cfg) -> ReportStatus:
    return ReportStatus(cfg.path(cfg.storage.get("status_file", "data/report_status.csv")))


def _run_dir(cfg, event: EarningsEvent) -> Path:
    return cfg.path(cfg.storage.runs_dir) / f"{event.date}_{event.ticker}"


# ---------------------------------------------------------------- status rows <-> events

def _period(event: EarningsEvent) -> str:
    if not event.fiscal:
        return ""
    return f"{event.fiscal} {event.fiscal_year}" if event.fiscal_year else event.fiscal


def row_fields(event: EarningsEvent) -> dict:
    return {"symbol": event.yahoo_ticker, "company": event.name, "earnings_date": event.date,
            "session": event.session or "", "market_cap": event.market_cap_text or ""}


def event_from_row(row: dict) -> EarningsEvent:
    ticker = ticker_of(row["symbol"])
    period = (row.get("period") or "").split()
    fiscal = period[0].upper() if period and period[0].upper() in {"Q1", "Q2", "Q3", "Q4"} else None
    year = int(period[1]) if fiscal and len(period) > 1 and period[1].isdigit() else None
    return EarningsEvent(
        date=dt.date.fromisoformat(row["earnings_date"]), name=row.get("company") or ticker,
        symbol=f"{ticker}:CN", eps_actual=None, eps_consensus=None, eps_previous=None,
        revenue_actual=None, revenue_consensus=None, revenue_previous=None,
        market_cap=parse_money(row.get("market_cap")), market_cap_text=row.get("market_cap"),
        fiscal=fiscal, session=row.get("session") or None, importance=3, te_url=None,
        source="status", fiscal_year=year)


def _id_from_url(url: str | None) -> str | None:
    url = (url or "").strip().rstrip("/")
    return url.rsplit("/", 1)[-1] if url.startswith("http") else None


def known_uploads(row: dict, state: State) -> dict:
    """{explainer|short: YouTube id} from the CSV and the state db (either may be behind)."""
    ups = {kind: _id_from_url(row.get(f"youtube_{kind}")) for kind in KINDS.values()}
    return {**{k: v for k, v in ups.items() if v}, **state.get(row["key"])["uploads"]}


def missing_videos(cfg, row: dict, state: State) -> list[str]:
    """Formats with neither an mp4 in the run folder nor a YouTube upload."""
    event, uploads = event_from_row(row), known_uploads(row, state)
    run_dir = _run_dir(cfg, event)
    return [f for f in cfg.video.formats
            if KINDS[f] not in uploads and not (run_dir / f"{KINDS[f]}.mp4").exists()]


def new_videos(cfg, row: dict, state: State) -> list[str]:
    """Missing formats that no earlier run started generating (those need NotebookLM quota)."""
    tasks = state.get(row["key"])["tasks"]
    return [f for f in missing_videos(cfg, row, state) if f not in tasks]


def finishable(cfg, row: dict, state: State) -> list[str]:
    """Formats not on YouTube yet that need no new video: already made, or already started."""
    uploads, new = known_uploads(row, state), new_videos(cfg, row, state)
    return [f for f in cfg.video.formats if KINDS[f] not in uploads and f not in new]


def needs_notebooklm(cfg, row: dict, state: State) -> bool:
    """The row's next step talks to NotebookLM (start videos, or wait for / download them)."""
    return bool(new_videos(cfg, row, state)) or (row.get("stage") or PENDING) == NOTEBOOK


def _notify(cfg, title: str, message: str) -> None:
    """Send a notification and record the result, so the dashboard shows when one failed."""
    method = cfg.notify.get("method", "none")
    error = notify.notify(method, title, message)
    if method != "none":
        check.save_results(cfg, [{
            "name": "Notifications", "ok": not error,
            "detail": f"not sent: {error}. Message: {title}" if error else f"{method}: sent '{title}'",
            "fix": "check the notify settings in .env and config.yaml" if error else ""}])


def signed_out_blocker(cfg, job: "Job | None" = None) -> str | None:
    """Check the NotebookLM sign-in once per run; run `notebooklm login` if it expired.
    Returns why NotebookLM can't be used now, or None. Notifies when it stays signed out."""
    from .videogen_notebooklm import ensure_signed_in  # lazy: heavy import

    reason = ensure_signed_in(cfg.video)
    if reason:
        log.error(reason)
        if job:
            job.note("*", reason)
        _notify(cfg, "NotebookLM is signed out",
                      "The job can't make videos until you sign in again: run notebooklm login "
                      "(or python -m e2v.pipeline check). Reports wait without using attempts.")
    return reason


def quota_blocker(cfg, key: str, day: dt.date, state: State, formats: list[str]) -> str | None:
    """Why a report may not start new videos now, or None when it may.

    - at most selection.max_companies_per_day reports per day (a report started earlier
      today and resumed now does not count twice);
    - NotebookLM's five-hour usage must be under video.max_usage_percent, so both videos
      of the report fit in what is left. When only some `formats` are still missing, they
      just have to fit, by NotebookLM's own cost estimate.
    """
    per_day = int(cfg.selection.get("max_companies_per_day", 2))
    started = state.generated_on(day) - {key}
    if len(started) >= per_day:
        return f"{len(started)} reports already started today (max_companies_per_day={per_day})"
    limit = cfg.video.get("max_usage_percent")
    if limit is None:
        return None
    from .videogen_notebooklm import get_usage  # lazy: heavy import

    try:
        usage = get_usage(cfg.video, formats)
    except Exception as exc:  # noqa: BLE001 - NotebookLM itself still refuses when out of quota
        log.warning("Could not read NotebookLM usage, continuing without the check: %s", exc)
        return None
    log.info("NotebookLM usage: %.0f%% of the five-hour limit (resets %s), %.0f%% weekly; "
             "the videos cost about %.0f%%", usage.used_percent, f"{usage.resets_at:%H:%M}",
             usage.weekly_used_percent, usage.video_cost_percent)
    if len(formats) < len(cfg.video.formats) and usage.video_cost_percent:
        if usage.used_percent + usage.video_cost_percent > 100:
            return (f"NotebookLM usage is {usage.used_percent:.0f}% and the missing video needs "
                    f"about {usage.video_cost_percent:.0f}%, resets {usage.resets_at:%a %H:%M}")
    elif usage.used_percent >= float(limit):
        return (f"NotebookLM usage is {usage.used_percent:.0f}% (must be under {limit}%), "
                f"resets {usage.resets_at:%a %H:%M}")
    if not usage.sufficient:
        return "NotebookLM reports not enough quota for the videos"
    return None


def _work_started(row: dict, state: State) -> bool:
    """A notebook, video or upload exists for this row (the CSV or the state db may be behind)."""
    saved = state.get(row["key"])
    return bool(row.get("notebook_url") or row.get("youtube_explainer") or row.get("youtube_short")
                or saved.get("notebook_id") or saved["tasks"] or saved["uploads"])


def _same_report(row: dict, e: EarningsEvent) -> bool:
    """`row` is the same report as `e` under another date: calendars move dates, sometimes by
    a day every day. Quarterly reports are about 90 days apart."""
    return (row["key"].split("|")[0] == e.ticker and row["key"] != make_key(e.ticker, e.date)
            and bool(row.get("earnings_date"))
            and abs((dt.date.fromisoformat(row["earnings_date"]) - e.date).days) <= 30)


def sync_calendar(cfg, day: dt.date, status: ReportStatus) -> list[EarningsEvent]:
    """Add/refresh a row for every qualifying report from the window start to the lookahead."""
    until = day + dt.timedelta(days=int(cfg.selection.get("lookahead_days", 7)))
    events = fetch_events(cfg, day, until)
    start, rows = _window_start(cfg, day), {r["key"]: r for r in status.rows()}
    state = State(cfg.path(cfg.storage.state_db))
    by_ticker: dict[str, EarningsEvent] = {}
    for e in events:  # Trading Economics first, so it wins a date disagreement with Yahoo
        if start <= e.date <= until and qualifies(e, cfg.selection):
            by_ticker.setdefault(e.ticker, e)
    for e in by_ticker.values():
        key, fields = make_key(e.ticker, e.date), row_fields(e)
        row = rows.get(key)
        if row and row.get("stage") in FINISHED:
            continue  # nothing left to do: don't refresh its market cap every run
        if row is None:
            others = [r for r in rows.values() if _same_report(r, e)]
            # Already made (or being made, or skipped) under its earlier date: not a new report.
            kept = next((r for r in others
                         if (r.get("stage") in (DONE, SKIP) or _work_started(r, state))
                         and not (_period(e) and r.get("period") and r["period"] != _period(e))),
                        None)
            if kept:
                log.info("%s on %s is the report already in the queue as %s (%s)", e.ticker,
                         e.date, kept["key"], kept.get("stage") or PENDING)
                continue
            fields["stage"] = SCHEDULED if e.date > day else PENDING
            log.info("New report in the queue: %s %s on %s", e.ticker, _period(e), e.date)
            # A report that moved to another date: drop its old, never-started row.
            for r in others:
                if r.get("stage") in (SCHEDULED, PENDING) and not _work_started(r, state):
                    log.info("%s moved from %s to %s", e.ticker, r["earnings_date"], e.date)
                    status.remove(r["key"])
        if _period(e) and not (row or {}).get("period"):
            fields["period"] = _period(e)
        status.update(key, **fields)
    return events


def _released(cfg, row: dict, now: dt.datetime) -> bool:
    """Has today's report been released yet? (selection.release_times, local time)"""
    times = {"AM": "07:30", "PM": "17:30", **cfg.selection.get("release_times", {})}
    hh, mm = map(int, times.get((row.get("session") or "AM").upper(), times["AM"]).split(":"))
    return now.time() >= dt.time(hh, mm)


def queue(cfg, day: dt.date, session: str | None, status: ReportStatus,
          now: dt.datetime | None = None) -> list[dict]:
    """Rows to work on now: due, not finished; reports already under way first.

    With `now` (runs without --session: the every-5-hours run and the retry), today's
    reports are only due once their release time has passed.
    """
    due = []
    for row in status.rows():
        stage = row.get("stage") or PENDING
        if stage in FINISHED or not row.get("earnings_date"):
            continue
        date = dt.date.fromisoformat(row["earnings_date"])
        if date > day:
            continue
        # Today's after-close reports wait for the PM run (and vice versa).
        if date == day and session and row.get("session") and row["session"].upper() != session:
            continue
        if date == day and not session and now and not _released(cfg, row, now):
            continue
        due.append(row)
    due.sort(key=lambda r: (r.get("stage") not in STARTED, -(parse_money(r.get("market_cap")) or 0),
                            r["earnings_date"]))
    return due


# ---------------------------------------------------------------- one report

DASHBOARD_URL = "http://127.0.0.1:8765/"


def _search(event: EarningsEvent, cfg, run_dir: Path, key: str, status: ReportStatus,
            saved_page: str | None) -> tuple[list[Path], str | None, list[str]]:
    """The saved page gave nothing: look for the report with Google, and alert the user that
    the link needs an update. Returns what collect_documents does."""
    pdfs, page, urls = collector.collect_documents(event, cfg, run_dir, ("discovered",))
    searches = [("with a Google search", collector.search_documents),
                ("on SEC EDGAR", collector.edgar_documents)]
    # The full report is often posted after the release: give it some time first.
    if (_today(cfg) - event.date).days >= cfg.documents.get("press_release_after_days", 2):
        searches.append(("as a press release only", collector.press_release))
    where = "with a Google search"
    for how, search in searches:
        if pdfs:
            break
        try:
            pdfs, page, urls = search(event, cfg, run_dir)
            where = how
        except Exception as exc:  # noqa: BLE001
            log.warning("Looking for the report %s failed: %s", how, exc)
    problem = ("The saved link gave no PDFs for this report (not posted yet, moved, or the site "
               "blocks the job)." if saved_page else "No results page is saved for this company.")
    source = collector.load_sources(cfg.path(cfg.documents.ir_sources_file)).get(event.ticker) or {}
    if pdfs and page in collector.source_urls(source, event):
        status.update(key, link_alert="", link_suggestion="", news_links="")  # saved just now
    elif pdfs:
        found = f"{problem} {len(pdfs)} document(s) were found {where} and used."
        status.update(key, link_alert=found, news_links="",
                      link_suggestion=page if where == "with a Google search"
                      and ".pdf" not in page.lower() else "")
        _notify(cfg, f"Update the link: {event.name}",
                      f"{found}\n{page}\n\nUpdate the link for the next report: {DASHBOARD_URL}")
    else:
        page, news = saved_page, []
        try:
            news = llm.find_news_links(cfg.llm.model, event.name, event.ticker, event.fiscal or "",
                                       str(event.date), 3, [])
        except Exception as exc:  # noqa: BLE001
            log.warning("News search failed: %s", exc)
        status.update(key, link_alert=f"{problem} No other search found it either.",
                      link_suggestion="", news_links=" | ".join(news), searched_on=_today(cfg))
    return pdfs, page, urls


class VideosWaiting(Exception):
    """What could be finished is uploaded; the report's other video waits for quota."""


class NoPdfsYet(Exception):
    """The report's PDFs are not available: it waits, no video is made from news alone."""


def _documents(event: EarningsEvent, cfg, run_dir: Path, key: str, status: ReportStatus) -> dict:
    """Download the PDFs and find news links once; later runs read them from sources.json.

    PDFs come from the saved results page, else from the run folder (saved there by hand), else,
    once a day, from a Google search, SEC EDGAR or the press release. If the saved page didn't give them, the row gets a
    link alert for the dashboard. Without any PDF raises NoPdfsYet."""
    path = run_dir / "sources.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    status.update(key, stage=DOCUMENTS)
    pdfs, ir_url, pdf_urls = collector.collect_documents(event, cfg, run_dir, ("configured",))
    if pdfs:
        status.update(key, link_alert="", link_suggestion="", news_links="")
    else:  # saved there by hand, for sites that refuse the job (BRP)
        pdfs = [p for p in sorted(run_dir.glob("*.pdf")) if p.read_bytes()[:5] == b"%PDF-"]
    if not pdfs and status.get(key).get("searched_on") != str(_today(cfg)):
        pdfs, ir_url, pdf_urls = _search(event, cfg, run_dir, key, status, ir_url)
    # The file names too: some sites' PDF links are only an id (/static-files/<id>).
    quarter, year = collector.infer_period(event, pdf_urls + [p.name for p in pdfs])
    period = f"{quarter} {year}" if quarter else str(year)
    log.info("%s %s: %d PDFs from %s", event.ticker, period, len(pdfs), ir_url)
    status.update(key, period=period, ir_page=ir_url, report_links=" | ".join(pdf_urls),
                  pdfs_found=len(pdfs))
    if not pdfs:
        raise NoPdfsYet(f"no report PDFs found on {ir_url or 'any results page'}. "
                        f"To go ahead, save them in {run_dir}")
    news: list[str] = []
    try:
        news = llm.find_news_links(cfg.llm.model, event.name, event.ticker, period,
                                   str(event.date), cfg.documents.get("extra_web_sources", 2),
                                   list(cfg.documents.get("exclude_domains", [])))
    except Exception as exc:  # noqa: BLE001
        log.warning("News search failed: %s", exc)
    status.update(key, news_links_found=len(news))
    docs = {"ir_url": ir_url, "pdfs": [p.name for p in pdfs], "pdf_urls": pdf_urls,
            "news": news, "quarter": quarter, "year": year}
    path.write_text(json.dumps(docs, indent=2), encoding="utf-8")
    return docs


def _docs_without_collecting(event: EarningsEvent, cfg, run_dir: Path) -> dict:
    """Metadata inputs for videos made by an older version that wrote no sources.json."""
    quarter, year = collector.infer_period(event, [p.name for p in sorted(run_dir.glob("*.pdf"))])
    source = collector.load_sources(cfg.path(cfg.documents.ir_sources_file)).get(event.ticker) or {}
    return {"ir_url": next(iter(collector.source_urls(source, event)), None), "pdfs": [], "pdf_urls": [], "news": [], "quarter": quarter,
            "year": year}


def process_report(row: dict, cfg, state: State, status: ReportStatus, dry_run: bool,
                   allow_generate: bool = True, day: dt.date | None = None,
                   hold: str | None = None) -> str | None:
    """Take one report from wherever it stopped to uploaded. Returns a summary, or None if
    there was nothing left to do.

    `hold` is why no new video may be started now: only videos already made or started are
    finished and uploaded, then VideosWaiting is raised."""
    key, event = row["key"], event_from_row(row)
    run_dir = _run_dir(cfg, event)
    run_dir.mkdir(parents=True, exist_ok=True)
    uploads = known_uploads(row, state)
    if all(KINDS[f] in uploads for f in cfg.video.formats):
        status.update(key, stage=DONE)
        return None
    status.update(key, last_error="")
    missing = missing_videos(cfg, row, state)
    if hold:
        new = new_videos(cfg, row, state)
        missing = [f for f in missing if f not in new]
    if missing and not allow_generate:
        raise RuntimeError(f"No {', '.join(KINDS[f] for f in missing)}.mp4 in {run_dir}")

    # 1) Documents (only needed while a video still has to be made)
    if missing or (run_dir / "sources.json").exists():
        docs = _documents(event, cfg, run_dir, key, status)
    else:
        docs = _docs_without_collecting(event, cfg, run_dir)
    quarter, year = docs["quarter"], docs["year"]
    period = f"{quarter} {year}" if quarter else str(year)
    sources = ([docs["ir_url"]] if docs["ir_url"] else []) + docs["news"]

    # 2) Notebook + videos: reuse the notebook and any video already started
    errors: list[str] = []
    saved = state.get(key)
    notebook_id = saved.get("notebook_id") or _id_from_url(row.get("notebook_url"))
    if missing:
        status.update(key, stage=NOTEBOOK)
        vcfg = cfg.video
        prompt = cfg.path(vcfg.prompt_file).read_text(encoding="utf-8").format_map(
            {"company": event.name, "ticker": event.ticker, "fiscal": quarter or "", "year": year,
             "date": f"{event.date:%B %d, %Y}"})
        from .videogen_notebooklm import generate_videos  # lazy: heavy import

        facts = run_dir / "facts.md"
        result = generate_videos(
            f"{event.name} {period} Earnings Call", [run_dir / n for n in docs["pdfs"]],
            docs["news"], prompt, vcfg, run_dir, formats=missing, notebook_id=notebook_id,
            tasks=saved["tasks"], want_facts=not facts.exists(),
            on_status=lambda **fields: status.update(key, **fields),
            on_save=lambda **ids: state.upsert(key, **ids),
            # Counts toward max_companies_per_day only once NotebookLM starts a video for it:
            # a report that fails earlier (no PDFs) or reuses existing videos doesn't use a slot.
            on_started=lambda fmt: state.upsert(key, generation_day=str(day or _today(cfg))))
        notebook_id, errors = result.notebook_id, result.errors
        if result.facts:
            facts.write_text(result.facts, encoding="utf-8")

    # 3) Metadata + upload of every video that is not on YouTube yet
    videos = {f: run_dir / f"{KINDS[f]}.mp4" for f in cfg.video.formats
              if (run_dir / f"{KINDS[f]}.mp4").exists()}
    status.update(key, stage=READY if dry_run else UPLOADING)
    lines = upload_videos(event, key, videos, uploads, sources, quarter, year, cfg, state,
                          status, dry_run)
    if errors:  # the videos that did finish are uploaded; the rest is retried next run
        raise RuntimeError("; ".join(errors))
    if hold:
        status.update(key, stage=NOTEBOOK)
        raise VideosWaiting(hold, "\n\n".join(lines))
    status.update(key, stage=READY if dry_run else DONE)
    notebook = f"Notebook: https://notebooklm.google.com/notebook/{notebook_id}" if notebook_id else ""
    return f"{event.name} ({event.ticker}) {period}\n{notebook}\n\n" + "\n\n".join(lines)


def upload_videos(event, key: str, videos: dict, uploads: dict, sources: list[str],
                  quarter: str | None, year: int, cfg, state: State, status: ReportStatus,
                  dry_run: bool) -> list[str]:
    """Build metadata for each video (format -> mp4) and upload it once. Returns summary lines."""
    run_dir = _run_dir(cfg, event)
    uploads = dict(uploads)
    plan = [(KINDS[f], video_tools.ensure_vertical(p) if f == "SHORT" else p)
            for f, p in videos.items()]
    svc = None
    thumbs = state.get(key)["thumbnails"] if thumbnails_on(cfg) else None
    retry_playlist = {k for k, v in state.get(key)["playlist"].items() if v == "failed"}
    if not dry_run and any(kind not in uploads or (thumbs is not None and kind not in thumbs)
                           or kind in retry_playlist for kind, _ in plan):
        svc = youtube.get_service(cfg.path(cfg.youtube.client_secrets),
                                  cfg.path(cfg.youtube.token_file))
        youtube.check_channel(svc, cfg.youtube)
    lines = []
    for kind, path in plan:
        meta = metadata.build_metadata(event, kind, cfg, sources, quarter, year)
        (run_dir / f"{kind}_metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        if dry_run and kind not in uploads:
            lines.append(f"[dry-run] {kind}: {meta['title']} ({path})")
            status.update(key, **{f"youtube_{kind}": "dry-run (not uploaded)"})
            continue
        if kind not in uploads:  # idempotent: never upload twice
            status.update(key, **{f"youtube_{kind}": "uploading"})
            try:
                uploads[kind] = youtube.upload_video(svc, path, meta, cfg.youtube)
            except Exception:
                status.update(key, **{f"youtube_{kind}": "failed"})
                raise
            state.upsert(key, uploads=uploads)
            retry_playlist.add(kind)  # just uploaded: goes in the playlist too
        if kind in retry_playlist:
            add_to_playlist(cfg, svc, state, key, kind, uploads[kind])
        url = (f"https://youtube.com/shorts/{uploads[kind]}" if kind == "short"
               else f"https://youtu.be/{uploads[kind]}")
        status.update(key, **{f"youtube_{kind}": url})
        lines.append(f"{kind}: {meta['title']}\n{url}")
        if thumbs is not None and kind not in thumbs:
            try:
                set_thumbnail(cfg, svc, state, key, event, kind, uploads[kind],
                              f"{quarter} {year}" if quarter else str(year))
            except ThumbnailLimit as exc:
                log.warning("%s: thumbnails are left for a later run", exc)
                thumbs = None
    return lines


def playlist_kinds(cfg) -> set[str]:
    """Kinds of video (explainer / short) that go in youtube.playlist_id; none without one."""
    if not cfg.youtube.get("playlist_id"):
        return set()
    return {k.lower() for k in cfg.youtube.get("playlist_videos", ["explainer"])}


def add_to_playlist(cfg, svc, state: State, key: str, kind: str, video_id: str) -> bool:
    """Put an uploaded video in the playlist. A failure is logged, not raised: the video is up,
    and every later run tries again (catch_up_playlist)."""
    if kind not in playlist_kinds(cfg):
        return True
    done = state.get(key)["playlist"]
    try:
        youtube.add_to_playlist(svc, cfg.youtube.playlist_id, video_id)
        done[kind] = "added"
    except Exception as exc:  # noqa: BLE001
        log.warning("Adding %s %s to the playlist failed: %s", key, kind, exc)
        done[kind] = "failed"
    state.upsert(key, playlist=done)
    return done[kind] == "added"


def catch_up_playlist(cfg, state: State, status: ReportStatus, job: "Job", svc=None) -> int:
    """Add the videos an earlier run could not put in the playlist. Returns how many failed."""
    todo = [(row["key"], kind, known_uploads(row, state).get(kind))
            for row in status.rows()
            for kind, v in state.get(row["key"])["playlist"].items() if v == "failed"]
    todo = [t for t in todo if t[2]]
    if not todo:
        return 0
    if svc is None:
        svc = youtube.get_service(cfg.path(cfg.youtube.client_secrets),
                                  cfg.path(cfg.youtube.token_file))
        youtube.check_channel(svc, cfg.youtube)
    failed = 0
    for key, kind, video_id in todo:
        ok = add_to_playlist(cfg, svc, state, key, kind, video_id)
        failed += not ok
        job.note(key, f"{kind} added to the playlist" if ok else f"error: {kind} not added to the playlist")
    return failed


def thumbnails_on(cfg) -> bool:
    return bool((cfg.youtube.get("thumbnail") or {}).get("enabled", False))


class ThumbnailLimit(RuntimeError):
    """YouTube refuses more thumbnails for now (uploadRateLimitExceeded, a rolling limit of
    about 10 a day). Every later thumbnail would fail too, so stop trying until a later run."""


def set_thumbnail(cfg, svc, state: State, key: str, event, kind: str, video_id: str,
                  period: str) -> bool:
    """Make the video's thumbnail and set it on YouTube (svc None: only make the file).
    A failure is logged, not raised: the video is already up, and every later run tries again
    (catch_up_thumbnails). Raises ThumbnailLimit when YouTube's upload limit is reached."""
    try:
        path = thumbnail.make(kind, _run_dir(cfg, event), event.name, event.ticker, period, cfg)
        if svc is None:
            log.info("[dry-run] %s thumbnail: %s", kind, path)
            return True
        youtube.set_thumbnail(svc, video_id, path)
    except Exception as exc:
        if "uploadRateLimitExceeded" in str(exc):
            raise ThumbnailLimit(f"YouTube thumbnail upload limit reached at {key} {kind}") from exc
        log.warning("Thumbnail for %s %s failed: %s", key, kind, exc)
        return False
    thumbs = state.get(key)["thumbnails"]
    thumbs[kind] = path.name
    state.upsert(key, thumbnails=thumbs)
    return True


# ---------------------------------------------------------------- commands

def _attempt(row: dict, cfg, state: State, status: ReportStatus, dry_run: bool,
             allow_generate: bool = True, day: dt.date | None = None,
             hold: str | None = None) -> tuple[bool, str]:
    """Process one row, recording failures in the CSV. Returns (success, what happened)."""
    key = row["key"]
    name = row.get("company") or key
    log.info("Processing %s (stage: %s)", key, row.get("stage") or PENDING)
    try:
        summary = process_report(row, cfg, state, status, dry_run, allow_generate, day, hold)
        if summary:
            status.update(key, attempts=0)
            _notify(cfg, f"{'[dry-run] ' if dry_run else ''}Published: {name} "
                         f"{status.get(key).get('period') or ''}".rstrip(), summary)
            print(summary)
            return True, ("videos ready: dry run, not uploaded" if dry_run
                          else "published: " + " ".join(summary.split("\n")[-1:]))
        return True, "already done: nothing left to do"
    except VideosWaiting as exc:
        reason, uploaded = exc.args
        log.info("The rest of %s is left for a later run: %s", key, reason)
        status.update(key, attempts=0, last_error=f"waiting: {reason}"[:500])
        if not dry_run:
            _notify(cfg, f"Partly published: {name}",
                    f"{uploaded}\n\nThe other video waits: {reason}")
        return True, f"waiting: the finished video is uploaded, the other one waits: {reason}"
    except NoPdfsYet as exc:
        return _wait_for_pdfs(row, cfg, status, dry_run, day or _today(cfg), exc)
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        log.error("Failed %s: %s\n%s", key, exc, tb)
        status.update(key, last_error=str(exc)[:500])
        if dry_run:  # dry runs don't use up attempts
            return False, f"error: {exc}"
        attempts = int(status.get(key).get("attempts") or 0) + 1
        limit = int(cfg.selection.get("max_attempts", 3))
        ticker, date = key.split("|")
        retry = f"python -m e2v.pipeline run --ticker {ticker} --date {date}"
        if attempts >= limit:
            status.update(key, attempts=attempts, stage=FAILED)
            _notify(cfg, f"FAILED: {name}",
                          f"{exc}\n\nGave up after {attempts} attempts. Retry with:\n{retry}"
                          f"\n\n{tb[-1500:]}")
            return False, f"gave up: after {attempts} attempts: {exc}"
        else:
            status.update(key, attempts=attempts)
            _notify(cfg, f"Error (attempt {attempts}/{limit}): {name}",
                          f"{exc}\n\nThe next run continues where this one stopped.")
            return False, f"error: attempt {attempts}/{limit}, retried next run: {exc}"


def _wait_for_pdfs(row: dict, cfg, status: ReportStatus, dry_run: bool, day: dt.date,
                   exc: NoPdfsYet) -> tuple[bool, str]:
    """Leave the report for a later run without using an attempt; give up after
    documents.wait_for_pdfs_days. Notifies the first time and when giving up."""
    key = row["key"]
    name, days = row.get("company") or key, int(cfg.documents.get("wait_for_pdfs_days", 14))
    log.info("No PDFs for %s: %s", key, exc)
    if not dry_run and (day - dt.date.fromisoformat(row["earnings_date"])).days > days:
        status.update(key, stage=FAILED, last_error=f"gave up after {days} days: {exc}"[:500])
        ticker, date = key.split("|")
        _notify(cfg, f"FAILED: {name}",
                      f"After {days} days, {exc}\n\nThen retry with:\n"
                      f"python -m e2v.pipeline run --ticker {ticker} --date {date}")
        return False, f"gave up: after {days} days: {exc}"
    # Back to pending: nothing has started, so the calendar may still move the report.
    status.update(key, stage=PENDING, last_error=f"waiting: {exc}"[:500])
    if not dry_run and row.get("pdfs_found") != "0":  # "0": an earlier run already said so
        news = status.get(key).get("news_links", "").replace(" | ", "\n")
        _notify(cfg, f"Waiting for PDFs: {name}",
                      f"{exc}\nOr update the link on the dashboard: {DASHBOARD_URL}\n\n"
                      + (f"News about the report:\n{news}\n\n" if news else "")
                      + f"Every run looks again, for {days} days after the report date.")
    return True, f"waiting: {exc}"


def _forced_row(cfg, args, day: dt.date, status: ReportStatus, events) -> dict | None:
    """Row for `--ticker` (added to the CSV if missing); clears an earlier give-up."""
    ticker = ticker_of(args.ticker)
    # The report on --date if there is one, otherwise the latest one up to that day.
    rows = [r for r in status.rows()
            if r["key"].split("|")[0] == ticker and r["earnings_date"] <= str(day)]
    rows = [r for r in rows if r["earnings_date"] == str(day)] or rows
    if not rows:
        match = sorted((e for e in events or [] if e.ticker == ticker and e.date <= day),
                       key=lambda e: e.date, reverse=True)
        if not match:
            log.error("%s is not in %s or on the calendar", ticker, status.path)
            return None
        key = make_key(ticker, match[0].date)
        status.update(key, **row_fields(match[0]), period=_period(match[0]), stage=PENDING)
        return status.get(key)
    row = max(rows, key=lambda r: r["earnings_date"])
    if row.get("stage") in (FAILED, SKIP, DONE):
        status.update(row["key"], stage=PENDING, attempts=0)
    return status.get(row["key"])


class Job:
    """One pipeline run, recorded in state.db and shown on the dashboard."""

    def __init__(self, cfg, state: State, command: str):
        self.cfg, self.state = cfg, state
        self.id = state.start_job(command)
        dashboard.write(cfg)

    def note(self, key: str, outcome: str) -> None:
        self.state.note_job(self.id, key, outcome)
        dashboard.write(self.cfg)

    def finish(self, result: str) -> None:
        self.state.finish_job(self.id, result)
        dashboard.write(self.cfg)


def _lock(cfg):
    """Exclusive lock for the duration of a run, or None if another run holds it.

    The every-5-hours task and the usage-reset retry can start at the same time; two runs
    working on the same report would create two notebooks. The OS frees the lock if the
    process dies, so a crashed run never blocks the next one.
    """
    path = cfg.path(cfg.storage.state_db).parent / "run.lock"
    fh = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _recorded(name: str, body):
    """Run `body(cfg, args, job)` as a recorded job: ok / errors / nothing to do / crashed."""
    def cmd(cfg, args) -> int:
        flags = [f"--{k.replace('_', '-')} {v}" for k, v in vars(args).items()
                 if k in ("session", "ticker", "date") and v]
        flags += [f"--{k.replace('_', '-')}" for k in ("first", "dry_run")
                  if getattr(args, k, False)]
        if getattr(args, "label", None):
            flags.append(f"--label {args.label}")
        job = Job(cfg, State(cfg.path(cfg.storage.state_db)), " ".join([name, *flags]))
        lock = _lock(cfg)
        if lock is None:
            job.note("*", "skipped: another run is still in progress")
            job.finish("skipped")
            log.info("Another run is still in progress - nothing to do")
            return 0
        try:
            code = body(cfg, args, job)
        except BaseException as exc:
            job.note("*", f"crashed: {exc}")
            job.finish("crashed")
            raise
        finally:
            lock.close()
        notes = [n for n in job.state.jobs(1)[0]["notes"] if n["key"] != "*"]
        waited = notes and all(n["outcome"].startswith("waiting") for n in notes)
        job.finish("errors" if code else "waiting" if waited else "ok" if notes else "nothing to do")
        return code
    return cmd


def _run(cfg, args, job: Job) -> int:
    state, status = State(cfg.path(cfg.storage.state_db)), _status(cfg)
    day = dt.date.fromisoformat(args.date) if args.date else _today(cfg)
    events = None
    try:
        events = sync_calendar(cfg, day, status)
    except Exception as exc:  # noqa: BLE001 - unfinished rows can still be worked on
        log.warning("Calendar sync failed: %s", exc)
        job.note("*", f"Calendar sync failed: {exc}")

    if args.first or args.ticker:
        if args.first:
            if not events:
                return 1
            e = events[0]  # test mode: first row on the calendar page, no filters
            key = make_key(e.ticker, e.date)
            status.update(key, **row_fields(e), period=_period(e))
            if (status.get(key).get("stage") or "") in (FAILED, SKIP, DONE, SCHEDULED, ""):
                status.update(key, stage=PENDING, attempts=0)
            row = status.get(key)
        else:
            row = _forced_row(cfg, args, day, status, events)
        if not row:
            job.note("*", f"{args.ticker or 'first'}: not in the status file or on the calendar")
            return 1
        if needs_notebooklm(cfg, row, state) and signed_out_blocker(cfg, job):
            return 1
        ok, outcome = _attempt(row, cfg, state, status, args.dry_run)
        job.note(row["key"], outcome)
        return 0 if ok else 1

    now = None if args.date else dt.datetime.now(ZoneInfo(cfg.get("timezone", "America/Toronto"))
                                                 ).replace(tzinfo=None)
    rows = queue(cfg, day, args.session, status, now)
    if not rows:
        log.info("Nothing to process for %s (session=%s)", day, args.session)
        if not args.dry_run:
            _catch_up(cfg, state, status, job)
        return 0
    budget = int(cfg.selection.get("max_companies_per_run", 2))
    failures, blocked = 0, None
    # Half-finished reports first: they need the least to be published.
    rows.sort(key=lambda r: not 0 < len(new_videos(cfg, r, state)) < len(cfg.video.formats))
    signed_out = None  # checked once, before the first report that needs NotebookLM
    for row in rows:
        if needs_notebooklm(cfg, row, state):
            if signed_out is None:
                signed_out = signed_out_blocker(cfg, job) or ""
            if signed_out:
                log.info("Leaving %s for a later run: %s", row["key"], signed_out)
                status.update(row["key"], last_error=f"waiting: {signed_out}")
                job.note(row["key"], f"waiting: {signed_out}")
                continue
        # Uploading finished videos, or waiting for videos already generating, is free.
        # Starting videos uses the NotebookLM quota: check the limits first.
        new, hold = new_videos(cfg, row, state), None
        starts_videos = bool(new)
        if starts_videos:
            if budget <= 0:
                reason = "max_companies_per_run reached"
            elif len(new) < len(cfg.video.formats):  # needs less quota than a whole report
                reason = quota_blocker(cfg, row["key"], day, state, new)
            else:  # once blocked, still true for the rest of this run
                reason = blocked = blocked or quota_blocker(cfg, row["key"], day, state, new)
            if reason and finishable(cfg, row, state):
                hold, starts_videos = reason, False  # publish the video that is there
            elif reason:
                log.info("Leaving %s for a later run: %s", row["key"], reason)
                status.update(row["key"], last_error=f"waiting: {reason}")
                job.note(row["key"], f"waiting: {reason}")
                continue
            else:
                budget -= 1
        ok, outcome = _attempt(row, cfg, state, status, args.dry_run, day=day, hold=hold)
        job.note(row["key"], outcome)
        failures += not ok
        if starts_videos and outcome.startswith("waiting"):
            budget += 1  # no PDFs, so no videos were started: the next report may use the slot
    if not args.dry_run:
        _catch_up(cfg, state, status, job)
    if not args.dry_run and not args.date:
        schedule_after_reset(cfg, day, now, state, status, job)
    return 1 if failures or signed_out else 0


def _catch_up(cfg, state: State, status: ReportStatus, job: Job) -> None:
    """Thumbnails and playlists never fail a run: the videos are up, and the next run tries again."""
    try:
        catch_up_thumbnails(cfg, state, status, job)
    except Exception as exc:  # noqa: BLE001
        log.warning("Thumbnail catch-up failed: %s", exc)
    try:
        catch_up_playlist(cfg, state, status, job)
    except Exception as exc:  # noqa: BLE001
        log.warning("Playlist catch-up failed: %s", exc)


def schedule_after_reset(cfg, day: dt.date, now, state: State, status: ReportStatus,
                         job: Job) -> None:
    """Reports still need videos but NotebookLM usage is too high: run again when it resets.

    Not when today's max_companies_per_day is reached (the next AM run takes over), nor
    when usage is fine (then only max_companies_per_run held them back: the next regular
    run picks them up).
    """
    if not cfg.get("retry_after_usage_reset", True) or cfg.video.get("max_usage_percent") is None:
        return
    if not any(new_videos(cfg, r, state) for r in queue(cfg, day, None, status)):
        return
    if len(state.generated_on(day)) >= int(cfg.selection.get("max_companies_per_day", 2)):
        return
    from .videogen_notebooklm import get_usage  # lazy: heavy import

    try:
        usage = get_usage(cfg.video)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read NotebookLM usage to schedule a retry: %s", exc)
        return
    if usage.used_percent < float(cfg.video.max_usage_percent):
        return
    at = usage.resets_at + dt.timedelta(minutes=int(cfg.get("retry_margin_minutes", 5)))
    if scheduler.schedule_retry(at):
        job.note("*", f"Next run scheduled for {at:%a %b} {at.day}, {at:%H:%M}, "
                      f"after NotebookLM usage resets ({usage.used_percent:.0f}% now)")


cmd_run = _recorded("run", _run)


def _upload(cfg, args, job: Job) -> int:
    """Upload the videos of an earlier run (e.g. a dry run) without generating anything."""
    state, status = State(cfg.path(cfg.storage.state_db)), _status(cfg)
    key = make_key(ticker_of(args.ticker), args.date)
    row = status.get(key)
    if not row:  # run from before the status file drove the pipeline
        event_file = cfg.path(cfg.storage.runs_dir) / f"{args.date}_{ticker_of(args.ticker)}" / "event.json"
        if not event_file.exists():
            log.error("%s is not in %s and %s does not exist", key, status.path, event_file)
            job.note(key, f"error: no earlier run in {event_file.parent}")
            return 1
        data = json.loads(event_file.read_text(encoding="utf-8"))
        data.pop("ticker", None)
        data["date"] = dt.date.fromisoformat(data["date"])
        status.update(key, **row_fields(EarningsEvent(**data)), stage=READY)
        row = status.get(key)
    ok, outcome = _attempt(row, cfg, state, status, args.dry_run, allow_generate=False)
    job.note(key, outcome)
    return 0 if ok else 1


cmd_upload = _recorded("upload", _upload)


def missing_thumbnails(rows: list[dict], state: State, force: bool = False) -> list[tuple]:
    """(row, kind, video_id) of uploaded videos without a thumbnail, explainers first: they
    matter most and YouTube only takes about 10 thumbnails a day."""
    todo = []
    for row in rows:
        done = {} if force else state.get(row["key"])["thumbnails"]
        for kind, video_id in known_uploads(row, state).items():
            if kind not in done:
                todo.append((row, kind, video_id))
    order = list(KINDS.values())
    return sorted(todo, key=lambda t: order.index(t[1]) if t[1] in order else len(order))


def catch_up_thumbnails(cfg, state: State, status: ReportStatus, job: Job, svc=None,
                        rows: list[dict] | None = None, force: bool = False,
                        dry_run: bool = False, show: bool = False) -> int:
    """Set the thumbnails that earlier runs could not (e.g. YouTube's upload limit).
    Returns the number that failed."""
    if not thumbnails_on(cfg) and rows is None:
        return 0
    todo = missing_thumbnails(rows if rows is not None else status.rows(), state, force)
    if not todo:
        return 0
    if svc is None and not dry_run:
        svc = youtube.get_service(cfg.path(cfg.youtube.client_secrets),
                                  cfg.path(cfg.youtube.token_file))
        youtube.check_channel(svc, cfg.youtube)
    if force:  # new headline numbers and backgrounds
        for row in {r["key"]: r for r, _, _ in todo}.values():
            run_dir = _run_dir(cfg, event_from_row(row))
            for f in ["thumbnail.json", *(f"{k}_thumbnail_bg.png" for k in KINDS.values())]:
                (run_dir / f).unlink(missing_ok=True)
    failed = 0
    for i, (row, kind, video_id) in enumerate(todo):
        key, event = row["key"], event_from_row(row)
        path = _run_dir(cfg, event) / f"{kind}_thumbnail.jpg"
        try:
            ok = set_thumbnail(cfg, svc, state, key, event, kind, video_id,
                               row.get("period") or str(event.date.year))
        except ThumbnailLimit as exc:
            left = len(todo) - i
            log.warning("%s: %d thumbnail(s) left for a later run", exc, left)
            job.note("*", f"waiting: YouTube thumbnail limit, {left} thumbnail(s) left")
            if show:
                print(f"WAIT {left} thumbnail(s): YouTube's upload limit (about 10 a day) is "
                      f"reached. Every run tries again.")
            return failed + left
        failed += not ok
        job.note(key, (f"{kind} thumbnail {'made' if svc is None else 'set'}" if ok
                       else f"error: {kind} thumbnail failed"))
        if show:
            print(f"{'OK  ' if ok else 'FAIL'} {key:18} {kind:9} {path}")
    return failed


def _thumbnails(cfg, args, job: Job) -> int:
    """Make thumbnails for reports already on YouTube and set them on their videos."""
    state, status = State(cfg.path(cfg.storage.state_db)), _status(cfg)
    rows = [r for r in status.rows() if known_uploads(r, state)]
    if args.ticker:
        rows = [r for r in rows if r["key"].split("|")[0] == ticker_of(args.ticker)]
    if args.date:
        rows = [r for r in rows if r.get("earnings_date") == args.date]
    if not rows:
        log.error("No report on YouTube matches")
        return 1
    if not missing_thumbnails(rows, state, args.force):
        print("Every video already has its thumbnail (--force to remake them)")
        return 0
    failed = catch_up_thumbnails(cfg, state, status, job, rows=rows, force=args.force,
                                 dry_run=args.dry_run, show=True)
    return 1 if failed else 0


cmd_thumbnails = _recorded("thumbnails", _thumbnails)


def cmd_sync(cfg, args) -> int:
    day = dt.date.fromisoformat(args.date) if args.date else _today(cfg)
    status = _status(cfg)
    sync_calendar(cfg, day, status)
    _print_queue(cfg, day, args.session, status)
    return 0


def cmd_calendar(cfg, args) -> None:
    day = dt.date.fromisoformat(args.date) if args.date else _today(cfg)
    until = day + dt.timedelta(days=int(cfg.selection.get("lookahead_days", 7)))
    events = fetch_events(cfg, day, until)
    status = _status(cfg)
    stages = {r["key"]: r.get("stage") or PENDING for r in status.rows()}
    print(f"{'date':10} {'sym':9} {'imp':3} {'sess':4} {'mcap':>10} {'fiscal':6} {'src':5} "
          f"{'stage':9} name")
    for e in sorted(events, key=lambda e: (e.date, -(e.market_cap or 0))):
        mark = "*" if qualifies(e, cfg.selection) else " "
        print(f"{mark}{e.date} {e.symbol:9} {e.importance:3} {e.session or '':4} "
              f"{e.market_cap_text or '':>10} {e.fiscal or '':6} {e.source:5} "
              f"{stages.get(make_key(e.ticker, e.date), ''):9} {e.name}")
    print("\n* = qualifies for a video (added to the status file by `sync` / `run`)")
    _print_queue(cfg, day, args.session, status)


def _print_queue(cfg, day, session, status: ReportStatus) -> None:
    rows = queue(cfg, day, session, status)
    print(f"\nTo do on {day} (session={session or 'any'}):")
    for r in rows or []:
        print(f"  {r['key']:20} {r.get('stage') or PENDING:10} attempts={r.get('attempts') or 0}"
              f"  {r.get('company', '')}")
    if not rows:
        print("  nothing")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="e2v")
    p.add_argument("--config", default=None)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("calendar", "sync", "run"):
        sp = sub.add_parser(name)
        sp.add_argument("--date", help="YYYY-MM-DD (default: today in config timezone)")
        sp.add_argument("--session", choices=["AM", "PM"], default=None)
        if name == "run":
            sp.add_argument("--dry-run", action="store_true")
            group = sp.add_mutually_exclusive_group()
            group.add_argument("--ticker", help="force one TSX ticker (also retries a failed one); "
                                                "with --date, the report on that date")
            sp.add_argument("--label", help="which scheduled task started the run (Every5h, "
                                            "Retry); shown on the dashboard, names the log")
            group.add_argument("--first", action="store_true",
                               help="test: process the first company on the calendar, ignoring "
                                    "date/importance/market-cap filters")
    up = sub.add_parser("upload", help="upload the videos of an earlier run in data/runs")
    up.add_argument("--ticker", required=True)
    up.add_argument("--date", required=True, help="report date YYYY-MM-DD (the run folder's date)")
    up.add_argument("--dry-run", action="store_true", help="only write the metadata files")
    th = sub.add_parser("thumbnails", help="make thumbnails for videos already on YouTube and "
                                           "set them (once per video)")
    th.add_argument("--ticker", help="only this ticker")
    th.add_argument("--date", help="only reports on this date YYYY-MM-DD")
    th.add_argument("--force", action="store_true",
                    help="remake them (new headline number + background) and set them again")
    th.add_argument("--dry-run", action="store_true", help="only make the image files")
    sub.add_parser("auth-youtube")
    ck = sub.add_parser("check", help="test the connection to NotebookLM, Gemini and YouTube")
    ck.add_argument("only", nargs="*", type=str.lower, metavar="notebooklm|gemini|youtube",
                    help="only these services (default: all)")
    db = sub.add_parser("dashboard", help="open the dashboard (local server, so its "
                                          "'Check connections' button works)")
    db.add_argument("--port", type=int, default=8765)
    db.add_argument("--file", action="store_true",
                    help="only rebuild data/dashboard.html and open the file, no server")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per NotebookLM request
    cfg = load_config(args.config)
    if args.cmd == "calendar":
        cmd_calendar(cfg, args)
        return 0
    if args.cmd == "sync":
        return cmd_sync(cfg, args)
    if args.cmd == "dashboard" and not args.file:
        from .serve import serve

        return serve(cfg, args.port)
    if args.cmd == "dashboard":
        path = dashboard.write(cfg)
        if not path:
            return 1
        import webbrowser

        print(path)
        webbrowser.open(path.as_uri())
        return 0
    if args.cmd == "check":
        from .check import run_checks

        if not args.verbose:  # the result lines are the output; -v shows requests and tracebacks
            logging.getLogger().setLevel(logging.WARNING)
        return run_checks(cfg, args.only)
    if args.cmd == "auth-youtube":
        svc = youtube.get_service(cfg.path(cfg.youtube.client_secrets),
                                  cfg.path(cfg.youtube.token_file), interactive=True)
        cid, title = youtube.channel(svc)
        print(f"YouTube token saved for channel '{title}' ({cid}).")
        expected = cfg.youtube.get("channel_name") or ""
        if expected and title.casefold() != expected.casefold():
            print(f"WARNING: config.yaml youtube.channel_name is '{expected}'. Uploads will be "
                  f"refused until you run auth-youtube again and pick that channel.")
        return 0
    if args.cmd == "upload":
        return cmd_upload(cfg, args)
    if args.cmd == "thumbnails":
        return cmd_thumbnails(cfg, args)
    return cmd_run(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
