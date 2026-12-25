#!/usr/bin/env python3
"""
spotseek app - the phone-friendly screen for spotseek.

Runs inside the Rover Android app: a small server that only the phone itself
can reach (127.0.0.1), which the app's screen talks to.
"""

import hashlib
import json
import mimetypes
import re
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import engine as eng
import spotseek as ss

HOST, PORT = "127.0.0.1", int(os.environ.get("SPOTSEEK_PORT", "8765"))   # the Android app uses its own port
APP_URL = f"http://{HOST}:{PORT}/"
WEB = os.path.join(ss.HERE, "web")
PLACEHOLDERS = {"PASTE_YOUR_CLIENT_ID_HERE", "PICK_A_USERNAME", "PICK_A_PASSWORD", ""}

SP = {"obj": None, "client_id": None}
PLAYLIST_CACHE = {"at": 0, "data": None}
SPOTIFY_IMG = {}   # a few Spotify covers, for reading their colour
PLAYLIST_CACHE_FILE = os.path.join(ss.DATA_HOME, "playlists_cache.json")   # so the list shows offline too
LIKED_CACHE = {"at": 0, "data": None}


# ───────────────────────────── config ─────────────────────────────

def ensure_config():
    if not os.path.exists(ss.CONFIG_PATH):
        shutil.copy(os.path.join(ss.HERE, "config.example.toml"), ss.CONFIG_PATH)


def cfg():
    ensure_config()
    return ss.load_config()


def toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{s}"'


def save_config(c):
    lines = ["# spotseek settings (saved from the app)", ""]
    for k, v in c.items():
        if not isinstance(v, dict):
            lines.append(f"{k} = {toml_value(v)}")
    for k, v in c.items():
        if isinstance(v, dict):
            lines += ["", f"[{k}]"] + [f"{kk} = {toml_value(vv)}" for kk, vv in v.items()]
    tmp = f"{ss.CONFIG_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"   # never shared by two saves
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, ss.CONFIG_PATH)


def is_configured(c):
    return (c["spotify"].get("client_id", "") not in PLACEHOLDERS
            and c["soulseek"].get("username", "") not in PLACEHOLDERS
            and c["soulseek"].get("password", "") not in PLACEHOLDERS)


def spotify(c=None):
    c = c or cfg()
    cid = c["spotify"]["client_id"]
    if SP["obj"] is None or SP["client_id"] != cid:
        SP["obj"] = ss.Spotify(cid, c["spotify"].get("redirect_uri", "http://127.0.0.1:8888/callback"),
                               interactive=False)
        SP["client_id"] = cid
    return SP["obj"]


# ───────────────────────────── download engine ─────────────────────────────

ENGINE = None


def engine():
    global ENGINE
    if ENGINE is None:
        ENGINE = eng.Engine(cfg, spotify)
    return ENGINE


# ───────────────────────────── settings API ─────────────────────────────

def settings_out(c):
    return {
        "download_dir": c["download_dir"],
        "client_id": "" if c["spotify"]["client_id"] in PLACEHOLDERS else c["spotify"]["client_id"],
        "username": "" if c["soulseek"]["username"] in PLACEHOLDERS else c["soulseek"]["username"],
        "password": "" if c["soulseek"]["password"] in PLACEHOLDERS else c["soulseek"]["password"],
        "share_downloads": bool(c["soulseek"].get("share_downloads", False)),
        "share_wifi_only": bool(c["soulseek"].get("share_wifi_only", False)),
        "share_dirs": [str(d) for d in c["soulseek"].get("share_dirs", [])],
        "playlist_folders": c["playlist_folders"],
        "storage": c["storage"],
        "quality": c["quality"],
        "album_art": c["album_art"],
        "search": {**{k: c["search"][k] for k in ("wait_seconds", "max_attempts_per_track", "parallel_downloads", "min_speed", "flex_order", "flex_min_speed", "auto_flex")},
                   "wifi_only": bool(c["search"].get("wifi_only")),
                   "schedule": {"on": bool(c["search"].get("schedule_on")), "from": c["search"].get("schedule_from", 1),
                                "to": c["search"].get("schedule_to", 7)}},
    }


def settings_in(data):
    c = cfg()
    if "download_dir" in data and data["download_dir"].strip():
        c["download_dir"] = data["download_dir"].strip()
    for key, section, field in (("client_id", "spotify", "client_id"),
                                ("username", "soulseek", "username"),
                                ("password", "soulseek", "password")):
        if key in data:
            c[section][field] = str(data[key]).strip()
    if "share_downloads" in data:
        c["soulseek"]["share_downloads"] = bool(data["share_downloads"])
    if "share_wifi_only" in data:
        c["soulseek"]["share_wifi_only"] = bool(data["share_wifi_only"])
    if isinstance(data.get("share_dirs"), list):
        c["soulseek"]["share_dirs"] = list(dict.fromkeys(str(d).strip() for d in data["share_dirs"] if str(d).strip()))
    if "wifi_only" in (data.get("search") or {}):
        c["search"]["wifi_only"] = bool(data["search"]["wifi_only"])
    sc = (data.get("search") or {}).get("schedule")
    if isinstance(sc, dict):
        c["search"]["schedule_on"] = bool(sc.get("on"))
        c["search"]["schedule_from"] = int(sc.get("from", 1)) % 24
        c["search"]["schedule_to"] = int(sc.get("to", 7)) % 24
    pf = data.get("playlist_folders") or {}
    if data.get("storage") in ("library", "folders"):
        c["storage"] = data["storage"]
        pf["enabled"] = data["storage"] != "library"
    if "enabled" in pf:
        c["playlist_folders"]["enabled"] = bool(pf["enabled"])
    if pf.get("path", "").strip():
        c["playlist_folders"]["path"] = pf["path"].strip()
    ints = {"min_bitrate", "min_bit_depth", "max_bit_depth", "min_sample_rate",
            "max_sample_rate", "duration_tolerance", "min_size", "wait_seconds",
            "max_attempts_per_track", "parallel_downloads", "min_speed", "flex_min_speed", "min_kbps",
            "second_min_kbps", "redo_kbps", "redo_rate", "redo_bits"}
    for section in ("quality", "album_art", "search"):
        for k, v in (data.get(section) or {}).items():
            if k not in c[section] or k.startswith("schedule"):
                continue
            if k in ints:
                v = int(v)
            elif k == "formats":
                v = [str(x).lower() for x in v] or ["flac", "mp3"]
            elif k == "format_order":
                v = list(dict.fromkeys(str(x).lower() for x in v)) if isinstance(v, list) else []
            elif k in ("allow_missing_info", "best_first", "wifi_only", "auto_flex", "redo_default", "format_priority"):
                v = bool(v)
            elif k == "flex_order":
                v = [x for x in v if x in ss.FLEX] if isinstance(v, list) else []
                for x in ss.FLEX_DEFAULT:
                    if x not in v:
                        v.insert(min(ss.FLEX_DEFAULT.index(x), len(v)), x)
            elif k == "min_tier" and v not in ss.MIN_TIERS:
                continue
            elif k == "second_min_tier" and v not in ss.MIN_TIERS and v != "":
                continue
            elif k == "mode" and v not in ("require", "embed_if_missing", "off"):
                continue
            c[section][k] = v
    save_config(c)
    PLAYLIST_CACHE["data"] = None
    if ENGINE:
        ENGINE.reload_config()
    return c


# ───────────────────────────── app icon ─────────────────────────────

ICONS = os.path.join(WEB, "icons")


MANIFEST = {
    "name": "Rover", "short_name": "Rover", "start_url": "/", "display": "standalone",
    "background_color": "#0d0e11", "theme_color": "#0d0e11",
    "icons": [
        {"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icons/icon-maskable-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
        {"src": "/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}


def replaygain(f):
    """ReplayGain values stored in the file's tags (FLAC/Ogg comments, MP3 TXXX frames, M4A freeform atoms)."""
    out = {}
    tags = getattr(f, "tags", None)
    if not tags:
        return out
    try:
        items = list(tags.items())
    except Exception:
        return out
    for k, v in items:
        key = str(k).lower()
        for name in ("track_gain", "track_peak", "album_gain", "album_peak"):
            if key.endswith("replaygain_" + name):
                if isinstance(v, (list, tuple)):
                    v = v[0] if v else ""
                text = getattr(v, "text", None)
                if text:
                    v = text[0]
                if isinstance(v, bytes):
                    v = v.decode("utf-8", "ignore")
                try:
                    out["rg_" + name] = float(str(v).lower().replace("db", "").strip())
                except ValueError:
                    pass
    return out


def audio_quality(path):
    """Format, bit depth, sample rate and bitrate, read from the file itself."""
    out = {"ext": os.path.splitext(path)[1][1:].lower()}
    try:
        import mutagen
        f = mutagen.File(path)
        info = getattr(f, "info", None)
        if info is not None:
            length = getattr(info, "length", 0) or 0
            br = getattr(info, "bitrate", 0) or 0
            if not br and length:
                br = int(os.path.getsize(path) * 8 / length)
            out.update(bitrate=int(br), sample_rate=getattr(info, "sample_rate", 0) or 0,
                       bits=getattr(info, "bits_per_sample", 0) or 0,
                       channels=getattr(info, "channels", 0) or 0, length=length)
            mode = getattr(info, "bitrate_mode", None)   # mp3: constant / variable
            if mode is not None and "VBR" in str(mode).upper():
                out["vbr"] = True
        out.update(replaygain(f))
    except Exception:
        pass
    return out


# ───────────────────────────── files on the phone ─────────────────────────────

def storage_root():
    """The phone's main storage (what file managers call Internal storage)."""
    for p in ("~/storage/shared", "/storage/emulated/0"):
        p = os.path.realpath(os.path.expanduser(p))
        if os.path.isdir(p):
            return p
    return os.path.expanduser("~")


def list_dirs(path):
    root = storage_root()
    path = os.path.realpath(os.path.expanduser(path or root))
    if not path.startswith(root) or not os.path.isdir(path):
        path = root
    dirs = []
    try:
        for d in sorted(os.listdir(path), key=str.lower):
            full = os.path.join(path, d)
            if not d.startswith(".") and os.path.isdir(full):
                dirs.append(d)
    except PermissionError:
        pass
    rel = os.path.relpath(path, root)
    return {"path": path, "root": root, "label": "Internal storage" + ("" if rel == "." else "/" + rel),
            "parent": None if path == root else os.path.dirname(path), "dirs": dirs}


def library_file(path):
    """A song the app may play: only audio files inside your music or playlist folders."""
    return os.path.realpath(path) if path and engine().allowed(path) else None


def cover_art(path):
    try:
        import mutagen
        from mutagen.flac import FLAC, Picture
        from mutagen.mp4 import MP4
        import base64
        f = mutagen.File(path)
        if f is None:
            return None
        if isinstance(f, FLAC) and f.pictures:
            return f.pictures[0].data
        if isinstance(f, MP4):
            covr = (f.tags or {}).get("covr")
            return bytes(covr[0]) if covr else None
        if f.tags is not None and hasattr(f.tags, "getall"):
            apic = f.tags.getall("APIC")
            return apic[0].data if apic else None
        if f.tags is not None:
            for b64 in f.tags.get("metadata_block_picture", []):
                return Picture(base64.b64decode(b64)).data
    except Exception:
        return None
    return None


# ───────────────────────────── pictures (covers and artist photos) ─────────────────────────────
# Real pictures, saved on the phone so they load fast and work offline:
#   song cover  = art embedded in the file, else the Spotify album cover remembered at
#                 download time, else (older downloads) looked up on Spotify once
#   artist photo = the artist's Spotify picture, looked up once

# each song's measured loudness (LUFS) and peak, from the app, so it's only worked out once per file
LOUD_FILE = os.path.join(eng.DATA_DIR, "loudness.json")
_loud = None
_loud_lock = threading.Lock()


def _loud_key(p):
    st = os.stat(p)
    return f"{p}|{st.st_size}|{int(st.st_mtime)}"


def loudness_get(p):
    global _loud
    with _loud_lock:
        if _loud is None:
            try:
                _loud = ss.read_json_safely(LOUD_FILE, {}) or {}
            except Exception:
                _loud = {}
        try:
            return _loud.get(_loud_key(p))
        except OSError:
            return None


def loudness_put(p, lufs, peak):
    loudness_get(p)
    with _loud_lock:
        _loud[_loud_key(p)] = {"lufs": round(float(lufs), 1), "peak": round(float(peak), 4)}
        ss.write_json_atomically(LOUD_FILE, _loud)


PIC_DIR = os.path.join(eng.DATA_DIR, "pictures")
PIC_INDEX = os.path.join(eng.DATA_DIR, "pictures.json")
PIC_LOCK = threading.Lock()
PICS = {}


def pic_index():
    with PIC_LOCK:
        if not PICS:
            try:
                with open(PIC_INDEX) as f:
                    PICS.update(json.load(f))
            except Exception:
                pass
            PICS.setdefault("artists", {})
            PICS.setdefault("songs", {})
        return PICS


def save_pic_index():
    with PIC_LOCK:
        try:
            eng.atomic_json(PIC_INDEX, PICS)
        except Exception:
            pass


def cached_image(url):
    if not url:
        return None
    os.makedirs(PIC_DIR, exist_ok=True)
    p = os.path.join(PIC_DIR, hashlib.sha1(url.encode()).hexdigest() + ".jpg")
    if os.path.exists(p):
        with open(p, "rb") as f:
            return f.read()
    try:
        data = ss.fetch(url)
    except Exception:
        return None
    with open(p + ".tmp", "wb") as f:
        f.write(data)
    os.replace(p + ".tmp", p)
    return data


def song_cover(path):
    data = cover_art(path)          # embedded in the file
    if data:
        return data
    e = engine()
    with e.lock:
        v = e.library.entry_for_path(path)
        url = (v or {}).get("cover")
    if not url:
        b = os.path.basename(path)
        known = pic_index()["songs"]
        if b in known:
            url = known[b]
        else:
            stem = os.path.splitext(b)[0]
            artist, title = stem.split(" - ", 1) if " - " in stem else ("", stem)
            try:
                url = spotify().find_cover(artist, title)
            except Exception:
                return None           # offline or not logged in: try again later
            known[b] = url or ""
            save_pic_index()
            if v is not None and url:
                with e.lock:
                    v["cover"] = url
                    e.library.save()
    return cached_image(url)


def artist_picture(name, aid=None):
    if not name:
        return None
    known = pic_index()["artists"]
    k = name.lower()
    if k not in known:
        try:
            known[k] = spotify().artist_image(name, aid) or ""
        except Exception:
            return None
        save_pic_index()
    return cached_image(known[k])


# ───────────────────────────── HTTP ─────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, name, ctype):
        path = os.path.join(WEB, name)
        if not os.path.exists(path):
            return self.send_error(404)
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def query(self):
        from urllib.parse import parse_qs, urlparse
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

    def send_media(self, name):
        """Stream a song to the player, with seeking (HTTP Range) support."""
        p = library_file(name)
        if not p:
            return self.send_error(404)
        size = os.path.getsize(p)
        ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
        if p.lower().endswith(".flac"):
            ctype = "audio/flac"
        elif p.lower().endswith(".m4a"):
            ctype = "audio/mp4"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            elif b:
                start = size - int(b)
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            return self.send_file("index.html", "text/html; charset=utf-8")
        if path == "/icon.svg":
            return self.send_file("icons/icon.svg", "image/svg+xml")
        if path == "/manifest.json":
            body = json.dumps(MANIFEST).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        m = re.fullmatch(r"/icons/(icon(?:-maskable)?(?:-(?:192|512))?\.(?:svg|png))", path)
        if m:
            f = m.group(1)
            return self.send_file("icons/" + f, "image/svg+xml" if f.endswith(".svg") else "image/png")
        try:
            if path == "/api/ping":
                return self.send_json({"app": "spotseek"})
            if path == "/api/state":
                c = cfg()
                sp = spotify(c) if is_configured(c) else None
                return self.send_json({
                    "configured": is_configured(c),
                    "logged_in": bool(sp and sp.logged_in),
                    "login_error": (sp.login_result.get("error") if sp else None),
                    "spotify_reconnect": bool(sp and sp.needs_reconnect),
                    **engine().snapshot(),
                })
            if path == "/api/playlists":
                c = cfg()
                sp = spotify(c)
                stale = False
                if PLAYLIST_CACHE["data"] is None or time.time() - PLAYLIST_CACHE["at"] > 120 \
                        or "refresh" in self.path:
                    try:
                        raw = sp.my_playlists()
                        PLAYLIST_CACHE.update(at=time.time(), data=raw)
                        ss.write_json_atomically(PLAYLIST_CACHE_FILE, raw)
                    except (ss.SpotifyOffline, ss.NeedLogin):
                        # offline, or Spotify wants a fresh login: show the last list we had
                        if PLAYLIST_CACHE["data"] is None:
                            PLAYLIST_CACHE["data"] = ss.read_json_safely(PLAYLIST_CACHE_FILE, None)
                        if PLAYLIST_CACHE["data"] is None:
                            raise
                        stale = True
                out = []
                auto_on = set(engine().auto_ids())
                for p in PLAYLIST_CACHE["data"]:
                    if not p:
                        continue
                    imgs = p.get("images") or []
                    out.append({
                        "id": p["id"], "name": p["name"],
                        "owner": (p.get("owner") or {}).get("display_name", ""),
                        "total": (p.get("items") or p.get("tracks") or {}).get("total", 0),
                        "image": imgs[0]["url"] if imgs else None,
                        "saved": engine().saved_count(p["id"]),
                        "of": engine().song_total(p["id"]),
                        "auto": p["id"] in auto_on,
                    })
                if not stale:
                    engine().refresh_song_lists(PLAYLIST_CACHE["data"], sp)
                return self.send_json(out, headers={"X-Stale": "1"} if stale else None)
            if path == "/api/saved_counts":
                # how many songs of each playlist are saved, so the cards stay right while downloads run
                e = engine()
                with e.lock:
                    ids = set(e.library.playlists) | set(e.library.pl_tracks)
                    return self.send_json({pid: {"saved": e.library.saved_count(pid),
                                                 "of": len((e.library.pl_tracks.get(pid) or {}).get("t") or []) or None}
                                           for pid in ids})
            if path == "/api/settings":
                return self.send_json(settings_out(cfg()))
            if path == "/api/storage":
                e = engine()
                with e.lock:
                    return self.send_json(e.library.storage())
            if path == "/api/liked_total":
                try:
                    return self.send_json({"total": spotify().liked_total()})
                except ss.NeedLogin:
                    raise
                except Exception:
                    return self.send_json({"total": None})
            if path == "/api/liked":
                c = cfg()
                sp = spotify(c)
                if LIKED_CACHE["data"] is None or time.time() - LIKED_CACHE["at"] > 120 or "refresh" in self.path:
                    try:
                        LIKED_CACHE.update(at=time.time(), data=sp.liked_tracks())
                    except ss.NeedLogin:
                        raise
                    except Exception as e:
                        if "403" in str(e):
                            return self.send_json({"error": "scope"}, 403)
                        raise
                e = engine()
                with e.lock:
                    out = [{"id": t.id, "title": t.title, "artists": ", ".join(t.artists), "album": t.album,
                            "thumb": t.thumb, "duration": t.duration, "added_at": getattr(t, "added_at", ""),
                            "saved": bool(e.library.find(t))} for t in LIKED_CACHE["data"]]
                return self.send_json(out)
            q = self.query()
            if path == "/api/library":
                return self.send_json({"songs": engine().songs(), "playlists": engine().playlists(),
                                       "storage": engine().library.mode})
            if path == "/api/playlist":
                return self.send_json({"name": q.get("name", ""), "files": engine().playlist_songs(q.get("name", ""))})
            if path == "/api/albums":
                return self.send_json(spotify().search_albums(q.get("q", "")) if q.get("q", "").strip() else [])
            if path == "/api/search":
                return self.send_json(spotify().search(q["q"]) if q.get("q", "").strip() else {"artists": [], "albums": []})
            if path == "/api/artist":
                sp = spotify()
                a = sp.artist(q["id"])
                try:
                    top = sp.artist_popular(a["id"], a["name"])
                except Exception:
                    top = []
                e = engine()
                with e.lock:
                    for t in top:
                        k = e.library.find(ss.Track(id=t["id"], title=t["title"], artists=t["artists"],
                                                    album=t["album"], duration=t["duration"], art_url=None))
                        t["file"] = e.library.path_for(k) if k else None
                a["popular"] = top
                return self.send_json(a)
            if path == "/api/playlist_preview":
                # the playlist's songs from Spotify, before any test search or download
                sp = spotify()
                tracks = sp.playlist_tracks(q["id"])
                e = engine()
                out = []
                with e.lock:
                    e.library.remember_tracks(q["id"], tracks)
                    for t in tracks:
                        k = e.library.find(t)
                        out.append({"title": t.title, "artists": ", ".join(t.artists), "album": t.album,
                                    "duration": t.duration, "image": t.thumb or t.art_url,
                                    "file": e.library.path_for(k) if k else None})
                return self.send_json({"tracks": out, "auto": q["id"] in e.auto_ids()})
            if path == "/api/album_check":
                # one of your albums: find it on Spotify and say which of its songs you don't have yet
                sp = spotify()
                album, artist = q.get("album", ""), q.get("artist", "")
                norm = lambda x: re.sub(r"\s*[\(\[].*?[\)\]]", "", x or "").strip().lower()
                found = sp.search(f'album:"{album}" artist:"{artist}"')["albums"] or sp.search(f"{album} {artist}")["albums"]
                if not found:
                    return self.send_json({"found": False})
                pick = (next((a for a in found if a["name"].lower() == album.lower()), None)
                        or next((a for a in found if norm(a["name"]) == norm(album)), None) or found[0])
                tracks = sp.album_tracks(pick["id"])
                e = engine()
                with e.lock:
                    files = []
                    for t in tracks:
                        k = e.library.find(t)
                        files.append(e.library.path_for(k) if k else None)
                return self.send_json({"found": True, **pick, "tracks": [
                    {"id": t.id, "title": t.title, "artists": ", ".join(t.artists), "duration": t.duration, "file": f}
                    for t, f in zip(tracks, files)]})
            if path == "/api/album":
                sp = spotify()
                raw = sp.album(q["id"])
                tracks = sp.album_tracks(q["id"])
                e = engine()
                with e.lock:
                    saved = [bool(e.library.find(t)) for t in tracks]
                return self.send_json({**sp._album_card(raw),
                    "label": raw.get("label", ""), "date": raw.get("release_date", ""),
                    "tracks": [{"title": t.title, "artists": ", ".join(t.artists), "duration": t.duration,
                                "saved": s} for t, s in zip(tracks, saved)]})
            if path == "/playlist-cover":
                p = engine().playlist_cover(q.get("name", ""))
                if not p:
                    self.send_response(404)
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    return
                with open(p, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg" if data[:2] == b"\xff\xd8" else "image/png")
                self.send_header("Cache-Control", "max-age=31536000")   # the app adds ?v=<time changed>
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/quality":
                p = library_file(q.get("f"))
                out = audio_quality(p) if p else {}
                if p:
                    try:
                        out["size"] = os.path.getsize(p)   # for the player's file-size pill
                        out.update(loudness_get(p) or {})
                    except OSError:
                        pass
                return self.send_json(out)
            if path == "/api/fs":
                return self.send_json(list_dirs(q.get("path")))
            if path == "/media":
                return self.send_media(q.get("f"))
            if path == "/spotify-img":
                # a Spotify cover passed through Rover, so the page can read its colour (for the playlist tint)
                u = q.get("u", "")
                host = urllib.parse.urlparse(u).hostname or ""
                if not (u.startswith("https://") and (host.endswith(".scdn.co") or host.endswith(".spotifycdn.com"))):
                    return self.send_error(404)
                data = SPOTIFY_IMG.get(u)
                if data is None:
                    with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Rover"}), timeout=10) as r:
                        data = r.read(3_000_000)
                    if len(SPOTIFY_IMG) > 60:
                        SPOTIFY_IMG.clear()
                    SPOTIFY_IMG[u] = data
                self.send_response(200)
                self.send_header("Content-Type", "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path in ("/art", "/artist-art"):
                if path == "/art":
                    p = library_file(q.get("f"))
                    data = song_cover(p) if p else None
                else:
                    data = artist_picture(q.get("name", ""), q.get("id") or None)
                if not data:
                    self.send_response(404)
                    self.send_header("Cache-Control", "max-age=600")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_error(404)
        except ss.NeedLogin:
            self.send_json({"error": "login"}, 401)
        except ss.SpotifyOffline:
            self.send_json({"error": "offline"}, 503)
        except Exception as e:
            log_error(self.path, e)
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            data = self.body()
            if path == "/api/login":
                url = spotify().begin_login(return_to="spotseek://login" if ss.IN_APP else APP_URL)
                return self.send_json({"url": url})
            if path == "/api/logout":
                spotify().logout()
                PLAYLIST_CACHE["data"] = None
                LIKED_CACHE["data"] = None
                return self.send_json({"ok": True})
            if path == "/api/start":
                ok = engine().add_playlist(data["id"], data["name"], data.get("image"),
                                           bool(data.get("dry_run")), bool(data.get("from_test")),
                                           data.get("only") or None, one=data.get("track"))
                return self.send_json({"ok": ok}, 200 if ok else 409)
            if path == "/api/redownload":   # get a song again from someone else (it was censored, wrong version...)
                p = library_file(data.get("f"))
                reason = data.get("reason") if data.get("reason") in ("censored", "version", "quality", "other") else "other"
                tgt = data.get("target") if reason == "quality" and isinstance(data.get("target"), dict) else None
                if tgt:   # a quality to aim for: bitrate (kbps), sample rate (Hz), bit depth
                    tgt = {k: max(0, int(tgt.get(k) or 0)) for k in ("kbps", "rate", "bits")}
                    tgt = tgt if any(tgt.values()) else None
                pid = engine().redownload(p, reason, tgt) if p else None
                return self.send_json({"ok": bool(pid), "id": pid}, 200 if pid else 409)
            if path == "/api/loudness":
                p = library_file(data.get("f"))
                if not p or data.get("lufs") is None:
                    return self.send_json({"ok": False}, 400)
                loudness_put(p, data["lufs"], data.get("peak") or 0)
                return self.send_json({"ok": True})
            if path == "/api/retry":
                order = data.get("order")
                if data.get("flex") and isinstance(order, list):   # your order becomes the default
                    c = cfg()
                    c["search"]["flex_order"] = [x for x in order if x in ss.FLEX] or ss.FLEX_DEFAULT
                    try:
                        c["search"]["flex_min_speed"] = max(0, int(data.get("min_speed") or 0))
                    except (TypeError, ValueError):
                        pass
                    save_config(c)
                    for k in ("flex_order", "flex_min_speed"):
                        engine().cfg["search"][k] = c["search"][k]
                idxs = data.get("idx")
                idxs = idxs if isinstance(idxs, list) else [idxs]
                if data.get("now"):   # waiting for its automatic retry: go now
                    ok = engine().retry_now(data["id"], [int(i) for i in idxs])
                    return self.send_json({"ok": ok}, 200 if ok else 409)
                ok = engine().retry(data["id"], [int(i) for i in idxs], bool(data.get("flex")))
                return self.send_json({"ok": ok}, 200 if ok else 409)
            if path == "/api/schedule_now":
                engine().ignore_schedule()   # download now; the schedule applies again once the queue is empty
                return self.send_json({"ok": True})
            if path == "/api/network":
                # the Android app: the phone switched between Wi-Fi and mobile data
                engine().set_network(bool(data.get("mobile")))
                return self.send_json({"ok": True})
            if path == "/api/auto":
                engine().set_auto(data["id"], data.get("name", ""), data.get("image"), bool(data.get("on")))
                return self.send_json({"ok": True, "on": bool(data.get("on"))})
            if path == "/api/stop":
                engine().stop_playlist(data["id"])
                return self.send_json({"ok": True})
            if path == "/api/dismiss":
                engine().dismiss(data["id"])
                return self.send_json({"ok": True})
            if path == "/api/settings":
                return self.send_json(settings_out(settings_in(data)))
            if path == "/api/library/delete":
                engine().delete_songs(data.get("files", []))
                return self.send_json({"ok": True})
            if path == "/api/playlist/add":
                name = ss.safe_name(data.get("name", "").strip())
                if not name:
                    return self.send_json({"error": "give the playlist a name"}, 400)
                engine().playlist_add(name, data.get("files", []))
                return self.send_json({"ok": True, "name": name})
            if path == "/api/playlist/remove":
                engine().playlist_remove(data["name"], data.get("files", []))
                return self.send_json({"ok": True})
            if path == "/api/playlist/rename":
                try:
                    name = engine().playlist_rename(data["name"], data.get("new", "").strip())
                except ValueError as e:
                    return self.send_json({"error": str(e)}, 400)
                return self.send_json({"ok": True, "name": name})
            if path == "/api/library/dedupe":
                removed, freed = engine().dedupe()
                return self.send_json({"removed": removed, "freed": freed})
            if path == "/api/playlist/cover":
                img = data.get("image")
                raw = None
                if img:
                    import base64
                    raw = base64.b64decode(img.split(",", 1)[-1])
                    if not (raw[:2] == b"\xff\xd8" or raw[:8] == b"\x89PNG\r\n\x1a\n") or len(raw) > 10_000_000:
                        return self.send_json({"error": "that isn't a picture Rover can use"}, 400)
                engine().set_playlist_cover(data["name"], raw)
                return self.send_json({"ok": True})
            if path == "/api/playlist/delete":
                engine().playlist_delete(data["name"])
                return self.send_json({"ok": True})
            if path == "/api/fs/mkdir":
                parent = list_dirs(data.get("path"))["path"]
                name = ss.safe_name(data.get("name", ""))
                os.makedirs(os.path.join(parent, name), exist_ok=True)
                return self.send_json(list_dirs(os.path.join(parent, name)))
            if path == "/api/quit":
                self.send_json({"ok": True})
                threading.Thread(target=quit_soon, daemon=True).start()
                return
            self.send_error(404)
        except ss.NeedLogin:
            self.send_json({"error": "login"}, 401)
        except ss.SpotifyOffline:
            self.send_json({"error": "offline"}, 503)
        except Exception as e:
            log_error(self.path, e)
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)


def log_error(where, e):
    """Keep the last errors (with where they happened) so a problem can be tracked down."""
    import traceback
    try:
        p = os.path.join(eng.DATA_DIR, "errors.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {where}\n{traceback.format_exc()}\n")
        if os.path.getsize(p) > 200_000:   # keep it small
            with open(p, encoding="utf-8") as f:
                tail = f.read()[-100_000:]
            with open(p, "w", encoding="utf-8") as f:
                f.write(tail)
    except Exception:
        pass


def quit_soon():
    time.sleep(0.5)
    os._exit(0)


def port_in_use():
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


def main():
    open_browser = "--no-open" not in sys.argv
    if port_in_use():  # already running: just show it
        if open_browser:
            ss.open_url(APP_URL)
        print(f"spotseek is already running at {APP_URL}")
        return
    ensure_config()   # (the app keeps the phone's CPU and Wi-Fi awake itself)
    if is_configured(cfg()):
        engine()  # resumes any playlists that were still downloading
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"spotseek is running at {APP_URL}")
    print("Leave this running. Close it from the app (Settings → Quit) or press CTRL+C.")
    if open_browser:
        threading.Timer(0.8, ss.open_url, args=(APP_URL,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
