"""Report documents from SEC EDGAR, for TSX companies that also file in the US.

The SEC allows scripts that name a contact (SEC_CONTACT_EMAIL in .env) and stay under 10
requests per second: https://www.sec.gov/os/webmaster-faq#developers
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import time
import unicodedata
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from . import sites
from .calendar_te import EarningsEvent
from .config import env

log = logging.getLogger(__name__)

TICKERS = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
INDEX = "https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/{accession}-index.htm"
FORMS = ("6-K", "40-F", "20-F", "8-K", "10-Q", "10-K")
REPORT_FORMS = ("20-F", "10-Q", "10-K")  # the report is the filing's main document, not an exhibit
MIN_BYTES = 20_000  # smaller exhibits are certifications, consents and cover pages
_SUFFIXES = {"the", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited",
             "plc", "lp"}


def _get(url: str):
    time.sleep(0.2)
    r = sites.get(url, timeout=60, headers={
        "User-Agent": f"FinancialReports {env('SEC_CONTACT_EMAIL')}"})
    r.raise_for_status()
    return r


def _plain(name: str) -> str:
    """Company name without legal suffixes, e.g. "Vizsla Silver Corp." -> "vizsla silver"."""
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    name = re.sub(r"/[a-z]+/?\s*$", "", name)  # "ROYAL BANK OF CANADA \ /CAN/"
    words = re.findall(r"[a-z0-9]+", name.replace("'", "").replace(".", ""))
    return " ".join(w for w in words if w not in _SUFFIXES)


def find_cik(name: str, companies: dict) -> int | None:
    """The company's EDGAR number. By name: a TSX ticker is often another company's in the US."""
    wanted = _plain(name)
    ciks = {c["cik_str"] for c in companies.values() if wanted and _plain(c["title"]) == wanted}
    return ciks.pop() if len(ciks) == 1 else None


def find_filings(submissions: dict, day: dt.date) -> list[tuple[str, str]]:
    """(form, accession number) of the filings made around the report date, nearest first."""
    recent = submissions["filings"]["recent"]
    found = []
    for form, accession, filed in zip(recent["form"], recent["accessionNumber"],
                                      recent["filingDate"]):
        days = (dt.date.fromisoformat(filed) - day).days
        if form in FORMS and -3 <= days <= 30:
            found.append((abs(days), form, accession))
    found.sort(key=lambda f: f[0])
    return [(form, accession) for _, form, accession in found]


def find_exhibits(html: str, base_url: str, form: str) -> list[str]:
    """The web pages of a filing that can be a report: big exhibits, or the main document."""
    urls = []
    for row in BeautifulSoup(html, "html.parser").select("table.tableFile tr"):
        cells, link = row.find_all("td"), row.find("a", href=True)
        if len(cells) < 5 or not link:
            continue
        kind, size = cells[3].get_text(strip=True), cells[4].get_text(strip=True)
        wanted = kind.startswith(("EX-99", "EX-13")) or (form in REPORT_FORMS and kind == form)
        url = urljoin(base_url, link["href"].replace("/ix?doc=", ""))
        if wanted and url.lower().endswith((".htm", ".html")) and int(size or 0) >= MIN_BYTES:
            urls.append(url)
    return urls


def find_documents(event: EarningsEvent, limit: int = 8) -> list[tuple[str, str, str]]:
    """(url, html, filing page) of the documents filed around the report date."""
    if not env("SEC_CONTACT_EMAIL"):
        log.info("EDGAR skipped: set SEC_CONTACT_EMAIL in .env to search it")
        return []
    cik = find_cik(event.name, _get(TICKERS).json())
    if not cik:
        log.info("%s is not on EDGAR", event.name)
        return []
    out = []
    for form, accession in find_filings(_get(SUBMISSIONS.format(cik=cik)).json(), event.date)[:5]:
        index = INDEX.format(cik=cik, folder=accession.replace("-", ""), accession=accession)
        for url in find_exhibits(_get(index).text, index, form):
            out.append((url, _get(url).text, index))
            if len(out) >= limit:
                return out
    return out
