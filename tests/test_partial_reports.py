"""One of a report's two videos fails to start: the other is kept, and the rest is made later."""
import asyncio
import datetime as dt
import json
from types import SimpleNamespace as NS

import pytest
from test_calendar import _args, _synced

EXPLAINER, SHORT = "EXPLAINER", "SHORT"


def _bad_gateway():
    from notebooklm.exceptions import ServerError

    return ServerError("Server error 502 calling CREATE_ARTIFACT: Bad Gateway", status_code=502)


class FakeArtifacts:
    """`replies`: what each generate_video call does, an exception or a task id."""

    def __init__(self, replies, videos=()):
        self.replies, self.videos, self.asked = list(replies), list(videos), 0

    async def generate_video(self, nb_id, **options):
        self.asked += 1
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return NS(task_id=reply, is_failed=False, is_rate_limited=False, error=None)

    async def list_video(self, nb_id):
        if isinstance(self.videos, Exception):
            raise self.videos
        return self.videos

    async def wait_for_completion(self, nb_id, task_id, timeout):
        return NS(is_complete=True, error=None)

    async def download_video(self, nb_id, path, artifact_id):
        with open(path, "wb") as fh:
            fh.write(artifact_id.encode())


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch):
    from e2v import videogen_notebooklm as vg

    monkeypatch.setattr(vg, "RETRY_WAITS", (0, 0))


def _request(artifacts, tasks):
    from e2v import videogen_notebooklm as vg

    return asyncio.run(vg._request_video(NS(artifacts=artifacts), "nb", SHORT, tasks,
                                         lambda **ids: None))


def test_failed_request_is_tried_again():
    artifacts = FakeArtifacts([_bad_gateway(), "t2"])
    assert _request(artifacts, {EXPLAINER: "t1"}).task_id == "t2" and artifacts.asked == 2


def test_video_started_by_a_failed_request_is_not_made_twice():
    running = NS(id="t2", title="", duration_seconds=None, is_completed=False, is_failed=False,
                 status_str="in_progress")
    artifacts, tasks = FakeArtifacts([_bad_gateway()], [running]), {EXPLAINER: "t1"}
    assert _request(artifacts, tasks) is None
    assert tasks == {EXPLAINER: "t1", SHORT: "t2"} and artifacts.asked == 1


def test_no_second_request_when_the_notebook_cannot_be_checked():
    artifacts = FakeArtifacts([_bad_gateway(), "t2"])
    artifacts.videos = RuntimeError("offline")
    with pytest.raises(Exception, match="502"):
        _request(artifacts, {})
    assert artifacts.asked == 1


def test_one_video_failing_to_start_keeps_the_other(tmp_path, monkeypatch):
    import notebooklm
    from e2v import videogen_notebooklm as vg

    artifacts = FakeArtifacts(["t1", _bad_gateway(), _bad_gateway(), _bad_gateway()])

    class Client:
        notebooks = NS()
        sources = NS()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None
    client = Client()
    client.artifacts = artifacts

    async def get_or_none(nb_id):
        return NS(id=nb_id)

    async def add_sources(*a):
        return None
    client.notebooks.get_or_none = get_or_none
    monkeypatch.setattr(vg, "_add_sources", add_sources)
    monkeypatch.setattr(notebooklm.NotebookLMClient, "from_storage", lambda **k: client)
    columns = {}
    result = vg.generate_videos("T", [], [], "prompt", FakeCfg(), tmp_path, notebook_id="nb",
                                want_facts=False, on_status=lambda **f: columns.update(f))
    assert list(result.videos) == [EXPLAINER] and (tmp_path / "explainer.mp4").exists()
    assert len(result.errors) == 1 and "SHORT" in result.errors[0] and "502" in result.errors[0]
    assert columns["explainer_status"] == "done" and columns["short_status"].startswith("failed")


class FakeCfg(dict):
    formats = [EXPLAINER, SHORT]


@pytest.fixture
def half_done(tmp_path, monkeypatch):
    """TD has a finished explainer in NotebookLM and no Short; RY (bigger) has nothing."""
    from e2v import pipeline
    from e2v import videogen_notebooklm as vg

    cfg, status = _synced(tmp_path, monkeypatch, dt.date(2026, 12, 4), max_companies_per_run=5,
                          max_companies_per_day=5)
    cfg["video"]["max_usage_percent"] = 30
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])
    for row in status.rows():
        if row["key"].split("|")[0] not in ("RY", "TD"):
            status.update(row["key"], stage="skip")
    key = "TD|2026-12-03"
    state = pipeline.State(tmp_path / "state.db")
    state.upsert(key, notebook_id="nb1", tasks={EXPLAINER: "t1"})
    status.update(key, stage="notebook")
    run_dir = tmp_path / "runs" / "2026-12-03_TD"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "sources.json").write_text(json.dumps(
        {"ir_url": None, "pdfs": [], "pdf_urls": [], "news": [], "quarter": "Q4", "year": 2026}))
    env = NS(cfg=cfg, status=status, state=state, key=key, used=39.0, made=[], uploaded=[],
             notices=[])

    def usage(vcfg, formats=None):
        cost = {EXPLAINER: 39, SHORT: 34}
        return vg.Usage(used_percent=env.used, weekly_used_percent=5,
                        resets_at=dt.datetime(2026, 12, 4, 15, 0), sufficient=True,
                        video_cost_percent=sum(cost[f] for f in formats or cost))

    def generate(title, pdfs, urls, prompt, vcfg, out_dir, formats, **kw):
        env.made.append((out_dir.name, list(formats)))
        for f in formats:
            (out_dir / f"{f.lower()}.mp4").write_bytes(b"x")
        return vg.VideoResult(notebook_id="nb1")
    monkeypatch.setattr(vg, "get_usage", usage)
    monkeypatch.setattr(vg, "generate_videos", generate)
    monkeypatch.setattr(pipeline.notify, "notify", lambda m, title, msg: env.notices.append(title))
    monkeypatch.setattr(pipeline.video_tools, "ensure_vertical", lambda p: p)
    monkeypatch.setattr(pipeline.youtube, "get_service", lambda *a: None)
    monkeypatch.setattr(pipeline.youtube, "check_channel", lambda *a: None)
    monkeypatch.setattr(pipeline.youtube, "upload_video", lambda svc, path, meta, y:
                        env.uploaded.append(path.name) or f"id{len(env.uploaded)}")
    monkeypatch.setattr(pipeline, "schedule_after_reset", lambda *a: None)
    env.run = lambda: pipeline.cmd_run(cfg, _args())
    return env


def test_missing_video_only_has_to_fit_in_the_quota_left(half_done):
    """39% used is too much for a whole report (RY), but the Short's 34% still fits."""
    assert half_done.run() == 0
    assert half_done.made == [("2026-12-03_TD", [EXPLAINER, SHORT])]
    assert half_done.uploaded == ["explainer.mp4", "short.mp4"]
    assert half_done.status.get(half_done.key)["stage"] == "done"
    assert "usage is 39%" in half_done.status.get("RY|2026-12-03")["last_error"]


def test_finished_video_is_published_while_the_other_waits(half_done):
    half_done.used = 80.0
    assert half_done.run() == 0
    assert half_done.made == [("2026-12-03_TD", [EXPLAINER])]
    assert half_done.uploaded == ["explainer.mp4"]
    row = half_done.status.get(half_done.key)
    assert row["stage"] == "notebook" and "needs about 34%" in row["last_error"]
    assert not int(row["attempts"] or 0)
    # Still no quota: nothing more to do, and the explainer is not uploaded again.
    half_done.run()
    assert len(half_done.made) == 1 and half_done.uploaded == ["explainer.mp4"]
    # Quota is back: only the Short is made, and the report is done.
    half_done.used = 10.0
    half_done.cfg["selection"]["max_companies_per_run"] = 1
    half_done.run()
    assert half_done.made[1:] == [("2026-12-03_TD", [SHORT])]
    assert half_done.uploaded == ["explainer.mp4", "short.mp4"]
    assert half_done.status.get(half_done.key)["stage"] == "done"
