import datetime as dt
from pathlib import Path

NOW = dt.datetime(2026, 12, 9, 9, 30)


def _task(name, label, next_):
    return {"name": name, "label": label, "state": "Ready", "next": next_, "last": None, "result": 0}


def test_next_run_tile_states():
    from e2v.dashboard import _next_run_html

    every5h = _task("FinancialReports-Every5h", "every 5 hours", dt.datetime(2026, 12, 9, 12, 0))
    retry = _task("FinancialReports-Retry", "retry after NotebookLM reset", dt.datetime(2026, 12, 9, 10, 14))
    h = _next_run_html([every5h], NOW, running=False)
    assert "Wed Dec 9, 12:00" in h and "in 2h 30m" in h and "every 5 hours" in h
    # The soonest one first, the other one after it.
    h = _next_run_html([every5h, retry], NOW, running=False)
    assert h.index("10:14") < h.index("then Wed Dec 9, 12:00") and "in 44 min" in h
    assert "retry after NotebookLM reset" in h
    # Missed while the PC was asleep.
    assert "Overdue" in _next_run_html([_task("FinancialReports-Every5h", "every 5 hours",
                                                  dt.datetime(2026, 12, 9, 7, 0))], NOW, False)
    assert "Running now" in _next_run_html([every5h], NOW, running=True)
    assert "Not scheduled" in _next_run_html([], NOW, False)
    assert "register_tasks.ps1" in _next_run_html([_task("x", "x", None)], NOW, False)
    assert "Unknown" in _next_run_html(None, NOW, False)


def test_render_has_next_run_tile():
    from e2v.dashboard import render

    every5h = _task("FinancialReports-Every5h", "every 5 hours", dt.datetime(2026, 12, 9, 12, 0))
    page = render([], [], Path("logs"), NOW, {}, [every5h])
    assert "Next run" in page and 'data-at="2026-12-09T12:00:00"' in page
