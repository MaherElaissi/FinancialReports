"""Daily pipeline: calendar -> pick companies -> docs -> NotebookLM videos -> YouTube -> notify.

Usage (from project root, with PYTHONPATH=src or `pip install -e .`):
    python -m e2v.pipeline calendar                 # show today's candidates
    python -m e2v.pipeline auth-youtube             # one-time OAuth login
    python -m e2v.pipeline run --session AM         # morning run (pre-market releases)
    python -m e2v.pipeline run --session PM         # evening run (after-close releases)
    python -m e2v.pipeline run --dry-run            # everything except the YouTube upload
    python -m e2v.pipeline run --ticker NA --date 2026-12-04   # force one company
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
from .calendar_te import fetch_calendar
from .config import load_config
from .selector import select_companies
from .state import State

log = logging.getLogger("e2v")


def _today(cfg) -> dt.date:
    return dt.datetime.now(ZoneInfo(cfg.get("timezone", "America/Toronto"))).date()


def cmd_calendar(cfg, args) -> None:
    day = dt.date.fromisoformat(args.date) if args.date else _today(cfg)
    events = fetch_calendar(cfg.calendar_url, today=day)
    print(f"{'date':10} {'sym':9} {'imp':3} {'sess':4} {'mcap':>10} {'fiscal':6} name")
    for e in sorted(events, key=lambda e: (e.date, -(e.market_cap or 0))):
        mark = "*" if e.date == day else " "
        print(f"{mark}{e.date} {e.symbol:9} {e.importance:3} {e.session or '':4} "
              f"{e.market_cap_text or '':>10} {e.fiscal or '':6} {e.name}")
    picks = select_companies(events, day, cfg.selection, args.session, set())
    print("\nWould pick:", ", ".join(f"{p.name} ({p.ticker})" for p in picks) or "nothing")


def process_company(event, cfg, state: State, dry_run: bool) -> str:
    key = f"{event.ticker}|{event.date}|{event.fiscal}"
    run_dir = cfg.path(cfg.storage.runs_dir) / f"{event.date}_{event.ticker}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "event.json").write_text(json.dumps(event.to_dict(), indent=2), encoding="utf-8")
    state.upsert(key, ticker=event.ticker, report_date=str(event.date), status="running", error=None)

    # 1) Documents
    pdfs, ir_url = collector.collect_documents(event, cfg, run_dir)
    log.info("%s: %d PDFs from %s", event.ticker, len(pdfs), ir_url)
    news: list[str] = []
    try:
        news = llm.find_news_links(cfg.llm.model, event.name, event.ticker, event.fiscal or "",
                                   str(event.date), cfg.documents.get("extra_web_sources", 2),
                                   list(cfg.documents.get("exclude_domains", [])))
    except Exception as exc:  # noqa: BLE001
        log.warning("News search failed: %s", exc)
    if not pdfs and not news:
        raise RuntimeError("No documents or news found - check ir_sources.yaml for this ticker")
    sources = ([ir_url] if ir_url else []) + news

    # 2) Videos
    vcfg = cfg.video
    prompt = cfg.path(vcfg.prompt_file).read_text(encoding="utf-8").format_map(
        {"company": event.name, "ticker": event.ticker, "fiscal": event.fiscal or "",
         "date": f"{event.date:%B %d, %Y}"})
    title = f"{event.ticker} {event.fiscal} {event.date}"
    from .videogen_notebooklm import generate_videos  # lazy: heavy import

    result = generate_videos(title, pdfs, news, prompt, vcfg, run_dir)
    (run_dir / "facts.md").write_text(result.facts or "", encoding="utf-8")
    state.upsert(key, notebook_id=result.notebook_id)

    # 3) Metadata + upload
    plan = []
    if "EXPLAINER" in result.videos:
        plan.append(("explainer", result.videos["EXPLAINER"]))
    if "SHORT" in result.videos:
        plan.append(("short", video_tools.ensure_vertical(result.videos["SHORT"])))

    uploads = state.uploads(key)
    svc = None if dry_run else youtube.get_service(cfg.path(cfg.youtube.client_secrets),
                                                   cfg.path(cfg.youtube.token_file))
    lines = []
    for kind, path in plan:
        meta = metadata.build_metadata(event, result.facts, kind, cfg, sources)
        (run_dir / f"{kind}_metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        if dry_run:
            lines.append(f"[dry-run] {kind}: {meta['title']} ({path})")
            continue
        if kind not in uploads:  # idempotent: never upload twice
            uploads[kind] = youtube.upload_video(svc, path, meta, cfg.youtube)
            state.upsert(key, uploads=uploads)
        url = (f"https://youtube.com/shorts/{uploads[kind]}" if kind == "short"
               else f"https://youtu.be/{uploads[kind]}")
        lines.append(f"{kind}: {meta['title']}\n{url}")

    state.upsert(key, status="dry-run" if dry_run else "done")
    return f"{event.name} ({event.ticker}) {event.fiscal}\n\n" + "\n\n".join(lines)


def cmd_run(cfg, args) -> int:
    state = State(cfg.path(cfg.storage.state_db))
    day = dt.date.fromisoformat(args.date) if args.date else _today(cfg)
    events = fetch_calendar(cfg.calendar_url, today=day)
    if args.ticker:
        picks = [e for e in events if e.ticker.upper() == args.ticker.upper() and e.date == day]
    else:
        picks = select_companies(events, day, cfg.selection, args.session, state.done_keys())
    method = cfg.notify.get("method", "none")
    if not picks:
        log.info("Nothing to process for %s (session=%s)", day, args.session)
        return 0
    failures = 0
    for event in picks:
        log.info("Processing %s (%s), mcap %s", event.name, event.symbol, event.market_cap_text)
        try:
            summary = process_company(event, cfg, state, args.dry_run)
            notify.notify(method, f"Published: {event.name} {event.fiscal}", summary)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            tb = traceback.format_exc()
            log.error("Failed %s: %s\n%s", event.ticker, exc, tb)
            State(cfg.path(cfg.storage.state_db)).upsert(
                f"{event.ticker}|{event.date}|{event.fiscal}", status="failed", error=str(exc)[:2000])
            notify.notify(method, f"FAILED: {event.name}", f"{exc}\n\n{tb[-1500:]}")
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
            sp.add_argument("--ticker", help="force a specific TSX ticker")
    sub.add_parser("auth-youtube")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    if args.cmd == "calendar":
        cmd_calendar(cfg, args)
        return 0
    if args.cmd == "auth-youtube":
        youtube.get_service(cfg.path(cfg.youtube.client_secrets), cfg.path(cfg.youtube.token_file),
                            interactive=True)
        print("YouTube token saved.")
        return 0
    return cmd_run(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
