import pytest


@pytest.fixture(autouse=True)
def _notebooklm_signed_in(monkeypatch):
    """Tests never reach the real NotebookLM: the sign-in check passes unless a test says not."""
    from e2v import videogen_notebooklm as vg

    monkeypatch.setattr(vg, "_real_ensure_signed_in", vg.ensure_signed_in, raising=False)
    monkeypatch.setattr(vg, "ensure_signed_in", lambda vcfg, allow_login=True: None)
