import pytest

import tokens

NAMES = ("SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET", "SPOTIPY_REDIRECT_URI")


def test_required_env_fails_naming_every_missing_var(monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPOTIPY_CLIENT_ID", "id")
    with pytest.raises(SystemExit) as exc:
        tokens.required_env()
    message = str(exc.value)
    assert "SPOTIPY_CLIENT_SECRET" in message and "SPOTIPY_REDIRECT_URI" in message
    assert "SPOTIPY_CLIENT_ID" not in message


def test_required_env_returns_values_in_order(monkeypatch):
    for name in NAMES:
        monkeypatch.setenv(name, name.lower())
    assert tokens.required_env() == ("spotipy_client_id", "spotipy_client_secret", "spotipy_redirect_uri")
