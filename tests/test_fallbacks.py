"""Reports without PDFs: SEC EDGAR, the press release, and sites the job must not visit."""
import datetime as dt
from types import SimpleNamespace as NS

import pytest
import requests

from e2v import collector, edgar, llm, pipeline, serve, sites
from e2v.collector import edgar_documents, press_release  # the real ones: conftest stubs them

from test_link_alerts import KEY, _documents, env  # noqa: F401 - env is a fixture

SEDAR = "https://www.sedarplus.ca/csa-party/records/document.html"
DAY = dt.date(2026, 12, 11)


def _event(status):
    return pipeline.event_from_row(status.get(KEY))


# ---------------------------------------------------------------- sites the job must not visit

def test_off_limits_matches_the_site_and_not_lookalikes():
    assert sites.off_limits(SEDAR) and sites.off_limits("http://sedar.com/x")
    for ok in ("https://notsedar.com", "https://www.empireco.ca/Q2-SEDAR.pdf",
               "https://x.com/?u=sedarplus.ca"):
        assert not sites.off_limits(ok)


def test_redirect_to_an_off_limits_site_is_not_followed(monkeypatch):
    sent = []

    def send(self, request, **kw):
        sent.append(request.url)
        r = requests.Response()
        r.status_code, r.url, r.request = 302, request.url, request
        r.headers["Location"] = SEDAR
        r._content = b""
        r.raw = NS(close=lambda: None, release_conn=lambda: None)
        return r
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(sites.OffLimits):
        sites.get("https://search.example/redirect")
    assert llm._resolve("https://search.example/redirect") == SEDAR
    assert set(sent) == {"https://search.example/redirect"}


def test_off_limits_links_are_dropped(monkeypatch, tmp_path):
    answer = f"{SEDAR} https://brp.com/q3.pdf"
    monkeypatch.setattr(llm, "grounded_search", lambda *a: (answer, [SEDAR]))
    assert llm.find_report_urls("m", "BRP", "DOO", "Q3", "d") == ["https://brp.com/q3.pdf"]
    assert llm.find_news_links("m", "BRP", "DOO", "Q3", "d", 5, []) == ["https://brp.com/q3.pdf"]
    assert llm.discover_ir_page("m", "BRP", "DOO") == "https://brp.com/q3.pdf"
    assert collector._get_html(SEDAR, True) == ""  # not with the browser either
    assert collector.download_pdf(SEDAR + ".pdf", tmp_path, 10) is None


def test_off_limits_link_cannot_be_saved(env):  # noqa: F811
    cfg, *_, src = env
    before = src.read_text(encoding="utf-8")
    assert "automated access" in serve.update_link(cfg, KEY, SEDAR)
    assert src.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------- EDGAR

def test_company_is_matched_by_name_not_ticker():
    companies = {"0": {"cik_str": 1, "ticker": "GGD", "title": "Some Other Fund"},
                 "1": {"cik_str": 1796073, "ticker": "VZLA", "title": "Vizsla Silver Corp."},
                 "2": {"cik_str": 1000275, "ticker": "RY", "title": "ROYAL BANK OF CANADA \\"},
                 "3": {"cik_str": 1000275, "ticker": "RYLBF", "title": "ROYAL BANK OF CANADA \\"},
                 "4": {"cik_str": 5, "ticker": "A", "title": "Twin Corp"},
                 "5": {"cik_str": 6, "ticker": "B", "title": "Twin Inc"}}
    assert edgar.find_cik("Vizsla Silver Corp", companies) == 1796073
    assert edgar.find_cik("Royal Bank of Canada", companies) == 1000275  # two share classes
    assert edgar.find_cik("GoGold Resources Inc.", companies) is None
    assert edgar.find_cik("Twin Ltd", companies) is None  # two companies: not guessed


def test_filings_around_the_report_date():
    recent = {"form": ["6-K", "SC 13G", "6-K", "6-K"],
              "accessionNumber": ["late", "other", "same", "old"],
              "filingDate": ["2026-12-20", "2026-12-11", "2026-12-11", "2026-11-19"]}
    assert edgar.find_filings({"filings": {"recent": recent}}, DAY) == [("6-K", "same"),
                                                                        ("6-K", "late")]


def _row(doc, kind, size, prefix="/Archives/edgar/data/1/2/"):
    return (f'<tr><td>1</td><td>x</td><td><a href="{prefix}{doc}">{doc}</a></td>'
            f"<td>{kind}</td><td>{size}</td></tr>")


def test_only_big_exhibits_or_the_main_report():
    html = ('<table class="tableFile"><tr><th>Seq</th></tr>' + _row("form6k.htm", "6-K", 50000)
            + _row("exhibit99-1.htm", "EX-99.1", 456794) + _row("exhibit99-3.htm", "EX-99.3", 7551)
            + _row("a.jpg", "GRAPHIC", 116390) + "</table>")
    base = "https://www.sec.gov/Archives/edgar/data/1/2/i.htm"
    assert edgar.find_exhibits(html, base, "6-K") == [
        "https://www.sec.gov/Archives/edgar/data/1/2/exhibit99-1.htm"]
    html = '<table class="tableFile">' + _row("q.htm", "10-Q", 900000, "/ix?doc=/Archives/") + "</table>"
    assert edgar.find_exhibits(html, base, "10-Q") == ["https://www.sec.gov/Archives/q.htm"]


def test_edgar_needs_a_contact_address(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sites, "get", lambda *a, **k: pytest.fail("went online"))
    assert edgar.find_documents(_event(env[1])) == []


def test_edgar_names_the_contact_and_keeps_confirmed_documents(env, monkeypatch):  # noqa: F811
    cfg, status, run_dir, *_ = env
    base = "https://www.sec.gov/Archives/edgar/data/7/000012/"
    recent = {"form": ["6-K"], "accessionNumber": ["0000-1-2"], "filingDate": ["2026-12-03"]}
    agents = []

    def get(url, headers, **kw):
        agents.append(headers["User-Agent"])
        text = f"<p>{url}</p>"
        data = {"0": {"cik_str": 7, "title": "BRP Inc."}}
        if "submissions" in url:
            data = {"filings": {"recent": recent}}
        elif url.endswith("-index.htm"):
            text = ('<table class="tableFile">' + _row("fs.htm", "EX-99.1", 99999, base)
                    + _row("drill.htm", "EX-99.2", 99999, base) + "</table>")
        return NS(json=lambda: data, text=text, raise_for_status=lambda: None)
    monkeypatch.setenv("SEC_CONTACT_EMAIL", "me@example.com")
    monkeypatch.setattr(edgar.time, "sleep", lambda s: None)
    monkeypatch.setattr(sites, "get", get)
    monkeypatch.setattr(collector, "html_to_pdf",
                        lambda html, dest: dest.write_bytes(b"%PDF-" + html.encode()) and dest)
    monkeypatch.setattr(llm, "check_report_pdf", lambda m, pdf, *a: {
        "match": b"fs.htm" in pdf, "quarter": "Q3", "year": 2027})
    pdfs, page, urls = edgar_documents(_event(status), cfg, run_dir)
    assert urls == [base + "fs.htm"] and page.endswith("0000-1-2-index.htm")
    assert [p.name for p in run_dir.glob("*.pdf")] == [pdfs[0].name]
    assert collector.infer_period(_event(status), [pdfs[0].name]) == ("Q3", 2027)
    assert set(agents) == {"FinancialReports me@example.com"}


# ---------------------------------------------------------------- press release

def test_press_release_only_from_official_sites(env, monkeypatch):  # noqa: F811
    cfg, status, run_dir, *_ = env  # BRP's saved page is on news.brp.com
    read = []
    monkeypatch.setattr(llm, "find_press_release_urls", lambda *a: [
        "https://www.tradingview.com/news/brp", "https://newswire.ca.evil.com/x",
        "https://news.brp.com/list", "https://www.newswire.ca/news-releases/brp-q3.html"])
    monkeypatch.setattr(collector, "_get_html", lambda url, pw: read.append(url) or url)
    monkeypatch.setattr(collector, "html_to_pdf",
                        lambda html, dest: dest.write_bytes(b"%PDF-" + html.encode()) and dest)
    monkeypatch.setattr(llm, "check_report_pdf", lambda m, pdf, *a: {
        "match": b"brp-q3" in pdf, "quarter": "Q3", "year": 2027})
    pdfs, page, urls = press_release(_event(status), cfg, run_dir)
    assert read == ["https://news.brp.com/list", "https://www.newswire.ca/news-releases/brp-q3.html"]
    assert [p.name for p in pdfs] == ["2027_Q3_press_release.pdf"] and urls == [page] == read[1:]


@pytest.mark.parametrize("today, used", [(4, False), (5, True)])
def test_press_release_waits_for_the_full_report(env, monkeypatch, today, used):  # noqa: F811
    _, status, run_dir, notes, _ = env  # reported on December 3
    pdf = run_dir / "2027_Q3_press_release.pdf"
    monkeypatch.setattr(pipeline, "_today", lambda cfg: dt.date(2026, 12, today))
    monkeypatch.setattr(collector, "collect_documents", lambda e, c, r, attempts: ([], None, []))
    monkeypatch.setattr(collector, "search_documents", lambda *a: ([], None, []))
    monkeypatch.setattr(collector, "press_release", lambda *a: (
        pdf.write_bytes(b"%PDF-") and [pdf], "https://www.newswire.ca/r", ["https://www.newswire.ca/r"]))
    if not used:
        with pytest.raises(pipeline.NoPdfsYet):
            _documents(env)
        return
    assert _documents(env)["pdfs"] == [pdf.name]
    row = status.get(KEY)
    assert "press release only" in row["link_alert"] and not row.get("link_suggestion")


def test_web_page_becomes_a_pdf_without_going_online(tmp_path):
    pytest.importorskip("playwright")
    html = ("<nav>MENU</nav><h1>Results</h1><img src='https://example.com/x.png'>"
            "<script>document.body.innerHTML=''</script><table><tr><td>Revenue</td></tr></table>")
    try:
        p = collector.html_to_pdf(html, tmp_path / "r.pdf")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no browser installed: {exc}")
    assert p.read_bytes().startswith(b"%PDF-")
