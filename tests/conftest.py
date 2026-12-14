import pytest


@pytest.fixture(autouse=True)
def _notebooklm_signed_in(monkeypatch):
    """Tests never reach the real NotebookLM: the sign-in check passes unless a test says not."""
    from e2v import videogen_notebooklm as vg

    monkeypatch.setattr(vg, "_real_ensure_signed_in", vg.ensure_signed_in, raising=False)
    monkeypatch.setattr(vg, "ensure_signed_in", lambda vcfg, allow_login=True: None)


@pytest.fixture(autouse=True)
def _no_task_scheduler(monkeypatch):
    """The dashboard asks Windows Task Scheduler for the next run: not in tests."""
    from e2v import scheduler

    monkeypatch.setattr(scheduler, "task_runs", lambda max_age=60: [])


@pytest.fixture(autouse=True)
def _no_fallback_searches(monkeypatch):
    """EDGAR and press release searches find nothing, and never go online, unless a test says so."""
    from e2v import collector

    monkeypatch.delenv("SEC_CONTACT_EMAIL", raising=False)
    monkeypatch.setattr(collector, "edgar_documents", lambda *a: ([], None, []))
    monkeypatch.setattr(collector, "press_release", lambda *a: ([], None, []))
