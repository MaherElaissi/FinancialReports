"""data/dashboard.html: when the job ran, what each run did, and where every report stands.

Rewritten by the pipeline at the start and end of every run and after each report, so an
open browser tab (it reloads itself every minute) follows a run live. Open it with
`python -m e2v.pipeline dashboard`.
"""
from __future__ import annotations

import datetime as dt
import html
import logging
import re
from pathlib import Path
from urllib.parse import quote_plus

from .report_status import (DOCUMENTS, DONE, FAILED, NOTEBOOK, PENDING, READY, SCHEDULED, SKIP,
                            UPLOADING, ReportStatus)
from . import runlock
from .state import State

log = logging.getLogger(__name__)

STAGE_LABELS = {
    SCHEDULED: ("Scheduled", "muted"), PENDING: ("To do", "info"),
    DOCUMENTS: ("Collecting PDFs", "info"), NOTEBOOK: ("Making videos", "info"),
    READY: ("Ready to upload", "warn"), UPLOADING: ("Uploading", "info"),
    DONE: ("Published", "ok"), FAILED: ("Failed", "bad"), SKIP: ("Skipped", "muted"),
}
STALE_HOURS = 3  # a run with no end after this long was killed (Task Scheduler time limit)


def _e(v) -> str:
    return html.escape(str(v if v is not None else ""))


def _badge(text: str, tone: str) -> str:
    return f'<span class="badge {tone}">{_e(text)}</span>'


def _mcap(text: str | None) -> str:
    return f"${text.lstrip('$')}" if text else ""


def _link(url: str, text: str) -> str:
    return f'<a href="{_e(url)}" target="_blank" rel="noopener">{_e(text)}</a>' if url else ""


def _when(iso: str | None) -> str:
    if not iso:
        return ""
    t = dt.datetime.fromisoformat(iso)
    return f"{t:%a %b} {t.day}, {t:%H:%M}"


def _duration(a: str, b: str | None) -> str:
    if not b:
        return ""
    s = int((dt.datetime.fromisoformat(b) - dt.datetime.fromisoformat(a)).total_seconds())
    return f"{s // 3600}h {s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s"


def _job_result(job: dict, live: bool | None = None) -> tuple[str, str]:
    """live: whether a run holds the run lock now (None = unknown). With the lock free, a run
    with no end died without writing it."""
    if not job["finished_at"]:
        age = dt.datetime.now() - dt.datetime.fromisoformat(job["started_at"])
        if live is False or age >= dt.timedelta(hours=STALE_HOURS):
            return "Interrupted", "bad"
        return "Running", "info"
    r = job["result"] or ""
    tone = {"ok": "ok", "nothing to do": "muted", "waiting": "muted", "skipped": "muted",
            "errors": "warn"}.get(r, "bad")
    return r.capitalize(), tone


def _outcome_tone(outcome: str) -> str:
    o = outcome.lower()
    if o.startswith(("published", "uploaded", "already done", "videos ready")):
        return "ok"
    if o.startswith(("waiting", "later")):
        return "muted"
    if o.startswith("gave up"):
        return "bad"
    return "warn" if o.startswith("error") else "info"


def _video_cell(row: dict, kind: str) -> str:
    url = row.get(f"youtube_{kind}") or ""
    if url.startswith("http"):
        return _badge("On YouTube", "ok") + " " + _link(url, "watch")
    gen = row.get(f"{kind}_status") or ""
    if url:  # uploading / failed / dry-run
        return _badge(url, "bad" if "fail" in url else "warn")
    if gen == "done":
        return _badge("Made", "warn")
    if gen:
        return _badge(gen[:40], "bad" if gen.startswith(("failed", "refused")) else "info")
    return '<span class="dim">-</span>'


def _log_link(job: dict, logs_dir: Path) -> str:
    m = re.search(r"--(?:session|label) (\w+)", job["command"] or "")
    if not m:
        return ""
    name = f"{job['started_at'][:10]}_{m.group(1)}.log"
    return _link(f"logs/{name}", "log") if (logs_dir / name).exists() else ""


def _checks_html(checks: dict[str, dict]) -> str:
    """One row per service from data/checks.json (the last `check`, CLI or button)."""
    out = []
    for name in ("NotebookLM", "Gemini", "YouTube", "Notifications"):
        c = checks.get(name)
        if not c:
            out.append(f'<tr><td class="co">{name}</td><td>{_badge("None sent yet" if name == "Notifications" else "Not checked", "muted")}</td>'
                       f'<td class="dim">-</td><td></td></tr>')
            continue
        fix = f'<div class="dim">Fix: {_e(c.get("fix"))}</div>' if c.get("fix") else ""
        out.append(
            f'<tr><td class="co">{name}</td>'
            f'<td>{_badge("OK", "ok") if c.get("ok") else _badge("Failed", "bad")}</td>'
            f'<td><div class="{"" if c.get("ok") else "bad-text"}">{_e(c.get("detail"))}</div>{fix}</td>'
            f'<td class="dim">{_e(_when(c.get("at")))}</td></tr>')
    return "".join(out)


def _until(at: dt.datetime, now: dt.datetime) -> str:
    """'in 2h 05m' / 'in 12 min' / 'now'; the page's script keeps it current."""
    mins = int((at - now).total_seconds() // 60)
    if mins <= 0:
        return "now"
    return f"in {mins // 60}h {mins % 60:02d}m" if mins >= 60 else f"in {mins} min"


def _next_run_html(tasks: list[dict] | None, now: dt.datetime, running: bool) -> str:
    """'Next run' tile: the soonest planned start of the FinancialReports-* scheduled tasks."""
    if tasks is None:
        return ('<div class="value">Unknown</div>'
                '<div class="sub">Task Scheduler could not be read</div>')
    planned = sorted((t for t in tasks if t["next"]), key=lambda t: t["next"])
    if not planned:
        return ('<div class="value bad-text">Not scheduled</div><div class="sub">run '
                '<code>scripts\\register_tasks.ps1</code> to run the job every 5 hours</div>')
    first = planned[0]
    at = first["next"]
    if at <= now:
        when = (f'{_badge("Overdue", "warn")} starts as soon as the PC is awake'
                if not running else "")
    else:
        when = f'<span class="until" data-at="{at.isoformat()}">{_e(_until(at, now))}</span>'
    parts = [p for p in (when, _e(first["label"])) if p]
    if running:
        parts.insert(0, _badge("Running now", "info"))
    later = "".join(f'<div class="dim">then {_e(_when(t["next"].isoformat()))}, {_e(t["label"])}'
                    f'</div>' for t in planned[1:2])
    return (f'<div class="value">{_e(_when(at.isoformat()))}</div>'
            f'<div class="sub">{" · ".join(parts)}</div>{later}')


def _notify_alert(checks: dict[str, dict]) -> str:
    """Banner while the last notification could not be sent: nothing else would tell the user."""
    c = checks.get("Notifications")
    if not c or c.get("ok"):
        return ""
    return (f'<div class="card" style="margin-top:16px"><div class="alert" role="alert">'
            f'<span class="co">Notifications are not reaching you</span> '
            f'<span class="dim">{_e(_when(c.get("at")))}</span><div>{_e(c.get("detail"))}</div>'
            f'<div class="dim">Fix: {_e(c.get("fix"))}</div></div></div>')


_NO_LINK_NEEDED = {NOTEBOOK, READY, UPLOADING, DONE, SKIP}


def _alerts_html(rows: list[dict]) -> str:
    """Reports still waiting for their PDFs, each with a box to update the link.

    A report that got past the documents step (its PDFs were found another way) or is
    skipped no longer needs the link: it is not listed."""
    out = []
    for r in rows:
        if not r.get("link_alert") or r.get("stage") in _NO_LINK_NEEDED:
            continue
        q = quote_plus(f"{r.get('company') or r.get('symbol')} {r.get('period') or (r.get('earnings_date') or '')[:4]} "
                       f"quarterly results")
        links = [_link(r.get("link_suggestion") or "", "page where the PDFs were found"),
                 _link(r.get("ir_page") or "", "page tried")
                 if r.get("ir_page") != r.get("link_suggestion") else "",
                 *(_link(u, f"news {i}") for i, u in
                   enumerate(filter(None, (r.get("news_links") or "").split(" | ")), 1)),
                 _link(f"https://www.google.com/search?q={q}", "search Google"),
                 _link(f"https://www.bing.com/news/search?q={q}", "search Bing News")]
        out.append(
            f'<div class="alert"><div><span class="co">{_e(r.get("company") or r["key"])}</span> '
            f'<span class="dim">{_e(r.get("symbol"))} · {_e(r.get("earnings_date"))}</span></div>'
            f'<div>{_e(r["link_alert"])}</div><div class="alert-links">'
            f'{" · ".join(x for x in links if x)}</div>'
            f'<form class="link-form" data-key="{_e(r["key"])}">'
            f'<input type="url" required aria-label="Results page of {_e(r.get("company"))}" '
            f'placeholder="https://… page that lists the quarterly PDFs" '
            f'value="{_e(r.get("link_suggestion"))}">'
            f'<button class="btn" type="submit">Save link</button>'
            f'<span class="link-msg dim" role="status"></span></form></div>')
    if not out:
        return ""
    return (f'<h2>Links to update <span class="badge warn">{len(out)}</span></h2>'
            f'<div class="card">{"".join(out)}</div>')


def render(rows: list[dict], jobs: list[dict], logs_dir: Path, now: dt.datetime,
           checks: dict[str, dict] | None = None, tasks: list[dict] | None = None,
           live: bool | None = None) -> str:
    rows = sorted(rows, key=lambda r: r.get("earnings_date") or "", reverse=True)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.get("stage") or PENDING] = counts.get(r.get("stage") or PENDING, 0) + 1
    in_progress = sum(counts.get(s, 0) for s in (PENDING, DOCUMENTS, NOTEBOOK, READY, UPLOADING))

    last = jobs[0] if jobs else None
    if last:
        text, tone = _job_result(last, live)
        last_html = (f'<div class="value">{_e(_when(last["started_at"]))}</div>'
                     f'<div class="sub">{_badge(text, tone)} {_e(last["command"])}</div>')
    else:
        last_html = '<div class="value">Never</div><div class="sub">No run recorded yet</div>'
    running = bool(last and _job_result(last, live)[0] == "Running")
    tiles = [
        ("Last run", last_html),
        ("Next run", _next_run_html(tasks, now, running)),
        ("Published", f'<div class="value">{counts.get(DONE, 0)}</div>'
                      f'<div class="sub">reports on YouTube</div>'),
        ("In progress", f'<div class="value">{in_progress}</div>'
                        f'<div class="sub">due, not finished</div>'),
        ("Scheduled", f'<div class="value">{counts.get(SCHEDULED, 0)}</div>'
                      f'<div class="sub">reporting in the coming days</div>'),
        ("Failed", f'<div class="value{" bad-text" if counts.get(FAILED) else ""}">'
                   f'{counts.get(FAILED, 0)}</div><div class="sub">gave up after retries</div>'),
    ]
    tiles_html = "".join(
        f'<div class="tile{" when" if t in ("Last run", "Next run") else ""}">'
        f'<div class="label">{_e(t)}</div>{b}</div>' for t, b in tiles)

    filters = [("all", "All", len(rows))] + [
        (s, STAGE_LABELS[s][0], counts[s]) for s in STAGE_LABELS if counts.get(s)]
    filter_html = "".join(
        f'<button data-f="{_e(k)}"{" class=on" if k == "all" else ""}>{_e(label)} '
        f'<span class="n">{n}</span></button>' for k, label, n in filters)

    body = []
    for r in rows:
        stage = r.get("stage") or PENDING
        label, tone = STAGE_LABELS.get(stage, (stage, "muted"))
        session = {"AM": "before open", "PM": "after close"}.get(r.get("session") or "", "")
        err = r.get("last_error") or ""
        note = (f'<div class="note {"dim" if err.startswith("waiting") else "bad-text"}">'
                f'{_e(err[:300])}</div>') if err else ""
        attempts = r.get("attempts") or "0"
        nb = _link(r.get("notebook_url") or "", "notebook")
        links = r.get("report_links") or ""
        pdfs = r.get("pdfs_found") or ""
        pdf_html = (f'<span title="{_e(links.replace(" | ", chr(10)))}">{_e(pdfs)} PDF'
                    f'{"" if pdfs == "1" else "s"}</span>') if pdfs else '<span class="dim">-</span>'
        body.append(
            f'<tr data-s="{_e(stage)}">'
            f'<td><div class="co">{_e(r.get("company") or r["key"])}</div>'
            f'<div class="dim">{_e(r.get("symbol"))} · {_e(_mcap(r.get("market_cap")))}</div></td>'
            f'<td><div>{_e(r.get("earnings_date"))}</div><div class="dim">{_e(session)}</div></td>'
            f'<td>{_e(r.get("period"))}</td>'
            f'<td>{_badge(label, tone)}'
            f'{f"<div class=dim>attempt {_e(attempts)}</div>" if attempts not in ("", "0") else ""}'
            f'{note}</td>'
            f'<td>{pdf_html}<div>{nb}</div></td>'
            f'<td>{_video_cell(r, "explainer")}</td><td>{_video_cell(r, "short")}</td>'
            f'<td class="dim">{_e(_when(r.get("updated_at")))}</td></tr>')
    reports_html = "".join(body) or '<tr><td colspan="8" class="empty">No reports yet</td></tr>'

    job_rows = []
    for j in jobs:
        text, tone = _job_result(j, live)
        grouped: dict[str, list[str]] = {}  # same outcome (e.g. waiting for quota) -> tickers
        for n in j["notes"]:
            if n["key"] != "*":
                grouped.setdefault(n["outcome"], []).append(n["key"].split("|")[0])
        notes = "".join(
            f'<li>{_badge(out.split(":")[0][:30], _outcome_tone(out))} '
            f'<b>{_e(", ".join(keys))}</b> {_e(out.partition(":")[2][:200])}</li>'
            for out, keys in grouped.items())
        general = "".join(f'<div class="dim">{_e(n["outcome"])}</div>'
                          for n in j["notes"] if n["key"] == "*")
        job_rows.append(
            f'<tr><td>{_e(_when(j["started_at"]))}</td>'
            f'<td class="dim">{_e(_duration(j["started_at"], j["finished_at"]))}</td>'
            f'<td><code>{_e(j["command"])}</code></td><td>{_badge(text, tone)}</td>'
            f'<td>{general}<ul class="notes">{notes}</ul></td>'
            f'<td>{_log_link(j, logs_dir)}</td></tr>')
    jobs_html = "".join(job_rows) or '<tr><td colspan="6" class="empty">No runs yet</td></tr>'

    run_btn = ('<button class="btn" id="run-btn" type="button" disabled>Job running…</button>'
               if running else
               '<button class="btn" id="run-btn" type="button">Run job now</button>')
    return PAGE.format(now=_e(f"{now:%a %b} {now.day}, {now:%H:%M}"), tiles=tiles_html,
                       filters=filter_html, reports=reports_html, jobs=jobs_html,
                       checks=_checks_html(checks or {}), run_btn=run_btn,
                       alerts=_notify_alert(checks or {}) + _alerts_html(rows))


def page_path(cfg) -> Path:
    state_db = cfg.path(cfg.storage.state_db)
    return cfg.path(cfg.storage.get("dashboard_file") or state_db.parent / "dashboard.html")


def write(cfg) -> Path | None:
    """Regenerate the dashboard. Never fails the pipeline."""
    from .check import load_results

    path = page_path(cfg)
    try:
        status = ReportStatus(cfg.path(cfg.storage.get("status_file", "data/report_status.csv")))
        state = State(cfg.path(cfg.storage.state_db))
        from .scheduler import task_runs

        page = render(status.rows(), state.jobs(40), path.parent / "logs", dt.datetime.now(),
                      load_results(cfg), task_runs(), runlock.held(cfg))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(page, encoding="utf-8")
        return path
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not write the dashboard: %s", exc)
        return None


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Financial Reports</title>
<style>
:root {{
  --bg: #f6f7f9; --card: #ffffff; --text: #1b1f24; --dim: #667085; --line: #e4e7ec;
  --ok-bg: #e7f6ec; --ok: #1a7f37; --warn-bg: #fff4e0; --warn: #9a5b00;
  --bad-bg: #fdecec; --bad: #c2332b; --info-bg: #e8f0fe; --info: #1f5fbf;
  --muted-bg: #eef0f3; --muted: #555f6d; --accent: #1f5fbf;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #0f1216; --card: #171b21; --text: #e6e8eb; --dim: #8b949e; --line: #2a3038;
    --ok-bg: #12301c; --ok: #5cc87a; --warn-bg: #33270f; --warn: #e3a948;
    --bad-bg: #3a1716; --bad: #f2766d; --info-bg: #14243d; --info: #79a8f2;
    --muted-bg: #22272e; --muted: #a0a8b3; --accent: #79a8f2;
  }}
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--bg); color: var(--text);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }}
main {{ max-width: 1280px; margin: 0 auto; padding: 24px 16px 48px; }}
header {{ display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap;
  gap: 8px; margin-bottom: 20px; }}
h1 {{ font-size: 22px; margin: 0; }} h2 {{ font-size: 16px; margin: 32px 0 12px; }}
.dim {{ color: var(--dim); font-size: 12px; }}
.tiles {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }}
.tile {{ background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 14px 16px; }}
.label {{ color: var(--dim); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }}
.value {{ font-size: 24px; font-weight: 600; margin: 4px 0 2px; font-variant-numeric: tabular-nums; }}
.tile.when .value {{ font-size: 17px; }}
.sub {{ color: var(--dim); font-size: 12px; }}
.card {{ background: var(--card); border: 1px solid var(--line); border-radius: 10px; overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--line); vertical-align: top; }}
th {{ font-size: 12px; color: var(--dim); font-weight: 500; white-space: nowrap; }}
tr:last-child td {{ border-bottom: 0; }}
.co {{ font-weight: 600; }}
.badge {{ display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px;
  font-weight: 500; white-space: nowrap; }}
.ok {{ background: var(--ok-bg); color: var(--ok); }} .warn {{ background: var(--warn-bg); color: var(--warn); }}
.bad {{ background: var(--bad-bg); color: var(--bad); }} .info {{ background: var(--info-bg); color: var(--info); }}
.muted {{ background: var(--muted-bg); color: var(--muted); }}
.bad-text {{ color: var(--bad); }}
.note {{ font-size: 12px; margin-top: 4px; max-width: 320px; }}
a {{ color: var(--accent); }}
code {{ font-size: 12px; }}
.filters {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }}
.filters button {{ border: 1px solid var(--line); background: var(--card); color: var(--text);
  border-radius: 999px; padding: 4px 12px; font: inherit; font-size: 13px; cursor: pointer; }}
.filters button.on {{ background: var(--text); color: var(--bg); border-color: var(--text); }}
.filters .n {{ opacity: .6; }}
ul.notes {{ margin: 0; padding: 0; list-style: none; }} ul.notes li {{ margin: 2px 0; }}
.empty {{ color: var(--dim); text-align: center; padding: 24px; }}
.section-head {{ display: flex; align-items: center; justify-content: space-between; gap: 12px;
  margin: 32px 0 12px; }}
.section-head h2 {{ margin: 0; }}
.btn {{ border: 1px solid var(--accent); background: var(--accent); color: var(--bg); border-radius: 8px;
  padding: 6px 14px; font: inherit; font-size: 13px; font-weight: 500; cursor: pointer; }}
.btn:disabled {{ opacity: .6; cursor: progress; }}
#check-msg {{ font-size: 12px; margin-right: auto; margin-left: 12px; }}
.head-right {{ display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }}
#run-msg {{ font-size: 12px; }}
.alert {{ padding: 12px 16px; border-bottom: 1px solid var(--line); border-left: 4px solid var(--warn); }}
.alert:last-child {{ border-bottom: 0; }}
.alert-links {{ font-size: 13px; margin: 4px 0 8px; }}
.link-form {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
.link-form input {{ flex: 1 1 320px; max-width: 640px; padding: 6px 10px; font: inherit; font-size: 13px;
  color: var(--text); background: var(--bg); border: 1px solid var(--line); border-radius: 8px; }}
.link-msg {{ font-size: 12px; }}
</style></head>
<body><main>
<header><h1>Financial Reports</h1><div class="head-right">
<span class="dim">Updated {now} · reloads every minute</span><span id="run-msg" class="dim"></span>
{run_btn}</div></header>
<section class="tiles">{tiles}</section>
{alerts}

<div class="section-head"><h2>Connections</h2><span id="check-msg" class="dim"></span>
<button class="btn" id="check-btn" type="button">Check connections</button></div>
<div class="card"><table>
<thead><tr><th>Service</th><th>Status</th><th>Details</th><th>Checked</th></tr></thead>
<tbody>{checks}</tbody></table></div>

<h2>Reports</h2>
<div class="filters">{filters}</div>
<div class="card"><table>
<thead><tr><th>Company</th><th>Earnings date</th><th>Period</th><th>Status</th>
<th>Sources</th><th>Explainer</th><th>Short</th><th>Updated</th></tr></thead>
<tbody id="reports">{reports}</tbody></table></div>

<h2>Job runs</h2>
<div class="card"><table>
<thead><tr><th>Started</th><th>Took</th><th>Command</th><th>Result</th><th>What it did</th><th></th></tr></thead>
<tbody>{jobs}</tbody></table></div>
</main>
<script>
const KEY = "e2v-filter";
function apply(f) {{
  document.querySelectorAll(".filters button").forEach(b => b.classList.toggle("on", b.dataset.f === f));
  document.querySelectorAll("#reports tr[data-s]").forEach(tr =>
    tr.style.display = (f === "all" || tr.dataset.s === f) ? "" : "none");
}}
document.querySelectorAll(".filters button").forEach(b => b.addEventListener("click", () => {{
  apply(b.dataset.f);
  try {{ localStorage.setItem(KEY, b.dataset.f); }} catch (e) {{}}
}}));
let saved = "all";
try {{ saved = localStorage.getItem(KEY) || "all"; }} catch (e) {{}}
if (document.querySelector(`.filters button[data-f="${{saved}}"]`)) apply(saved);

// Reload every minute, but not while a link is being typed.
setInterval(() => {{
  const typing = [...document.querySelectorAll(".link-form input")].some(i =>
    i === document.activeElement || i.value !== i.defaultValue);
  if (!typing) location.reload();
}}, 60000);

document.querySelectorAll(".link-form").forEach(form => form.addEventListener("submit", async ev => {{
  ev.preventDefault();
  const msg = form.querySelector(".link-msg"), btn = form.querySelector("button");
  const input = form.querySelector("input");
  const fail = text => {{ msg.textContent = text; msg.className = "link-msg bad-text"; btn.disabled = false; }};
  if (!location.protocol.startsWith("http"))
    return fail("Saving needs the dashboard server: run python -m e2v.pipeline dashboard");
  btn.disabled = true; msg.className = "link-msg dim"; msg.textContent = "Saving…";
  try {{
    const r = await fetch("/api/link", {{ method: "POST",
      headers: {{ "X-E2V-Check": "1", "Content-Type": "application/json" }},
      body: JSON.stringify({{ key: form.dataset.key, url: input.value }}) }});
    const data = await r.json().catch(() => ({{}}));
    if (!r.ok) return fail("Not saved: " + (data.error || "HTTP " + r.status));
    msg.textContent = "Saved. The next run uses this link.";
    input.defaultValue = input.value;
    setTimeout(() => location.reload(), 2500);
  }} catch (e) {{ fail("Not saved: is the dashboard server still running?"); }}
}}));

// Buttons that need the dashboard server (python -m e2v.pipeline dashboard).
function serverAction(btnId, msgId, url, busyText, onOk) {{
  const btn = document.getElementById(btnId), msg = document.getElementById(msgId);
  if (!btn) return;
  btn.addEventListener("click", async () => {{
    if (!location.protocol.startsWith("http")) {{
      msg.textContent = "The button needs the dashboard server: run python -m e2v.pipeline dashboard "
        + "and open http://127.0.0.1:8765/";
      msg.className = "bad-text";
      return;
    }}
    if (btnId === "run-btn" && !confirm("Start the job now? It works through every due report "
        + "and can make videos and publish them to YouTube.")) return;
    btn.disabled = true; msg.className = "dim"; msg.textContent = busyText;
    try {{
      const r = await fetch(url, {{ method: "POST", headers: {{ "X-E2V-Check": "1" }} }});
      if (!r.ok) {{
        let err = "HTTP " + r.status;
        try {{ err = (await r.json()).error || err; }} catch (e) {{}}
        throw new Error(err);
      }}
      onOk(msg);
    }} catch (e) {{
      msg.textContent = "Could not run: " + e.message
        + (e instanceof TypeError ? " (is the dashboard server still running?)" : "");
      msg.className = "bad-text"; btn.disabled = false;
    }}
  }});
}}
// "in 2h 05m" under Next run, kept current between reloads (also for the plain file).
function untilText(at) {{
  const mins = Math.floor((new Date(at) - new Date()) / 60000);
  if (mins <= 0) return "now";
  return mins >= 60 ? `in ${{Math.floor(mins / 60)}}h ${{String(mins % 60).padStart(2, "0")}}m` : `in ${{mins}} min`;
}}
function updateUntil() {{
  document.querySelectorAll(".until[data-at]").forEach(el => el.textContent = untilText(el.dataset.at));
}}
updateUntil(); setInterval(updateUntil, 30000);

serverAction("check-btn", "check-msg", "/api/check",
  "Checking NotebookLM, Gemini and YouTube… (about 10 s; if NotebookLM is signed out, "
  + "a Google sign-in window opens: sign in there)", () => location.reload());
serverAction("run-btn", "run-msg", "/api/run", "Starting the job…", msg => {{
  msg.textContent = "Job started. It shows under Job runs in a few seconds; log: data/logs/<date>_Manual.log";
  setTimeout(() => location.reload(), 8000);
}});
</script>
</body></html>
"""
