import os
import json
import requests
import spotipy
from spotipy.oauth2 import SpotifyOAuth, SpotifyClientCredentials
from spotipy.cache_handler import CacheHandler
from pathlib import Path
from dotenv import load_dotenv
try:
    import streamlit as st
except ImportError:  # FastAPI context: streamlit not required
    st = None

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

SCOPE = "playlist-modify-public playlist-modify-private user-read-private"

CONFIG_PATH = BASE_DIR / "config" / "mood_features.json"
with open(CONFIG_PATH, "r") as f:
    MOOD_MAP = json.load(f)

EMOTIONS = list(MOOD_MAP.keys())
EMOTION_TO_INDEX = {e: i for i, e in enumerate(EMOTIONS)}
INDEX_TO_EMOTION = {i: e for i, e in enumerate(EMOTIONS)}


class SessionCacheHandler(CacheHandler):
    """Legacy Streamlit-session token cache (used only by app.py OAuth flow)."""

    def __init__(self):
        self.key = "spotify_token_info"

    def _require_streamlit(self):
        if st is None:
            raise RuntimeError("SessionCacheHandler requires Streamlit runtime (app.py only).")
        return st.session_state

    def get_cached_token(self):
        return self._require_streamlit().get(self.key)

    def save_token_to_cache(self, token_info):
        self._require_streamlit()[self.key] = token_info


def _make_auth(cache_handler=None):
    return SpotifyOAuth(
        client_id=os.getenv("SPOTIFY_CLIENT_ID"),
        client_secret=os.getenv("SPOTIFY_CLIENT_SECRET"),
        redirect_uri=os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback"),
        scope=SCOPE,
        cache_handler=cache_handler or SessionCacheHandler(),
        open_browser=False,
    )


def get_search_query(mood_label, mode="match"):
    """Spotify search query for a mood.

    mode="match" mirrors the mood; mode="lift" aims to move the listener
    toward a better mood (falls back to the match query if none is set).
    """
    data = MOOD_MAP.get(mood_label)
    if not data:
        return ""
    if mode == "lift":
        return data.get("lift_query") or data["search_query"]
    return data["search_query"]

def get_track_queries(mood_label, mode="match"):
    """Spotify search queries used to fetch tracks for a mood.

    Genre filters return real, recognisable songs; plain mood words mostly
    match song *titles* literally ("Happy Upbeat Music"), so they are only a
    fallback when no genres are configured.
    """
    data = MOOD_MAP.get(mood_label)
    if not data:
        return []
    genres = data.get("lift_genres" if mode == "lift" else "genres") or []
    if genres:
        return [f'genre:"{g}"' for g in genres]
    query = get_search_query(mood_label, mode)
    return [query] if query else []


def get_playlist_queries(mood_label, mode="match"):
    """Playlist searches for a mood ("heartbreak songs"). Human-curated mood
    playlists match the feeling far better than genre filters do."""
    data = MOOD_MAP.get(mood_label) or {}
    return list(data.get("lift_playlists" if mode == "lift" else "playlists") or [])


def get_mood_info(mood_label):
    return MOOD_MAP.get(mood_label)

def get_all_moods():
    return list(MOOD_MAP.keys())

def get_spotify():
    """Legacy user-OAuth client (Streamlit app.py only)."""
    auth_manager = _make_auth()
    return spotipy.Spotify(auth_manager=auth_manager)


_cc_sp = None


def get_client_credentials_sp():
    """Display-only Spotify client (FastAPI): no user login, search only."""
    global _cc_sp
    if _cc_sp is None:
        auth_manager = SpotifyClientCredentials(
            client_id=os.getenv("SPOTIFY_CLIENT_ID"),
            client_secret=os.getenv("SPOTIFY_CLIENT_SECRET"),
        )
        # Fail fast: spotipy's defaults (3 retries with backoff) can stall a
        # request for a minute on a flaky connection. The API also applies its
        # own time budget, so one quick retry is enough here.
        _cc_sp = spotipy.Spotify(
            auth_manager=auth_manager,
            requests_timeout=5,
            retries=1,
            status_retries=1,
            backoff_factor=0.2,
        )
    return _cc_sp


def search_tracks_cc(query, limit=10, offset=0, market=None):
    """Search tracks via client-credentials client. Raises on failure."""
    sp = get_client_credentials_sp()
    return search_tracks(sp, query, limit=limit, offset=offset, market=market)

def get_user_info(sp):
    user = sp.current_user()
    return {
        "id": user["id"],
        "display_name": user.get("display_name", "User"),
        "images": user.get("images", []),
    }

def _track_dict(track):
    return {
        "id": track["id"],
        "name": track["name"],
        "artist": ", ".join(a["name"] for a in track["artists"]),
        "album": track["album"]["name"],
        "album_image": track["album"]["images"][0]["url"] if track["album"].get("images") else None,
        "preview_url": track.get("preview_url"),
        "uri": track["uri"],
        "external_url": track["external_urls"]["spotify"],
        "explicit": bool(track.get("explicit", False)),
    }


def search_tracks(sp, query, limit=10, offset=0, market=None):
    market = market or os.getenv("SPOTIFY_MARKET", "US")
    results = sp.search(q=query, type="track", limit=limit, offset=offset, market=market)
    return [_track_dict(t) for t in results["tracks"]["items"] if t]


MIN_PLAYLIST_SIZE = 30  # tiny playlists are usually personal mixes, not mood lists
# Mood searches also surface sleep/kids/study filler and sped-up edits; skip those.
# Edits and cover/tribute acts, matched against "title artist".
_EDITS = ("slowed", "sped up", "nightcore", "8d audio", "tribute", "karaoke", "made famous")
_FILLER_PLAYLISTS = _EDITS + ("baby", "babies", "kids", "lullab", "sleep", "christmas", "xmas",
                              "study", "lofi", "lo-fi", "white noise", "meditation")


def _is_filler(name, words=_FILLER_PLAYLISTS):
    name = (name or "").lower()
    return any(w in name for w in words)


def search_playlists_cc(query, market=None):
    """[{id, total}] for playlists matching a mood search (max 10: dev-mode cap)."""
    market = market or os.getenv("SPOTIFY_MARKET", "US")
    res = get_client_credentials_sp().search(q=query, type="playlist", limit=10, market=market)
    out = []
    for p in res["playlists"]["items"]:
        # Spotify renamed the playlist "tracks" field to "items"; accept both.
        total = ((p or {}).get("items") or (p or {}).get("tracks") or {}).get("total", 0)
        if p and total >= MIN_PLAYLIST_SIZE and not _is_filler(p.get("name")):
            out.append({"id": p["id"], "total": total})
    return out


def playlist_tracks_cc(playlist_id, offset=0, limit=50, market=None):
    """One page of a playlist's tracks. /items works for client credentials; /tracks is 403."""
    market = market or os.getenv("SPOTIFY_MARKET", "US")
    page = get_client_credentials_sp()._get(
        f"playlists/{playlist_id}/items", limit=limit, offset=offset, market=market
    )
    tracks = []
    for it in page.get("items", []):
        t = it.get("item") or it.get("track")
        if t and t.get("type", "track") == "track" and t.get("id") and not it.get("is_local") and not _is_filler(
            f'{t.get("name")} {" ".join(a["name"] for a in t.get("artists", []))}', _EDITS
        ):
            tracks.append(_track_dict(t))
    return tracks

def create_playlist(sp, user_id, name, description, track_uris):
    if sp._auth:
        token = sp._auth
    elif sp.auth_manager:
        token = sp.auth_manager.get_cached_token()["access_token"]
    else:
        raise ValueError("No auth token available")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    data = {"name": name, "description": description, "public": True}
    r = requests.post("https://api.spotify.com/v1/me/playlists", headers=headers, json=data)
    r.raise_for_status()
    playlist = r.json()
    playlist_id = playlist["id"]

    for i in range(0, len(track_uris), 100):
        batch = track_uris[i:i + 100]
        r2 = requests.post(
            f"https://api.spotify.com/v1/playlists/{playlist_id}/items",
            headers=headers, json={"uris": batch}
        )
        r2.raise_for_status()

    return {
        "id": playlist_id,
        "name": playlist["name"],
        "url": playlist["external_urls"]["spotify"],
        "snapshot_id": playlist["snapshot_id"],
    }

def get_auth_url():
    return _make_auth().get_authorize_url()
