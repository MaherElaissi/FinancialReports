"""Find and download the quarterly-results PDFs from a company's IR page."""
from __future__ import annotations

import datetime as dt
import email.utils
import logging
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

from . import llm
from .calendar_te import UA, EarningsEvent

log = logging.getLogger(__name__)

GOOD = {
    "report-to-shareholders": 4, "report_to_shareholders": 4, "shareholders": 2,
    "press-release": 3, "news-release": 3, "earnings-release": 4, "earnings": 2,
    "results": 2, "mda": 3, "md-a": 3, "financial-statements": 3, "interim": 2,
    "supplementary": 2, "supp": 1, "investor-presentation": 3, "presentation": 2,
}
BAD = ("annual-information", "aif", "proxy", "circular", "sustainab", "esg", "climate",
       "fact-sheet", "factsheet", "prospectus", "notice", "dividend", "glossary",
       "transcript", "invite", "invitation", "french", "_fr", "-fr.", "/fr/")
QUARTER_WORDS = {"Q1": ("q1", "first"), "Q2": ("q2", "second"), "Q3": ("q3", "third"),
                 "Q4": ("q4", "fourth")}


def load_sources(path: Path) -> dict:
    if path.exists():
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {}


def save_source(path: Path, ticker: str, name: str, url: str) -> None:
    data = load_sources(path)
    data[ticker] = {"name": name, "ir_url": url, "verified": False}
    path.write_text(yaml.safe_dump(data, sort_keys=True, allow_unicode=True), encoding="utf-8")


def _get_html(url: str, playwright_fallback: bool, ua: str = UA, render: bool = False) -> str:
    """The IR page's HTML. `render` (ir_sources.yaml) skips the plain GET for pages that only
    list their documents after JavaScript runs; `ua` is that site's User-Agent."""
    html = ""
    if not render:
        try:
            r = requests.get(url, headers={"User-Agent": ua}, timeout=30)
            r.raise_for_status()
            html = r.text
        except requests.RequestException as exc:
            log.warning("GET %s failed: %s", url, exc)
    if render or (playwright_fallback and html.lower().count(".pdf") < 2):
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page(user_agent=ua)
                # Not "networkidle": pages with trackers (bmo.com) never get there.
                page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=10_000)
                except Exception:  # noqa: BLE001 - still busy: take what has loaded
                    pass
                html = page.content()
                browser.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("Playwright render of %s failed: %s", url, exc)
    return html


def score_link(href: str, text: str, fiscal: str | None, years: tuple[str, ...]) -> int:
    s = (href + " " + text).lower().replace(" ", "-")
    if any(b in s for b in BAD):
        return -100
    score = sum(w for k, w in GOOD.items() if k in s)
    if fiscal and fiscal.upper() in QUARTER_WORDS:
        if any(q in s for q in QUARTER_WORDS[fiscal.upper()]):
            score += 4
        elif any(q in s for k, qs in QUARTER_WORDS.items() if k != fiscal.upper() for q in qs):
            score -= 6  # explicitly another quarter
    if any(y in s for y in years):
        score += 3
    return score


PERIOD_PATTERNS = (  # (regex, group of the year, group of the quarter)
    (re.compile(r"(?<!\d)(20\d{2})[\s_-]*q([1-4])(?![0-9])"), 1, 2),            # 2026q4, 2026_Q4
    (re.compile(r"(?<![a-z0-9])q([1-4])[\s_-]*(?:f|fy)?[\s_-]*(20\d{2}|\d{2})(?!\d)"), 2, 1),  # q4-2026, Q4F26
    (re.compile(r"(?<!\d)([1-4])q[\s_-]*(20\d{2}|\d{2})(?!\d)"), 2, 1),          # 4q26
    (re.compile(r"(first|second|third|fourth)[\s_-]+quarter[\s_-]+(?:of[\s_-]+)?(?:fiscal[\s_-]+)?"
                r"(20\d{2})"), 2, 1),                                              # fourth quarter 2026
    (re.compile(r"(20\d{2})[\s_-]+(first|second|third|fourth)[\s_-]+quarter"), 1, 2),
)
ANNUAL = re.compile(r"annual[\s_-]*report|(?:^|[/_-])ar[_-]?(20\d{2})")


def link_period(href: str, text: str = "") -> tuple[int, str] | None:
    """(year, quarter) named in a link, e.g. .../irdeck2026q4.pdf -> (2026, "Q4")."""
    s = (urlparse(href).path + " " + text).lower()
    for rx, gy, gq in PERIOD_PATTERNS:
        m = rx.search(s)
        if m:
            y, q = m.group(gy), m.group(gq)
            q = q if q.isdigit() else str(["first", "second", "third", "fourth"].index(q) + 1)
            return (int(y) if len(y) == 4 else 2000 + int(y)), f"Q{q}"
    return None


def _pdf_anchors(html: str, base_url: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        if ".pdf" in href.lower() and href not in seen:
            seen.add(href)
            out.append((href, a.get_text(" ", strip=True)))
    return out


def find_period_links(html: str, base_url: str, fiscal: str | None, fiscal_year: int | None,
                      day: dt.date) -> tuple[tuple[int, str] | None, list[str]]:
    """Every PDF on the IR page for one reporting period: release, report, slides, speech, ...

    The period is the calendar's fiscal quarter/year when known, otherwise the latest period
    named on the page. For Q4 the annual report of that year is included too (banks publish
    their Q4 report to shareholders as the annual report). Returns (period, urls), the most
    useful documents first.
    """
    anchors = _pdf_anchors(html, base_url)
    tagged = [(link_period(h, t), h, t) for h, t in anchors]
    periods = {p for p, _, _ in tagged if p and p[0] <= day.year + 1}
    if fiscal and fiscal_year:
        target = (fiscal_year, fiscal.upper())
    elif fiscal:
        target = max((p for p in periods if p[1] == fiscal.upper()), default=None)
    else:
        target = max(periods, default=None)
    if not target:
        return None, []
    years = (str(target[0]),)
    picked = []
    for p, href, text in tagged:
        s = (href + " " + text).lower()
        if any(b in s.replace(" ", "-") for b in BAD):
            continue
        annual = (target[1] == "Q4" and p is None and ANNUAL.search(urlparse(href).path.lower() + " "
                  + text.lower()) and str(target[0]) in s)
        if p == target or annual:
            picked.append((score_link(href, text, target[1], years), href))
    picked.sort(key=lambda r: -r[0])  # stable: equal scores keep page order
    return target, [h for _, h in picked]


def find_pdf_links(html: str, base_url: str, fiscal: str | None, day: dt.date) -> list[tuple[int, str]]:
    """Fallback when no link names a period: rank links by keywords."""
    years = (str(day.year), str(day.year + 1), str(day.year)[2:], str(day.year + 1)[2:])
    ranked = [(score_link(h, t, fiscal, years), h) for h, t in _pdf_anchors(html, base_url)]
    ranked.sort(reverse=True)
    return [r for r in ranked if r[0] >= 5]


def last_modified(url: str, ua: str = UA) -> dt.date | None:
    try:
        r = requests.head(url, headers={"User-Agent": ua}, timeout=30, allow_redirects=True)
        lm = r.headers.get("Last-Modified")
        return email.utils.parsedate_to_datetime(lm).date() if lm else None
    except Exception:  # noqa: BLE001
        return None


def download_pdf(url: str, dest_dir: Path, max_mb: int, ua: str = UA) -> Path | None:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(urlparse(url).path).name or "doc.pdf")[-120:]
    dest = dest_dir / name
    if dest.exists() and dest.read_bytes()[:5].startswith(b"%PDF"):  # from an earlier run
        return dest
    try:
        with requests.get(url, headers={"User-Agent": ua}, timeout=120, stream=True) as r:
            r.raise_for_status()
            size = 0
            with open(dest, "wb") as fh:
                for chunk in r.iter_content(1 << 16):
                    size += len(chunk)
                    if size > max_mb * 1024 * 1024:
                        raise ValueError(f"{url} exceeds {max_mb} MB")
                    fh.write(chunk)
        if not dest.read_bytes()[:5].startswith(b"%PDF"):
            raise ValueError(f"{url} is not a PDF")
        return dest
    except Exception as exc:  # noqa: BLE001
        log.warning("Download failed %s: %s", url, exc)
        dest.unlink(missing_ok=True)
        return None


def infer_period(event: EarningsEvent, pdf_urls: list[str]) -> tuple[str | None, int]:
    """Fiscal quarter and year of the report, e.g. ("Q4", 2026).

    Calendar data first; otherwise read them from the PDF links
    (irdeck2026q4.pdf -> Q4, 2026). The year falls back to the report date's year.
    """
    quarter, year = event.fiscal, event.fiscal_year
    for url in pdf_urls:
        found = link_period(url)
        if found and (not quarter or found[1] == quarter):
            return quarter or found[1], year or found[0]
    return quarter, year or event.date.year


def collect_documents(event: EarningsEvent, cfg, run_dir: Path
                      ) -> tuple[list[Path], str | None, list[str]]:
    """Download every PDF of the report's period from the IR page.

    Returns (downloaded_pdfs, ir_url_used, their_urls). PDFs already in `run_dir` from an
    earlier, interrupted run are not downloaded again.
    """
    dcfg = cfg.documents
    src_file = cfg.path(dcfg.ir_sources_file)
    sources = load_sources(src_file)
    source = sources.get(event.ticker) or {}
    ir_url = source.get("ir_url")
    tried = set()

    for attempt in ("configured", "discovered"):
        if attempt == "discovered":
            try:
                ir_url = llm.discover_ir_page(cfg.llm.model, event.name, event.ticker)
            except Exception as exc:  # noqa: BLE001
                log.warning("IR discovery failed: %s", exc)
                ir_url = None
        if not ir_url or ir_url in tried:
            continue
        tried.add(ir_url)
        # Per-site options in ir_sources.yaml, for the configured page only.
        opts = source if attempt == "configured" else {}
        ua, render = opts.get("user_agent") or UA, bool(opts.get("render"))
        log.info("Scanning IR page (%s): %s", attempt, ir_url)
        html = _get_html(ir_url, dcfg.get("use_playwright_fallback", True), ua, render)
        period, links = find_period_links(html, ir_url, event.fiscal, event.fiscal_year,
                                          event.date)
        if links and not (event.fiscal and event.fiscal_year):
            # The period (or its year) came from the page itself: if those documents are old,
            # this report's results are not posted yet and we would summarize the last one.
            changed = last_modified(links[0], ua)
            if changed and changed < event.date - dt.timedelta(days=45):
                log.warning("Newest documents on %s (%s %s) date from %s - results for %s not "
                            "posted yet?", ir_url, period[1], period[0], changed, event.date)
                links = []
        if links:
            log.info("%d PDFs for %s %s on the IR page", len(links), period[1], period[0])
        else:
            links = [h for _, h in find_pdf_links(html, ir_url, event.fiscal, event.date)]
        pdfs, urls = [], []
        for href in links:
            p = download_pdf(href, run_dir, dcfg.get("max_pdf_mb", 150), ua)
            if p:
                pdfs.append(p)
                urls.append(href)
            if len(pdfs) >= dcfg.get("max_pdfs_per_company", 12):
                break
        if pdfs:
            if attempt == "discovered":
                save_source(src_file, event.ticker, event.name, ir_url)
            return pdfs, ir_url, urls
    return [], ir_url, []
