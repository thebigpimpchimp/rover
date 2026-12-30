#!/usr/bin/env python3
"""
spotseek - download the songs in a Spotify playlist from Soulseek, on your phone.

Runs inside the Rover Android app. Pick a playlist, and every track is searched on
Soulseek, filtered by your quality rules, downloaded, checked for album art,
and saved as "Artist - Title.ext" in a folder named after the playlist.

Usage:
    python spotseek.py                 # pick a playlist from a list
    python spotseek.py <playlist url>  # use a specific playlist
    python spotseek.py --dry-run       # search only, show what would be picked
"""

import asyncio
import base64
import collections
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
# Where settings and data are kept: the app's private storage (SPOTSEEK_HOME), or next to the code.
DATA_HOME = os.environ.get("SPOTSEEK_HOME", HERE)
IN_APP = bool(os.environ.get("SPOTSEEK_APP"))
CONFIG_PATH = os.path.join(DATA_HOME, "config.toml")
TOKEN_PATH = os.path.join(DATA_HOME, ".spotify_token.json")

LOSSLESS = {"flac", "wav", "alac", "aiff", "aif", "ape", "wv"}
# flexible search, for songs that failed twice. The five things that most often stop a song
# being found on Soulseek; you rank them, and the bottom ones are loosened first.
FLEX = {"artist": "Artist name", "title": "Exact title", "format": "File type", "quality": "Audio quality",
        "length": "Song length", "speed": "Download speed"}
FLEX_DEFAULT = ["artist", "length", "title", "format", "quality", "speed"]   # song length is one of the last things loosened
FLEX_OLD_DEFAULT = ["artist", "title", "format", "quality", "length", "speed"]
FLEX_DONE = {"artist": "artist", "title": "title", "format": "file type", "quality": "quality",
             "length": "length", "speed": "speed"}
ALL_FORMATS = ["flac", "mp3", "m4a", "ogg", "opus", "wav", "aiff", "aif", "alac", "ape", "wv"]


def loosen(q, keys):
    """A copy of the quality rules with the given parts relaxed."""
    q = dict(q)
    if "format" in keys:    # any common file type (AAC, OGG, Opus, WAV…), not just the ones you chose
        q["formats"] = list(q["formats"]) + [f for f in ALL_FORMATS if f not in q["formats"]]
    if "quality" in keys:   # down to 128 kbps, any sample rate or bit depth
        q["min_tier"] = "128"
        q["missing_bitrate_ok"] = True
        q.update(min_bit_depth=1, max_bit_depth=32, min_sample_rate=8000, max_sample_rate=768000)
        q["min_kbps"] = 0
    if "length" in keys:    # only a little: the length is the best sign a file really is the right song
        q["duration_tolerance"] = int(q["duration_tolerance"]) + 2
    return q


def loosen_search(s, keys):
    """Download speed: wait longer in people's queues, allow slow people, try more of them."""
    s = dict(s)
    if "speed" in keys:
        s["min_speed"] = int(s.get("flex_min_speed", 0) or 0)
        s["queue_timeout"] = max(180, int(s["queue_timeout"]) * 4)
        s["stall_timeout"] = max(120, int(s["stall_timeout"]) * 2)
        s["max_attempts_per_track"] = int(s["max_attempts_per_track"]) * 2
    return s


# lowest quality allowed -> quality band number (see tier())
MIN_TIERS = {"hires": 6, "lossless": 5, "320": 4, "256": 3, "192": 2, "128": 1}


class NeedLogin(Exception):
    """Raised (in app mode) when Spotify needs the user to log in."""


class SpotifyOffline(Exception):
    """Spotify couldn't be reached (no internet, or it didn't answer). The saved login is kept."""


class SpotifyBusy(Exception):
    """Spotify asked Rover to wait before asking again (too many requests). Rover doesn't sit waiting:
    it says so straight away, and asks nothing more until the wait is over."""


class SpotifySlow(SpotifyBusy):
    """Spotify can't be asked right now without waiting (Rover's own limit, or Spotify asked for a short pause).
    Pages use Deezer instead straight away; nothing is blocked for later."""


class Stopped(Exception):
    """Raised when the user presses Stop."""


def write_json_atomically(path, data):
    """Write to a temporary file, then swap it in: the file is never half-written, even when several
    things save at once (a half-written login file is what stopped Rover's engine answering)."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json_safely(path, default=None):
    """Read a saved file; if it was damaged, keep what can be read instead of failing every time."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return default
    try:
        return json.loads(text)
    except ValueError:
        try:
            return json.JSONDecoder().raw_decode(text.lstrip())[0]   # the first complete part
        except ValueError:
            return default


def open_url(url):
    """Opening links is done by the app itself (Spotify login opens in the browser from the app)."""
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass


# ───────────────────────────── config ─────────────────────────────

def load_config():
    if not os.path.exists(CONFIG_PATH):
        sys.exit(f"No config found. Copy config.example.toml to config.toml and fill it in:\n"
                 f"  cp config.example.toml config.toml && nano config.toml")
    with open(CONFIG_PATH, "rb") as f:
        cfg = tomllib.load(f)
    sp = cfg.setdefault("spotify", {})
    sp.setdefault("client_id", "")
    sp.setdefault("skip", False)          # you chose to use Rover without Spotify (you can log in any time)
    dz = cfg.setdefault("deezer", {})
    dz.setdefault("user", "")             # your Deezer profile (optional): its public playlists show in Playlists
    dz.setdefault("user_name", "")
    q = cfg.setdefault("quality", {})
    q.setdefault("formats", ["flac", "mp3"])
    if "best_first" not in q:
        # quality is now a ranking: best file first, min_bitrate is only the floor
        q["best_first"] = True
        q["min_bitrate"] = min(int(q.get("min_bitrate", 128)), 128)
    q.setdefault("min_bitrate", 128)
    if q.get("min_tier") not in MIN_TIERS:
        br = int(q["min_bitrate"])
        q["min_tier"] = "320" if br >= 300 else "256" if br >= 250 else "192" if br >= 180 else "128"
    q.setdefault("min_kbps", 0)   # lowest bitrate for every file, FLAC included (0 = off)
    # prefer some file types over others: try every source of the first before the next (e.g. WAV, then FLAC)
    q.setdefault("format_priority", False)
    q.setdefault("format_order", list(q.get("formats") or []))
    # second search (the automatic retry when a song wasn't found): how low it may go ("" / 0 = same as above)
    q.setdefault("second_min_tier", "")
    q.setdefault("second_min_kbps", 0)
    # "Retry download" for better quality: a target to aim for, used straight away if redo_default is on
    q.setdefault("redo_default", False)
    q.setdefault("redo_kbps", 0)
    q.setdefault("redo_rate", 0)
    q.setdefault("redo_bits", 0)
    q.setdefault("min_bit_depth", 16)
    q.setdefault("min_sample_rate", 44100)
    q.setdefault("max_bit_depth", 24)
    q.setdefault("max_sample_rate", 96000)
    q.setdefault("duration_tolerance", 3)
    if not q.get("tol3"):   # the old standard was 5 seconds; it's now 3 (a length you chose yourself is kept)
        if int(q["duration_tolerance"]) == 5:
            q["duration_tolerance"] = 3
        q["tol3"] = True
    q.setdefault("allow_missing_info", False)
    a = cfg.setdefault("album_art", {})
    a.setdefault("mode", "embed_if_missing")
    a.setdefault("min_size", 500)
    s = cfg.setdefault("search", {})
    s.setdefault("wait_seconds", 12)
    s.setdefault("max_attempts_per_track", 6)
    if "parallel_downloads" not in s:
        s["parallel_downloads"] = 3
        s["queue_timeout"] = min(int(s.get("queue_timeout", 45)), 45)  # don't sit in slow queues
    s.setdefault("queue_timeout", 45)
    s.setdefault("stall_timeout", 60)
    s.setdefault("min_speed", 0)   # KB/s; 0 = no minimum
    s.setdefault("wifi_only", False)
    if not isinstance(s.get("schedule_on"), bool):   # optional: only download between these hours
        s.pop("schedule", None)
        s["schedule_on"] = False
    s.setdefault("schedule_from", 1)
    s.setdefault("schedule_to", 7)   # never download on mobile data (the Android app reports the network)
    # flexible search: what matters most, top first. The bottom ones are loosened first.
    fo = [x for x in s.get("flex_order", []) if x in FLEX]
    if fo == FLEX_OLD_DEFAULT:   # never changed by you: the new standard order (song length loosened near the end)
        fo = list(FLEX_DEFAULT)
    for x in FLEX_DEFAULT:   # something new in the list goes where it sits by default, not loosened first
        if x not in fo:
            fo.insert(min(FLEX_DEFAULT.index(x), len(fo)), x)
    s["flex_order"] = fo
    s.setdefault("auto_flex", False)   # second automatic try uses a flexible search
    s.setdefault("flex_min_speed", 0)   # KB/s: the slowest download a flexible search will take (0 = any)
    s.setdefault("skip_words", ["remix", "live", "instrumental", "karaoke", "acapella",
                                "a cappella", "cover", "8d", "sped up", "slowed", "nightcore"])
    cfg.setdefault("download_dir", "~/storage/shared/Music/spotseek")
    cfg["download_dir"] = os.path.expanduser(cfg["download_dir"])
    pf = cfg.setdefault("playlist_folders", {})
    pf.setdefault("enabled", False)
    pf.setdefault("path", "~/storage/shared/Music/spotseek Playlists")
    pf["path"] = os.path.expanduser(pf["path"])
    # where songs go: "library" (one music folder + playlist files) or "folders"
    # (a folder per playlist; a song in several playlists is stored once and shared)
    # ("both" was removed: it needed a second copy of every song)
    if cfg.get("storage") not in ("library", "folders"):
        cfg["storage"] = "library"
    pf["enabled"] = cfg["storage"] != "library"
    return cfg


# ───────────────────────────── Spotify ─────────────────────────────

class Spotify:
    """Minimal Spotify Web API client using the PKCE flow (no client secret needed)."""

    AUTH = "https://accounts.spotify.com/authorize"
    TOKEN = "https://accounts.spotify.com/api/token"
    API = "https://api.spotify.com/v1"
    SCOPES = "playlist-read-private playlist-read-collaborative user-library-read"

    _login_server = None  # shared so a second login attempt can free the port

    def __init__(self, client_id, redirect_uri="http://127.0.0.1:8888/callback", interactive=True):
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.interactive = interactive
        self.token = None
        self.login_result = {}
        self.needs_reconnect = False   # Spotify turned the saved login down; the app keeps working, it just can't fetch new lists
        self._lock = threading.Lock()   # one token refresh at a time (Spotify replaces the refresh token each time)
        self.token = read_json_safely(TOKEN_PATH)

    @property
    def logged_in(self):
        return bool(self.token and self.token.get("refresh_token"))

    def logout(self):
        self.token = None
        if os.path.exists(TOKEN_PATH):
            os.remove(TOKEN_PATH)

    # --- auth ---
    def _save(self, tok):
        tok["expires_at"] = time.time() + tok.get("expires_in", 3600) - 60
        self.needs_reconnect = False
        if "refresh_token" not in tok and self.token:
            tok["refresh_token"] = self.token.get("refresh_token")
        self.token = tok
        write_json_atomically(TOKEN_PATH, tok)

    def _post_token(self, data):
        req = urllib.request.Request(self.TOKEN, data=urllib.parse.urlencode(data).encode(),
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def begin_login(self, return_to=None):
        """Start the login: returns the Spotify URL to open. A small server on the
        redirect port catches the reply and saves the token. If return_to is set,
        the browser is sent there afterwards (used by the app screen)."""
        verifier = secrets.token_urlsafe(64)[:96]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        url = self.AUTH + "?" + urllib.parse.urlencode({
            "client_id": self.client_id, "response_type": "code",
            "redirect_uri": self.redirect_uri, "code_challenge_method": "S256",
            "code_challenge": challenge, "scope": self.SCOPES, "state": state,
        })
        result = self.login_result = {"done": False, "error": None}
        sp = self
        parsed = urllib.parse.urlparse(self.redirect_uri)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                code, st, err = (qs.get(k, [None])[0] for k in ("code", "state", "error"))
                if not code and not err:
                    self.send_response(404)
                    self.end_headers()
                    return
                if err or st != state:
                    result["error"] = err or "login didn't match, try again"
                else:
                    try:
                        sp._save(sp._post_token({
                            "grant_type": "authorization_code", "code": code,
                            "redirect_uri": sp.redirect_uri, "client_id": sp.client_id,
                            "code_verifier": verifier,
                        }))
                    except Exception as e:
                        result["error"] = f"couldn't finish login: {e}"
                result["done"] = True
                if return_to and return_to.startswith("http"):
                    self.send_response(302)
                    self.send_header("Location", return_to)
                    self.end_headers()
                elif return_to:
                    # Android app: the login happened in the browser; send the person back to the app
                    msg = result["error"] or "You're logged in to Spotify."
                    page = (
                        "<html><head><meta name='viewport' content='width=device-width,initial-scale=1'></head>"
                        "<body style='margin:0;background:#0d0e11;color:#f2f3f5;font:17px sans-serif;"
                        "display:flex;align-items:center;justify-content:center;height:100vh;text-align:center'>"
                        f"<div style='padding:24px'><h2>{msg}</h2>"
                        f"<a href='{return_to}' style='display:inline-block;margin-top:12px;padding:14px 26px;"
                        "border-radius:14px;background:#ff8a5c;color:#1a0e08;font-weight:700;text-decoration:none'>"
                        "Back to spotseek</a></div>"
                        f"<script>setTimeout(function(){{location.href='{return_to}'}},300)</script></body></html>")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(page.encode())
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    msg = result["error"] or "Done - you can go back to Rover now."
                    self.wfile.write(f"<h2>{msg}</h2>".encode())

            def log_message(self, *a):
                pass

        if Spotify._login_server:
            try:
                Spotify._login_server.server_close()
            except Exception:
                pass
        HTTPServer.allow_reuse_address = True
        server = HTTPServer((parsed.hostname, parsed.port), Handler)
        server.timeout = 1
        Spotify._login_server = server

        def serve():
            deadline = time.time() + 600
            while not result["done"] and time.time() < deadline and Spotify._login_server is server:
                try:
                    server.handle_request()
                except Exception:
                    break
            try:
                server.server_close()
            except Exception:
                pass

        threading.Thread(target=serve, daemon=True).start()
        return url

    def login(self):
        url = self.begin_login()
        print("\nOpening Spotify login in your browser...")
        print("If it doesn't open, copy this link into your browser:\n" + url + "\n")
        open_url(url)
        while not self.login_result["done"]:
            time.sleep(0.5)
        if self.login_result["error"]:
            sys.exit(f"Spotify login failed: {self.login_result['error']}")
        print("Logged in to Spotify.")

    def _ensure_token(self):
        if not self.token:
            if not self.interactive:
                raise NeedLogin()
            return self.login()
        if time.time() < self.token.get("expires_at", 0):
            return
        try:
            with self._lock:
                # another request may have just refreshed it while this one waited
                if self.token and time.time() < self.token.get("expires_at", 0):
                    return
                self._save(self._post_token({"grant_type": "refresh_token",
                                             "refresh_token": self.token["refresh_token"],
                                             "client_id": self.client_id}))
        except urllib.error.HTTPError as e:
            if e.code not in (400, 401):
                raise SpotifyOffline(f"Spotify answered {e.code}")
            # Spotify really turned the saved login down. In the app the login is still kept
            # (your music, library and player don't need Spotify); it just can't fetch new lists.
            self.needs_reconnect = True
            if not self.interactive:
                raise NeedLogin()
            self.token = None
            self.login()
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            # no internet: never a reason to log in again
            raise SpotifyOffline(str(getattr(e, "reason", e)))

    def _busy_check(self):
        left = getattr(self, "busy_until", 0) - time.time()
        if left > 0:
            mins = int(left // 60) + 1
            raise SpotifyBusy(f"Spotify is limiting requests right now. Try again in {mins} minute{'s' if mins != 1 else ''}."
                              if left > 60 else "Spotify is limiting requests right now. Try again in a moment.")

    _PACE = threading.Lock()
    _SENT = collections.deque()

    def _pace(self):
        """At most 60 requests to Spotify in any 30 seconds (far bigger bursts are what get an app limited for hours).
        It never makes anything wait: at the limit it says so at once, and pages show Deezer's version instead.
        (It used to sleep up to 30 seconds while holding a lock, so pages loaded forever.)"""
        with Spotify._PACE:
            now = time.time()
            while Spotify._SENT and now - Spotify._SENT[0] > 30:
                Spotify._SENT.popleft()
            if len(Spotify._SENT) >= 60:
                raise SpotifySlow("Spotify is busy right now")
            Spotify._SENT.append(now)

    def get(self, url):
        if not url.startswith("http"):
            url = self.API + url
        for _ in range(5):
            self._busy_check()
            self._pace()
            self._ensure_token()
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token['access_token']}"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    try:
                        wait = int(e.headers.get("Retry-After", "5"))
                    except ValueError:
                        wait = 5
                    if wait > 8:   # a long wait: don't hang (that's what kept pages loading forever); say so instead
                        self.busy_until = time.time() + wait
                        self._busy_check()
                    if wait > 2:   # a short wait: use Deezer now rather than keep the page waiting
                        raise SpotifySlow("Spotify is busy right now")
                    time.sleep(wait + 0.5)
                elif e.code == 401:
                    self.token["expires_at"] = 0
                else:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                raise SpotifyOffline(str(getattr(e, "reason", e)))
        raise RuntimeError(f"Spotify request kept failing: {url}")

    def paged(self, url):
        while url:
            page = self.get(url)
            yield from page.get("items", [])
            url = page.get("next")

    # --- data ---
    def my_playlists(self):
        return list(self.paged("/me/playlists?limit=50"))

    def playlist(self, pid):
        return self.get(f"/playlists/{pid}?fields=id,name,owner(display_name)")

    @staticmethod
    def _img(obj, size="large"):
        """Spotify gives images largest first (usually 640, 300, 64 px)."""
        imgs = obj.get("images") or []
        if not imgs:
            return None
        if size == "medium":
            return (imgs[1] if len(imgs) > 1 else imgs[0])["url"]
        return imgs[0]["url"]

    def find_cover(self, artist, title):
        """Album cover for a song we only know by name (downloaded by an older version)."""
        q = urllib.parse.urlencode({"q": f"{title} {artist}", "type": "track", "limit": 1})
        items = (self.get(f"/search?{q}").get("tracks") or {}).get("items") or []
        return self._img(items[0].get("album") or {}) if items else None

    def artist_image(self, name, aid=None):
        if aid:
            return self._img(self.get(f"/artists/{aid}"))
        q = urllib.parse.urlencode({"q": name, "type": "artist", "limit": 5})
        items = (self.get(f"/search?{q}").get("artists") or {}).get("items") or []
        best = next((a for a in items if a and a["name"].lower() == name.lower()), items[0] if items else None)
        return self._img(best) if best else None

    def _album_card(self, a):
        return {"id": a["id"], "name": a["name"],
                "artist": ", ".join(x["name"] for x in a.get("artists", [])),
                "artist_id": (a.get("artists") or [{}])[0].get("id"),
                "year": (a.get("release_date") or "")[:4],
                "type": a.get("album_type", "album"),
                "total": a.get("total_tracks", 0), "image": self._img(a, "medium"),
                "image_large": self._img(a)}

    def _track_card(self, t):
        album = t.get("album") or {}
        return {"id": t["id"], "title": t["name"],
                "artists": [a["name"] for a in t.get("artists", [])],
                "artist_ids": [a.get("id") for a in t.get("artists", [])],
                "album": album.get("name", ""), "album_id": album.get("id") or "", "duration": t.get("duration_ms", 0) / 1000,
                "image": self._img(album, "medium"), "image_large": self._img(album),
                "explicit": bool(t.get("explicit")), "isrc": (t.get("external_ids") or {}).get("isrc") or "",
                "popularity": t.get("popularity")}

    def search(self, query):
        """Artists, albums and songs. Spotify allows at most 10 results per type."""
        q = urllib.parse.urlencode({"q": query, "type": "artist,album,track", "limit": 10})
        res = self.get(f"/search?{q}")
        artists = [{"id": a["id"], "name": a["name"], "image": self._img(a, "medium"),
                    "genres": (a.get("genres") or [])[:2], "popularity": a.get("popularity"),
                    "followers": (a.get("followers") or {}).get("total")}
                   for a in (res.get("artists") or {}).get("items", []) if a]
        albums = [self._album_card(a) for a in (res.get("albums") or {}).get("items", []) if a]
        tracks, seen = [], set()
        for t in (res.get("tracks") or {}).get("items", []):
            if not t or not t.get("id"):
                continue
            k = (norm(clean_title(t["name"])), norm((t.get("artists") or [{}])[0].get("name", "")))
            if k in seen:
                continue   # the same song on a single and an album: keep the first
            seen.add(k)
            tracks.append(self._track_card(t))
        return {"artists": artists, "albums": albums, "tracks": tracks}

    def cover_choices(self, artist, title, album=""):
        """Album covers that might belong to a song, biggest picture of each (for Change cover)."""
        out, seen = [], set()
        for q in ([f'track:"{title}" artist:"{artist}"', f"{title} {artist}"] + ([f'album:"{album}" artist:"{artist}"'] if album else [])):
            kind = "album" if q.startswith("album:") else "track"
            items = (self.get("/search?" + urllib.parse.urlencode({"q": q, "type": kind, "limit": 5})).get(kind + "s") or {}).get("items") or []
            for it in items:
                al = it if kind == "album" else (it or {}).get("album") or {}
                imgs = sorted(al.get("images") or [], key=lambda i: -(i.get("width") or 0))
                if not imgs or al.get("id") in seen:
                    continue
                seen.add(al.get("id"))
                out.append({"url": imgs[0]["url"], "w": imgs[0].get("width") or 640, "h": imgs[0].get("height") or 640,
                            "source": "Spotify", "label": al.get("name") or ""})
            if len(out) >= 3:
                break
        return out[:3]

    def cover_search(self, text):
        """Change cover › search: album covers matching whatever you typed (biggest picture of each)."""
        items = (self.get("/search?" + urllib.parse.urlencode({"q": text, "type": "album", "limit": 9})).get("albums") or {}).get("items") or []
        out = []
        for al in items:
            imgs = sorted((al or {}).get("images") or [], key=lambda i: -(i.get("width") or 0))
            if imgs:
                out.append({"url": imgs[0]["url"], "w": imgs[0].get("width") or 640, "h": imgs[0].get("height") or 640,
                            "source": "Spotify", "label": al.get("name") or ""})
        return out

    def album_cover(self, album, artist):
        """The official cover of an album (the biggest Spotify has), or ""."""
        for q in (f'album:"{album}" artist:"{artist}"', f"{album} {artist}"):
            items = (self.get("/search?" + urllib.parse.urlencode({"q": q, "type": "album", "limit": 5})).get("albums") or {}).get("items") or []
            hit = next((a for a in items if a and norm(clean_title(a.get("name") or "")) == norm(clean_title(album))), None)
            if hit:
                imgs = sorted(hit.get("images") or [], key=lambda i: -(i.get("width") or 0))
                return imgs[0]["url"] if imgs else ""
        return ""

    def album_date(self, album, artist):
        """An album's release date from Spotify search ("" if not found)."""
        for q in (f'album:"{album}" artist:"{artist}"', f"{album} {artist}"):
            items = (self.get("/search?" + urllib.parse.urlencode({"q": q, "type": "album", "limit": 5})).get("albums") or {}).get("items") or []
            hit = next((a for a in items if a and norm(clean_title(a.get("name") or "")) == norm(clean_title(album))), None)
            if hit:
                return hit.get("release_date") or ""
        return ""

    def search_playlists(self, query, offset=0):
        """Public playlists people have made, for Search. Spotify's own editorial and auto-made playlists
        (owner "spotify") are left out: Spotify doesn't let apps like Rover open those."""
        q = urllib.parse.urlencode({"q": query, "type": "playlist", "limit": 10, "offset": offset})
        out = []
        for p in ((self.get(f"/search?{q}").get("playlists") or {}).get("items") or []):
            if not p or not p.get("id") or ((p.get("owner") or {}).get("id") or "").lower() == "spotify":
                continue
            items = p.get("items") or p.get("tracks") or {}
            out.append({"id": p["id"], "name": p.get("name") or "", "owner": (p.get("owner") or {}).get("display_name") or "",
                        "image": self._img(p, "medium"), "total": items.get("total") or 0, "source": "spotify"})
        return out

    def search_albums(self, query):
        return self.search(query)["albums"]

    def artist(self, aid):
        a = self.get(f"/artists/{aid}")
        out, url = [], f"/artists/{aid}/albums?include_groups=album,single&limit=10"
        while url and len(out) < 80:
            page = self.get(url)
            out += [self._album_card(x) for x in page.get("items", []) if x]
            url = page.get("next")
        seen, albums = set(), []
        for x in out:   # Spotify lists the same album once per market/edition: keep one
            k = (x["name"].lower(), x["type"])
            if k not in seen:
                seen.add(k)
                albums.append(x)
        return {"id": a["id"], "name": a["name"], "image": self._img(a),
                "genres": (a.get("genres") or [])[:3],
                "albums": [x for x in albums if x["type"] == "album"],
                "singles": [x for x in albums if x["type"] != "album"]}

    def album(self, aid):
        return self.get(f"/albums/{aid}")

    def track(self, tid):
        t = self.get(f"/tracks/{tid}")
        album = t.get("album") or {}
        return Track(id=t["id"], title=t["name"], artists=[a["name"] for a in t.get("artists", [])],
                     album=album.get("name", ""), duration=t.get("duration_ms", 0) / 1000,
                     art_url=self._img(album), thumb=self._img(album, "medium"),
                     artist_ids=[a.get("id") for a in t.get("artists", [])],
                     album_total=album.get("total_tracks") or 0, explicit=bool(t.get("explicit")),
                     album_type=album.get("album_type") or "", album_date=album.get("release_date") or "", album_id=album.get("id") or "")

    def album_tracks(self, aid):
        a = self.album(aid)
        art, thumb = self._img(a), self._img(a, "medium")
        tracks, page = [], a.get("tracks") or {}
        while True:
            for t in page.get("items", []):
                if not t:
                    continue
                tracks.append(Track(
                    id=t.get("id") or f"{t['name']}-{t.get('duration_ms', 0)}",
                    title=t["name"], artists=[x["name"] for x in t.get("artists", [])],
                    album=a.get("name", ""), duration=t.get("duration_ms", 0) / 1000,
                    art_url=art, thumb=thumb, artist_ids=[x.get("id") for x in t.get("artists", [])],
                    album_total=a.get("total_tracks") or 0, explicit=bool(t.get("explicit")),
                    album_type=a.get("album_type") or "", album_date=a.get("release_date") or "", album_id=a.get("id") or "",
                    track_no=t.get("track_number") or 0, disc_no=t.get("disc_number") or 0,
                    album_artist=", ".join(x["name"] for x in a.get("artists", []) if x.get("name"))))
            if not page.get("next"):
                break
            page = self.get(page["next"])
        return tracks

    def liked_total(self):
        """How many Liked Songs you have (one small request)."""
        return (self.get("/me/tracks?limit=1") or {}).get("total", 0)

    def playlist_snapshot(self, pid):
        """Changes whenever the playlist changes: used by auto-download to spot new songs.
        Liked Songs isn't a real Spotify playlist, so for it this is "how many, and the newest one's date"."""
        if pid == "liked":
            r = self.get("/me/tracks?limit=1") or {}
            items = r.get("items") or []
            return f'{r.get("total", 0)}|{(items[0] or {}).get("added_at", "") if items else ""}'
        return (self.get(f"/playlists/{pid}?fields=snapshot_id") or {}).get("snapshot_id")

    def any_playlist_tracks(self, pid):
        """A playlist's songs, or your Liked Songs for "liked"."""
        return self.liked_tracks() if pid == "liked" else self.playlist_tracks(pid)

    def artist_popular(self, aid, name):
        """An artist's most popular songs. Spotify no longer gives apps an artist's top tracks
        (or play counts), so this uses Spotify search for the artist's tracks, which it orders
        by popularity, keeping only songs where they're the main artist."""
        # Spotify gives search results a few at a time (and fewer to apps now), and many are songs the
        # artist is only featured on or repeats of the same song, so keep reading pages until there are 10.
        out, seen, offset = [], set(), 0
        for _ in range(8):
            q = urllib.parse.urlencode({"q": f'artist:"{name}"', "type": "track", "limit": 10, "offset": offset})
            items = (self.get(f"/search?{q}").get("tracks") or {}).get("items") or []
            if not items:
                break
            offset += len(items)
            for t in items:
                if not t or not t.get("artists") or t["artists"][0].get("id") != aid:
                    continue
                key = norm(clean_title(t["name"]))
                if key in seen:
                    continue
                seen.add(key)
                album = t.get("album") or {}
                out.append({"id": t["id"], "title": t["name"],
                            "artists": [a["name"] for a in t.get("artists", [])],
                            "artist_ids": [a.get("id") for a in t.get("artists", [])],
                            "album": album.get("name", ""), "album_id": album.get("id") or "", "duration": t.get("duration_ms", 0) / 1000,
                            "image": self._img(album, "medium"), "image_large": self._img(album),
                            "explicit": bool(t.get("explicit")), "isrc": (t.get("external_ids") or {}).get("isrc") or ""})
            if len(out) >= 10:
                break
        return out[:10]

    def liked_tracks(self):
        """Your Liked Songs, newest first."""
        tracks = []
        for entry in self.paged("/me/tracks?limit=50"):
            t = entry.get("track") or entry.get("item")
            if not t or t.get("is_local"):
                continue
            album = t.get("album") or {}
            tr = Track(
                id=t.get("id") or f"{t['name']}-{t.get('duration_ms', 0)}",
                title=t["name"], artists=[a["name"] for a in t.get("artists", [])],
                album=album.get("name", ""), duration=t.get("duration_ms", 0) / 1000,
                art_url=self._img(album), thumb=self._img(album, "medium"),
                artist_ids=[a.get("id") for a in t.get("artists", [])], album_total=album.get("total_tracks") or 0,
                explicit=bool(t.get("explicit")), album_type=album.get("album_type") or "", album_date=album.get("release_date") or "", album_id=album.get("id") or "")
            tr.added_at = entry.get("added_at", "")
            tracks.append(tr)
        return tracks

    def playlist_tracks(self, pid):
        tracks = []
        for entry in self.paged(f"/playlists/{pid}/items?limit=100&additional_types=track"):
            t = entry.get("item") or entry.get("track")  # field was renamed in 2026
            if not t or t.get("type", "track") != "track" or t.get("is_local"):
                continue
            album = t.get("album") or {}
            tracks.append(Track(
                id=t.get("id") or f"{t['name']}-{t['duration_ms']}",
                title=t["name"],
                artists=[a["name"] for a in t.get("artists", [])],
                album=(t.get("album") or {}).get("name", ""),
                duration=t.get("duration_ms", 0) / 1000,
                album_total=album.get("total_tracks") or 0, explicit=bool(t.get("explicit")),
                album_type=album.get("album_type") or "", album_date=album.get("release_date") or "", album_id=album.get("id") or "", art_url=self._img(album),
                thumb=self._img(album, "medium"),
                artist_ids=[a.get("id") for a in t.get("artists", [])],
            ))
        return tracks


DEEZER = "https://api.deezer.com"


_DZ_LOCK = threading.Lock()
_DZ_LAST = [0.0]


# Every Deezer request in Rover goes through one shared limit: Deezer allows about 50 in 5 seconds per phone.
# What you're looking at can use up to 40 of them; background jobs (artist pictures, covers, dates) only 20,
# so they never crowd out For you, search or an artist page. Set DZ_BG.on in a background thread.
DZ_BG = threading.local()
_DZ_SENT = collections.deque()


def dz_pace():
    limit = 20 if getattr(DZ_BG, "on", False) else 40
    while True:
        with _DZ_LOCK:
            now = time.time()
            while _DZ_SENT and now - _DZ_SENT[0] > 5:
                _DZ_SENT.popleft()
            if len(_DZ_SENT) < limit:
                _DZ_SENT.append(now)
                return
            wait = 5 - (now - _DZ_SENT[0]) + 0.05
        time.sleep(max(0.05, wait))


def deezer_get(path, _again=True):
    """Deezer's public API (no account needed). Requests share one limit (see dz_pace), and if Deezer still
    says it's busy, Rover waits a moment and tries once more."""
    dz_pace()
    req = urllib.request.Request(DEEZER + path, headers={"User-Agent": "Rover"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if isinstance(data, dict) and data.get("error"):
        if _again and str((data["error"] or {}).get("code")) == "4":   # "quota exceeded": too many at once
            time.sleep(5)
            return deezer_get(path, _again=False)
        raise LookupError(str(data["error"].get("message") or "Deezer error"))
    return data


def deezer_album_info(album, artist):
    """An album's biggest cover and release date from Deezer (None if Deezer doesn't know it)."""
    dzid = deezer_find_album(album, artist)
    if not dzid:
        return None
    a = deezer_get(f"/album/{dzid}")
    return {"cover": a.get("cover_xl") or a.get("cover_big") or "", "date": a.get("release_date") or ""}


# ---- Deezer stand-ins for Spotify's artist and album pages (used while Spotify is limiting requests or can't
# be reached). They give the same shape of data as the Spotify versions, so the pages look the same.
def _dz_album_card(a, artist_name=""):
    rt = (a.get("record_type") or "album").lower()
    ar = a.get("artist") or {}
    return {"id": f"dz{a.get('id')}", "name": a.get("title") or "",
            "artist": ar.get("name") or artist_name,
            "artist_id": f"dzar{ar['id']}" if ar.get("id") else None,
            "year": (a.get("release_date") or "")[:4],
            "type": "album" if rt == "album" else ("compilation" if rt == "compile" else "single"),
            "total": a.get("nb_tracks") or 0,
            "image": a.get("cover_medium") or a.get("cover_big"), "image_large": a.get("cover_xl") or a.get("cover_big"),
            "date": a.get("release_date") or ""}


def deezer_find_artist(name, dzid=None):
    if dzid:
        return deezer_get(f"/artist/{dzid}")
    rows = deezer_get("/search/artist?" + urllib.parse.urlencode({"q": name, "limit": 10})).get("data") or []
    exact = [r for r in rows if norm(r.get("name", "")) == norm(name)]
    return (exact or rows or [None])[0]


def deezer_artist(name, dzid=None, keep_id=None):
    """An artist page from Deezer: like Spotify.artist() (albums and singles, newest first; no compilations)."""
    a = deezer_find_artist(name, dzid)
    if not a or not a.get("id"):
        raise LookupError("Deezer doesn't know this artist")
    rows = deezer_get(f"/artist/{a['id']}/albums?limit=100").get("data") or []
    cards, seen = [], set()
    for x in sorted(rows, key=lambda x: x.get("release_date") or "", reverse=True):
        c = _dz_album_card(x, a.get("name", ""))
        k = (c["name"].lower(), c["type"])
        if c["type"] == "compilation" or k in seen:
            continue
        seen.add(k)
        cards.append(c)
    return {"id": keep_id or f"dzar{a['id']}", "name": a.get("name", ""),
            "image": a.get("picture_xl") or a.get("picture_big") or a.get("picture_medium"), "genres": [],
            "albums": [c for c in cards if c["type"] == "album"], "singles": [c for c in cards if c["type"] != "album"],
            "source": "deezer", "dz_id": a["id"]}


def deezer_artist_popular(dzid):
    """An artist's top songs from Deezer, like Spotify.artist_popular()."""
    rows = deezer_get(f"/artist/{dzid}/top?limit=30").get("data") or []
    out, seen = [], set()
    for t in rows:
        ar, al = t.get("artist") or {}, t.get("album") or {}
        if str(ar.get("id")) != str(dzid):
            continue
        title = t.get("title") or ""
        key = norm(clean_title(title))
        if not title or key in seen:
            continue
        seen.add(key)
        out.append({"id": f"dz{t.get('id')}", "title": title, "artists": [ar.get("name") or ""], "artist_ids": [f"dzar{dzid}"],
                    "album": al.get("title") or "", "album_id": f"dz{al['id']}" if al.get("id") else "", "duration": t.get("duration") or 0,
                    "image": al.get("cover_medium"), "image_large": al.get("cover_xl") or al.get("cover_big"),
                    "explicit": bool(t.get("explicit_lyrics")), "isrc": t.get("isrc") or ""})
        if len(out) >= 10:
            break
    return out


def deezer_search(query):
    """Artists, albums and songs from Deezer, shaped like Spotify.search() (for using Rover without Spotify)."""
    enc = urllib.parse.urlencode({"q": query, "limit": 10})
    def get(kind):
        try:
            return deezer_get(f"/search/{kind}?{enc}").get("data") or []
        except Exception:
            return []
    artists = [{"id": f"dzar{a['id']}", "name": a.get("name") or "", "image": a.get("picture_medium") or a.get("picture_big"),
                "genres": [], "popularity": None, "followers": a.get("nb_fan")} for a in get("artist") if a.get("id")]
    albums = [_dz_album_card(a) for a in get("album") if a.get("id") and (a.get("record_type") or "album") != "compile"]
    tracks, seen = [], set()
    for t in get("track"):
        if not t.get("id"):
            continue
        ar, al = t.get("artist") or {}, t.get("album") or {}
        k = (norm(clean_title(t.get("title") or "")), norm(ar.get("name") or ""))
        if k in seen:
            continue
        seen.add(k)
        tracks.append({"id": f"dz{t['id']}", "title": t.get("title") or "", "artists": [ar.get("name") or ""],
                       "artist_ids": [f"dzar{ar['id']}"] if ar.get("id") else [], "album": al.get("title") or "",
                       "album_id": f"dz{al['id']}" if al.get("id") else "",
                       "duration": t.get("duration") or 0, "image": al.get("cover_medium"),
                       "image_large": al.get("cover_xl") or al.get("cover_big"),
                       "explicit": bool(t.get("explicit_lyrics")), "isrc": t.get("isrc") or "", "popularity": None})
    return {"artists": artists, "albums": albums, "tracks": tracks, "source": "deezer"}


def _dz_playlist_card(p):
    return {"id": f"dz:{p.get('id')}", "name": p.get("title") or "", "owner": (p.get("user") or p.get("creator") or {}).get("name", ""),
            "total": p.get("nb_tracks") or 0, "image": p.get("picture_medium") or p.get("picture_big") or p.get("picture")}


def deezer_user_find(text):
    """Your Deezer profile from a link (deezer.com/profile/123), its number, or your profile name."""
    text = (text or "").strip()
    m = re.search(r"profile/(\d+)", text) or re.fullmatch(r"(\d+)", text)
    if m:
        u = deezer_get(f"/user/{m.group(1)}")
        return {"id": str(u.get("id")), "name": u.get("name") or ""}
    rows = deezer_get("/search/user?" + urllib.parse.urlencode({"q": text, "limit": 10})).get("data") or []
    exact = [r for r in rows if norm(r.get("name", "")) == norm(text)]
    r = (exact or rows or [None])[0]
    if not r:
        raise LookupError("No Deezer profile with that name")
    return {"id": str(r.get("id")), "name": r.get("name") or ""}


def deezer_user_playlists(uid):
    """Someone's public Deezer playlists (newest first, as Deezer lists them)."""
    rows = deezer_get(f"/user/{uid}/playlists?limit=100").get("data") or []
    return [_dz_playlist_card(p) for p in rows if p.get("id") and (p.get("public", True))]


def deezer_chart_playlists():
    rows = deezer_get("/chart/0/playlists?limit=30").get("data") or []
    return [_dz_playlist_card(p) for p in rows if p.get("id")]


def deezer_find_album(name, artist):
    """A Deezer album id by name and artist (for when Spotify can't be asked)."""
    rows = deezer_get("/search/album?" + urllib.parse.urlencode({"q": f'artist:"{artist}" album:"{name}"', "limit": 10})).get("data") or []
    if not rows:
        rows = deezer_get("/search/album?" + urllib.parse.urlencode({"q": f"{artist} {name}", "limit": 10})).get("data") or []
    want = norm(clean_title(name))
    exact = [r for r in rows if norm(clean_title(r.get("title", ""))) == want and norm((r.get("artist") or {}).get("name", "")) == norm(artist)]
    best = (exact or [r for r in rows if norm(clean_title(r.get("title", ""))) == want] or [None])[0]
    return best and best.get("id")


def deezer_album(num):
    """(album card plus label and date, its Tracks) for a Deezer album id, like Spotify's album + album_tracks."""
    num = str(num).replace("dz", "", 1) if str(num).startswith("dz") else str(num)
    a = deezer_get(f"/album/{num}")
    rows, index = [], 0
    while index < 500:
        page = deezer_get(f"/album/{num}/tracks?limit=100&index={index}")
        got = page.get("data") or []
        rows += got
        index += len(got)
        if not got or not page.get("next"):
            break
    card = _dz_album_card(a)
    artist = (a.get("artist") or {}).get("name") or ""
    tracks = []
    for t in rows:
        if not t or not t.get("title"):
            continue
        tracks.append(Track(id=f"dz{t.get('id')}", title=t["title"], artists=[(t.get("artist") or {}).get("name") or artist],
                            album=a.get("title") or "", duration=t.get("duration") or 0,
                            art_url=card["image_large"], thumb=card["image"],
                            album_total=a.get("nb_tracks") or len(rows), explicit=bool(t.get("explicit_lyrics")),
                            album_type=card["type"], album_date=a.get("release_date") or "",
                            track_no=t.get("track_position") or 0, disc_no=t.get("disk_number") or 0, album_artist=artist,
                            album_id=f"dz{num}"))
    return dict(card, label=a.get("label") or "", date=a.get("release_date") or ""), tracks


def deezer_playlist_tracks(pid):
    """The songs of a public Deezer playlist (pid like "dz:1234"), as Tracks Rover can search Soulseek for."""
    num = str(pid).split(":", 1)[-1]
    out, index = [], 0
    while index < 2000:
        page = deezer_get(f"/playlist/{num}/tracks?limit=100&index={index}")
        rows = page.get("data") or []
        for t in rows:
            if not t or not t.get("title"):
                continue
            al, ar = t.get("album") or {}, t.get("artist") or {}
            out.append(Track(id=f"dz{t.get('id')}", title=t.get("title_short") or t["title"], artists=[ar.get("name") or ""],
                             album=al.get("title") or "", duration=t.get("duration") or 0,
                             art_url=al.get("cover_xl") or al.get("cover_big"), thumb=al.get("cover_medium"), album_id=f"dz{al['id']}" if al.get("id") else "",
                             explicit=bool(t.get("explicit_lyrics"))))
        index += len(rows)
        if not rows or not page.get("next"):
            break
    return out


@dataclass
class Track:
    id: str
    title: str
    artists: list
    album: str
    duration: float
    art_url: str | None
    thumb: str | None = None
    artist_ids: list = field(default_factory=list)
    tries: list = field(default_factory=list)
    prefer: list = field(default_factory=list)   # (person, folder) other songs of this album came from
    album_total: int = 0                          # songs on the album, from Spotify
    explicit: bool = False                        # Spotify marks it explicit: never take a clean/censored copy
    album_type: str = ""                          # Spotify: album, single (singles and EPs) or compilation
    album_date: str = ""                          # Spotify: the album's release date (2013, 2013-05 or 2013-05-17)
    redo: dict | None = None                      # "download again": what to avoid this time
    track_no: int = 0                             # its place on the album (album downloads)
    disc_no: int = 0
    album_artist: str = ""
    album_id: str = ""                            # the album's id (Spotify id, or "dz…" for Deezer): for "Go to album"

    @property
    def artist(self):
        return self.artists[0] if self.artists else ""

    def __str__(self):
        return f"{', '.join(self.artists)} - {self.title}"


def playlist_id_from(text):
    m = re.search(r"playlist[/:]([A-Za-z0-9]{22})", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{22}", text.strip()):
        return text.strip()
    return None


# ───────────────────────────── matching ─────────────────────────────

def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def clean_title(title):
    """Strip Spotify suffixes like ' - Remastered 2011', '(feat. X)', '- Radio Edit'."""
    t = re.sub(r"\s*[\(\[](feat|ft|with)\.?\s[^\)\]]*[\)\]]", "", title, flags=re.I)
    t = re.sub(r"\s+-\s+(\d{4}\s+)?(remaster(ed)?|mono|stereo|single|radio edit|album version|"
               r"original mix|from .*|\d{4} remaster(ed)?|remastered \d{4}).*$", "", t, flags=re.I)
    return t.strip() or title


STOP = {"the", "a", "an", "and", "of", "to", "in", "on", "my", "me", "you", "i"}


def tokens(s):
    toks = [w for w in norm(s).split() if w]
    keep = [w for w in toks if w not in STOP]
    return keep or toks


def wildcard(words):
    """'depeche mode' -> '*epeche *ode'. Soulseek treats a leading * as a wildcard,
    which gets past artist names the server blocks."""
    return " ".join("*" + w[1:] if len(w) > 3 else w for w in words.split())


def blocked(query, excluded):
    q = f" {norm(query)} "
    return any(f" {norm(p)} " in q for p in excluded if norm(p))


def search_queries(track, excluded=()):
    title = clean_title(track.title)
    artist, t, album = norm(track.artist), norm(title), norm(clean_title(track.album or ""))
    q = [f"{artist} {t}"]
    if t != norm(track.title):
        q.append(f"{artist} {norm(track.title)}")
    # artist-free and wildcard versions, for artists Soulseek blocks or very popular songs
    if album and album != t:
        q.append(f"{t} {album}")
    q.append(f"{wildcard(artist)} {t}")
    words = tokens(title)
    if len(words) >= 2:
        q.append(" ".join(words))
    q = list(dict.fromkeys(x.strip() for x in q if x.strip()))
    # skip queries the server has told us nobody will answer
    ok = [x for x in q if not blocked(x, excluded)]
    return ok or [x for x in q if "*" in x] or q


@dataclass
class Candidate:
    username: str
    filename: str
    size: int
    ext: str
    bitrate: int | None
    duration: int | None
    sample_rate: int | None
    bit_depth: int | None
    free_slot: bool
    queue: int
    speed: int
    score: float = 0.0

    def describe(self):
        if self.ext in LOSSLESS:
            q = f"{self.bit_depth or '?'}bit/{(self.sample_rate or 0) / 1000:g}kHz"
        else:
            q = f"{self.bitrate or '?'}kbps"
        return f"{self.ext.upper()} {q} from {self.username}"


def file_ext(filename, ext_field):
    e = (ext_field or "").lower().lstrip(".")
    if not e or len(e) > 5:
        e = os.path.splitext(filename.replace("\\", "/"))[1].lower().lstrip(".")
    return {"m4a": "m4a", "aac": "m4a"}.get(e, e)


def passes_quality(c, track, q):
    """Return None if the file meets the rules, or a reason string if not."""
    formats = [f.lower() for f in q["formats"]]
    if c.ext not in formats:
        return "format"
    strict = not q["allow_missing_info"]
    if c.duration and track.duration:
        if abs(c.duration - track.duration) > q["duration_tolerance"]:
            return "duration"
    elif strict and not c.duration and not q.get("missing_duration_ok"):
        return "no duration info"   # (only the file's length counts: a song we don't know the length of isn't the file's fault)
    if c.ext in LOSSLESS:
        if c.bit_depth:
            if not (q["min_bit_depth"] <= c.bit_depth <= q["max_bit_depth"]):
                return "bit depth"
        if c.sample_rate:
            if not (q["min_sample_rate"] <= c.sample_rate <= q["max_sample_rate"]):
                return "sample rate"
    else:
        br = c.bitrate
        if not br and c.duration:
            br = int(c.size * 8 / c.duration / 1000 * 1.05)  # estimate from size, 5% slack
        if not br and strict and not q.get("missing_bitrate_ok"):
            return "no bitrate info"
    if tier(c) < MIN_TIERS.get(q.get("min_tier", "128"), 1):
        return "below minimum quality"
    floor = int(q.get("min_kbps") or 0)
    if floor:
        kb = actual_kbps(c)
        if kb and kb < floor:   # files that don't say aren't turned away for it
            return "below minimum bitrate"
    # "Retry download" at a quality you picked: the file must say it reaches it
    tgt = (getattr(track, "redo", None) or {}).get("target") or {}
    if tgt.get("kbps") and (actual_kbps(c) or 0) < tgt["kbps"]:
        return "below the bitrate you asked for"
    if tgt.get("rate") and (not c.sample_rate or c.sample_rate < tgt["rate"]):
        return "below the sample rate you asked for"
    if tgt.get("bits") and (c.ext not in LOSSLESS or not c.bit_depth or c.bit_depth < tgt["bits"]):
        return "below the bit depth you asked for"
    return None


def actual_kbps(c):
    """The file's real bitrate (what it says, or size over length), FLAC included; 0 if unknown."""
    if c.bitrate:
        return c.bitrate
    if c.duration and c.size:
        return c.size * 8 / c.duration / 1000
    return 0


# Different recordings of a song: a file that is one of these, when the Spotify song isn't (or the
# other way round), is a different version and never used.
RECORDING_WORDS = ["live", "demo", "acoustic", "instrumental", "unplugged", "karaoke", "a cappella", "acapella",
                   "re recorded", "rerecorded", "taylor s version", "orchestral", "piano version"]
# The same recording mastered differently (remastered or not, mono): used if nothing better, but files that
# match the album's version come first; see version_score.


def _has(text, w):
    return re.search(rf"\b{re.escape(w)}\b", text) is not None


CLEAN_WORDS = ["clean", "censored", "edited", "radio edit", "radio version", "clean version", "bleeped", "uncensored"]
# "download again": the stricter rules for each reason you can give
VERSION_STRICT = ["remaster", "remastered", "mono", "remix", "mix", "edit", "radio edit", "extended", "sped up",
                  "slowed", "nightcore", "cover", "version", "live", "demo", "acoustic", "instrumental"]


def version_ok(c, track):
    """False when the file is a different recording than the Spotify song (live vs studio, demo, acoustic...),
    or a clean/censored copy of an explicit song."""
    base = norm(os.path.basename(c.filename.replace("\\", "/")))
    full = norm(c.filename.replace("\\", "/"))
    spot = norm(track.title + " " + (track.album or ""))
    for w in RECORDING_WORDS:
        if _has(base, w) != _has(spot, w):
            return False
    if getattr(track, "explicit", False):
        for w in CLEAN_WORDS[:-1]:
            if _has(full, w) and not _has(spot, w) and not _has(full, "un" + w) and not _has(full, "explicit"):
                return False
    redo = getattr(track, "redo", None)
    if redo:
        if redo.get("size") and c.size == redo["size"]:
            return False   # the very same file again
        r = redo.get("reason")
        if r == "censored":
            if any(_has(full, w) and not _has(spot, w) for w in CLEAN_WORDS[:-1]) and not _has(full, "explicit"):
                return False
        elif r == "version":
            if any(_has(base, w) != _has(spot, w) for w in VERSION_STRICT):
                return False
            if c.duration and track.duration and abs(c.duration - track.duration) > 2:
                return False
        elif r in ("wrong_song", "wrong_artist"):
            # the whole title in the file's own name (no near misses), the right length, and not the wrong song again
            bw = set(base.split())
            if not all(t in bw for t in tokens(clean_title(track.title))):
                return False
            if r == "wrong_artist":   # it was someone else's song: the artist has to be named on the file itself
                fw = set(full.split())
                if not any(all(t in fw for t in tokens(a)) for a in track.artists):
                    return False
            bad = redo.get("bad_dur") or 0
            if c.duration and track.duration and abs(c.duration - track.duration) > 4:
                return False
            if bad and c.duration and abs(c.duration - bad) < 1.5 and not (track.duration and abs(track.duration - bad) < 3):
                return False   # the same length as the wrong song: most likely that song again
        elif r == "broken":
            if c.duration and track.duration and abs(c.duration - track.duration) > 3:
                return False   # not the full song
            bad = redo.get("bad_dur") or 0
            if bad and c.duration and abs(c.duration - bad) < 1 and track.duration and abs(track.duration - bad) > 3:
                return False   # cut off at the same point as the broken copy
        elif r == "quality" and not redo.get("target"):   # with a target, the target decides (see passes_quality)
            if tier(c) <= redo.get("tier", -1):
                return False
    return True


def version_score(c, track):
    """Matches the album's mastering (e.g. '2011 Remaster' or not): + when it does, - when it clearly doesn't."""
    path = norm(c.filename.replace("\\", "/"))
    spot = norm(track.title + " " + (track.album or ""))
    s = 0
    if getattr(track, "explicit", False) and (_has(path, "explicit") or _has(path, "dirty")):
        s += 30   # says it's the explicit version
    for w in ("remaster", "mono"):
        want, got = _has(spot, w) or _has(spot, w + "ed"), _has(path, w) or _has(path, w + "ed")
        if want and got:
            s += 25
            years = re.findall(r"\b(19\d\d|20\d\d)\b", spot)
            if years and any(y in path for y in years):
                s += 15   # the same remaster year
        elif got and not want:
            s -= 60       # a remaster when the album you're filling isn't one
        elif want and not got:
            s -= 15
    return s


def matches_track(c, track, skip_words, loose_title=False, loose_artist=False):
    path = norm(c.filename)
    words = set(path.split())
    title_toks = tokens(clean_title(track.title))
    # the title must be in the file's own name: a folder named after the album ("How to Save a Life")
    # would otherwise make every song in it look like the title song
    base_words = set(norm(os.path.basename(c.filename.replace("\\", "/"))).split())
    hits = sum(t in base_words for t in title_toks)
    # loose: one word may differ in titles of three words or more ("Pt. 2", spelling, missing "feat")
    need = len(title_toks) - (1 if loose_title and len(title_toks) >= 3 else 0)
    if hits < need:
        return False
    artist_hit = any(all(t in words for t in tokens(a)) for a in track.artists)
    album_toks = tokens(clean_title(track.album or ""))
    album_hit = bool(album_toks) and norm(clean_title(track.album)) != norm(clean_title(track.title)) \
        and all(t in words for t in album_toks)
    if not (artist_hit or album_hit):
        # loose artist: files from compilations or with the artist spelled differently. Only when the whole
        # title is there and the length is within 3 seconds, so it is still very likely the same song.
        if not (loose_artist and hits == len(title_toks) and c.duration and track.duration
                and abs(c.duration - track.duration) <= 3):
            return False
    if not version_ok(c, track):
        return False
    # don't grab a remix/live version unless the Spotify title is one
    basename = norm(os.path.basename(c.filename.replace("\\", "/")))
    spot = norm(track.title)
    for w in skip_words:
        nw = norm(w)
        if re.search(rf"\b{re.escape(nw)}\b", basename) and not re.search(rf"\b{re.escape(nw)}\b", spot):
            return False
    return True


def effective_bitrate(c):
    if c.ext in LOSSLESS:
        return (c.bit_depth or 16) * (c.sample_rate or 44100) * 2 / 1000  # CD = 1411
    if c.bitrate:
        return c.bitrate
    if c.duration:
        return c.size * 8 / c.duration / 1000
    return 0


def tier(c):
    """Quality band, highest first. Files in the same band count as equal quality."""
    if c.ext in LOSSLESS:
        hires = (c.bit_depth or 16) > 16 or (c.sample_rate or 44100) > 48000
        return 6 if hires else 5
    br = effective_bitrate(c)
    for limit, t in ((300, 4), (250, 3), (180, 2), (120, 1)):
        if br >= limit:
            return t
    return 0


TIER_NAMES = {6: "hi-res", 5: "lossless", 4: "320 kbps", 3: "256 kbps", 2: "192 kbps", 1: "128 kbps", 0: "low"}


def score(c, track, q):
    s = tier(c) * 1000 if q.get("best_first", True) else 0   # quality always wins
    formats = [f.lower() for f in q["formats"]]
    if not q.get("best_first", True):
        s += (len(formats) - formats.index(c.ext)) * 1000
    if c.free_slot:
        s += 60
    s -= min(c.queue, 50)
    s += min(c.speed / 100_000, 30)                             # up to +30 for fast peers
    if c.duration and track.duration:
        s -= abs(c.duration - track.duration) * 2
    if norm(clean_title(track.title)) in norm(os.path.basename(c.filename.replace("\\", "/"))):
        s += 15
    s += version_score(c, track)
    # songs of the same album: the same person's same folder keeps the whole album one version
    folder = os.path.dirname(c.filename.replace("\\", "/"))
    if (c.username, folder) in getattr(track, "prefer", ()):
        s += 300
    elif any(u == c.username for u, _ in getattr(track, "prefer", ())):
        s += 40
    return s


def try_order(pool, per_tier=2, best_first=True, format_order=None):
    """Best quality first, but only a couple of tries per quality band before
    falling back, so one slow band can't use up every attempt. Within a band,
    people with a free upload slot (who start right away) go first, and a band
    where everyone has a queue only gets one try.
    With format_order (e.g. ["wav", "flac"]), every source of the first format is tried
    before any of the next; formats not in the list come last."""
    if format_order:
        rank = {f: n for n, f in enumerate(format_order)}
        out = []
        for n in sorted({rank.get(c.ext, len(rank)) for c in pool}):
            out += try_order([c for c in pool if rank.get(c.ext, len(rank)) == n], per_tier, best_first)
        return out
    if not best_first:
        # "minimum quality" mode: anything that meets it is fine, so fastest first
        out, users = [], set()
        for c in sorted(pool, key=lambda c: (c.free_slot, c.score), reverse=True):
            if c.username not in users:
                users.add(c.username)
                out.append(c)
        return out
    pool = sorted(pool, key=lambda c: (tier(c), c.free_slot, c.score), reverse=True)
    first, rest, used, users = [], [], {}, set()
    free_in_tier = {}
    for c in pool:
        free_in_tier[tier(c)] = free_in_tier.get(tier(c), False) or c.free_slot
    for c in pool:
        if c.username in users:
            continue
        users.add(c.username)
        t = tier(c)
        limit = per_tier if free_in_tier[t] else 1
        if used.get(t, 0) < limit:
            used[t] = used.get(t, 0) + 1
            first.append(c)
        else:
            rest.append(c)
    return first + rest


def candidates_from_results(results):
    from aioslsk.protocol.primitives import AttributeKey
    out = []
    for r in results:
        for item in r.shared_items:  # locked_results can't be downloaded
            attrs = item.get_attribute_map()
            out.append(Candidate(
                username=r.username, filename=item.filename, size=item.filesize,
                ext=file_ext(item.filename, item.extension),
                bitrate=attrs.get(AttributeKey.BITRATE),
                duration=attrs.get(AttributeKey.DURATION),
                sample_rate=attrs.get(AttributeKey.SAMPLE_RATE),
                bit_depth=attrs.get(AttributeKey.BIT_DEPTH),
                free_slot=r.has_free_slots, queue=r.queue_size, speed=r.avg_speed,
            ))
    return out


# ───────────────────────────── album art ─────────────────────────────

def art_info(path):
    """Return (has_art, largest_side_px or 0)."""
    import mutagen
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import ID3NoHeaderError
    from mutagen.mp4 import MP4

    def size_of(data):
        try:
            from io import BytesIO
            from struct import unpack
            b = data
            if b[:8] == b"\x89PNG\r\n\x1a\n":
                w, h = unpack(">II", b[16:24])
                return max(w, h)
            if b[:2] == b"\xff\xd8":
                bio = BytesIO(b)
                bio.read(2)
                while True:
                    marker = bio.read(2)
                    if len(marker) < 2:
                        return 0
                    if marker[1] in (0xC0, 0xC1, 0xC2):
                        bio.read(3)
                        h, w = unpack(">HH", bio.read(4))
                        return max(w, h)
                    seglen = unpack(">H", bio.read(2))[0]
                    bio.read(seglen - 2)
        except Exception:
            pass
        return 0

    try:
        f = mutagen.File(path)
    except ID3NoHeaderError:
        return False, 0
    if f is None:
        return False, 0
    pics = []
    if isinstance(f, FLAC):
        pics = [p.data for p in f.pictures]
    elif isinstance(f, MP4):
        pics = [bytes(c) for c in (f.tags or {}).get("covr", [])]
    elif f.tags is not None and hasattr(f.tags, "getall"):  # ID3 (mp3, aiff, wav)
        pics = [fr.data for fr in f.tags.getall("APIC")]
    elif f.tags is not None:  # Vorbis comments (ogg/opus)
        for b64 in f.tags.get("metadata_block_picture", []):
            try:
                pics.append(Picture(base64.b64decode(b64)).data)
            except Exception:
                pass
    if not pics:
        return False, 0
    return True, max(size_of(p) for p in pics)


def embed_art(path, image):
    import mutagen
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, ID3
    from mutagen.mp4 import MP4, MP4Cover

    mime = "image/png" if image[:4] == b"\x89PNG" else "image/jpeg"
    f = mutagen.File(path)
    if isinstance(f, FLAC):
        p = Picture()
        p.type, p.mime, p.data = 3, mime, image
        f.clear_pictures()
        f.add_picture(p)
        f.save()
    elif isinstance(f, MP4):
        fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
        f.tags = f.tags or {}
        f.tags["covr"] = [MP4Cover(image, imageformat=fmt)]
        f.save()
    elif path.lower().endswith((".ogg", ".opus")):
        p = Picture()
        p.type, p.mime, p.data = 3, mime, image
        f.tags["metadata_block_picture"] = [base64.b64encode(p.write()).decode()]
        f.save()
    else:  # mp3 and other ID3 formats
        try:
            tags = ID3(path)
        except Exception:
            tags = ID3()
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=image))
        tags.save(path)


def write_album_tags(path, track):
    """Album downloads: write the album's name, artist, year and the song's place on it into the file, so every
    music player files it under the album you downloaded (the uploader's tags often name a different release)."""
    import mutagen
    f = mutagen.File(path, easy=True)
    if f is None:
        return False
    if f.tags is None:
        try:
            f.add_tags()
        except Exception:
            pass
    vals = {"album": track.album, "albumartist": track.album_artist or track.artist,
            "date": (track.album_date or "")[:10]}
    if track.track_no:
        vals["tracknumber"] = f"{track.track_no}/{track.album_total}" if track.album_total else str(track.track_no)
    if track.disc_no:
        vals["discnumber"] = str(track.disc_no)
    changed = False
    for k, v in vals.items():
        if not v:
            continue
        try:
            if (f.get(k) or [""])[0] != v:
                f[k] = [v]; changed = True
        except Exception:
            pass   # a tag this file type can't hold
    if changed:
        f.save()
    return changed


def fetch(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.read()


# ───────────────────────────── downloading ─────────────────────────────

def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|]+', " ", s)
    return re.sub(r"\s+", " ", s).strip(" .")[:150] or "untitled"


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry_run = "--dry-run" in sys.argv
    cfg = load_config()
    sp = Spotify(cfg["spotify"]["client_id"], cfg["spotify"].get("redirect_uri", "http://127.0.0.1:8888/callback"))

    pid = playlist_id_from(args[0]) if args else None
    if pid:
        name = sp.playlist(pid)["name"]
    else:
        lists = sp.my_playlists()
        if not lists:
            sys.exit("No playlists found on your Spotify account.")
        print("\nYour playlists:\n")
        for i, p in enumerate(lists, 1):
            total = (p.get("items") or p.get("tracks") or {}).get("total", "?")
            print(f"  {i:>3}. {p['name']}  ({total} tracks)")
        while True:
            choice = input("\nType a number (or paste a playlist link): ").strip()
            pid = playlist_id_from(choice)
            if pid:
                name = sp.playlist(pid)["name"]
                break
            if choice.isdigit() and 1 <= int(choice) <= len(lists):
                p = lists[int(choice) - 1]
                pid, name = p["id"], p["name"]
                break
            print("That's not one of the numbers above.")

    import engine
    eng = engine.Engine(load_config, lambda: sp)
    seen = {}

    def show(snap):
        for j in snap["jobs"]:
            for i, t in enumerate(j["tracks"]):
                key = (t["state"], t["detail"][:20])
                if seen.get(i) == key or t["state"] == "pending":
                    continue
                seen[i] = key
                mark = {"done": "✓", "failed": "✗", "skipped": "·"}.get(t["state"], "…")
                print(f"{mark} {t['artists']} - {t['title']}: {t['detail']}")

    eng.on_change = show
    print(f"\nStarting '{name}'... (press CTRL+C to stop; it resumes next time)")
    eng.add_playlist(pid, name, None, dry_run)
    time.sleep(2)
    while eng.busy():
        time.sleep(2)
    j = eng.snapshot()["jobs"][-1]
    print(f"\nFinished: {j['ok']} downloaded, {j['skipped']} already in your library, {j['failed']} not found.")
    print(f"Songs are in {cfg['download_dir']}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped. Run it again to pick up where you left off.")
