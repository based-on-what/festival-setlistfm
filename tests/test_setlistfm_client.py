import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import requests

import errors
from config import Config
from infrastructure.cache import TTLCache
from infrastructure.setlistfm_client import SetlistFMClient, parse_setlist_url


def make_config(api_key="key"):
    return Config(
        spotify_client_id="id",
        spotify_client_secret="secret",
        spotify_refresh_token="token",
        setlistfm_api_key=api_key,
        setlistfm_rate_per_sec=1000.0,  # sin espera real en tests
        setlistfm_retry_wait_seconds=0.0,
    )


CONFIG = make_config()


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


class FakeSession:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs.get("params", {})))
        if self.exc:
            raise self.exc
        return self.response


def make_client(response=None, exc=None, config=CONFIG):
    session = FakeSession(response, exc)
    return SetlistFMClient(config, session, TTLCache(ttl=60)), session


class HandlerSession:
    """Answers each GET with handler(url, params) -> FakeResponse."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, **kwargs):
        params = kwargs.get("params", {})
        self.calls.append((url, params))
        return self.handler(url, params)


def make_handler_client(handler):
    session = HandlerSession(handler)
    return SetlistFMClient(CONFIG, session, TTLCache(ttl=60)), session


FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="ascii"))


def artist_page(names, total, items_per_page=20):
    return {
        "artist": [{"mbid": f"mbid-{n}", "name": n} for n in names],
        "total": total,
        "itemsPerPage": items_per_page,
    }


# --- search_artists: paginación ---

def test_search_artists_reports_more_pages_available():
    client, _ = make_client(FakeResponse(json_data=artist_page(["A"], total=50)))
    artists, err, has_more = client.search_artists("a", page=1)
    assert err is None
    assert has_more is True
    assert artists[0]["name"] == "A"


def test_search_artists_last_page_has_no_more():
    """total=50, 20 por página: la página 3 cubre hasta el ítem 60."""
    client, _ = make_client(FakeResponse(json_data=artist_page(["A"], total=50)))
    _, _, has_more = client.search_artists("a", page=3)
    assert has_more is False


def test_search_artists_exact_page_boundary_has_no_more():
    client, _ = make_client(FakeResponse(json_data=artist_page(["A"], total=40)))
    _, _, has_more = client.search_artists("a", page=2)
    assert has_more is False


def test_search_artists_passes_page_to_api():
    client, session = make_client(FakeResponse(json_data=artist_page(["A"], total=1)))
    client.search_artists("tool", page=4)
    _, params = session.calls[0]
    assert params["artistName"] == "tool"
    assert params["p"] == 4


def test_search_artists_maps_missing_fields():
    client, _ = make_client(FakeResponse(json_data={"artist": [{"name": "Solo"}]}))
    artists, _, _ = client.search_artists("solo")
    assert artists[0] == {
        "id": "Solo", "mbid": None, "name": "Solo",
        "sortName": "", "disambiguation": "", "url": "", "image": None,
    }


def test_search_artists_null_mbid_falls_back_to_name_as_id():
    client, _ = make_client(FakeResponse(json_data={"artist": [{"mbid": None, "name": "Solo"}]}))
    artists, _, _ = client.search_artists("solo")
    assert artists[0]["id"] == "Solo"


# --- search_artists: errores ---

def test_search_artists_without_api_key():
    client, session = make_client(config=make_config(api_key=""))
    assert client.search_artists("x") == ([], errors.SETLISTFM_NOT_CONFIGURED, False)
    assert session.calls == []


def test_search_artists_404_is_empty_not_error():
    client, _ = make_client(FakeResponse(status_code=404))
    assert client.search_artists("x") == ([], None, False)


@pytest.mark.parametrize("status,expected", [
    (401, errors.SETLISTFM_API_KEY_INVALID),
    (403, errors.SETLISTFM_QUOTA_EXCEEDED),
    (429, errors.SETLISTFM_RATE_LIMITED),
    (500, errors.SETLISTFM_HTTP_PREFIX + "500"),
])
def test_search_artists_error_codes(status, expected):
    client, _ = make_client(FakeResponse(status_code=status))
    assert client.search_artists("x") == ([], expected, False)


@pytest.mark.parametrize("exc,expected", [
    (requests.Timeout(), errors.SETLISTFM_TIMEOUT),
    (requests.ConnectionError(), errors.SETLISTFM_CONNECTION_ERROR),
])
def test_search_artists_network_errors(exc, expected):
    client, _ = make_client(exc=exc)
    assert client.search_artists("x") == ([], expected, False)


# --- 429 de setlist.fm: esperar y reintentar, no abortar ---

class SequenceSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, **kwargs):
        self.calls += 1
        return self.responses.pop(0)


def test_rate_limit_is_retried_after_waiting():
    session = SequenceSession([FakeResponse(429), FakeResponse(json_data=artist_page(["A"], total=1))])
    client = SetlistFMClient(CONFIG, session, TTLCache(ttl=60))
    artists, err, _ = client.search_artists("a")
    assert err is None and artists[0]["name"] == "A"
    assert session.calls == 2


def test_rate_limit_on_every_attempt_is_reported():
    session = SequenceSession([FakeResponse(429)] * 3)
    client = SetlistFMClient(CONFIG, session, TTLCache(ttl=60))
    assert client.search_artists("a") == ([], errors.SETLISTFM_RATE_LIMITED, False)
    assert session.calls == 3


def test_rate_limit_pauses_every_caller_for_retry_after(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    session = SequenceSession([
        FakeResponse(429, headers={"Retry-After": "3"}),
        FakeResponse(json_data=artist_page(["A"], total=1)),
    ])
    client = SetlistFMClient(CONFIG, session, TTLCache(ttl=60))
    client.search_artists("a")
    assert sleeps and sleeps[0] == pytest.approx(3.0, abs=0.05)


# --- get_recent_setlist: 401 y 403 son distintos ---

def test_recent_setlist_401_is_bad_key():
    client, _ = make_client(FakeResponse(status_code=401))
    assert client.get_recent_setlist(None, "A", False) == (None, errors.SETLISTFM_API_KEY_INVALID)


def test_recent_setlist_403_is_quota_exceeded():
    client, _ = make_client(FakeResponse(status_code=403))
    assert client.get_recent_setlist(None, "A", False) == (None, errors.SETLISTFM_QUOTA_EXCEEDED)


# --- parse_setlist_url: solo páginas de setlist de setlist.fm ---

SETLIST_PATH = "/setlist/alfilera/2026/centro-cultural-matucana-100-santiago-chile-7b71b24c.html"
SETLIST_URL  = "https://www.setlist.fm" + SETLIST_PATH


@pytest.mark.parametrize("url", [
    SETLIST_URL,
    "https://setlist.fm" + SETLIST_PATH,
    "http://www.setlist.fm" + SETLIST_PATH,
    "https://WWW.SETLIST.FM" + SETLIST_PATH,
    "  " + SETLIST_URL + "?utm_source=x#top  ",
])
def test_parse_setlist_url_extracts_setlist_id(url):
    assert parse_setlist_url(url) == "7b71b24c"


@pytest.mark.parametrize("url", [
    "",
    "https://www.setlist.fm/festival/2026/festival-neutral-2026-2bd5503a.html",
    "https://www.setlist.fm/setlists/alfilera-138689ed.html",
    "https://evil.com" + SETLIST_PATH,
    "https://www.setlist.fm.evil.com" + SETLIST_PATH,
    "https://www.setlist.fm@evil.com" + SETLIST_PATH,
    "https://user@www.setlist.fm" + SETLIST_PATH,
    "https://www.setlist.fm:8080" + SETLIST_PATH,
    "ftp://www.setlist.fm" + SETLIST_PATH,
    "www.setlist.fm" + SETLIST_PATH,
    "https://www.setlist.fm/setlist/alfilera/2026/venue-zzzzzzzz.html",
    "https://www.setlist.fm/setlist/alfilera/2026/venue.html",
    "https://www.setlist.fm/setlist/alfilera/extra/2026/venue-7b71b24c.html",
    "https://[www.setlist.fm" + SETLIST_PATH,
    SETLIST_URL + "?pad=" + "x" * 500,
])
def test_parse_setlist_url_rejects_anything_else(url):
    assert parse_setlist_url(url) is None


# --- get_festival_lineup: setlist sembrado -> venue + fecha -> lineup ---

SEED        = load_fixture("setlistfm_setlist_7b71b24c.json")
SEED_DATE   = SEED["eventDate"]  # 26-09-2026
LINEUP_PAGE = load_fixture("setlistfm_venue_date_festival_neutral_2026.json")


def festival_handler(seed_status=200, search_status=200):
    """Festival Neutral was a one-day festival: other days at that venue have nothing."""
    def handler(url, params):
        if url.endswith("/setlist/7b71b24c"):
            return FakeResponse(seed_status, SEED)
        if url.endswith("/search/setlists"):
            if params["date"] != SEED_DATE:
                return FakeResponse(404)
            return FakeResponse(search_status, LINEUP_PAGE)
        raise AssertionError(f"unexpected request {url}")
    return handler


def seed_day_only(page):
    def handler(url, params):
        if url.endswith("/setlist/7b71b24c"):
            return FakeResponse(200, SEED)
        return FakeResponse(200, page) if params["date"] == SEED_DATE else FakeResponse(404)
    return handler


def lineup_setlist(i, mbid=True):
    return {
        "id":     f"{i:08x}",
        "artist": {"mbid": f"mbid-{i}" if mbid else None, "name": f"Band {i}"},
        "sets":   {"set": []},
    }


def paged_handler(total, per_page=20):
    def handler(url, params):
        if url.endswith("/setlist/7b71b24c"):
            return FakeResponse(200, SEED)
        if params["date"] != SEED_DATE:
            return FakeResponse(404)
        start = (params["p"] - 1) * per_page
        items = [lineup_setlist(i) for i in range(start, min(start + per_page, total))]
        return FakeResponse(200, {"setlist": items, "total": total, "itemsPerPage": per_page})
    return handler


def test_festival_lineup_rejects_invalid_url_without_requests():
    client, session = make_handler_client(festival_handler())
    festival_page = "https://www.setlist.fm/festival/2026/festival-neutral-2026-2bd5503a.html"
    assert client.get_festival_lineup(festival_page) == (None, errors.FESTIVAL_URL_INVALID)
    assert session.calls == []


def test_festival_lineup_without_api_key_makes_no_requests():
    session = HandlerSession(festival_handler())
    client = SetlistFMClient(make_config(api_key=""), session, TTLCache(ttl=60))
    assert client.get_festival_lineup(SETLIST_URL) == (None, errors.SETLISTFM_NOT_CONFIGURED)
    assert session.calls == []


def test_festival_lineup_parses_real_api_fixture():
    client, session = make_handler_client(festival_handler())
    lineup, err = client.get_festival_lineup(SETLIST_URL)
    assert err is None
    assert lineup["label"] == "Centro Cultural Matucana 100, Santiago - 26-09-2026"
    assert len(lineup["artists"]) == 16
    alfilera = next(a for a in lineup["artists"] if a["name"] == "Alfilera")
    assert alfilera["id"] == alfilera["mbid"] == "905c1973-9f16-4217-ace8-3d4f755579af"
    assert alfilera["festival"] == {"setlist_id": "7b71b24c", "label": lineup["label"]}
    assert session.calls[1][1] == {"venueId": "73d4bec1", "date": "26-09-2026", "p": 1}
    # One-day festival: the neighbouring days are checked once each and come back empty.
    assert [params["date"] for _, params in session.calls[2:]] == ["25-09-2026", "27-09-2026"]


@pytest.mark.parametrize("status,expected", [
    (404, errors.FESTIVAL_NOT_FOUND),
    (401, errors.SETLISTFM_API_KEY_INVALID),
    (403, errors.SETLISTFM_QUOTA_EXCEEDED),
    (429, errors.SETLISTFM_RATE_LIMITED),
    (500, errors.SETLISTFM_HTTP_PREFIX + "500"),
])
def test_festival_lineup_seed_setlist_errors(status, expected):
    client, _ = make_handler_client(festival_handler(seed_status=status))
    assert client.get_festival_lineup(SETLIST_URL) == (None, expected)


def test_festival_lineup_quota_during_search_is_reported():
    client, _ = make_handler_client(festival_handler(search_status=403))
    assert client.get_festival_lineup(SETLIST_URL) == (None, errors.SETLISTFM_QUOTA_EXCEEDED)


def test_festival_lineup_network_error_is_reported():
    client, _ = make_client(exc=requests.Timeout())
    assert client.get_festival_lineup(SETLIST_URL) == (None, errors.SETLISTFM_TIMEOUT)


def test_festival_lineup_follows_pagination():
    client, session = make_handler_client(paged_handler(total=25))
    lineup, _ = client.get_festival_lineup(SETLIST_URL)
    assert len(lineup["artists"]) == 25
    assert [params["p"] for _, params in session.calls[1:] if params["date"] == SEED_DATE] == [1, 2]


def test_festival_lineup_caps_search_pages():
    client, session = make_handler_client(paged_handler(total=1000))
    lineup, _ = client.get_festival_lineup(SETLIST_URL)
    assert len(session.calls) == 1 + 10
    assert len(lineup["artists"]) == 200


def test_festival_lineup_keeps_one_entry_per_artist():
    repeat = {**lineup_setlist(2), "artist": {"mbid": "mbid-1", "name": "Band 1"}}
    page = {"setlist": [lineup_setlist(1), repeat, lineup_setlist(3, mbid=False)],
            "total": 3, "itemsPerPage": 20}
    client, _ = make_handler_client(seed_day_only(page))
    lineup, _ = client.get_festival_lineup(SETLIST_URL)
    assert [(a["id"], a["festival"]["setlist_id"]) for a in lineup["artists"]] == [
        ("mbid-1", "00000001"), ("Band 3", "00000003"),
    ]


def test_festival_lineup_prewarms_festival_setlist_cache():
    client, session = make_handler_client(festival_handler())
    client.get_festival_lineup(SETLIST_URL)
    candelabro = next(s for s in LINEUP_PAGE["setlist"] if s["artist"]["name"] == "Candelabro")
    calls_before = len(session.calls)
    songs, err = client.get_festival_setlist(
        candelabro["artist"]["mbid"], "Candelabro", candelabro["id"], include_taped=False
    )
    assert err is None
    assert songs == SetlistFMClient._extract_songs(candelabro, include_taped=False)
    assert len(session.calls) == calls_before


# --- get_festival_lineup: todos los días de ese escenario ---

def day_page(date, start, count):
    items = [{**lineup_setlist(i), "eventDate": date} for i in range(start, start + count)]
    return {"setlist": items, "total": count, "itemsPerPage": 20}


def stage_handler(pages_by_date, seed_date):
    seed = {**SEED, "eventDate": seed_date}

    def handler(url, params):
        if url.endswith("/setlist/7b71b24c"):
            return FakeResponse(200, seed)
        page = pages_by_date.get(params["date"])
        return FakeResponse(200, page) if page else FakeResponse(404)
    return handler


def searched_dates(session):
    return [params["date"] for url, params in session.calls if url.endswith("/search/setlists")]


def test_festival_lineup_brings_every_day_of_that_stage():
    # Real shape of Perry's Stage, Lollapalooza Chicago 2025: 9/9/9/8 setlists.
    pages = {
        "31-07-2025": day_page("31-07-2025", 0, 9),
        "01-08-2025": day_page("01-08-2025", 9, 9),
        "02-08-2025": day_page("02-08-2025", 18, 9),
        "03-08-2025": day_page("03-08-2025", 27, 8),
    }
    client, session = make_handler_client(stage_handler(pages, seed_date="02-08-2025"))
    lineup, err = client.get_festival_lineup(SETLIST_URL)
    assert err is None
    assert len(lineup["artists"]) == 35
    assert lineup["label"] == "Centro Cultural Matucana 100, Santiago - 31-07-2025 to 03-08-2025"
    assert lineup["artists"][0]["festival"]["label"].endswith("- 31-07-2025")
    assert lineup["artists"][-1]["festival"]["label"].endswith("- 03-08-2025")
    assert searched_dates(session) == [
        "02-08-2025", "01-08-2025", "31-07-2025", "30-07-2025", "03-08-2025", "04-08-2025",
    ]


def test_festival_lineup_skips_ordinary_shows_on_neighbouring_days():
    pages = {
        "26-09-2026": day_page("26-09-2026", 0, 16),
        "25-09-2026": day_page("25-09-2026", 100, 2),
        "27-09-2026": day_page("27-09-2026", 200, 7),
    }
    client, _ = make_handler_client(stage_handler(pages, seed_date="26-09-2026"))
    lineup, _ = client.get_festival_lineup(SETLIST_URL)
    assert len(lineup["artists"]) == 16
    assert lineup["label"].endswith("- 26-09-2026")


def test_festival_lineup_looks_at_most_three_days_each_side():
    start = datetime(2025, 7, 25)
    dates = [(start + timedelta(days=d)).strftime("%d-%m-%Y") for d in range(15)]
    pages = {d: day_page(d, i * 10, 9) for i, d in enumerate(dates)}
    client, session = make_handler_client(stage_handler(pages, seed_date="01-08-2025"))
    lineup, _ = client.get_festival_lineup(SETLIST_URL)
    assert len(searched_dates(session)) == 7
    assert len(lineup["artists"]) == 63


def test_festival_lineup_with_unparseable_date_keeps_only_that_day():
    pages = {"bad-date": day_page("bad-date", 0, 9)}
    client, session = make_handler_client(stage_handler(pages, seed_date="bad-date"))
    lineup, _ = client.get_festival_lineup(SETLIST_URL)
    assert len(lineup["artists"]) == 9
    assert searched_dates(session) == ["bad-date"]


# --- get_festival_setlist: el setlist exacto de ese festival ---

def test_festival_setlist_fetches_that_setlist():
    client, session = make_handler_client(festival_handler())
    songs, err = client.get_festival_setlist(None, "Alfilera", "7b71b24c", include_taped=False)
    assert err is None
    assert songs == SetlistFMClient._extract_songs(SEED, include_taped=False)
    assert session.calls[0][0].endswith("/setlist/7b71b24c")


def test_festival_setlist_without_songs_is_none():
    empty = {**SEED, "sets": {"set": []}}
    client, _ = make_handler_client(lambda url, params: FakeResponse(200, empty))
    assert client.get_festival_setlist(None, "Alfilera", "7b71b24c", False) == (None, None)


@pytest.mark.parametrize("status,expected", [
    (404, None),
    (401, errors.SETLISTFM_API_KEY_INVALID),
    (403, errors.SETLISTFM_QUOTA_EXCEEDED),
    (429, errors.SETLISTFM_RATE_LIMITED),
    (502, errors.SETLISTFM_HTTP_PREFIX + "502"),
])
def test_festival_setlist_errors(status, expected):
    client, _ = make_client(FakeResponse(status_code=status))
    assert client.get_festival_setlist(None, "A", "7b71b24c", False) == (None, expected)


def test_cache_keeps_latest_and_festival_setlists_apart():
    latest = {"setlist": [{"sets": {"set": [{"song": [{"name": f"Latest {i}"} for i in range(3)]}]}}]}

    def handler(url, params):
        return FakeResponse(200, SEED if url.endswith("/setlist/7b71b24c") else latest)

    client, session = make_handler_client(handler)
    festival, _ = client.get_festival_setlist("m1", "A", "7b71b24c", False)
    recent, _ = client.get_recent_setlist("m1", "A", False)
    assert [s["name"] for s in recent] == ["Latest 0", "Latest 1", "Latest 2"]
    assert festival == SetlistFMClient._extract_songs(SEED, include_taped=False)
    assert client.get_festival_setlist("m1", "A", "7b71b24c", False) == (festival, None)
    assert client.get_recent_setlist("m1", "A", False) == (recent, None)
    assert len(session.calls) == 2


@pytest.mark.parametrize("fetch", [
    lambda c: c.get_festival_setlist("m1", "A", "7b71b24c", False, cache_only=True),
    lambda c: c.get_recent_setlist("m1", "A", False, cache_only=True),
])
def test_cache_only_miss_reports_quota_without_requests(fetch):
    client, session = make_client(FakeResponse(json_data=SEED))
    assert fetch(client) == (None, errors.SETLISTFM_QUOTA_EXCEEDED)
    assert session.calls == []


def test_cache_only_hit_still_returns_prewarmed_songs():
    client, session = make_handler_client(festival_handler())
    client.get_festival_lineup(SETLIST_URL)
    calls_before = len(session.calls)
    songs, err = client.get_festival_setlist(
        "905c1973-9f16-4217-ace8-3d4f755579af", "Alfilera", "7b71b24c", False, cache_only=True
    )
    assert err is None and songs
    assert len(session.calls) == calls_before


def test_festival_lineup_prefers_the_artist_setlist_that_has_songs():
    empty = {**lineup_setlist(1), "id": "0000000a"}
    full = {**lineup_setlist(1), "id": "0000000b",
            "sets": {"set": [{"song": [{"name": "Real set"}]}]}}
    page = {"setlist": [empty, lineup_setlist(2), full], "total": 3, "itemsPerPage": 20}
    client, _ = make_handler_client(seed_day_only(page))
    lineup, _ = client.get_festival_lineup(SETLIST_URL)
    assert [(a["id"], a["festival"]["setlist_id"]) for a in lineup["artists"]] == [
        ("mbid-1", "0000000b"), ("mbid-2", "00000002"),
    ]


def test_cache_keeps_setlists_of_different_festivals_apart():
    other = {**SEED, "id": "2371b0ab", "sets": {"set": [{"song": [{"name": "Other fest"}]}]}}

    def handler(url, params):
        return FakeResponse(200, other if url.endswith("/setlist/2371b0ab") else SEED)

    client, _ = make_handler_client(handler)
    first, _ = client.get_festival_setlist("m1", "A", "7b71b24c", False)
    second, _ = client.get_festival_setlist("m1", "A", "2371b0ab", False)
    assert [s["name"] for s in second] == ["Other fest"]
    assert first != second
