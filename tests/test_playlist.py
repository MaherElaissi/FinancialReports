"""Uploaded videos go in the YouTube playlist: once, and again later if YouTube refused."""
import datetime as dt
from types import SimpleNamespace as NS

import pytest
from test_calendar import _args, _synced

KEY = "RY|2026-12-03"


@pytest.fixture
def env(tmp_path, monkeypatch):
    from e2v import pipeline

    cfg, status = _synced(tmp_path, monkeypatch, dt.date(2026, 12, 4))
    cfg["youtube"] = {**cfg["youtube"], "playlist_id": "PL1", "playlist_videos": ["explainer"]}
    cfg["youtube"]["thumbnail"] = {"enabled": False}
    run_dir = tmp_path / "runs" / "2026-12-03_RY"
    run_dir.mkdir(parents=True, exist_ok=True)
    for kind in ("explainer", "short"):
        (run_dir / f"{kind}.mp4").write_bytes(b"x")
    e = NS(cfg=cfg, status=status, state=pipeline.State(tmp_path / "state.db"), added=[],
           playlist=set(), refuse=False, run_dir=run_dir)

    def add(svc, playlist_id, video_id):
        if e.refuse:
            raise RuntimeError("quotaExceeded")
        e.added.append((playlist_id, video_id))
        new = video_id not in e.playlist
        e.playlist.add(video_id)
        return new
    monkeypatch.setattr(pipeline.youtube, "add_to_playlist", add)
    monkeypatch.setattr(pipeline.youtube, "get_service", lambda *a: "svc")
    monkeypatch.setattr(pipeline.youtube, "check_channel", lambda *a: None)
    monkeypatch.setattr(pipeline.youtube, "upload_video",
                        lambda svc, path, meta, y: f"id-{path.stem}")
    monkeypatch.setattr(pipeline.video_tools, "ensure_vertical", lambda p: p)
    return e


def _upload(env, dry_run=False):
    from e2v import pipeline

    event = pipeline.event_from_row(env.status.get(KEY))
    videos = {f: env.run_dir / f"{k}.mp4" for f, k in pipeline.KINDS.items()}
    uploads = env.state.get(KEY)["uploads"]
    return pipeline.upload_videos(event, KEY, videos, uploads, [], "Q4", 2026, env.cfg,
                                  env.state, env.status, dry_run)


def test_explainer_is_added_to_the_playlist_once(env):
    _upload(env)
    assert env.added == [("PL1", "id-explainer")]  # the Short stays out (playlist_videos)
    assert env.state.get(KEY)["playlist"] == {"explainer": "added"}
    _upload(env)  # nothing new uploaded: nothing added again
    assert env.added == [("PL1", "id-explainer")]


def test_shorts_too_when_asked(env):
    env.cfg["youtube"]["playlist_videos"] = ["explainer", "short"]
    _upload(env)
    assert [v for _, v in env.added] == ["id-explainer", "id-short"]


def test_refused_add_keeps_the_upload_and_is_retried(env):
    from e2v import pipeline

    env.refuse = True
    _upload(env)
    assert env.state.get(KEY)["uploads"] == {"explainer": "id-explainer", "short": "id-short"}
    assert env.state.get(KEY)["playlist"] == {"explainer": "failed"}
    env.status.update(KEY, stage="done")
    env.refuse = False
    job = pipeline.Job(env.cfg, env.state, "run")
    assert pipeline.catch_up_playlist(env.cfg, env.state, env.status, job) == 0
    assert env.added == [("PL1", "id-explainer")]
    assert env.state.get(KEY)["playlist"] == {"explainer": "added"}
    assert pipeline.catch_up_playlist(env.cfg, env.state, env.status, job) == 0
    assert len(env.added) == 1


def test_no_playlist_no_call(env):
    env.cfg["youtube"]["playlist_id"] = ""
    _upload(env)
    assert env.added == [] and env.state.get(KEY)["playlist"] == {}


def test_dry_run_adds_nothing(env):
    _upload(env, dry_run=True)
    assert env.added == []


def test_youtube_add_skips_a_video_already_there():
    from e2v import youtube

    inserted = []

    class Items:
        def __init__(self, have):
            self.have = have

        def list(self, **kw):
            return NS(execute=lambda: {"items": [{"id": "x"}] if kw["videoId"] in self.have else []})

        def insert(self, part, body):
            inserted.append(body["snippet"]["resourceId"]["videoId"])
            return NS(execute=lambda: {})
    svc = NS(playlistItems=lambda: Items({"old"}))
    assert youtube.add_to_playlist(svc, "PL1", "old") is False
    assert youtube.add_to_playlist(svc, "PL1", "new") is True and inserted == ["new"]
