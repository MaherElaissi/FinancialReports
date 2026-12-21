"""Find and download the quarterly-results PDFs from a company's IR page."""
from __future__ import annotations

import datetime as dt
import email.utils
import logging
import re
from pathlib import Path
from urllib.parse import unquote_plus, urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

from . import edgar, llm, sites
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
    """Remember the page a report was found on, so next quarter starts there. A link marked
    `verified: true` is the user's own and is never replaced."""
    data = load_sources(path)
    if (data.get(ticker) or {}).get("verified"):
        return
    data[ticker] = {"name": name, "ir_url": url, "verified": False}
    log.info("Saved %s as the results page of %s for next quarter", url, ticker)
    path.write_text(yaml.safe_dump(data, sort_keys=True, allow_unicode=True), encoding="utf-8")


def source_urls(source: dict, event: EarningsEvent) -> list[str]:
    """The saved results page(s) to try. `{year}` in an ir_url stands for sites with one page per
    year: the report's fiscal year if known, then its date's year and the one before (a fiscal
    year's last report often comes out in the next calendar year)."""
    url = source.get("ir_url")
    if not url:
        return []
    years = [event.fiscal_year, event.date.year, event.date.year - 1]
    return list(dict.fromkeys(url.replace("{year}", str(y)) for y in years if y))


def by_year(url: str, year: int) -> str:
    """.../2026 -> .../{year}, so a page for one year still works next year."""
    return re.sub(rf"/{year}(?=/|$)", "/{year}", url)


def set_source(path: Path, ticker: str, name: str, url: str) -> None:
    """The user's own link for a company (dashboard): verified, so discovery never replaces it."""
    data = load_sources(path)
    old = data.get(ticker) or {}
    same_site = urlparse(old.get("ir_url") or "").netloc == urlparse(url).netloc
    options = {k: v for k, v in old.items() if k in ("user_agent", "render")} if same_site else {}
    data[ticker] = {**options, "name": old.get("name") or name, "ir_url": url, "verified": True}
    path.write_text(yaml.safe_dump(data, sort_keys=True, allow_unicode=True), encoding="utf-8")


def _get_html(url: str, playwright_fallback: bool, ua: str = UA, render: bool = False) -> str:
    """The IR page's HTML. `render` (ir_sources.yaml) skips the plain GET for pages that only
    list their documents after JavaScript runs; `ua` is that site's User-Agent."""
    html = ""
    if sites.off_limits(url):
        log.info("Skipped, the site forbids automated access: %s", url)
        return html
    if not render:
        try:
            r = sites.get(url, headers={"User-Agent": ua}, timeout=30)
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
                resp = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                if resp and resp.status >= 400:
                    log.warning("%s refused the job's browser: HTTP %s", url, resp.status)
                try:
                    page.wait_for_load_state("networkidle", timeout=10_000)
                except Exception:  # noqa: BLE001 - still busy: take what has loaded
                    pass
                html = page.content()
                browser.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("Playwright render of %s failed: %s", url, exc)
    return html


def _is_bad(href: str, text: str) -> bool:
    s = (unquote_plus(href) + " " + text).lower().replace(" ", "-")
    return any(b in s for b in BAD)


def score_link(href: str, text: str, fiscal: str | None, years: tuple[str, ...]) -> int:
    if _is_bad(href, text):
        return -100
    s = (href + " " + text).lower().replace(" ", "-")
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
    (re.compile(r"(?<![a-z0-9])fy[\s_-]*(20\d{2}|\d{2})[\s_-]*q([1-4])(?![0-9])"), 1, 2),  # FY27Q3
    (re.compile(r"(?<!\d)(20\d{2})[\s_-]*q([1-4])(?![0-9])"), 1, 2),            # 2026q4, 2026_Q4
    (re.compile(r"(?<![a-z0-9])q([1-4])[\s_-]*(?:f|fy)?[\s_-]*(20\d{2}|\d{2})(?!\d)"), 2, 1),  # q4-2026, Q4F26
    (re.compile(r"(?<!\d)([1-4])q[\s_-]*(20\d{2}|\d{2})(?!\d)"), 2, 1),          # 4q26
    (re.compile(r"(first|second|third|fourth)[\s_-]+quarter[\s_-]+(?:of[\s_-]+)?(?:fiscal[\s_-]+)?"
                r"(20\d{2})"), 2, 1),                                              # fourth quarter 2026
    (re.compile(r"(20\d{2})[\s_-]+(first|second|third|fourth)[\s_-]+quarter"), 1, 2),
    (re.compile(r"(?<![a-z0-9])(2\d)q([1-4])(?![0-9])"), 1, 2),                     # 26Q4
    (re.compile(r"/(20\d{2})/q([1-4])/"), 1, 2),                                   # /2026/Q4/report.pdf
)
ANNUAL = re.compile(r"annual[\s_-]*report|(?:^|[/_-])ar[_-]?(20\d{2})")


def link_period(href: str, text: str = "") -> tuple[int, str] | None:
    """(year, quarter) named in a link, e.g. .../irdeck2026q4.pdf -> (2026, "Q4")."""
    s = (unquote_plus(urlparse(href).path) + " " + text).lower()
    for rx, gy, gq in PERIOD_PATTERNS:
        m = rx.search(s)
        if m:
            y, q = m.group(gy), m.group(gq)
            q = q if q.isdigit() else str(["first", "second", "third", "fourth"].index(q) + 1)
            return (int(y) if len(y) == 4 else 2000 + int(y)), f"Q{q}"
    return None


def _pdf_anchors(html: str, base_url: str) -> list[tuple[str, str]]:
    """(url, text) of every PDF link. Some sites (news.brp.com) link /static-files/<id> and only
    name the file in the link's title: that name is then part of the text."""
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        named = ".pdf" in href.lower()
        if (named or a.get("type") == "application/pdf") and href not in seen:
            seen.add(href)
            text = a.get_text(" ", strip=True)
            out.append((href, text if named else f"{text} {a.get('title') or ''}".strip()))
    return out


def _file_name(href: str, text: str) -> str:
    """Local name of a PDF: from its URL, or from the link text when the URL has no file name."""
    name = Path(urlparse(href).path).name
    if not name.lower().endswith(".pdf") and text:
        # "Press Release BRP_Q3FY27_Press_Release_Final.pdf" -> the link text keeps it unique
        name = text if text.lower().endswith(".pdf") else f"{text}.pdf"
    return re.sub(r"[^A-Za-z0-9._-]", "_", name or "doc.pdf")[-120:]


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
        if _is_bad(href, text):
            continue
        # The year must be in the file name or text: folders are often named by upload date.
        named = (Path(urlparse(href).path).name + " " + text).lower()
        annual = (target[1] == "Q4" and p is None and ANNUAL.search(urlparse(href).path.lower() + " "
                  + text.lower()) and str(target[0]) in named)
        if p == target or annual:
            picked.append((score_link(href, text, target[1], years), href))
    picked.sort(key=lambda r: -r[0])  # stable: equal scores keep page order
    return target, [h for _, h in picked]


def find_pdf_links(html: str, base_url: str, fiscal: str | None, day: dt.date) -> list[tuple[int, str]]:
    """Fallback when no link names the period: rank the links that name none by keywords.
    A link that does name one is another quarter's, or find_period_links would have taken it."""
    years = (str(day.year), str(day.year + 1), str(day.year)[2:], str(day.year + 1)[2:])
    ranked = [(score_link(h, t, fiscal, years), h) for h, t in _pdf_anchors(html, base_url)
              if not link_period(h, t)]
    ranked.sort(reverse=True)
    return [r for r in ranked if r[0] >= 5]


def last_modified(url: str, ua: str = UA) -> dt.date | None:
    try:
        r = sites.head(url, headers={"User-Agent": ua}, timeout=30, allow_redirects=True)
        lm = r.headers.get("Last-Modified")
        return email.utils.parsedate_to_datetime(lm).date() if lm else None
    except Exception:  # noqa: BLE001
        return None


def _embedded_pdf(html: bytes, base_url: str) -> str | None:
    """The PDF shown by a viewer page (<object>, <embed> or <iframe>), if there is one."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["object", "embed", "iframe"]):
        src = urljoin(base_url, (tag.get("data") or tag.get("src") or "").strip())
        parts = urlparse(src)
        if parts.scheme in ("http", "https") and (parts.path.lower().endswith(".pdf")
                                                  or tag.get("type") == "application/pdf"):
            return src
    return None


def _fetch(url: str, dest: Path, max_mb: int, ua: str) -> str:
    """Save `url` in `dest`. Returns its final address, after redirects."""
    with sites.get(url, headers={"User-Agent": ua}, timeout=120, stream=True) as r:
        r.raise_for_status()
        size = 0
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 16):
                size += len(chunk)
                if size > max_mb * 1024 * 1024:
                    raise ValueError(f"{url} exceeds {max_mb} MB")
                fh.write(chunk)
        return r.url


def download_pdf(url: str, dest_dir: Path, max_mb: int, ua: str = UA, text: str = ""
                 ) -> Path | None:
    """Download a PDF. Some sites (laurentianbank.ca) answer a .pdf link with a web page that
    shows the PDF from another address: that one is then downloaded."""
    dest = dest_dir / _file_name(url, text)
    if dest.exists() and dest.read_bytes()[:5].startswith(b"%PDF"):  # from an earlier run
        return dest
    try:
        final_url = _fetch(url, dest, max_mb, ua)
        if not dest.read_bytes()[:5].startswith(b"%PDF"):
            embedded = _embedded_pdf(dest.read_bytes(), final_url)
            if embedded:
                log.info("%s is a page showing %s", url, embedded)
                _fetch(embedded, dest, max_mb, ua)
        if not dest.read_bytes()[:5].startswith(b"%PDF"):
            raise ValueError(f"{url} is not a PDF")
        return dest
    except Exception as exc:  # noqa: BLE001
        log.warning("Download failed %s: %s", url, exc)
        dest.unlink(missing_ok=True)
        return None


def html_to_pdf(html: str, dest: Path) -> Path:
    """Print a report that is only published as a web page. Scripts don't run and nothing is
    loaded from the web: only the text and tables count."""
    from playwright.sync_api import sync_playwright

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "link", "noscript", "iframe", "nav", "footer", "form",
                     "img", "svg"]):
        tag.decompose()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_context(java_script_enabled=False).new_page()
            page.route("**/*", lambda route: route.abort())
            page.set_content(str(soup), wait_until="domcontentloaded", timeout=60_000)
            page.pdf(path=str(dest), format="Letter", scale=0.8)
        finally:
            browser.close()
    return dest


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


def _keep_if_report(p: Path, url: str, event: EarningsEvent, cfg, run_dir: Path) -> Path | None:
    """Move a document into `run_dir` if the LLM confirms it is this report, else delete it."""
    try:
        answer = llm.check_report_pdf(cfg.llm.model, p.read_bytes(), event.name, event.ticker,
                                      str(event.date))
    except Exception as exc:  # noqa: BLE001 - not checked = not used
        log.warning("Could not check %s: %s", url, exc)
        answer = {}
    if answer.get("match") is not True:
        log.info("Search result is not the report of %s: %s", event.ticker, url)
        p.unlink()
        return None
    name = p.name
    if not link_period(name) and answer.get("quarter") in QUARTER_WORDS and answer.get("year"):
        name = f"{answer['year']}_{answer['quarter']}_{name}"  # infer_period reads it
    return p.replace(run_dir / name)


def _unchecked(run_dir: Path) -> Path:
    """Where documents wait to be checked: hand-saved PDFs are picked up from run_dir itself."""
    folder = run_dir / "search"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def edgar_documents(event: EarningsEvent, cfg, run_dir: Path
                    ) -> tuple[list[Path], str | None, list[str]]:
    """The report as filed with the SEC, for companies also listed in the US. EDGAR has web
    pages, so they are printed to PDF. Returns what search_documents does."""
    pdfs, urls, page = [], [], None
    for url, html, filing in edgar.find_documents(event):
        name = re.sub(r"[^A-Za-z0-9._-]", "_", "_".join(Path(urlparse(url).path).parts[-2:]))
        p = html_to_pdf(html, _unchecked(run_dir) / f"EDGAR_{Path(name).stem}.pdf")
        p = _keep_if_report(p, url, event, cfg, run_dir)
        if p:
            pdfs.append(p)
            urls.append(url)
            page = page or filing
    log.info("EDGAR: %d documents for %s", len(pdfs), event.ticker)
    return pdfs, page, urls


NEWSWIRES = ("newswire.ca", "globenewswire.com", "businesswire.com", "prnewswire.com",
             "newsfilecorp.com", "accessnewswire.com")


def _site(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def press_release(event: EarningsEvent, cfg, run_dir: Path
                  ) -> tuple[list[Path], str | None, list[str]]:
    """The results press release, published as a web page by a newswire or on the company's
    saved site (never a news article), printed to PDF. Returns what search_documents does."""
    period = f"{event.fiscal or 'latest'} {event.fiscal_year or ''}".strip()
    source = load_sources(cfg.path(cfg.documents.ir_sources_file)).get(event.ticker) or {}
    official = {*NEWSWIRES, _site(source.get("ir_url") or "")} - {""}
    found = llm.find_press_release_urls(cfg.llm.model, event.name, event.ticker, period,
                                        str(event.date))
    for url in [u for u in found if _site(u) in official][:4]:
        html = _get_html(url, False)
        if not html:
            continue
        p = html_to_pdf(html, _unchecked(run_dir) / "press_release.pdf")
        p = _keep_if_report(p, url, event, cfg, run_dir)
        if p:
            log.info("Using the press release of %s: %s", event.ticker, url)
            return [p], url, [url]
    return [], None, []


def search_documents(event: EarningsEvent, cfg, run_dir: Path
                     ) -> tuple[list[Path], str | None, list[str]]:
    """Last resort: a Google search for the report's PDFs, on any site.

    Each PDF is read by the LLM and only kept if it is this company's report for this quarter.
    Returns (pdfs, page_they_were_on, their_urls).
    """
    dcfg = cfg.documents
    oldest = event.date - dt.timedelta(days=45)
    period = f"{event.fiscal or 'latest'} {event.fiscal_year or ''}".strip()
    found: dict[str, tuple[str, str]] = {}  # PDF -> (link text, page)
    for url in llm.find_report_urls(cfg.llm.model, event.name, event.ticker, period,
                                    str(event.date))[:8]:
        if ".pdf" in urlparse(url).path.lower():
            found.setdefault(url, ("", url))
            continue
        html = _get_html(url, False)
        _, links = find_period_links(html, url, event.fiscal, event.fiscal_year, event.date)
        links = links or [h for _, h in find_pdf_links(html, url, event.fiscal, event.date)]
        texts = dict(_pdf_anchors(html, url))
        for href in links[:4]:
            found.setdefault(href, (texts.get(href, ""), url))
    pdfs, urls, page = [], [], None
    for href, (text, source_page) in list(found.items())[:8]:
        if _is_bad(href, text) or (last_modified(href) or event.date) < oldest:
            continue
        p = download_pdf(href, _unchecked(run_dir), min(dcfg.get("max_pdf_mb", 150), 40), UA, text)
        p = p and _keep_if_report(p, href, event, cfg, run_dir)
        if not p:
            continue
        pdfs.append(p)
        urls.append(href)
        page = page or source_page
    log.info("Google search: %d PDFs for %s", len(pdfs), event.ticker)
    return pdfs, page, urls


def collect_documents(event: EarningsEvent, cfg, run_dir: Path,
                      attempts: tuple[str, ...] = ("configured", "discovered"),
                      ) -> tuple[list[Path], str | None, list[str]]:
    """Download every PDF of the report's period from the IR page.

    Tries the saved page ("configured"), then one found with a Google search ("discovered"); a
    discovered page that worked is saved in ir_sources.yaml for next quarter's report.
    Returns (downloaded_pdfs, ir_url_used, their_urls). Without any PDF, the urls are the links
    that were found but could not be downloaded. PDFs already in `run_dir` from an
    earlier, interrupted run are not downloaded again.
    """
    dcfg = cfg.documents
    src_file = cfg.path(dcfg.ir_sources_file)
    oldest = event.date - dt.timedelta(days=45)  # older documents are last quarter's
    sources = load_sources(src_file)
    source = sources.get(event.ticker) or {}
    saved = source_urls(source, event)
    tried = set()
    failed: list[str] = []

    ir_url = None
    for attempt, ir_url in [*(("configured", u) for u in saved), ("discovered", None)]:
        if attempt not in attempts:
            continue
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
            if changed and changed < oldest:
                log.warning("Newest documents on %s (%s %s) date from %s - results for %s not "
                            "posted yet?", ir_url, period[1], period[0], changed, event.date)
                links = []
        if links:
            log.info("%d PDFs for %s %s on the IR page", len(links), period[1], period[0])
        else:
            links = [h for _, h in find_pdf_links(html, ir_url, event.fiscal, event.date)
                     if (last_modified(h, ua) or event.date) >= oldest]
        texts = dict(_pdf_anchors(html, ir_url))
        pdfs, urls = [], []
        for href in links:
            p = download_pdf(href, run_dir, dcfg.get("max_pdf_mb", 150), ua, texts.get(href, ""))
            if p:
                pdfs.append(p)
                urls.append(href)
            if len(pdfs) >= dcfg.get("max_pdfs_per_company", 12):
                break
        if pdfs:
            if attempt == "discovered":
                save_source(src_file, event.ticker, event.name, by_year(ir_url, event.date.year))
            return pdfs, ir_url, urls
        failed += [h for h in links if h not in failed]
    return [], saved[0] if saved else ir_url, failed
