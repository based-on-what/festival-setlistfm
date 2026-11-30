import os

from dotenv import load_dotenv

_REQUIRED = ("SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET", "SPOTIPY_REDIRECT_URI")


def required_env() -> tuple[str, str, str]:
    missing = [name for name in _REQUIRED if not os.environ.get(name)]
    if missing:
        raise SystemExit(f"Missing environment variables: {', '.join(missing)} (set them or add them to .env)")
    return tuple(os.environ[name] for name in _REQUIRED)


def main() -> None:
    # Imported here: spotipy is only needed for this local helper, not by the app.
    from spotipy.oauth2 import SpotifyOAuth

    client_id, client_secret, redirect_uri = required_env()
    sp = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope="playlist-modify-public playlist-modify-private",
    )
    token_info = sp.get_access_token(as_dict=True)
    print("REFRESH TOKEN:", token_info["refresh_token"])


if __name__ == "__main__":
    load_dotenv()
    main()
