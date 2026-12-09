import datetime as dt

from test_calendar import _args, _synced


def _auth_error():
    from notebooklm.exceptions import AuthError

    try:
        try:
            raise AuthError("Authentication expired or invalid")
        except AuthError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as exc:
        return exc


def _usage():
    from e2v import videogen_notebooklm as vg

    return vg.Usage(used_percent=0, weekly_used_percent=0, resets_at=dt.datetime(2026, 12, 4, 15),
                    video_cost_percent=73, sufficient=True)


def test_is_signed_out_follows_the_cause():
    from e2v import videogen_notebooklm as vg

    assert vg.is_signed_out(_auth_error())
    assert not vg.is_signed_out(RuntimeError("429 quota"))


def test_login_restores_the_sign_in(monkeypatch):
    from e2v import videogen_notebooklm as vg

    signed_in = {"ok": False}

    def get_usage(vcfg):
        if not signed_in["ok"]:
            raise _auth_error()
        return _usage()
    logins = []
    monkeypatch.setattr(vg, "get_usage", get_usage)
    monkeypatch.setattr(vg, "login", lambda vcfg: logins.append(1) or signed_in.update(ok=True) or True)
    vcfg = {"login_when_signed_out": True}
    assert vg._real_ensure_signed_in(vcfg) is None and logins == [1]
    # Signed in already: no login.
    assert vg._real_ensure_signed_in(vcfg) is None and logins == [1]


def test_no_login_when_turned_off_or_nobody_signs_in(monkeypatch):
    from e2v import videogen_notebooklm as vg

    monkeypatch.setattr(vg, "get_usage", lambda vcfg: (_ for _ in ()).throw(_auth_error()))
    logins = []
    monkeypatch.setattr(vg, "login", lambda vcfg: logins.append(1) or False)
    assert "signed out" in vg._real_ensure_signed_in({"login_when_signed_out": False})
    assert logins == []
    assert "nobody signed in" in vg._real_ensure_signed_in({"login_when_signed_out": True})
    assert logins == [1]


def test_other_errors_are_not_a_sign_in_problem(monkeypatch):
    from e2v import videogen_notebooklm as vg

    monkeypatch.setattr(vg, "get_usage", lambda vcfg: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(vg, "login", lambda vcfg: (_ for _ in ()).throw(AssertionError("login")))
    assert vg._real_ensure_signed_in({}) is None


def test_signed_out_reports_wait_without_using_attempts(tmp_path, monkeypatch):
    """Signed out and nobody signs in: checked once, reports wait, attempts unchanged,
    one notification, run ends with an error."""
    from e2v import pipeline
    from e2v import videogen_notebooklm as vg

    day = dt.date(2026, 12, 4)
    cfg, status = _synced(tmp_path, monkeypatch, day, max_companies_per_run=5)
    monkeypatch.setattr(pipeline, "sync_calendar", lambda cfg, day, status: [])
    checks, notes, done = [], [], []
    monkeypatch.setattr(vg, "ensure_signed_in",
                        lambda vcfg, allow_login=True: checks.append(1) or "NotebookLM is signed out")
    monkeypatch.setattr(pipeline.notify, "notify", lambda m, title, msg: notes.append(title))
    monkeypatch.setattr(pipeline, "process_report", lambda row, *a, **k: done.append(row["key"]))
    # A report with videos made but not uploaded doesn't need NotebookLM: it still goes ahead.
    status.update("BMO|2026-12-02", stage="ready")
    run_dir = tmp_path / "runs" / "2026-12-02_BMO"
    run_dir.mkdir(parents=True)
    for name in ("explainer.mp4", "short.mp4"):
        (run_dir / name).write_bytes(b"x")
    assert pipeline.cmd_run(cfg, _args()) == 1
    assert checks == [1] and notes == ["NotebookLM is signed out"]
    assert done == ["BMO|2026-12-02"]
    row = status.get("RY|2026-12-03")
    assert row["last_error"] == "waiting: NotebookLM is signed out" and (row.get("attempts") or "0") == "0"
