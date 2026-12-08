"""Find and download the quarterly-results PDFs from a company's IR page."""
from __future__ import annotations

import datetime as dt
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
       "basel", "pillar", "fact-sheet", "prospectus", "notice", "dividend", "glossary",
       "transcript", "french", "_fr", "-fr.", "/fr/")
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


def _get_html(url: str, playwright_fallback: bool) -> str:
    html = ""
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
        r.raise_for_status()
        html = r.text
    except requests.RequestException as exc:
        log.warning("GET %s failed: %s", url, exc)
    if playwright_fallback and html.lower().count(".pdf") < 2:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page(user_agent=UA)
                page.goto(url, wait_until="networkidle", timeout=60_000)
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


def find_pdf_links(html: str, base_url: str, fiscal: str | None, day: dt.date) -> list[tuple[int, str]]:
    soup = BeautifulSoup(html, "html.parser")
    years = (str(day.year), str(day.year + 1), str(day.year)[2:], str(day.year + 1)[2:])
    seen, ranked = set(), []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        if ".pdf" not in href.lower() or href in seen:
            continue
        seen.add(href)
        ranked.append((score_link(href, a.get_text(" ", strip=True), fiscal, years), href))
    ranked.sort(reverse=True)
    return [r for r in ranked if r[0] >= 5]


def download_pdf(url: str, dest_dir: Path, max_mb: int) -> Path | None:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(urlparse(url).path).name or "doc.pdf")[-120:]
    dest = dest_dir / name
    try:
        with requests.get(url, headers={"User-Agent": UA}, timeout=120, stream=True) as r:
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

    Calendar data first; otherwise read them from the best-ranked PDF links
    (irdeck2026q4.pdf -> Q4, 2026). The year falls back to the report date's year.
    """
    quarter, year = event.fiscal, event.fiscal_year
    for url in pdf_urls:
        name = Path(urlparse(url).path).name.lower()
        if not quarter:
            m = re.search(r"q([1-4])(?!\d)", name) or re.search(r"(?<!\d)([1-4])q", name)
            word = next((k for k, (_, w) in QUARTER_WORDS.items()
                         if f"{w}-quarter" in name or f"{w}_quarter" in name), None)
            quarter = f"Q{m.group(1)}" if m else word
        if not year:
            m = re.search(r"(?<!\d)(20\d{2})", name)
            year = int(m.group(1)) if m else None
        if quarter and year:
            break
    return quarter, year or event.date.year


def collect_documents(event: EarningsEvent, cfg, run_dir: Path
                      ) -> tuple[list[Path], str | None, list[str]]:
    """Returns (downloaded_pdfs, ir_url_used, their_urls)."""
    dcfg = cfg.documents
    src_file = cfg.path(dcfg.ir_sources_file)
    sources = load_sources(src_file)
    ir_url = (sources.get(event.ticker) or {}).get("ir_url")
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
        log.info("Scanning IR page (%s): %s", attempt, ir_url)
        html = _get_html(ir_url, dcfg.get("use_playwright_fallback", True))
        links = find_pdf_links(html, ir_url, event.fiscal, event.date)
        pdfs, urls = [], []
        for _, href in links:
            p = download_pdf(href, run_dir, dcfg.get("max_pdf_mb", 150))
            if p:
                pdfs.append(p)
                urls.append(href)
            if len(pdfs) >= dcfg.get("max_pdfs_per_company", 4):
                break
        if pdfs:
            if attempt == "discovered":
                save_source(src_file, event.ticker, event.name, ir_url)
            return pdfs, ir_url, urls
    return [], ir_url, []
