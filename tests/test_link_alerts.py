"""The saved results page gives no PDFs: Google search, dashboard alert, new link."""
import datetime as dt
import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from e2v import collector, pipeline, serve
from e2v.dashboard import render

from test_calendar import _cfg

KEY = "DOO|2026-12-03"
URL = "https://news.brp.com/results"


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    src = tmp_path / "ir_sources.yaml"
    src.write_text(f"DOO:\n  name: BRP\n  ir_url: {URL}\n  verified: true\n", encoding="utf-8")
    cfg["documents"] = {**cfg["documents"], "ir_sources_file": str(src)}
    status = pipeline._status(cfg)
    status.update(KEY, symbol="DOO.TO", company="BRP Inc.", earnings_date="2026-12-03",
                  stage="pending")
    run_dir = tmp_path / "runs" / "2026-12-03_DOO"
    run_dir.mkdir(parents=True)
    notes = []
    monkeypatch.setattr(pipeline.notify, "notify", lambda m, title, msg: notes.append((title, msg)))
    monkeypatch.setattr(pipeline.llm, "find_news_links", lambda *a: ["https://news.com/brp"])
    monkeypatch.setattr(collector, "last_modified", lambda *a: None)
    return cfg, status, run_dir, notes, src


def _documents(env):
    cfg, status, run_dir, *_ = env
    return pipeline._documents(pipeline.event_from_row(status.get(KEY)), cfg, run_dir, KEY, status)


def test_search_only_keeps_pdfs_confirmed_as_this_report(env, monkeypatch):
    cfg, status, run_dir, *_ = env
    monkeypatch.setattr(collector.llm, "find_report_urls", lambda *a: [
        "https://cdn.com/right.pdf", "https://cdn.com/other.pdf", "https://cdn.com/error.pdf"])

    def download(url, dest, max_mb, ua, text):
        p = dest / url.rsplit("/", 1)[1]
        p.write_bytes(b"%PDF-" + p.name.encode())
        return p

    def check(model, pdf, *a):
        if b"error" in pdf:
            raise RuntimeError("503")
        return {"match": b"right" in pdf, "quarter": "Q3", "year": 2027}
    monkeypatch.setattr(collector, "download_pdf", download)
    monkeypatch.setattr(collector.llm, "check_report_pdf", check)
    event = pipeline.event_from_row(status.get(KEY))
    pdfs, _, urls = collector.search_documents(event, cfg, run_dir)
    assert [p.name for p in pdfs] == ["2027_Q3_right.pdf"] and urls == ["https://cdn.com/right.pdf"]
    assert collector.infer_period(event, urls + [p.name for p in pdfs]) == ("Q3", 2027)
    # Rejected files must not be left where hand-saved PDFs are picked up.
    assert [p.name for p in run_dir.glob("*.pdf")] == ["2027_Q3_right.pdf"]


def test_nothing_found_alerts_and_searches_once_a_day(env, monkeypatch):
    cfg, status, _, notes, _ = env
    searches = []
    monkeypatch.setattr(collector, "collect_documents", lambda e, c, r, attempts: ([], URL, []))
    monkeypatch.setattr(collector, "search_documents",
                        lambda *a: searches.append(1) or ([], None, []))
    for _ in range(2):
        with pytest.raises(pipeline.NoPdfsYet):
            _documents(env)
    row = status.get(KEY)
    assert searches == [1] and row["news_links"] == "https://news.com/brp"
    assert "saved link gave no PDFs" in row["link_alert"] and row["ir_page"] == URL
    pipeline._attempt(row | {"pdfs_found": ""}, cfg, pipeline.State(Path(cfg.storage.state_db)),
                      status, False, day=dt.date(2026, 12, 4))
    assert notes[0][0] == "Waiting for PDFs: BRP Inc." and "https://news.com/brp" in notes[0][1]


def test_found_elsewhere_is_used_and_suggests_the_link(env, monkeypatch):
    _, status, run_dir, notes, _ = env
    pdf = run_dir / "2027_Q3_a.pdf"

    def search(*a):
        pdf.write_bytes(b"%PDF-")
        return [pdf], "https://brp.com/new", ["https://brp.com/a.pdf"]
    monkeypatch.setattr(collector, "collect_documents", lambda e, c, r, attempts: ([], URL, []))
    monkeypatch.setattr(collector, "search_documents", search)
    docs = _documents(env)
    assert docs["pdfs"] == [pdf.name] and (docs["quarter"], docs["year"]) == ("Q3", 2027)
    assert status.get(KEY)["link_suggestion"] == "https://brp.com/new"
    assert notes[0][0] == "Update the link: BRP Inc."


def test_dashboard_alert_escapes_and_offers_a_box():
    row = {"key": KEY, "symbol": "DOO.TO", "company": "BRP <b>", "earnings_date": "2026-12-03",
           "link_alert": "The saved link gave no PDFs", "ir_page": URL, "stage": "pending"}
    page = render([row], [], Path("logs"), dt.datetime(2026, 12, 10))
    assert "Links to update" in page and f'data-key="{KEY}"' in page and "BRP &lt;b&gt;" in page
    assert "bing.com/news/search?q=BRP" in page and "google.com/search?q=BRP" in page
    assert "Links to update" not in render([{**row, "link_alert": ""}], [], Path("logs"),
                                           dt.datetime(2026, 12, 10))


@pytest.mark.parametrize("stage", ["notebook", "ready", "uploading", "done", "skip"])
def test_dashboard_hides_alert_once_the_report_got_its_pdfs(stage):
    row = {"key": KEY, "symbol": "DOO.TO", "company": "BRP", "earnings_date": "2026-12-03",
           "link_alert": "2 document(s) were found on SEC EDGAR and used.", "stage": stage}
    assert "Links to update" not in render([row], [], Path("logs"), dt.datetime(2026, 12, 10))


def test_save_link_from_the_dashboard(env):
    cfg, status, _, _, src = env
    status.update(KEY, stage="failed", attempts=3, link_alert="x", searched_on="2026-12-10")
    server = ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(cfg))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post(url, header=True, key=KEY):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port)
        c.request("POST", "/api/link", json.dumps({"key": key, "url": url}),
                  {"X-E2V-Check": "1"} if header else {})
        return c.getresponse().status
    try:
        assert post("https://brp.com/new", header=False) == 404  # e.g. another website
        for bad in ("javascript:alert(1)", "brp.com/new", "http://localhost/x", ""):
            assert post(bad) == 400
        assert post("https://brp.com/new", key="NOPE|2026-12-03") == 400
        assert collector.load_sources(src)["DOO"]["ir_url"] == URL
        assert post(f"https://brp.com/{dt.date.today().year}") == 200
    finally:
        server.shutdown()
        server.server_close()
    assert collector.load_sources(src)["DOO"] == {
        "name": "BRP", "ir_url": "https://brp.com/{year}", "verified": True}
    row = status.get(KEY)
    assert row["stage"] == "pending" and row["attempts"] == "0"
    assert not row.get("link_alert") and not row.get("searched_on")


# ---------------------------------------------------------------- PDF links that open a viewer page

VIEWER = "https://bank.example/docs/2026/Q4/report.pdf?documentId=1"
ASSET = "https://assets.example/x/report.pdf"


def _serve(monkeypatch, answers):
    asked = []

    class Response:
        def __init__(self, url):
            self.url, self.body = url, answers[url]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            yield self.body
    monkeypatch.setattr(collector.sites, "get",
                        lambda url, **k: asked.append(url) or Response(url))
    return asked


@pytest.mark.parametrize("tag", [f'<object data="{ASSET}"></object>',
                                 '<iframe src="//assets.example/x/report.pdf"></iframe>',
                                 f'<iframe src="https://ads.example/x"></iframe><embed src="{ASSET}">'])
def test_pdf_inside_a_viewer_page_is_downloaded(monkeypatch, tmp_path, tag):
    asked = _serve(monkeypatch, {VIEWER: f"<html>{tag}</html>".encode(), ASSET: b"%PDF-1.6 x"})
    p = collector.download_pdf(VIEWER, tmp_path, 10)
    assert p.name == "report.pdf" and p.read_bytes() == b"%PDF-1.6 x" and asked == [VIEWER, ASSET]


@pytest.mark.parametrize("page", [b"<html>Access denied</html>",
                                  f'<object data="{ASSET}"></object>'.encode()])
def test_web_page_is_never_kept_as_a_pdf(monkeypatch, tmp_path, page):
    _serve(monkeypatch, {VIEWER: page, ASSET: f'<object data="{ASSET}"></object>'.encode()})
    assert collector.download_pdf(VIEWER, tmp_path, 10) is None
    assert list(tmp_path.iterdir()) == []


def test_alert_says_when_pdfs_were_found_but_not_downloaded(env, monkeypatch):
    _, status, *_ = env
    link = "https://news.brp.com/2027/Q3/report.pdf"
    monkeypatch.setattr(collector, "_get_html", lambda *a: f'<a href="{link}">Q3</a>')
    monkeypatch.setattr(collector, "download_pdf", lambda *a: None)
    monkeypatch.setattr(collector.llm, "discover_ir_page", lambda *a: None)
    for name in ("search_documents", "edgar_documents", "press_release"):
        monkeypatch.setattr(collector, name, lambda *a: ([], None, []))
    with pytest.raises(pipeline.NoPdfsYet):
        _documents(env)
    alert = status.get(KEY)["link_alert"]
    assert "lists 1 PDF(s)" in alert and "could not download" in alert
