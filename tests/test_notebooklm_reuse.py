"""Reuse what NotebookLM already has instead of generating it again."""
import asyncio
import datetime as dt
from types import SimpleNamespace as NS

from test_calendar import _args, _synced


def _video(id, dur=None, done=True, failed=False):
    return NS(id=id, title=f"video {id}", duration_seconds=dur, is_completed=done,
              is_failed=failed, status_str="completed" if done else "in_progress")


class FakeArtifacts:
    def __init__(self, videos):
        self.videos = videos

    async def list_video(self, nb_id):
        return self.videos


def test_finished_videos_are_matched_by_length():
    from e2v import videogen_notebooklm as vg

    client = NS(artifacts=FakeArtifacts([_video("long", 450), _video("short", 90),
                                         _video("broken", failed=True)]))
    tasks, saved = {}, {}
    asyncio.run(vg._adopt_existing(client, "nb", ["EXPLAINER", "SHORT"], tasks,
                                   lambda **ids: saved.update(ids)))
    assert tasks == {"EXPLAINER": "long", "SHORT": "short"} and saved["tasks"] == tasks


def test_known_and_missing_videos():
    """Videos already tracked aren't taken twice; a running one is taken over; none -> none."""
    from e2v import videogen_notebooklm as vg

    client = NS(artifacts=FakeArtifacts([_video("mine", 450), _video("busy", done=False)]))
    tasks = {"EXPLAINER": "mine"}
    asyncio.run(vg._adopt_existing(client, "nb", ["SHORT"], tasks, lambda **ids: None))
    assert tasks == {"EXPLAINER": "mine", "SHORT": "busy"}
    tasks = {}
    asyncio.run(vg._adopt_existing(NS(artifacts=FakeArtifacts([])), "nb", ["SHORT"], tasks,
                                   lambda **ids: None))
    assert tasks == {}


def test_swapped_running_videos_are_put_right():
    from e2v import videogen_notebooklm as vg

    client = NS(artifacts=FakeArtifacts([_video("a", 90), _video("b", 450)]))
    waiting = {"EXPLAINER": "a", "SHORT": "b"}
    finals = [NS(is_complete=True), NS(is_complete=True)]
    tasks = dict(waiting)
    out = asyncio.run(vg._match_lengths(client, "nb", waiting, finals, tasks, lambda **ids: None))
    assert out == {"EXPLAINER": "b", "SHORT": "a"} and tasks == out


def test_existing_notebook_found_by_title():
    from e2v import videogen_notebooklm as vg

    created = []

    class Notebooks:
        async def list(self):
            return [NS(id="other", title="TD Q4 2026 Earnings Call"),
                    NS(id="nb7", title="Bank of Nova Scotia Q4 2026 Earnings Call")]

        async def create(self, title):
            created.append(title)
            return NS(id="new")
    saved = {}
    nb = asyncio.run(vg._notebook(NS(notebooks=Notebooks()),
                                  "Bank of Nova Scotia Q4 2026 Earnings Call", None,
                                  lambda **ids: saved.update(ids), lambda **f: None))
    assert nb == "nb7" and saved == {"notebook_id": "nb7"} and not created


def test_report_failing_before_videos_does_not_use_a_daily_slot(tmp_path, monkeypatch):
    from e2v import pipeline

    day = dt.date(2026, 12, 4)
    cfg, status = _synced(tmp_path, monkeypatch, day, max_companies_per_run=5,
                          max_companies_per_day=2)
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])
    done = []

    def fake_process(row, cfg, state, status, dry_run, allow_generate, day, hold):
        done.append(row["key"])
        if row["key"].startswith("RY|"):
            raise RuntimeError("No documents or news found")  # never reached NotebookLM
        state.upsert(row["key"], generation_day=str(day))
    monkeypatch.setattr(pipeline, "process_report", fake_process)
    pipeline.cmd_run(cfg, _args())
    assert done[0] == "RY|2026-12-03" and len(done) == 3  # RY + the 2 that made videos
