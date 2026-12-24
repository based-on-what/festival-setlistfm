import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Callable, Optional

import errors
from config import SETLIST_SOURCE_FESTIVAL, SETLIST_SOURCE_LATEST
from infrastructure.setlistfm_client import SetlistFMClient
from infrastructure.spotify_client import SpotifyClient, SpotifySearchFailed
from services.track_resolver import TrackResolver

log = logging.getLogger(__name__)

# Canciones a usar cuando el artista no tiene setlist reciente en setlist.fm.
_TOP_TRACKS_FALLBACK = 10
# Shown in spotify_failed when the top-tracks fallback got no answer.
_TOP_TRACKS_LABEL = "Top tracks"

_DESCRIPTION = "Created by Festival SetlistFM Creator - https://festival-setlistfm.up.railway.app/"

# Errors that would fail every later request of the build too, with nothing
# useful to salvage. The daily quota is handled separately: what already
# resolved is kept.
_ABORTING_SETLISTFM_ERRORS = (errors.SETLISTFM_API_KEY_INVALID, errors.SETLISTFM_RATE_LIMITED)


class PlaylistBuilder:
    def __init__(
        self,
        setlistfm: SetlistFMClient,
        resolver: TrackResolver,
        spotify: SpotifyClient,
        executor: ThreadPoolExecutor,
        build_deadline_seconds: float = 90.0,
    ):
        self._setlistfm = setlistfm
        self._resolver  = resolver
        self._spotify   = spotify
        self._executor  = executor
        self._deadline_seconds = build_deadline_seconds

    def build(
        self,
        artists: list[dict],
        prefer_original: bool = True,
        include_taped: bool = False,
        playlist_name: str = "",
        request_id: str = "",
        progress_cb: Optional[Callable[[int, int], None]] = None,
        per_artist_versions: Optional[list[bool]] = None,
        setlist_source: str = SETLIST_SOURCE_LATEST,
    ) -> dict:
        # Checked first: a revoked refresh token would otherwise surface once
        # per song, after setlist.fm requests were already spent on the build.
        user_id = self._spotify.get_current_user_id()
        all_track_ids, artist_results = self._collect_tracks(
            artists, prefer_original, include_taped, request_id, progress_cb, per_artist_versions,
            setlist_source,
        )

        if not all_track_ids:
            quota_ran_out = any(a["status"] == errors.QUOTA_PENDING for a in artist_results)
            code = errors.SETLISTFM_QUOTA_EXCEEDED if quota_ran_out else errors.NO_TRACKS_FOUND
            return {"error": code, "details": artist_results}

        # Dedupe across artists (shared covers / festival anthems), keeping
        # first-occurrence order.
        deduped = list(dict.fromkeys(all_track_ids))
        duplicates_removed = len(all_track_ids) - len(deduped)

        playlist_id, playlist_url = self._spotify.create_playlist(user_id, playlist_name, _DESCRIPTION)
        failed_chunks = self._spotify.add_tracks(playlist_id, deduped)

        log.info(
            "rid=%s playlist created id=%s tracks=%d dupes_removed=%d failed_chunks=%d",
            request_id, playlist_id, len(deduped), duplicates_removed, failed_chunks,
        )

        return {
            "playlist_url":       playlist_url,
            "playlist_id":        playlist_id,
            "total_tracks":       len(deduped),
            "duplicates_removed": duplicates_removed,
            "failed_chunks":      failed_chunks,
            "artists":            artist_results,
        }

    def _collect_tracks(
        self, artists: list[dict], prefer_original: bool, include_taped: bool,
        request_id: str = "",
        progress_cb: Optional[Callable[[int, int], None]] = None,
        per_artist_versions: Optional[list[bool]] = None,
        setlist_source: str = SETLIST_SOURCE_LATEST,
    ) -> tuple[list[str], list[dict]]:

        # Si no se envía la lista de preferencias por artista, usamos la global para todos
        if per_artist_versions is None:
            per_artist_versions = [prefer_original] * len(artists)

        # Shared by every artist task: once one sees the daily quota run out,
        # the rest skip setlist.fm instead of each burning a request on a 403.
        quota_hit = threading.Event()
        futures = [
            self._executor.submit(
                self._process_artist, a, is_orig, include_taped, request_id, setlist_source, quota_hit
            )
            for a, is_orig in zip(artists, per_artist_versions)
        ]

        # Shared deadline
        deadline = time.monotonic() + self._deadline_seconds
        all_track_ids, artist_results = [], []
        for i, (future, artist) in enumerate(zip(futures, artists)):
            remaining = deadline - time.monotonic()
            try:
                track_ids, result = future.result(timeout=max(0.0, remaining))
            except FutureTimeoutError:
                future.cancel()
                name = artist.get("name", "")
                log.warning("rid=%s artist=%s missed build deadline", request_id, name)
                track_ids = []
                result = _artist_result(name, "timeout")
            artist_results.append(result)
            if track_ids:
                all_track_ids.extend(track_ids)
            if progress_cb:
                progress_cb(i + 1, len(artists))
        return all_track_ids, artist_results

    def _process_artist(
        self, artist: dict, prefer_original: bool, include_taped: bool,
        request_id: str, setlist_source: str, quota_hit: threading.Event,
    ) -> tuple[list[str], dict]:
        name = artist.get("name", "")
        # Once the quota is spent, still answer from cache: festival imports
        # prewarm it, so most of a festival lineup needs no request at all.
        songs, err, status = self._fetch_songs(
            artist, include_taped, setlist_source, request_id, cache_only=quota_hit.is_set()
        )

        if err == errors.SETLISTFM_QUOTA_EXCEEDED:
            if not quota_hit.is_set():
                log.warning("rid=%s setlist.fm quota ran out at artist=%s", request_id, name)
            quota_hit.set()
            return [], self._quota_pending(name)
        if err in _ABORTING_SETLISTFM_ERRORS:
            raise RuntimeError(err)

        if not songs:
            # Sin setlist reciente: caemos a los top tracks del artista en Spotify.
            try:
                top = self._spotify.get_top_tracks(name, limit=_TOP_TRACKS_FALLBACK)
            except SpotifySearchFailed:
                return [], _artist_result(name, "no_setlist", spotify_failed=[_TOP_TRACKS_LABEL])
            log.info(
                "rid=%s no setlist for artist=%s err=%s top_tracks=%d",
                request_id, name, err, len(top),
            )
            if top:
                return top, _artist_result(name, "top_tracks", tracks=len(top))
            return [], _artist_result(name, "no_setlist")

        track_ids, missing, failed = self._resolver.resolve_all(name, songs, prefer_original)
        log.info(
            "rid=%s artist=%s songs=%d resolved=%d missing=%d spotify_failed=%d",
            request_id, name, len(songs), len(track_ids), len(missing), len(failed),
        )
        return track_ids, _artist_result(
            name, status if track_ids else "no_tracks",
            tracks=len(track_ids), missing=missing, spotify_failed=failed,
        )

    def _fetch_songs(
        self, artist: dict, include_taped: bool, setlist_source: str, request_id: str,
        cache_only: bool,
    ) -> tuple[Optional[list], Optional[str], str]:
        """(songs, error, status to report if they resolve).

        Festival mode falls back to the latest setlist when the artist has no
        festival reference or that festival setlist has no songs yet.
        """
        name, mbid = artist.get("name", ""), artist.get("mbid")
        if setlist_source != SETLIST_SOURCE_FESTIVAL:
            songs, err = self._setlistfm.get_recent_setlist(mbid, name, include_taped, cache_only)
            return songs, err, "ok"

        setlist_id = (artist.get("festival") or {}).get("setlist_id")
        if setlist_id:
            songs, err = self._setlistfm.get_festival_setlist(
                mbid, name, setlist_id, include_taped, cache_only
            )
            if songs or err == errors.SETLISTFM_QUOTA_EXCEEDED or err in _ABORTING_SETLISTFM_ERRORS:
                return songs, err, "ok"
            if err:
                log.info("rid=%s festival setlist failed artist=%s err=%s, using latest",
                         request_id, name, err)

        songs, err = self._setlistfm.get_recent_setlist(mbid, name, include_taped, cache_only)
        return songs, err, errors.LATEST_FALLBACK

    @staticmethod
    def _quota_pending(name: str) -> dict:
        return _artist_result(name, errors.QUOTA_PENDING)


def _artist_result(
    name: str, status: str, tracks: int = 0,
    missing: Optional[list[str]] = None, spotify_failed: Optional[list[str]] = None,
) -> dict:
    """One shape for every per-artist summary entry. spotify_failed lists songs
    Spotify did not answer for: they may exist, unlike missing."""
    return {
        "name":           name,
        "status":         status,
        "tracks":         tracks,
        "missing":        missing or [],
        "spotify_failed": spotify_failed or [],
    }
