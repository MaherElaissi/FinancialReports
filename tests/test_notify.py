"""Failed notifications are reported, recorded and shown; the title names the quarter."""
import datetime as dt
from pathlib import Path

import requests

from e2v import check, notify, pipeline
from e2v.dashboard import render

from test_calendar import _cfg

KEY = "DOO|2026-12-03"


class _Response(requests.Response):
    def __init__(self, code):
        super().__init__()
        self.status_code, self.url = code, "https://ntfy.sh/secret-topic"


def _send(monkeypatch, result, topic="secret-topic"):
    monkeypatch.setenv("NTFY_TOPIC", topic)

    def post(*a, **k):
        if isinstance(result, Exception):
            raise result
        return _Response(result)
    monkeypatch.setattr(notify.requests, "post", post)
    return notify.notify("ntfy", "title", "message")


def test_notify_says_why_it_failed_without_the_topic(monkeypatch, caplog):
    assert _send(monkeypatch, 200) is None
    assert _send(monkeypatch, 429) == "ntfy answered HTTP 429"
    assert _send(monkeypatch, requests.ConnectionError("https://ntfy.sh/secret-topic")) == \
        "ntfy: ConnectionError"
    assert _send(monkeypatch, 200, topic="") == "NTFY_TOPIC not set in .env"
    assert "NOT sent" in caplog.text and "secret-topic" not in caplog.text
    assert notify.notify("none", "t", "m") is None


def test_failure_stays_on_the_dashboard_until_one_is_sent(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg["notify"] = {"method": "ntfy"}
    now = dt.datetime(2026, 12, 10)

    def page():
        return render([], [], Path("logs"), now, check.load_results(cfg))
    assert "not reaching you" not in page()
    monkeypatch.setattr(pipeline.notify, "notify", lambda *a: "NTFY_TOPIC not set in .env")
    pipeline._notify(cfg, "Published: BRP", "x")
    assert "not reaching you" in page() and "NTFY_TOPIC not set in .env" in page()
    monkeypatch.setattr(pipeline.notify, "notify", lambda *a: None)
    pipeline._notify(cfg, "Published: BRP", "x")
    assert "not reaching you" not in page()


def test_published_title_has_the_quarter_found_in_the_pdfs(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    status, titles = pipeline._status(cfg), []
    status.update(KEY, symbol="DOO.TO", company="BRP Inc.", earnings_date="2026-12-03")
    monkeypatch.setattr(pipeline.notify, "notify", lambda m, title, msg: titles.append(title))
    monkeypatch.setattr(pipeline, "process_report",
                        lambda *a: status.update(KEY, period="Q3 2027") or "summary")
    pipeline._attempt(status.get(KEY), cfg, pipeline.State(tmp_path / "state.db"), status, False)
    assert titles == ["Published: BRP Inc. Q3 2027"]
