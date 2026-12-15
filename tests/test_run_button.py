"""A run that died without writing its end doesn't block "Run job now" or show as Running."""
import datetime as dt
from pathlib import Path

from test_calendar import _synced


def test_dead_run_does_not_block_the_run_button(tmp_path, monkeypatch):
    from e2v import pipeline, runlock, serve

    cfg, _ = _synced(tmp_path, monkeypatch, dt.date(2026, 12, 4))
    state = pipeline.State(tmp_path / "state.db")
    job_id = state.start_job("run --label Every5h")  # started, never finished

    assert not runlock.held(cfg)
    assert serve.running_job(cfg) is None            # it died: the lock is free

    held = runlock.acquire(cfg)                      # a run is really going
    try:
        assert runlock.held(cfg)
        assert serve.running_job(cfg)["id"] == job_id
    finally:
        runlock.release(held)
    assert not runlock.held(cfg)
    again = runlock.acquire(cfg)                     # checking never leaves it taken
    assert again is not None
    runlock.release(again)


def test_dashboard_shows_dead_run_as_interrupted():
    from e2v.dashboard import _job_result, render

    started = (dt.datetime.now() - dt.timedelta(minutes=5)).isoformat(timespec="seconds")
    job = {"id": 1, "command": "run --label Every5h", "started_at": started, "finished_at": None,
           "result": None, "notes": []}
    assert _job_result(job, live=True)[0] == "Running"
    assert _job_result(job, live=None)[0] == "Running"   # lock state unknown: go by age
    assert _job_result(job, live=False)[0] == "Interrupted"
    page = render([], [job], Path("logs"), dt.datetime.now(), {}, [], live=False)
    assert "Interrupted" in page and "Running now" not in page
