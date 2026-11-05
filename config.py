from dataclasses import dataclass
import os

SPOTIFY_TOKEN_URL  = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE   = "https://api.spotify.com/v1"
SETLISTFM_API_BASE = "https://api.setlist.fm/rest/1.0"

# Where each artist's songs come from (POST /api/create-playlist "setlist_source").
SETLIST_SOURCE_LATEST   = "latest"
SETLIST_SOURCE_FESTIVAL = "festival"
SETLIST_SOURCES         = (SETLIST_SOURCE_LATEST, SETLIST_SOURCE_FESTIVAL)


@dataclass(frozen=True)
class Config:
    spotify_client_id: str
    spotify_client_secret: str
    spotify_refresh_token: str
    setlistfm_api_key: str
    max_artists: int = 100
    setlist_cache_ttl: int = 3600
    thread_pool_workers: int = 32
    # Artist tasks mostly wait on the 2 req/s setlist.fm throttle and on the
    # track pool, so more threads than this only queue; it is not max_artists.
    artist_pool_workers: int = 16
    setlistfm_rate_per_sec: float = 2.0
    # Measured on this app's Spotify credentials (300 searches each): 20 req/s
    # drew 39% 429s, 10 req/s 9%, no pacing (48 threads) 74%.
    spotify_rate_per_sec: float = 8.0
    # Pause after a setlist.fm 429 that carries no Retry-After (observed at
    # ~1.4 req/s, below the 2 req/s pacing above).
    setlistfm_retry_wait_seconds: float = 1.0
    # 100 artists x 1-5 setlist.fm pages at 2 req/s is 50-250 s.
    build_deadline_seconds: float = 300.0

    def validate(self) -> list[str]:
        """Names of required env vars that are missing/empty."""
        required = {
            "SPOTIPY_CLIENT_ID":     self.spotify_client_id,
            "SPOTIPY_CLIENT_SECRET": self.spotify_client_secret,
            "SPOTIPY_REFRESH_TOKEN": self.spotify_refresh_token,
            "SETLISTFM_API_KEY":     self.setlistfm_api_key,
        }
        return [name for name, value in required.items() if not value]

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            spotify_client_id=os.environ.get("SPOTIPY_CLIENT_ID", ""),
            spotify_client_secret=os.environ.get("SPOTIPY_CLIENT_SECRET", ""),
            spotify_refresh_token=os.environ.get("SPOTIPY_REFRESH_TOKEN", ""),
            setlistfm_api_key=os.environ.get("SETLISTFM_API_KEY", ""),
        )
