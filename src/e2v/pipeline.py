"""Daily pipeline: calendar -> pick companies -> docs -> NotebookLM videos -> YouTube -> notify.

Usage (from project root, with PYTHONPATH=src or `pip install -e .`):
    python -m e2v.pipeline calendar                 # show today's candidates
    python -m e2v.pipeline auth-youtube             # one-time OAuth login
    python -m e2v.pipeline run --session AM         # morning run (pre-market releases)
    python -m e2v.pipeline run --session PM         # evening run (after-close releases)
    python -m e2v.pipeline run --dry-run            # everything except the YouTube upload
    python -m e2v.pipeline run --ticker NA --date 2026-12-04   # force one company
    python -m e2v.pipeline run --first --dry-run    # test: first company listed on the calendar
    python -m e2v.pipeline upload --ticker RY --date 2026-12-03   # upload videos already in data/runs
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
import traceback
from zoneinfo import ZoneInfo

from . import collector, llm, metadata, notify, video_tools, youtube
from .calendar_te import EarningsEvent, fetch_calendar
from .calendar_yahoo import fetch_yahoo
from .config import load_config
from .report_status import ReportStatus
from .selector import in_window, select_companies
from .state import State

log = logging.getLogger("e2v")


def _today(cfg) -> dt.date:
    return dt.datetime.now(ZoneInfo(cfg.get("timezone", "America/Toronto"))).date()


def fetch_events(cfg, day: dt.date) -> list:
    """Trading Economics + Yahoo Finance calendars, merged.

    Trading Economics comes first (so `--first` is its first row) and wins when both list
    the same ticker on the same day. Yahoo is only read for the days in the selection window.
    """
    events = []
    try:
        events = fetch_calendar(cfg.calendar_url, today=day)
    except Exception as exc:  # noqa: BLE001
        log.warning("Trading Economics calendar failed: %s", exc)
    yahoo_url = cfg.get("yahoo_calendar_url")
    if yahoo_url:
        window = cfg.selection.get("window", "today")
        start = day.replace(day=1) if window == "month" else day
        days = [start + dt.timedelta(n) for n in range((day - start).days + 1)]
        try:
            seen = {(e.ticker, e.date) for e in events}
            events += [e for e in fetch_yahoo(yahoo_url, days) if (e.ticker, e.date) not in seen]
        except Exception as exc:  # noqa: BLE001
            log.warning("Yahoo calendar failed: %s", exc)
    if not events:
        raise RuntimeError("Both earnings calendars failed - see warnings above")
    return events


def cmd_calendar(cfg, args) -> None:
    day = dt.date.fromisoformat(args.date) if args.date else _today(cfg)
    events = fetch_events(cfg, day)
    picked = State(cfg.path(cfg.storage.state_db)).picked_keys()
    print(f"{'date':10} {'sym':9} {'imp':3} {'sess':4} {'mcap':>10} {'fiscal':6} {'src':5} name")
    for e in sorted(events, key=lambda e: (e.date, -(e.market_cap or 0))):
        key = f"{e.ticker}|{e.date}|{e.fiscal}"
        mark = "x" if key in picked else "*" if e.date == day else " "
        print(f"{mark}{e.date} {e.symbol:9} {e.importance:3} {e.session or '':4} "
              f"{e.market_cap_text or '':>10} {e.fiscal or '':6} {e.source:5} {e.name}")
    picks = select_companies(events, day, cfg.selection, args.session, picked)
    print(f"\n* = today, x = already picked. Window: {cfg.selection.get('window', 'today')}")
    print("Would pick:", ", ".join(f"{p.name} ({p.ticker})" for p in picks) or "nothing")


def _status(cfg) -> ReportStatus:
    return ReportStatus(cfg.path(cfg.storage.get("status_file", "data/report_status.csv")))


def process_company(event, cfg, state: State, dry_run: bool) -> str:
    key = f"{event.ticker}|{event.date}|{event.fiscal}"
    status = _status(cfg)
    run_dir = cfg.path(cfg.storage.runs_dir) / f"{event.date}_{event.ticker}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "event.json").write_text(json.dumps(event.to_dict(), indent=2), encoding="utf-8")
    state.upsert(key, ticker=event.ticker, report_date=str(event.date), status="running", error=None)
    status.update(key, symbol=event.yahoo_ticker, company=event.name, earnings_date=event.date,
                  last_error="")

    # 1) Documents
    pdfs, ir_url, pdf_urls = collector.collect_documents(event, cfg, run_dir)
    quarter, year = collector.infer_period(event, pdf_urls)
    period = f"{quarter} {year}" if quarter else str(year)
    log.info("%s %s: %d PDFs from %s", event.ticker, period, len(pdfs), ir_url)
    status.update(key, period=period, ir_page=ir_url, report_links=" | ".join(pdf_urls),
                  pdfs_found=len(pdfs))
    news: list[str] = []
    try:
        news = llm.find_news_links(cfg.llm.model, event.name, event.ticker, period,
                                   str(event.date), cfg.documents.get("extra_web_sources", 2),
                                   list(cfg.documents.get("exclude_domains", [])))
    except Exception as exc:  # noqa: BLE001
        log.warning("News search failed: %s", exc)
    status.update(key, news_links_found=len(news))
    if not pdfs and not news:
        raise RuntimeError("No documents or news found - check ir_sources.yaml for this ticker")
    sources = ([ir_url] if ir_url else []) + news

    # 2) Videos
    vcfg = cfg.video
    prompt = cfg.path(vcfg.prompt_file).read_text(encoding="utf-8").format_map(
        {"company": event.name, "ticker": event.ticker, "fiscal": quarter or "", "year": year,
         "date": f"{event.date:%B %d, %Y}"})
    title = f"{event.name} {period} Earnings Call"
    from .videogen_notebooklm import generate_videos  # lazy: heavy import

    result = generate_videos(title, pdfs, news, prompt, vcfg, run_dir,
                             on_status=lambda **fields: status.update(key, **fields))
    (run_dir / "facts.md").write_text(result.facts or "", encoding="utf-8")
    state.upsert(key, notebook_id=result.notebook_id)

    # 3) Metadata + upload
    lines = upload_videos(event, key, result.videos, sources, quarter, year, cfg, state, status,
                          dry_run)
    state.upsert(key, status="dry-run" if dry_run else "done")
    notebook = f"Notebook: https://notebooklm.google.com/notebook/{result.notebook_id}"
    return f"{event.name} ({event.ticker}) {period}\n{notebook}\n\n" + "\n\n".join(lines)


def upload_videos(event, key: str, videos: dict, sources: list[str], quarter: str | None,
                  year: int, cfg, state: State, status: ReportStatus, dry_run: bool) -> list[str]:
    """Build metadata for each video (format -> mp4) and upload it once. Returns summary lines."""
    run_dir = cfg.path(cfg.storage.runs_dir) / f"{event.date}_{event.ticker}"
    plan = []
    if "EXPLAINER" in videos:
        plan.append(("explainer", videos["EXPLAINER"]))
    if "SHORT" in videos:
        plan.append(("short", video_tools.ensure_vertical(videos["SHORT"])))

    uploads = state.uploads(key)
    svc = None
    if not dry_run and any(kind not in uploads for kind, _ in plan):
        svc = youtube.get_service(cfg.path(cfg.youtube.client_secrets),
                                  cfg.path(cfg.youtube.token_file))
        youtube.check_channel(svc, cfg.youtube)
    lines = []
    for kind, path in plan:
        meta = metadata.build_metadata(event, kind, cfg, sources, quarter, year)
        (run_dir / f"{kind}_metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        if dry_run:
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
        url = (f"https://youtube.com/shorts/{uploads[kind]}" if kind == "short"
               else f"https://youtu.be/{uploads[kind]}")
        status.update(key, **{f"youtube_{kind}": url})
        lines.append(f"{kind}: {meta['title']}\n{url}")
    return lines


def cmd_upload(cfg, args) -> int:
    """Upload the videos of an earlier run (e.g. a dry run) without generating them again."""
    run_dir = cfg.path(cfg.storage.runs_dir) / f"{args.date}_{args.ticker.upper()}"
    if not (run_dir / "event.json").exists():
        log.error("No earlier run in %s", run_dir)
        return 1
    data = json.loads((run_dir / "event.json").read_text(encoding="utf-8"))
    data.pop("ticker", None)
    data["date"] = dt.date.fromisoformat(data["date"])
    event = EarningsEvent(**data)
    key = f"{event.ticker}|{event.date}|{event.fiscal}"
    videos = {fmt: run_dir / f"{fmt.lower()}.mp4" for fmt in ("EXPLAINER", "SHORT")
              if (run_dir / f"{fmt.lower()}.mp4").exists()}
    if not videos:
        log.error("No explainer.mp4 / short.mp4 in %s", run_dir)
        return 1
    # PDF file names carry the period (irdeck2026q4.pdf); the IR page is the listed source.
    quarter, year = collector.infer_period(event, [p.name for p in sorted(run_dir.glob("*.pdf"))])
    ir_url = (collector.load_sources(cfg.path(cfg.documents.ir_sources_file))
              .get(event.ticker) or {}).get("ir_url")
    state, status = State(cfg.path(cfg.storage.state_db)), _status(cfg)
    status.update(key, symbol=event.yahoo_ticker, company=event.name, earnings_date=event.date,
                  period=f"{quarter} {year}" if quarter else str(year), ir_page=ir_url,
                  **{f"{fmt.lower()}_status": "done" for fmt in videos})
    method = cfg.notify.get("method", "none")
    try:
        lines = upload_videos(event, key, videos, [ir_url] if ir_url else [], quarter, year, cfg,
                              state, status, args.dry_run)
    except Exception as exc:  # noqa: BLE001
        log.error("Upload failed for %s: %s", event.ticker, exc)
        status.update(key, last_error=str(exc)[:500])
        notify.notify(method, f"UPLOAD FAILED: {event.name}", str(exc))
        return 1
    if not args.dry_run:
        state.upsert(key, status="done", error=None)
        notify.notify(method, f"Published: {event.name}", "\n\n".join(lines))
    print("\n\n".join(lines))
    return 0


def cmd_run(cfg, args) -> int:
    state = State(cfg.path(cfg.storage.state_db))
    day = dt.date.fromisoformat(args.date) if args.date else _today(cfg)
    events = fetch_events(cfg, day)
    if args.first:  # test mode: first row on the calendar page, no filters
        picks = events[:1]
    elif args.ticker:
        # Forced ticker ignores the "already picked" list, so it can retry a failed company.
        window = cfg.selection.get("window", "today")
        picks = [e for e in events
                 if e.ticker.upper() == args.ticker.upper() and in_window(e, day, window)]
        picks = sorted(picks, key=lambda e: e.date, reverse=True)[:1]
    else:
        picks = select_companies(events, day, cfg.selection, args.session, state.picked_keys())
    method = cfg.notify.get("method", "none")
    if not picks:
        log.info("Nothing to process for %s (session=%s)", day, args.session)
        return 0
    failures = 0
    for event in picks:
        log.info("Processing %s (%s), mcap %s", event.name, event.symbol, event.market_cap_text)
        try:
            summary = process_company(event, cfg, state, args.dry_run)
            notify.notify(method, f"Published: {event.name} {event.fiscal or ''}", summary)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            tb = traceback.format_exc()
            log.error("Failed %s: %s\n%s", event.ticker, exc, tb)
            State(cfg.path(cfg.storage.state_db)).upsert(
                f"{event.ticker}|{event.date}|{event.fiscal}",
                status="dry-run-failed" if args.dry_run else "failed",  # dry runs don't block picks
                error=str(exc)[:2000])
            _status(cfg).update(f"{event.ticker}|{event.date}|{event.fiscal}",
                                last_error=str(exc)[:500])
            notify.notify(method, f"FAILED: {event.name}",
                          f"{exc}\n\nIt won't be picked again automatically. Retry with:\n"
                          f"python -m e2v.pipeline run --ticker {event.ticker} --date {event.date}"
                          f"\n\n{tb[-1500:]}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="e2v")
    p.add_argument("--config", default=None)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("calendar", "run"):
        sp = sub.add_parser(name)
        sp.add_argument("--date", help="YYYY-MM-DD (default: today in config timezone)")
        sp.add_argument("--session", choices=["AM", "PM"], default=None)
        if name == "run":
            sp.add_argument("--dry-run", action="store_true")
            group = sp.add_mutually_exclusive_group()
            group.add_argument("--ticker", help="force a specific TSX ticker")
            group.add_argument("--first", action="store_true",
                               help="test: process the first company on the calendar, ignoring "
                                    "date/importance/market-cap filters")
    up = sub.add_parser("upload", help="upload the videos of an earlier run in data/runs")
    up.add_argument("--ticker", required=True)
    up.add_argument("--date", required=True, help="report date YYYY-MM-DD (the run folder's date)")
    up.add_argument("--dry-run", action="store_true", help="only write the metadata files")
    sub.add_parser("auth-youtube")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    if args.cmd == "calendar":
        cmd_calendar(cfg, args)
        return 0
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
    return cmd_run(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
