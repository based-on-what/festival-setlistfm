import logging
import time
import threading
import unicodedata
import re
from typing import Optional

import requests

import errors
from config import Config, SPOTIFY_TOKEN_URL, SPOTIFY_API_BASE
from infrastructure import railway_vars
from infrastructure.cache import TTLCache
from infrastructure.throttle import Throttle

log = logging.getLogger(__name__)

def _normalize_artist(name: str) -> str:
    """Minúsculas, sin acentos ni puntuación para comparar nombres de artistas."""
    name = unicodedata.normalize("NFD", name.lower())
    name = "".join(c for c in name if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9\s]", "", name).strip()


def _pick_track_for_artist(search_artist: str, items: list[dict]) -> Optional[str]:
    """
    Devuelve el ID del primer track cuya lista de artistas contenga search_artist.
    Dos pasadas: primero coincidencia exacta normalizada, luego por contenido
    para manejar variantes como 'The Beatles' / 'Beatles'.
    """
    norm = _normalize_artist(search_artist)
    # Pasada 1 - exacta
    for item in items:
        for a in item.get("artists", []):
            if _normalize_artist(a["name"]) == norm:
                return item["id"]
    # Pasada 2 - leniente
    for item in items:
        for a in item.get("artists", []):
            ta = _normalize_artist(a["name"])
            if norm in ta or ta in norm:
                return item["id"]
    return None


def _pick_artist(search_artist: str, items: list[dict]) -> Optional[str]:
    """ID del artista cuyo nombre coincide con search_artist (exacto, luego leniente)."""
    norm = _normalize_artist(search_artist)
    for item in items:
        if _normalize_artist(item["name"]) == norm:
            return item["id"]
    for item in items:
        ta = _normalize_artist(item["name"])
        if norm in ta or ta in norm:
            return item["id"]
    return None


# Sentinel cached for "track not on Spotify" so known misses don't re-query.
_SEARCH_MISS = object()

_SEARCH_ATTEMPTS = 3
# Under heavy limiting Spotify asks for minutes; waiting that long would stall
# the whole build, so past this the search gives up and reports the failure.
_MAX_RETRY_WAIT_SECONDS = 10.0
# Pause before retrying a dropped connection or a 5xx, times the attempt
# number: retrying in the same millisecond hits the same outage.
_NETWORK_BACKOFF_SECONDS = 1.0


class SpotifySearchFailed(RuntimeError):
    """Spotify gave no usable answer (rate limit, 5xx, network) after retries.
    The song may well exist, so callers must not report it as missing."""


class _TokenCache:
    def __init__(self, config: Config, session: requests.Session):
        self._config  = config
        self._session = session
        self._token: Optional[str] = None
        self._expiry  = 0.0
        # Spotify may rotate the refresh token on any refresh, invalidating the
        # one in config; the latest one lives here.
        self._refresh_token = config.spotify_refresh_token
        self._lock    = threading.Lock()

    def get(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expiry - 60:
                return self._token
            self._token = self._refresh()
            return self._token

    def _refresh(self) -> str:
        cfg = self._config
        if not cfg.spotify_client_id or not cfg.spotify_client_secret:
            raise RuntimeError(errors.SPOTIFY_NOT_CONFIGURED)
        if not self._refresh_token:
            raise RuntimeError(errors.SPOTIFY_REFRESH_TOKEN_MISSING)

        try:
            resp = self._session.post(
                SPOTIFY_TOKEN_URL,
                data={"grant_type": "refresh_token", "refresh_token": self._refresh_token},
                auth=(cfg.spotify_client_id, cfg.spotify_client_secret),
                timeout=10,
            )
        except requests.Timeout:
            raise RuntimeError(errors.SPOTIFY_AUTH_TIMEOUT)
        except requests.ConnectionError:
            raise RuntimeError(errors.SPOTIFY_AUTH_CONNECTION_ERROR)

        if resp.status_code == 400:
            raise RuntimeError(errors.SPOTIFY_REFRESH_TOKEN_INVALID)
        if resp.status_code == 401:
            raise RuntimeError(errors.SPOTIFY_CREDENTIALS_INVALID)
        if not resp.ok:
            raise RuntimeError(f"{errors.SPOTIFY_AUTH_HTTP_PREFIX}{resp.status_code}")

        data = resp.json()
        self._expiry = time.time() + data.get("expires_in", 3600)
        log.info("spotify token refreshed, expires_in=%ds", data.get("expires_in", 3600))
        rotated = data.get("refresh_token")
        if rotated and rotated != self._refresh_token:
            self._persist_rotated(rotated)
        return data["access_token"]

    def _persist_rotated(self, rotated: str) -> None:
        # ponytail: runs under self._lock, so other threads wait out the Railway
        # call (10s timeout max); that also keeps concurrent upserts in order.
        self._refresh_token = rotated
        if not railway_vars.upsert_variable(self._session, "SPOTIPY_REFRESH_TOKEN", rotated):
            log.warning(
                "spotify rotated the refresh token and it is held in memory only: "
                "update SPOTIPY_REFRESH_TOKEN in Railway before the next restart (run tokens.py)"
            )


class SpotifyClient:
    def __init__(
        self,
        config: Config,
        session: requests.Session,
        auth_session: requests.Session,
        search_cache: TTLCache = None,
    ):
        self._session      = session
        self._token_cache  = _TokenCache(config, auth_session)
        self._search_cache = search_cache
        # Shared by every thread that calls Spotify: paces the build below the
        # rate limit, and a 429 or a dropped connection pauses all of them.
        self._throttle = Throttle(config.spotify_rate_per_sec)

    def auth_headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token_cache.get()}"}

    @staticmethod
    def _retry_after_seconds(resp) -> float:
        try:
            return max(float(resp.headers.get("Retry-After", "1")), 0.0)
        except ValueError:
            return 1.0

    @classmethod
    def _sleep_retry_after(cls, resp, cap: float = 2.0) -> None:
        time.sleep(min(cls._retry_after_seconds(resp), cap))

    def _get_with_retries(self, url: str, params: dict, what: str) -> requests.Response:
        """Paced GET. Retries 429 (after Retry-After), 5xx and network errors
        (with a growing pause). Raises SpotifySearchFailed with the last
        failure when no usable answer came back."""
        failure = ""
        for attempt in range(1, _SEARCH_ATTEMPTS + 1):
            self._throttle.acquire()
            try:
                r = self._session.get(url, headers=self.auth_headers(), params=params, timeout=6)
            except (requests.Timeout, requests.ConnectionError) as e:
                failure = f"{type(e).__name__}: {e}"
                self._throttle.penalize(_NETWORK_BACKOFF_SECONDS * attempt)
                continue
            if r.status_code == 429:
                failure = "429"
                wait = self._retry_after_seconds(r)
                if wait > _MAX_RETRY_WAIT_SECONDS:
                    break
                self._throttle.penalize(wait)
                continue
            if r.status_code >= 500:
                failure = str(r.status_code)
                self._throttle.penalize(_NETWORK_BACKOFF_SECONDS * attempt)
                continue
            if r.ok:
                return r
            failure = str(r.status_code)  # other 4xx: retrying cannot help
            break

        log.warning("spotify %s failed: %s", what, failure)
        raise SpotifySearchFailed(failure)

    def search_track(self, artist_name: Optional[str], track_name: str) -> Optional[str]:
        """Track ID, or None when Spotify answered and has no match.
        Raises SpotifySearchFailed when Spotify did not answer."""
        cache_key = (artist_name, track_name)
        if self._search_cache is not None:
            cached = self._search_cache.get(cache_key)
            if cached is not None:
                return None if cached is _SEARCH_MISS else cached

        q = f'artist:"{artist_name}" track:"{track_name}"' if artist_name else f'track:"{track_name}"'
        # Con artista pedimos 5 candidatos para poder descartar los que Spotify
        # devuelve de otros intérpretes; sin artista basta el primero.
        params = {"q": q, "type": "track", "limit": 5 if artist_name else 1}
        r = self._get_with_retries(
            f"{SPOTIFY_API_BASE}/search", params, f"search artist={artist_name!r} track={track_name!r}"
        )

        items = r.json().get("tracks", {}).get("items", [])

        if not items:
            tid = None
        elif artist_name:
            tid = _pick_track_for_artist(artist_name, items)
        else:
            tid = items[0]["id"]

        if self._search_cache is not None:
            self._search_cache.set(cache_key, _SEARCH_MISS if tid is None else tid)
        return tid

    def get_top_tracks(self, artist_name: str, limit: int = 10) -> list[str]:
        """
        IDs de los tracks mas escuchados del artista en Spotify. Fallback para
        artistas sin setlist en setlist.fm. Devuelve [] si Spotify no tiene a
        ese artista; lanza SpotifySearchFailed si Spotify no respondio.
        """
        what = f"top tracks artist={artist_name!r}"
        r = self._get_with_retries(
            f"{SPOTIFY_API_BASE}/search",
            {"q": f'artist:"{artist_name}"', "type": "artist", "limit": 5},
            what,
        )
        artist_id = _pick_artist(artist_name, r.json().get("artists", {}).get("items", []))
        if not artist_id:
            return []

        # market se omite a proposito: el token es de usuario, asi que Spotify
        # filtra por el pais de la cuenta admin.
        r = self._get_with_retries(f"{SPOTIFY_API_BASE}/artists/{artist_id}/top-tracks", {}, what)
        return [t["id"] for t in r.json().get("tracks", [])[:limit]]

    def get_current_user_id(self) -> str:
        try:
            me = self._session.get(f"{SPOTIFY_API_BASE}/me", headers=self.auth_headers(), timeout=8)
        except requests.RequestException:
            raise RuntimeError(errors.SPOTIFY_NETWORK_ERROR)
        if me.status_code == 401:
            raise RuntimeError(errors.SPOTIFY_TOKEN_EXPIRED)
        if not me.ok:
            raise RuntimeError(errors.SPOTIFY_COULD_NOT_GET_USER)
        return me.json()["id"]

    def create_playlist(self, user_id: str, name: str, description: str) -> tuple[str, str]:
        hdrs = {**self.auth_headers(), "Content-Type": "application/json"}
        try:
            pl = self._session.post(
                f"{SPOTIFY_API_BASE}/users/{user_id}/playlists",
                headers=hdrs,
                json={"name": name, "public": False, "description": description},
                timeout=10,
            )
        except requests.RequestException:
            raise RuntimeError(errors.SPOTIFY_NETWORK_ERROR)
        if not pl.ok:
            raise RuntimeError(errors.SPOTIFY_PLAYLIST_CREATION_FAILED)
        data = pl.json()
        return data["id"], data["external_urls"]["spotify"]

    def add_tracks(self, playlist_id: str, track_ids: list[str]) -> int:
        hdrs   = {**self.auth_headers(), "Content-Type": "application/json"}
        failed = 0
        for i in range(0, len(track_ids), 100):
            chunk = track_ids[i: i + 100]

            def do_post():
                return self._session.post(
                    f"{SPOTIFY_API_BASE}/playlists/{playlist_id}/tracks",
                    headers=hdrs,
                    json={"uris": [f"spotify:track:{tid}" for tid in chunk]},
                    timeout=10,
                )

            try:
                r = do_post()
                # Retry only on 429 (request definitely not applied); retrying
                # network errors could double-add the chunk.
                if r.status_code == 429:
                    self._sleep_retry_after(r)
                    r = do_post()
                if not r.ok:
                    failed += 1
            except requests.RequestException:
                failed += 1
        return failed
