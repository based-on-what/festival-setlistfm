import time

import pytest

from config import Config, SPOTIFY_TOKEN_URL
from infrastructure.cache import TTLCache
import requests

from infrastructure.spotify_client import SpotifyClient, SpotifySearchFailed


CONFIG = Config(
    spotify_client_id="id",
    spotify_client_secret="secret",
    spotify_refresh_token="token",
    setlistfm_api_key="key",
    spotify_rate_per_sec=1000.0,  # sin espera real en tests
)


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, headers=None):
        self.status_code = status_code
        self._json = json_data or {}
        self.headers = headers or {}

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._json


def track_payload(track_id, artist="Artist"):
    items = [{"id": track_id, "artists": [{"name": artist}]}] if track_id else []
    return {"tracks": {"items": items}}


def multi_track_payload(*pairs):
    """pairs: (track_id, artist_name) en el orden que los devuelve Spotify."""
    return {"tracks": {"items": [{"id": tid, "artists": [{"name": a}]} for tid, a in pairs]}}


class FakeSession:
    """Returns queued responses for get/post, records call count."""

    def __init__(self, get_responses=None, post_responses=None):
        self.get_responses = list(get_responses or [])
        self.post_responses = list(post_responses or [])
        self.get_calls = 0
        self.post_calls = 0

    def get(self, *args, **kwargs):
        self.get_calls += 1
        response = self.get_responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def post(self, *args, **kwargs):
        self.post_calls += 1
        if self.post_responses:
            return self.post_responses.pop(0)
        # auth token refresh path
        return FakeResponse(json_data={"access_token": "at", "expires_in": 3600})


def make_client(get_responses=None, post_responses=None, cache=None, config=CONFIG):
    session = FakeSession(get_responses, post_responses)
    auth_session = FakeSession()
    return SpotifyClient(config, session, auth_session, cache), session


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []
    monkeypatch.setattr(time, "sleep", recorded.append)
    return recorded


def test_search_track_hit_is_cached():
    cache = TTLCache(ttl=60)
    client, session = make_client([FakeResponse(json_data=track_payload("t1"))], cache=cache)
    assert client.search_track("Artist", "Song") == "t1"
    assert client.search_track("Artist", "Song") == "t1"
    assert session.get_calls == 1


def test_search_track_miss_is_cached():
    cache = TTLCache(ttl=60)
    client, session = make_client([FakeResponse(json_data=track_payload(None))], cache=cache)
    assert client.search_track("Artist", "Nope") is None
    assert client.search_track("Artist", "Nope") is None
    assert session.get_calls == 1


def test_search_track_5xx_is_retried(sleeps):
    responses = [FakeResponse(status_code=500), FakeResponse(json_data=track_payload("t1"))]
    client, session = make_client(responses)
    assert client.search_track("Artist", "Song") == "t1"
    assert session.get_calls == 2


def test_search_track_network_error_backs_off_then_retries(sleeps):
    responses = [requests.exceptions.SSLError("EOF"), FakeResponse(json_data=track_payload("t1"))]
    client, session = make_client(responses)
    assert client.search_track("Artist", "Song") == "t1"
    assert session.get_calls == 2
    assert sleeps[:1] == [pytest.approx(1.0, abs=0.05)]


def test_search_track_network_failure_logs_the_real_error(sleeps, caplog):
    client, _ = make_client([requests.exceptions.SSLError("EOF occurred in violation of protocol")] * 3)
    with pytest.raises(SpotifySearchFailed):
        client.search_track("Artist", "Song")
    assert "EOF occurred in violation of protocol" in caplog.text


def test_spotify_requests_are_paced_across_calls(sleeps):
    paced = Config("id", "secret", "token", "key", spotify_rate_per_sec=4.0)
    responses = [FakeResponse(json_data=track_payload("t1")), FakeResponse(json_data=track_payload("t2"))]
    client, _ = make_client(responses, config=paced)
    client.search_track("Artist", "One")
    client.search_track("Artist", "Two")
    assert sleeps == [pytest.approx(0.25, abs=0.05)]


def test_search_track_failure_raises_and_is_not_cached(sleeps, caplog):
    cache = TTLCache(ttl=60)
    responses = [FakeResponse(status_code=503)] * 3 + [FakeResponse(json_data=track_payload("t1"))]
    client, session = make_client(responses, cache=cache)
    with pytest.raises(SpotifySearchFailed):
        client.search_track("Artist", "Song")
    assert "track='Song' failed: 503" in caplog.text
    assert client.search_track("Artist", "Song") == "t1"
    assert session.get_calls == 4


def test_search_track_client_error_is_not_retried():
    client, session = make_client([FakeResponse(status_code=400)])
    with pytest.raises(SpotifySearchFailed):
        client.search_track("Artist", "Song")
    assert session.get_calls == 1


def test_search_track_waits_retry_after_on_429(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    responses = [
        FakeResponse(status_code=429, headers={"Retry-After": "1"}),
        FakeResponse(json_data=track_payload("t1")),
    ]
    client, session = make_client(responses)
    assert client.search_track("Artist", "Song") == "t1"
    assert session.get_calls == 2
    assert sleeps == [pytest.approx(1.0, abs=0.05)]


def test_search_track_429_on_every_attempt_raises(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    client, session = make_client([FakeResponse(status_code=429)] * 3)
    with pytest.raises(SpotifySearchFailed):
        client.search_track("Artist", "Song")
    assert session.get_calls == 3


def test_long_retry_after_gives_up_without_waiting(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    client, session = make_client([FakeResponse(status_code=429, headers={"Retry-After": "30"})])
    with pytest.raises(SpotifySearchFailed):
        client.search_track("Artist", "Song")
    assert sleeps == []
    assert session.get_calls == 1


def test_rate_limit_cooldown_is_shared_across_searches(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    responses = [
        FakeResponse(status_code=429, headers={"Retry-After": "5"}),
        FakeResponse(json_data=track_payload("t1")),
        FakeResponse(json_data=track_payload("t2")),
    ]
    client, _ = make_client(responses)
    assert client.search_track("Artist", "One") == "t1"
    # time.sleep is stubbed, so the cooldown is still running for the next search.
    assert client.search_track("Artist", "Two") == "t2"
    assert sleeps == [pytest.approx(5.0, abs=0.05)] * 2


def test_search_track_skips_wrong_artist():
    """Spotify devuelve un track de otro intérprete: no debe aceptarse."""
    payload = multi_track_payload(("wrong", "Otra Banda"), ("right", "Artist"))
    client, _ = make_client([FakeResponse(json_data=payload)])
    assert client.search_track("Artist", "Song") == "right"


def test_search_track_no_artist_match_is_none():
    payload = multi_track_payload(("wrong", "Otra Banda"))
    client, _ = make_client([FakeResponse(json_data=payload)])
    assert client.search_track("Artist", "Song") is None


def test_search_track_matches_artist_leniently():
    """'The Beatles' debe casar con 'Beatles' y viceversa."""
    payload = multi_track_payload(("t1", "The Beatles"))
    client, _ = make_client([FakeResponse(json_data=payload)])
    assert client.search_track("Beatles", "Song") == "t1"


def test_search_track_ignores_accents_and_punctuation():
    payload = multi_track_payload(("t1", "Héroes del Silencio"))
    client, _ = make_client([FakeResponse(json_data=payload)])
    assert client.search_track("Heroes del Silencio", "Song") == "t1"


def test_search_track_prefers_exact_artist_over_lenient():
    """El match exacto gana aunque aparezca después en los resultados."""
    payload = multi_track_payload(("lenient", "Artist Tribute Band"), ("exact", "Artist"))
    client, _ = make_client([FakeResponse(json_data=payload)])
    assert client.search_track("Artist", "Song") == "exact"


def test_search_track_without_artist_takes_first_item():
    """Fallback de medley: sin artista se acepta el primer resultado tal cual."""
    payload = multi_track_payload(("t1", "Cualquiera"))
    client, _ = make_client([FakeResponse(json_data=payload)])
    assert client.search_track(None, "Song") == "t1"


def test_add_tracks_retries_chunk_on_429(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    # Main session posts: first 429, then 201. Token refresh goes to auth_session.
    session = FakeSession(post_responses=[FakeResponse(status_code=429), FakeResponse(status_code=201)])
    auth_session = FakeSession()
    client = SpotifyClient(CONFIG, session, auth_session)
    failed = client.add_tracks("pl1", ["t1"])
    assert failed == 0
    assert session.post_calls == 2


def test_add_tracks_counts_failed_chunk():
    session = FakeSession(post_responses=[FakeResponse(status_code=500)])
    client = SpotifyClient(CONFIG, session, FakeSession())
    assert client.add_tracks("pl1", ["t1"]) == 1


def artist_payload(*names_ids):
    return FakeResponse(json_data={"artists": {"items": [{"id": i, "name": n} for n, i in names_ids]}})


def test_get_top_tracks_matches_artist_and_caps_limit():
    client, session = make_client([
        artist_payload(("Other Band", "a0"), ("Nouvelle Gaia", "a1")),
        FakeResponse(json_data={"tracks": [{"id": f"t{i}"} for i in range(12)]}),
    ])
    assert client.get_top_tracks("nouvelle gaia", limit=10) == [f"t{i}" for i in range(10)]
    assert session.get_calls == 2


def test_get_top_tracks_returns_empty_when_artist_not_matched():
    client, session = make_client([artist_payload(("Someone Else", "a0"))])
    assert client.get_top_tracks("Nouvelle Gaia") == []
    assert session.get_calls == 1


def test_get_top_tracks_raises_when_spotify_does_not_answer(sleeps):
    client, _ = make_client([FakeResponse(status_code=500)] * 3)
    with pytest.raises(SpotifySearchFailed):
        client.get_top_tracks("Nouvelle Gaia")


def test_get_top_tracks_retries_after_rate_limit(sleeps):
    client, _ = make_client([
        FakeResponse(status_code=429, headers={"Retry-After": "1"}),
        artist_payload(("Nouvelle Gaia", "a1")),
        FakeResponse(json_data={"tracks": [{"id": "t0"}]}),
    ])
    assert client.get_top_tracks("Nouvelle Gaia") == ["t0"]


RAILWAY_ENV = {
    "RAILWAY_API_TOKEN": "railway-api-token",
    "RAILWAY_PROJECT_ID": "proj",
    "RAILWAY_ENVIRONMENT_ID": "env",
    "RAILWAY_SERVICE_ID": "svc",
}
ROTATED = "rotated-refresh-token-secret"
UPSERT_OK = FakeResponse(json_data={"data": {"variableUpsert": True}})


class NotJsonResponse(FakeResponse):
    def json(self):
        raise ValueError("not json")


class AuthSession:
    """Answers Spotify token refreshes from a queue and Railway upserts with one fixed reply."""

    def __init__(self, token_responses, railway_response=UPSERT_OK):
        self.token_responses = list(token_responses)
        self.railway_response = railway_response
        self.token_posts = []
        self.railway_posts = []

    def post(self, url, **kwargs):
        if url == SPOTIFY_TOKEN_URL:
            self.token_posts.append(kwargs["data"])
            return self.token_responses.pop(0)
        self.railway_posts.append(kwargs)
        if isinstance(self.railway_response, Exception):
            raise self.railway_response
        return self.railway_response


def token_response(access_token, refresh_token=None):
    # expires_in=0 makes every get() refresh, so two calls exercise two refreshes.
    data = {"access_token": access_token, "expires_in": 0}
    if refresh_token is not None:
        data["refresh_token"] = refresh_token
    return FakeResponse(json_data=data)


@pytest.fixture
def railway_env(monkeypatch):
    for name, value in RAILWAY_ENV.items():
        monkeypatch.setenv(name, value)


def auth_headers_of(client):
    return client.auth_headers()["Authorization"]


def test_rotated_refresh_token_is_sent_on_next_refresh(railway_env):
    auth = AuthSession([token_response("a1", ROTATED), token_response("a2")])
    client = SpotifyClient(CONFIG, FakeSession(), auth)
    assert auth_headers_of(client) == "Bearer a1"
    assert auth_headers_of(client) == "Bearer a2"
    assert [p["refresh_token"] for p in auth.token_posts] == ["token", ROTATED]


def test_rotation_upserts_new_token_to_railway_once(railway_env):
    auth = AuthSession([token_response("a1", ROTATED), token_response("a2", ROTATED)])
    client = SpotifyClient(CONFIG, FakeSession(), auth)
    auth_headers_of(client)
    auth_headers_of(client)
    assert len(auth.railway_posts) == 1
    call = auth.railway_posts[0]
    assert call["headers"]["Authorization"] == "Bearer railway-api-token"
    assert call["json"]["variables"]["input"] == {
        "projectId": "proj",
        "environmentId": "env",
        "serviceId": "svc",
        "name": "SPOTIPY_REFRESH_TOKEN",
        "value": ROTATED,
        "skipDeploys": True,
    }


@pytest.mark.parametrize("railway_response", [
    FakeResponse(status_code=500),
    FakeResponse(json_data={"errors": [{"message": "Not Authorized"}]}),
    NotJsonResponse(),
    requests.ConnectionError("down"),
])
def test_failed_upsert_still_returns_access_token_and_warns(railway_env, caplog, railway_response):
    auth = AuthSession([token_response("a1", ROTATED), token_response("a2")], railway_response)
    client = SpotifyClient(CONFIG, FakeSession(), auth)
    assert auth_headers_of(client) == "Bearer a1"
    assert auth_headers_of(client) == "Bearer a2"
    assert auth.token_posts[1]["refresh_token"] == ROTATED
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any("before the next restart" in r.getMessage() for r in warnings)
    assert ROTATED not in caplog.text


def test_missing_railway_vars_skip_upsert_and_warn(monkeypatch, caplog):
    for name in RAILWAY_ENV:
        monkeypatch.delenv(name, raising=False)
    auth = AuthSession([token_response("a1", ROTATED)])
    client = SpotifyClient(CONFIG, FakeSession(), auth)
    assert auth_headers_of(client) == "Bearer a1"
    assert auth.railway_posts == []
    assert "RAILWAY_API_TOKEN" in caplog.text
    assert "before the next restart" in caplog.text
    assert ROTATED not in caplog.text


@pytest.mark.parametrize("returned_refresh_token", [None, "token"])
def test_unrotated_refresh_token_is_kept_and_not_upserted(railway_env, returned_refresh_token):
    auth = AuthSession([token_response("a1", returned_refresh_token), token_response("a2")])
    client = SpotifyClient(CONFIG, FakeSession(), auth)
    auth_headers_of(client)
    auth_headers_of(client)
    assert [p["refresh_token"] for p in auth.token_posts] == ["token", "token"]
    assert auth.railway_posts == []
