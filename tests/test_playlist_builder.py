import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import errors
from infrastructure.spotify_client import SpotifySearchFailed
from services.playlist_builder import PlaylistBuilder


SONG = {"name": "Song", "cover_artist": None, "is_medley_candidate": False, "is_tape": False}


class FakeSetlistFM:
    """Returns one song per artist; sleeps per-artist to simulate slowness."""

    def __init__(self, delays=None, without_setlist=(), festival=None, errors_by_artist=None,
                 cached_festival=()):
        self.delays = delays or {}
        self.without_setlist = set(without_setlist)
        self.festival = festival or {}  # setlist_id -> (songs, err)
        self.errors_by_artist = errors_by_artist or {}
        self.cached_festival = set(cached_festival)  # setlist_ids answerable with no request
        self.calls = []          # lookups that may hit the network
        self.offline_calls = []  # cache_only lookups

    def get_recent_setlist(self, mbid, artist_name, include_taped, cache_only=False):
        if cache_only:
            self.offline_calls.append(("latest", artist_name))
            return None, errors.SETLISTFM_QUOTA_EXCEEDED
        self.calls.append(("latest", artist_name))
        time.sleep(self.delays.get(artist_name, 0))
        if artist_name in self.errors_by_artist:
            return None, self.errors_by_artist[artist_name]
        if artist_name in self.without_setlist:
            return None, None
        return [SONG], None

    def get_festival_setlist(self, mbid, artist_name, setlist_id, include_taped, cache_only=False):
        if cache_only:
            self.offline_calls.append(("festival", artist_name))
            if setlist_id not in self.cached_festival:
                return None, errors.SETLISTFM_QUOTA_EXCEEDED
            return self.festival.get(setlist_id, (None, None))
        self.calls.append(("festival", artist_name))
        return self.festival.get(setlist_id, (None, None))


class FakeResolver:
    def __init__(self, track_id_by_artist=None, failed_by_artist=None):
        self.track_id_by_artist = track_id_by_artist or {}
        self.failed_by_artist = failed_by_artist or {}

    def resolve_all(self, artist_name, songs, prefer_original):
        failed = self.failed_by_artist.get(artist_name, [])
        if failed:
            return [], [], failed
        tid = self.track_id_by_artist.get(artist_name, f"id_{artist_name}")
        return [tid], [], []


class FakeSpotify:
    def __init__(self, top_tracks=None, unanswered_top_tracks=()):
        self.added = None
        self.top_tracks = top_tracks or {}
        self.unanswered_top_tracks = set(unanswered_top_tracks)

    def get_top_tracks(self, artist_name, limit=10):
        if artist_name in self.unanswered_top_tracks:
            raise SpotifySearchFailed("SSLError: EOF")
        return self.top_tracks.get(artist_name, [])[:limit]

    def get_current_user_id(self):
        return "user"

    def create_playlist(self, user_id, name, description):
        return "pl1", "https://open.spotify.com/playlist/pl1"

    def add_tracks(self, playlist_id, track_ids):
        self.added = track_ids
        return 0


@pytest.fixture
def executor():
    with ThreadPoolExecutor(max_workers=4) as ex:
        yield ex


def test_deadline_marks_slow_artist_timeout(executor):
    setlistfm = FakeSetlistFM(delays={"Slow": 2.0})
    spotify = FakeSpotify()
    builder = PlaylistBuilder(setlistfm, FakeResolver(), spotify, executor,
                              build_deadline_seconds=0.3)
    result = builder.build(
        [{"name": "Fast"}, {"name": "Slow"}],
        prefer_original=True, include_taped=False, playlist_name="X",
    )
    statuses = {a["name"]: a["status"] for a in result["artists"]}
    assert statuses == {"Fast": "ok", "Slow": "timeout"}
    assert result["total_tracks"] == 1
    assert spotify.added == ["id_Fast"]


def test_duplicate_tracks_removed_across_artists(executor):
    spotify = FakeSpotify()
    resolver = FakeResolver({"A": "shared", "B": "shared", "C": "unique"})
    builder = PlaylistBuilder(FakeSetlistFM(), resolver, spotify, executor)
    result = builder.build(
        [{"name": "A"}, {"name": "B"}, {"name": "C"}],
        prefer_original=True, include_taped=False, playlist_name="X",
    )
    assert result["total_tracks"] == 2
    assert result["duplicates_removed"] == 1
    assert spotify.added == ["shared", "unique"]


def test_progress_callback_invoked(executor):
    builder = PlaylistBuilder(FakeSetlistFM(), FakeResolver(), FakeSpotify(), executor)
    calls = []
    builder.build(
        [{"name": "A"}, {"name": "B"}],
        prefer_original=True, include_taped=False, playlist_name="X",
        progress_cb=lambda done, total: calls.append((done, total)),
    )
    assert calls == [(1, 2), (2, 2)]


def test_artist_without_setlist_falls_back_to_top_tracks(executor):
    setlistfm = FakeSetlistFM(without_setlist=["Nouvelle Gaia"])
    spotify = FakeSpotify(top_tracks={"Nouvelle Gaia": [f"top{i}" for i in range(12)]})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), spotify, executor)
    result = builder.build(
        [{"name": "Nouvelle Gaia"}, {"name": "B"}],
        prefer_original=True, include_taped=False, playlist_name="X",
    )
    gaia = next(a for a in result["artists"] if a["name"] == "Nouvelle Gaia")
    assert gaia["status"] == "top_tracks"
    assert gaia["tracks"] == 10
    assert spotify.added == [f"top{i}" for i in range(10)] + ["id_B"]


def test_artist_without_setlist_and_without_top_tracks_stays_no_setlist(executor):
    setlistfm = FakeSetlistFM(without_setlist=["Ghost"])
    spotify = FakeSpotify()
    builder = PlaylistBuilder(setlistfm, FakeResolver(), spotify, executor)
    result = builder.build(
        [{"name": "Ghost"}, {"name": "B"}],
        prefer_original=True, include_taped=False, playlist_name="X",
    )
    ghost = next(a for a in result["artists"] if a["name"] == "Ghost")
    assert ghost["status"] == "no_setlist"
    assert ghost["tracks"] == 0


def test_artist_result_lists_songs_spotify_did_not_answer(executor):
    resolver = FakeResolver(failed_by_artist={"Flaky": ["Song"]})
    builder = PlaylistBuilder(FakeSetlistFM(), resolver, FakeSpotify(), executor)
    result = builder.build([{"name": "Flaky"}, {"name": "B"}], playlist_name="X")
    flaky = next(a for a in result["artists"] if a["name"] == "Flaky")
    assert flaky["spotify_failed"] == ["Song"]
    assert flaky["missing"] == []
    assert all("spotify_failed" in a for a in result["artists"])


def test_unanswered_top_tracks_is_not_reported_as_no_setlist(executor):
    setlistfm = FakeSetlistFM(without_setlist=["DJ"])
    spotify = FakeSpotify(unanswered_top_tracks=["DJ"])
    builder = PlaylistBuilder(setlistfm, FakeResolver(), spotify, executor)
    result = builder.build([{"name": "DJ"}, {"name": "B"}], playlist_name="X")
    dj = next(a for a in result["artists"] if a["name"] == "DJ")
    assert dj["status"] == "no_setlist"
    assert dj["spotify_failed"] == ["Top tracks"]


# --- setlist_source="festival" ---

def statuses(result):
    return {a["name"]: a["status"] for a in result["artists"]}


def from_festival(name, setlist_id):
    return {"name": name, "festival": {"setlist_id": setlist_id, "label": "Fest - 26-09-2026"}}


def test_festival_mode_uses_the_festival_setlist(executor):
    setlistfm = FakeSetlistFM(festival={"s1": ([SONG], None)})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), executor)
    result = builder.build([from_festival("A", "s1")], playlist_name="X", setlist_source="festival")
    assert statuses(result) == {"A": "ok"}
    assert setlistfm.calls == [("festival", "A")]


def test_festival_mode_without_festival_songs_falls_back_to_latest(executor):
    setlistfm = FakeSetlistFM(festival={"s1": (None, None)})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), executor)
    result = builder.build([from_festival("A", "s1")], playlist_name="X", setlist_source="festival")
    assert statuses(result) == {"A": errors.LATEST_FALLBACK}
    assert result["artists"][0]["tracks"] == 1
    assert setlistfm.calls == [("festival", "A"), ("latest", "A")]


def test_festival_mode_transient_error_falls_back_to_latest(executor):
    setlistfm = FakeSetlistFM(festival={"s1": (None, errors.SETLISTFM_TIMEOUT)})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), executor)
    result = builder.build([from_festival("A", "s1")], playlist_name="X", setlist_source="festival")
    assert statuses(result) == {"A": errors.LATEST_FALLBACK}


def test_festival_mode_artist_added_by_hand_falls_back_to_latest(executor):
    setlistfm = FakeSetlistFM()
    builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), executor)
    result = builder.build([{"name": "Manual"}], playlist_name="X", setlist_source="festival")
    assert statuses(result) == {"Manual": errors.LATEST_FALLBACK}
    assert setlistfm.calls == [("latest", "Manual")]


def test_festival_mode_without_any_setlist_still_uses_top_tracks(executor):
    setlistfm = FakeSetlistFM(festival={"s1": (None, None)}, without_setlist=["A"])
    spotify = FakeSpotify(top_tracks={"A": ["top1"]})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), spotify, executor)
    result = builder.build([from_festival("A", "s1")], playlist_name="X", setlist_source="festival")
    assert statuses(result) == {"A": "top_tracks"}


def test_latest_mode_ignores_festival_reference(executor):
    setlistfm = FakeSetlistFM(festival={"s1": ([SONG], None)})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), executor)
    result = builder.build([from_festival("A", "s1")], playlist_name="X")
    assert statuses(result) == {"A": "ok"}
    assert setlistfm.calls == [("latest", "A")]


# --- cupo diario de setlist.fm agotado a mitad del build ---

def test_quota_mid_build_keeps_resolved_artists_and_marks_the_rest_pending():
    setlistfm = FakeSetlistFM(errors_by_artist={"C": errors.SETLISTFM_QUOTA_EXCEEDED})
    spotify = FakeSpotify()
    # One worker runs artists in order, so D starts after C hit the quota.
    with ThreadPoolExecutor(max_workers=1) as sequential:
        builder = PlaylistBuilder(setlistfm, FakeResolver(), spotify, sequential)
        result = builder.build([{"name": n} for n in "ABCD"], playlist_name="X")
    assert statuses(result) == {
        "A": "ok", "B": "ok", "C": errors.QUOTA_PENDING, "D": errors.QUOTA_PENDING,
    }
    assert spotify.added == ["id_A", "id_B"]
    assert ("latest", "D") not in setlistfm.calls


def test_after_quota_runs_out_cached_festival_setlists_still_resolve():
    setlistfm = FakeSetlistFM(
        errors_by_artist={"Manual": errors.SETLISTFM_QUOTA_EXCEEDED},
        festival={"s1": ([SONG], None), "s2": ([SONG], None)},
        cached_festival=["s1"],
    )
    with ThreadPoolExecutor(max_workers=1) as sequential:
        builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), sequential)
        result = builder.build(
            [{"name": "Manual"}, from_festival("Cached", "s1"), from_festival("Uncached", "s2")],
            playlist_name="X", setlist_source="festival",
        )
    assert statuses(result) == {
        "Manual": errors.QUOTA_PENDING, "Cached": "ok", "Uncached": errors.QUOTA_PENDING,
    }
    assert setlistfm.offline_calls == [("festival", "Cached"), ("festival", "Uncached")]


def test_quota_before_any_track_reports_quota_error(executor):
    quota = errors.SETLISTFM_QUOTA_EXCEEDED
    setlistfm = FakeSetlistFM(errors_by_artist={"A": quota, "B": quota})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), executor)
    result = builder.build([{"name": "A"}, {"name": "B"}], playlist_name="X")
    assert result["error"] == quota
    assert {a["status"] for a in result["details"]} == {errors.QUOTA_PENDING}


def test_quota_on_festival_setlist_marks_pending(executor):
    setlistfm = FakeSetlistFM(festival={"s1": (None, errors.SETLISTFM_QUOTA_EXCEEDED)})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), executor)
    result = builder.build([from_festival("A", "s1")], playlist_name="X", setlist_source="festival")
    assert result["error"] == errors.SETLISTFM_QUOTA_EXCEEDED
    assert result["details"][0]["status"] == errors.QUOTA_PENDING
    assert setlistfm.calls == [("festival", "A")]


def test_dead_spotify_token_aborts_before_touching_setlistfm(executor):
    class DeadTokenSpotify(FakeSpotify):
        def get_current_user_id(self):
            raise RuntimeError(errors.SPOTIFY_REFRESH_TOKEN_INVALID)

    setlistfm = FakeSetlistFM()
    builder = PlaylistBuilder(setlistfm, FakeResolver(), DeadTokenSpotify(), executor)
    with pytest.raises(RuntimeError, match=errors.SPOTIFY_REFRESH_TOKEN_INVALID):
        builder.build([{"name": "A"}], playlist_name="X")
    assert setlistfm.calls == []


@pytest.mark.parametrize("code", [errors.SETLISTFM_RATE_LIMITED, errors.SETLISTFM_API_KEY_INVALID])
def test_rate_limit_and_bad_key_still_abort_the_build(executor, code):
    setlistfm = FakeSetlistFM(errors_by_artist={"A": code})
    builder = PlaylistBuilder(setlistfm, FakeResolver(), FakeSpotify(), executor)
    with pytest.raises(RuntimeError, match=code):
        builder.build([{"name": "A"}], playlist_name="X")
