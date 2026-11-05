import logging
import math
import re
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlsplit

import requests

import errors
from config import Config, SETLISTFM_API_BASE, SETLIST_SOURCE_FESTIVAL, SETLIST_SOURCE_LATEST
from infrastructure.cache import TTLCache
from infrastructure.throttle import Throttle

log = logging.getLogger(__name__)

_SETLIST_HOSTS = {"www.setlist.fm", "setlist.fm"}
_SETLIST_PATH  = re.compile(r"/setlist/[^/]+/\d{4}/[^/]+-([0-9a-f]+)\.html")
_MAX_URL_LEN   = 500
# ponytail: 10 pages x 20 = 200 setlists per import across all festival days,
# double the lineup cap; raise it if a stage ever lists more (a warning is logged).
_MAX_LINEUP_PAGES = 10
# A festival keeps using its stage on consecutive days; 3 days each side covers
# week-long festivals without walking the venue's whole year.
_MAX_EXTRA_FESTIVAL_DAYS = 3
# A neighbouring day counts as the festival only when the stage is about as
# busy as the pasted day, so an ordinary show at that venue is left out.
_MIN_FESTIVAL_DAY_SETLISTS = 3


def parse_setlist_url(url: str) -> Optional[str]:
    """Setlist ID of a setlist.fm setlist page URL; None for any other URL.

    The URL itself is never fetched (setlist.fm's terms forbid scraping):
    only the extracted ID reaches the official API.
    """
    url = url.strip()
    if len(url) > _MAX_URL_LEN:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:  # malformed netloc, e.g. an unclosed IPv6 bracket
        return None
    if parts.scheme not in ("http", "https") or parts.netloc.lower() not in _SETLIST_HOSTS:
        return None
    match = _SETLIST_PATH.fullmatch(parts.path)
    return match.group(1) if match else None


def _cache_key(artist_key: str, include_taped: bool, source: str, festival_setlist_id: Optional[str]):
    """Single key shape for every cached setlist, so sources never collide."""
    return (artist_key, include_taped, source, festival_setlist_id)


_ATTEMPTS_ON_RATE_LIMIT = 3
_MAX_RETRY_WAIT_SECONDS = 10.0


class SetlistFMClient:
    def __init__(self, config: Config, session: requests.Session, cache: TTLCache):
        self._config   = config
        self._session  = session
        self._cache    = cache
        self._throttle = Throttle(config.setlistfm_rate_per_sec)

    def _headers(self) -> dict:
        return {"x-api-key": self._config.setlistfm_api_key, "Accept": "application/json"}

    def _get(self, url: str, params: dict, timeout: float) -> tuple[Optional[requests.Response], Optional[str]]:
        """Throttled GET. Failures every endpoint treats the same come back as
        error codes; 404 and other statuses are left to the caller. A 429 is
        retried after pausing the shared throttle, so one burst does not abort
        a whole build."""
        for attempt in range(_ATTEMPTS_ON_RATE_LIMIT):
            self._throttle.acquire()
            try:
                resp = self._session.get(url, headers=self._headers(), params=params, timeout=timeout)
            except requests.Timeout:
                return None, errors.SETLISTFM_TIMEOUT
            except requests.ConnectionError:
                return None, errors.SETLISTFM_CONNECTION_ERROR
            if resp.status_code != 429 or attempt == _ATTEMPTS_ON_RATE_LIMIT - 1:
                break
            wait = self._retry_wait(resp)
            log.info("setlist.fm 429, pausing %.1fs before retry %d", wait, attempt + 1)
            self._throttle.penalize(wait)

        if resp.status_code == 401:
            return None, errors.SETLISTFM_API_KEY_INVALID
        if resp.status_code == 403:
            return None, errors.SETLISTFM_QUOTA_EXCEEDED
        if resp.status_code == 429:
            return None, errors.SETLISTFM_RATE_LIMITED
        return resp, None

    def _retry_wait(self, resp: requests.Response) -> float:
        try:
            wait = float(resp.headers.get("Retry-After", self._config.setlistfm_retry_wait_seconds))
        except ValueError:
            wait = self._config.setlistfm_retry_wait_seconds
        return min(max(wait, 0.0), _MAX_RETRY_WAIT_SECONDS)

    @staticmethod
    def _http_error(resp: requests.Response) -> str:
        return f"{errors.SETLISTFM_HTTP_PREFIX}{resp.status_code}"

    @staticmethod
    def _artist_summary(artist: dict) -> dict:
        return {
            "id":             artist.get("mbid") or artist.get("name"),
            "mbid":           artist.get("mbid"),
            "name":           artist.get("name", ""),
            "sortName":       artist.get("sortName", ""),
            "disambiguation": artist.get("disambiguation", ""),
            "url":            artist.get("url", ""),
            "image":          None,
        }

    def search_artists(self, q: str, page: int = 1) -> tuple[list[dict], Optional[str], bool]:
        if not self._config.setlistfm_api_key:
            return [], errors.SETLISTFM_NOT_CONFIGURED, False

        resp, err = self._get(
            f"{SETLISTFM_API_BASE}/search/artists",
            {"artistName": q, "sort": "relevance", "p": page},
            timeout=6,
        )
        if err:
            return [], err, False
        if resp.status_code == 404:
            return [], None, False
        if not resp.ok:
            return [], self._http_error(resp), False

        data = resp.json()
        artists = [self._artist_summary(a) for a in data.get("artist", [])]
        total          = data.get("total", 0)
        items_per_page = data.get("itemsPerPage", 20)
        has_more       = page * items_per_page < total
        return artists, None, has_more

    def get_recent_setlist(
        self, mbid: Optional[str], artist_name: str, include_taped: bool, cache_only: bool = False
    ) -> tuple[Optional[list], Optional[str]]:
        """cache_only: answer from cache or report the quota as spent, with no
        request (a build uses it once the daily quota ran out)."""
        if not self._config.setlistfm_api_key:
            return None, errors.SETLISTFM_NOT_CONFIGURED

        cache_key = _cache_key(mbid or artist_name, include_taped, SETLIST_SOURCE_LATEST, None)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached, None
        if cache_only:
            return None, errors.SETLISTFM_QUOTA_EXCEEDED

        if mbid:
            url, base_params = f"{SETLISTFM_API_BASE}/artist/{mbid}/setlists", {}
        else:
            url, base_params = f"{SETLISTFM_API_BASE}/search/setlists", {"artistName": artist_name}

        for page in range(1, 6):
            resp, err = self._get(url, {**base_params, "p": page}, timeout=8)
            if err:
                return None, err
            if not resp.ok:
                return None, None

            setlists = resp.json().get("setlist", [])
            if not setlists:
                return None, None

            for setlist in setlists:
                songs = self._extract_songs(setlist, include_taped)
                if len(songs) >= 3:
                    self._cache.set(cache_key, songs)
                    return songs, None

        return None, None

    def get_festival_lineup(self, url: str) -> tuple[Optional[dict], Optional[str]]:
        """Every artist with a setlist at the venue and date of the pasted setlist.

        Multi-stage festivals list each stage as its own venue, so one URL
        covers one stage on one day.
        """
        if not self._config.setlistfm_api_key:
            return None, errors.SETLISTFM_NOT_CONFIGURED
        setlist_id = parse_setlist_url(url)
        if not setlist_id:
            return None, errors.FESTIVAL_URL_INVALID

        resp, err = self._get(f"{SETLISTFM_API_BASE}/setlist/{setlist_id}", {}, timeout=8)
        if err:
            return None, err
        if resp.status_code == 404:
            return None, errors.FESTIVAL_NOT_FOUND
        if not resp.ok:
            return None, self._http_error(resp)

        seed       = resp.json()
        venue      = seed.get("venue") or {}
        venue_id   = venue.get("id")
        event_date = seed.get("eventDate")
        if not venue_id or not event_date:
            return None, errors.FESTIVAL_NOT_FOUND

        setlists, err = self._festival_setlists(venue_id, event_date)
        if err:
            return None, err
        setlists = setlists or [seed]

        dates = list(dict.fromkeys(s.get("eventDate") or event_date for s in setlists))
        span  = dates[0] if len(dates) == 1 else f"{dates[0]} to {dates[-1]}"
        label = self._event_label(venue, span)
        # One entry per artist, in first-appearance order. An artist listed
        # twice (placeholder plus the real set, or two days) keeps one with songs.
        by_artist: dict[str, tuple[dict, dict]] = {}
        for setlist in setlists:
            artist = self._artist_summary(setlist.get("artist") or {})
            if not artist["name"] or not setlist.get("id"):
                continue
            kept = by_artist.get(artist["id"])
            if kept and (self._extract_songs(kept[1], True) or not self._extract_songs(setlist, True)):
                continue
            by_artist[artist["id"]] = (artist, setlist)

        artists = []
        for artist, setlist in by_artist.values():
            day = self._event_label(venue, setlist.get("eventDate") or event_date)
            artist["festival"] = {"setlist_id": setlist["id"], "label": day}
            artists.append(artist)
            self._prewarm_festival_setlist(artist["id"], setlist)
        return {"label": label, "artists": artists}, None

    def _festival_setlists(self, venue_id: str, seed_date: str) -> tuple[Optional[list], Optional[str]]:
        """Setlists at that venue on the pasted day plus the neighbouring days
        that look like the same festival, in date order."""
        seed_day, used, err = self._setlists_at(venue_id, seed_date, _MAX_LINEUP_PAGES)
        if err:
            return None, err
        try:
            day0 = datetime.strptime(seed_date, "%d-%m-%Y")
        except ValueError:
            return seed_day, None

        min_count = max(_MIN_FESTIVAL_DAY_SETLISTS, len(seed_day) // 2)
        budget = _MAX_LINEUP_PAGES - used
        before, after = [], []
        for step, days in ((-1, before), (1, after)):
            for offset in range(1, _MAX_EXTRA_FESTIVAL_DAYS + 1):
                if budget <= 0:
                    break
                date = (day0 + timedelta(days=step * offset)).strftime("%d-%m-%Y")
                day, used, err = self._setlists_at(venue_id, date, budget)
                if err:
                    return None, err
                budget -= used
                if len(day) < min_count:
                    break
                days.append(day)
        ordered = [s for day in reversed(before) for s in day] + seed_day
        return ordered + [s for day in after for s in day], None

    def _setlists_at(
        self, venue_id: str, event_date: str, max_pages: int
    ) -> tuple[Optional[list], int, Optional[str]]:
        """(setlists at that venue on that date, pages requested, error)."""
        setlists, used, pages = [], 0, 1
        while used < min(pages, max_pages):
            resp, err = self._get(
                f"{SETLISTFM_API_BASE}/search/setlists",
                {"venueId": venue_id, "date": event_date, "p": used + 1},
                timeout=8,
            )
            used += 1
            if err:
                return None, used, err
            if resp.status_code == 404:  # setlist.fm answers 404 to a search with no results
                break
            if not resp.ok:
                return None, used, self._http_error(resp)

            data     = resp.json()
            total    = data.get("total", 0)
            per_page = data.get("itemsPerPage") or 20
            setlists.extend(data.get("setlist", []))
            pages = math.ceil(total / per_page)
            if used == 1 and total > per_page * max_pages:
                log.warning("lineup truncated venue=%s date=%s total=%d", venue_id, event_date, total)
        return setlists, used, None

    @staticmethod
    def _event_label(venue: dict, event_date: str) -> str:
        city  = (venue.get("city") or {}).get("name")
        place = f"{venue.get('name', '')}, {city}" if city else venue.get("name", "")
        return f"{place} - {event_date}"

    def _prewarm_festival_setlist(self, artist_key: str, setlist: dict) -> None:
        # The import already holds each artist's full setlist; caching it now
        # saves one API call per artist when the build runs in festival mode.
        for include_taped in (False, True):
            self._cache.set(
                _cache_key(artist_key, include_taped, SETLIST_SOURCE_FESTIVAL, setlist["id"]),
                self._extract_songs(setlist, include_taped),
            )

    def get_festival_setlist(
        self, mbid: Optional[str], artist_name: str, setlist_id: str, include_taped: bool,
        cache_only: bool = False,
    ) -> tuple[Optional[list], Optional[str]]:
        """Songs of that exact setlist; (None, None) when it has none or is gone.
        cache_only works as in get_recent_setlist."""
        if not self._config.setlistfm_api_key:
            return None, errors.SETLISTFM_NOT_CONFIGURED

        cache_key = _cache_key(mbid or artist_name, include_taped, SETLIST_SOURCE_FESTIVAL, setlist_id)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached or None, None
        if cache_only:
            return None, errors.SETLISTFM_QUOTA_EXCEEDED

        resp, err = self._get(f"{SETLISTFM_API_BASE}/setlist/{setlist_id}", {}, timeout=8)
        if err:
            return None, err
        if resp.status_code == 404:
            return None, None
        if not resp.ok:
            return None, self._http_error(resp)

        songs = self._extract_songs(resp.json(), include_taped)
        self._cache.set(cache_key, songs)
        return songs or None, None

    @staticmethod
    def _extract_songs(setlist: dict, include_taped: bool) -> list[dict]:
        songs = []
        for sset in setlist.get("sets", {}).get("set", []):
            for song in sset.get("song", []):
                name = song.get("name", "").strip()
                if not name:
                    continue
                is_tape = bool(song.get("tape", False))
                if is_tape and not include_taped:
                    continue
                cover_info = song.get("cover")
                songs.append({
                    "name":                name,
                    "cover_artist":        cover_info.get("name") if cover_info else None,
                    "is_medley_candidate": " / " in name,
                    "is_tape":             is_tape,
                })
        return songs
