"""An expired or revoked YouTube token says to run auth-youtube instead of crashing."""
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from e2v import youtube


def test_dead_refresh_token_says_how_to_fix(tmp_path, monkeypatch):
    token = tmp_path / "youtube_token.json"
    token.write_text('{"token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s", '
                     '"expiry": "2020-01-01T00:00:00Z"}', encoding="utf-8")

    def refuse(self, request):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(Credentials, "refresh", refuse)
    with pytest.raises(RuntimeError, match="auth-youtube") as err:
        youtube.get_service(tmp_path / "client_secret.json", token)
    assert "expired or revoked" in str(err.value)
    assert token.read_text(encoding="utf-8").startswith('{"token": "t"')  # left untouched
