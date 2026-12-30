#!/usr/bin/env python3
"""
spotseek app - the phone-friendly screen for spotseek.

Runs inside the Rover Android app: a small server that only the phone itself
can reach (127.0.0.1), which the app's screen talks to.
"""

import base64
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
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import engine as eng
import podcasts as pods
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
    """Ready to use: a Soulseek account is all that's needed (Spotify is optional)."""
    return (c["soulseek"].get("username", "") not in PLACEHOLDERS
            and c["soulseek"].get("password", "") not in PLACEHOLDERS)


def spotify_ready(c):
    return c["spotify"].get("client_id", "") not in PLACEHOLDERS


# ---------- Deezer: free 30-second previews and "For you" recommendations ----------
# Deezer's public API needs no account or key. Rover only uses it for short previews and for
# finding similar music; downloads still go through Soulseek as usual.
DZ_API = "https://api.deezer.com"
_dz_cache, _dz_ids, _dz_lock = {}, {}, threading.Lock()


def dz_get(path, ttl=3600):
    """GET a Deezer API path, cached for ttl seconds. Raises on network trouble or a Deezer error."""
    now = time.time()
    with _dz_lock:
        hit = _dz_cache.get(path)
        if hit and now - hit[0] < ttl:
            return hit[1]
    for again in (True, False):
        ss.dz_pace()   # one shared limit for every Deezer request (Deezer allows about 50 in 5 seconds)
        req = urllib.request.Request(DZ_API + path, headers={"User-Agent": "Rover"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("error"):
            if again and str((data["error"] or {}).get("code")) == "4":   # "too many at once": wait a moment, try once more
                time.sleep(3)
                continue
            raise LookupError(str(data["error"].get("message") or "Deezer error"))
        break
    with _dz_lock:
        _dz_cache[path] = (now, data)
        if len(_dz_cache) > 400:
            for k in sorted(_dz_cache, key=lambda k: _dz_cache[k][0])[:100]:
                _dz_cache.pop(k, None)
    return data


def dz_track_card(t):
    al, ar = t.get("album") or {}, t.get("artist") or {}
    return {"dz": t.get("id"), "title": t.get("title") or "", "artists": [ar.get("name") or ""],
            "album": al.get("title") or "", "duration": t.get("duration") or 0,
            "image": al.get("cover_medium") or al.get("cover") or "", "has_preview": bool(t.get("preview"))}


def dz_find(artist, title, duration=0, isrc=""):
    """Find a song on Deezer: by its ISRC code when Spotify gave one, otherwise by artist + title,
    picking the closest length. Returns the Deezer track id or None."""
    key = (isrc or "") + "|" + ss.norm(artist) + "|" + ss.norm(ss.clean_title(title))
    if key in _dz_ids:
        return _dz_ids[key]
    found = None
    if isrc:
        try:
            found = dz_get("/track/isrc:" + urllib.parse.quote(isrc), 86400).get("id")
        except Exception:
            found = None
    if not found:
        want_t, want_a = ss.norm(ss.clean_title(title)), ss.norm(artist)
        for q in (f'artist:"{artist}" track:"{ss.clean_title(title)}"', f"{artist} {ss.clean_title(title)}"):
            try:
                items = dz_get("/search?" + urllib.parse.urlencode({"q": q, "limit": 10}), 86400).get("data") or []
            except Exception:
                items = []
            good = [t for t in items if ss.norm(ss.clean_title(t.get("title") or "")) == want_t
                    and want_a in ss.norm((t.get("artist") or {}).get("name") or "")] or \
                   [t for t in items if want_t in ss.norm(t.get("title") or "")]
            if good:
                good.sort(key=lambda t: abs((t.get("duration") or 0) - (duration or 0)) if duration else 0)
                found = good[0].get("id")
                break
    _dz_ids[key] = found
    return found


def dz_preview(q):
    """A fresh preview link (Deezer's links expire, so this is asked for each time a preview plays)."""
    tid = q.get("dz") or dz_find(q.get("artist", ""), q.get("title", ""), float(q.get("dur") or 0), q.get("isrc", ""))
    if not tid:
        return None
    t = dz_get(f"/track/{int(tid)}", 600)
    return t.get("preview") or None


def foryou(seeds, owned):
    """Rows of recommendations from the artists you play most, and (second) whether any of it failed
    (Deezer busy or unreachable), so the app asks again soon instead of keeping a thin page for 30 minutes.
    owned(artist, title) says whether a song is already in your library."""
    rows, seen_tracks, lib_artists, failed = [], set(), set(), False
    try:
        for k, v in engine().library.songs.items():   # song keys start with the (normalised) artist
            lib_artists.add(k.split("|", 1)[0])
            lib_artists.update(ss.norm(x) for x in (v.get("artists") or []))
    except Exception:
        pass

    def tracks_of(items, limit=14, skip_artist=None):
        out = []
        for t in items:
            c = dz_track_card(t)
            k = ss.norm(c["artists"][0]) + "|" + ss.norm(ss.clean_title(c["title"]))
            if k in seen_tracks or owned(c["artists"][0], c["title"]) or not c["has_preview"]:
                continue
            if skip_artist and ss.norm(c["artists"][0]) == ss.norm(skip_artist):
                continue
            seen_tracks.add(k)
            out.append(c)
            if len(out) >= limit:
                break
        return out

    def artist_id(name):
        items = dz_get("/search/artist?" + urllib.parse.urlencode({"q": name, "limit": 5}), 86400).get("data") or []
        best = next((a for a in items if ss.norm(a.get("name") or "") == ss.norm(name)), None)
        return (best or {}).get("id")

    for i, name in enumerate(seeds[:3]):
        try:
            aid = artist_id(name)
            if not aid:
                continue
            radio = tracks_of(dz_get(f"/artist/{aid}/radio?limit=40", 6 * 3600).get("data") or [], skip_artist=name)
            if radio:
                rows.append({"kind": "tracks", "title": f"Because you listen to {name}", "items": radio})
            if i < 2:
                rel = [a for a in (dz_get(f"/artist/{aid}/related?limit=20", 86400).get("data") or [])
                       if ss.norm(a.get("name") or "") not in lib_artists][:12]
                if rel:
                    rows.append({"kind": "artists", "title": f"Artists like {name}",
                                 "items": [{"name": a.get("name"), "image": a.get("picture_medium") or ""} for a in rel]})
        except Exception:
            failed = True
            continue
    # popular playlists right now (Deezer's chart): open one to preview it and download all of it, or just the songs you like
    try:
        pls = []
        for p in dz_get("/chart/0/playlists?limit=20", 6 * 3600).get("data") or []:
            if p and p.get("id") and (p.get("nb_tracks") or 0) >= 10:
                pls.append({"id": f"dz:{p['id']}", "name": p.get("title") or "", "owner": (p.get("user") or {}).get("name") or "Deezer",
                            "image": p.get("picture_medium") or p.get("picture") or "", "total": p.get("nb_tracks") or 0})
        if pls:
            rows.insert(min(1, len(rows)), {"kind": "playlists", "title": "Popular playlists", "items": pls[:12]})
    except Exception:
        failed = True
    try:
        chart = tracks_of(dz_get("/chart/0/tracks?limit=50", 6 * 3600).get("data") or [], limit=16)
        if chart:
            rows.append({"kind": "tracks", "title": "Popular right now", "items": chart})
    except Exception:
        failed = True
    return rows, failed


def spotify_busy_text(sp):
    try:
        if sp and getattr(sp, "busy_until", 0) > time.time():
            sp._busy_check()
    except ss.SpotifyBusy as e:
        return str(e)
    return ""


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


# ───────────────────────────── synced lyrics ─────────────────────────────
# Lyrics come from (in order) a .lrc file next to the song, lyrics saved in the song's own tags, or LRCLIB
# (lrclib.net, a free public library of timed lyrics). Whatever is found is saved, so a song only goes online once.
LYR_DIR = os.path.join(eng.DATA_DIR, "lyrics")
LRC_TIME = re.compile(r"\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]")


LYR_TOL = 2   # timed lyrics are only used if they were made for a recording within 2 seconds of this song's length


def _lrc_last(text):
    """When the last timed line starts, in seconds (0 if none)."""
    last = 0.0
    for m in re.finditer(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]", text or ""):
        last = max(last, int(m[1]) * 60 + int(m[2]))
    return last


def _lrc_length(text):
    """The song length an .lrc file says it was made for ([length: 3:41]), or 0."""
    m = re.search(r"\[length:\s*(\d+):(\d{2})(?:\.\d+)?\s*\]", text or "", re.I)
    return int(m[1]) * 60 + int(m[2]) if m else 0


def _lrc_fits(text, dur):
    """Do timed lyrics from a file or the song's tags belong to a recording of this length? If the file says what
    length it was made for, that must be within 2 seconds. Otherwise the last line has to come before the song ends
    and not long before it (a live recording runs much longer than the studio one its lyrics were timed to)."""
    if not dur:
        return True
    n = _lrc_length(text)
    if n:
        return abs(n - dur) <= LYR_TOL
    last = _lrc_last(text)
    return last <= dur + LYR_TOL and dur - last <= max(45, dur * 0.25)


def _untime(text):
    """Timed lyrics as plain lines (for a recording they weren't timed to)."""
    out = []
    for line in (text or "").splitlines():
        if re.match(r"\s*\[(ar|ti|al|by|length|offset|re|ve|au|#)\b", line, re.I):
            continue
        out.append(LRC_TIME.sub("", line).strip())
    return "\n".join(out).strip()


def _lyr_tags(path):
    try:
        import mutagen
        f = mutagen.File(path)
        tags = getattr(f, "tags", None)
        if not tags:
            return ""
        for k, v in list(tags.items()):
            key = str(k).lower()
            if key.startswith("uslt") or key in ("lyrics", "unsyncedlyrics", "syncedlyrics", "\xa9lyr", "lyrics-xxx"):
                if isinstance(v, (list, tuple)):
                    v = v[0] if v else ""
                v = getattr(v, "text", v)
                if isinstance(v, (list, tuple)):
                    v = v[0] if v else ""
                if isinstance(v, bytes):
                    v = v.decode("utf-8", "ignore")
                v = str(v).strip()
                if v:
                    return v
    except Exception:
        pass
    return ""


def _lrclib(artist, title, album, dur):
    """Find a song on LRCLIB, trying hard to get the timed version: the exact title, then the title without
    "- 2024 Remaster", "(feat. …)" and the like, then just the main artist, then a wider search. Plain
    (untimed) lyrics are only used if no timed version turns up anywhere."""
    def get(url):
        req = urllib.request.Request(url, headers={"User-Agent": "Rover (https://github.com/thebigpimpchimp/rover)"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))
    base = "https://lrclib.net/api/"
    main = re.split(r"\s*(?:,|&| feat\.? | ft\.? | featuring | x | with )\s*", artist or "", maxsplit=1, flags=re.I)[0].strip() or artist
    short = ss.clean_title(title) or title
    names, seen = [], set()
    for a_, t_ in ((artist, title), (artist, short), (main, short)):
        if a_ and t_ and (a_.lower(), t_.lower()) not in seen:
            seen.add((a_.lower(), t_.lower())); names.append((a_, t_))
    plain = None

    def near(h):   # close enough to be the same song (for untimed lyrics)
        return not dur or abs((h.get("duration") or 0) - dur) <= 10

    def exact(h):  # timed to a recording of exactly this length
        return not dur or abs((h.get("duration") or 0) - dur) <= LYR_TOL

    other = None   # timed lyrics for a different length of the same song: shown untimed if nothing better turns up

    for a_, t_ in names:
        for with_album in ((True, False) if album else (False,)):
            q = {"artist_name": a_, "track_name": t_}
            if with_album:
                q["album_name"] = album
            if dur:
                q["duration"] = int(round(dur))
            try:
                hit = get(base + "get?" + urllib.parse.urlencode(q))
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                hit = None
            if hit and hit.get("syncedLyrics"):
                if exact(hit):
                    return hit
                other = other or hit
                hit = dict(hit, syncedLyrics="", plainLyrics=hit.get("plainLyrics") or _untime(hit["syncedLyrics"]))
            if hit and hit.get("instrumental") and not plain:
                plain = hit
            if hit and hit.get("plainLyrics") and (not plain or not plain.get("plainLyrics")):
                plain = hit
    # no timed match yet: search more widely and take the closest length
    found = []
    for a_, t_ in names:
        for params in ({"artist_name": a_, "track_name": t_}, {"q": f"{a_} {t_}"}):
            try:
                found += get(base + "search?" + urllib.parse.urlencode(params)) or []
            except Exception:
                pass
        if any(h.get("syncedLyrics") and exact(h) for h in found):
            break
    want = ss.norm(short)
    def same_name(h):   # the same song (not a different one that happens to share words)
        n = ss.norm(ss.clean_title(h.get("trackName") or h.get("name") or ""))
        return n == want or want in n or n in want

    def ok(h):
        return near(h) and same_name(h)
    synced = [h for h in found if h.get("syncedLyrics") and ok(h) and exact(h)]
    if synced:
        return min(synced, key=lambda h: abs((h.get("duration") or 0) - (dur or 0)))
    if not plain:
        texts = [h for h in found if h.get("plainLyrics") and ok(h)]
        plain = min(texts, key=lambda h: abs((h.get("duration") or 0) - (dur or 0))) if texts else None
        if plain:
            plain = dict(plain, syncedLyrics="")   # its timing is for a different length
    if not plain:   # only lyrics for another length (a live recording, say): the words, untimed
        same = [h for h in found if (h.get("syncedLyrics") or h.get("plainLyrics")) and same_name(h)] or ([other] if other else [])
        if same:
            h = min(same, key=lambda h: abs((h.get("duration") or 0) - (dur or 0)))
            plain = dict(h, syncedLyrics="", plainLyrics=h.get("plainLyrics") or _untime(h.get("syncedLyrics")))
    if plain is not None and dur and plain.get("duration") and abs(plain["duration"] - dur) > LYR_TOL:
        plain = dict(plain, lengthDiffers=True)
    return plain


def song_lyrics(path, artist, title, album, dur, fresh=False):
    key = hashlib.sha1(f"{(artist or '').lower()}|{(title or '').lower()}|{int(dur or 0) // 3}".encode()).hexdigest()
    cache = os.path.join(LYR_DIR, key + ".json")
    if path:
        lrc = os.path.splitext(path)[0] + ".lrc"
        try:
            if os.path.isfile(lrc):
                with open(lrc, encoding="utf-8", errors="ignore") as fh:
                    txt = fh.read()
                if _lrc_fits(txt, dur):
                    return {"synced": txt, "plain": "", "source": "file"}
                return {"synced": "", "plain": _untime(txt), "source": "file", "length_differs": True}
        except OSError:
            pass
        t = _lyr_tags(path)
        if t and LRC_TIME.search(t):
            if _lrc_fits(t, dur):
                return {"synced": t, "plain": "", "source": "tags"}
            t = _untime(t); tag_mismatch = True
        else:
            tag_mismatch = False
        tag_plain = t
    else:
        tag_plain, tag_mismatch = "", False
    old = ss.read_json_safely(cache, None) if os.path.isfile(cache) else None
    if old and old.get("synced") and dur and "len" not in old:
        old = None if not engine().offline else old   # saved before lengths were checked: look again
    if old and old.get("synced") and dur and old.get("len") and abs(old["len"] - dur) > LYR_TOL:
        old = dict(old, synced="", plain=old.get("plain") or _untime(old["synced"]), length_differs=True)
    # timed lyrics are kept for good; untimed or missing ones are looked for again after 3 days
    if old and not fresh and (old.get("synced") or time.time() - old.get("at", 0) < 3 * 86400):
        if not old.get("synced") and tag_plain and not old.get("plain"):
            old = dict(old, plain=tag_plain, source="tags")
        return old
    if not (artist and title) or engine().offline:   # offline mode: only lyrics already on the phone
        return old or {"synced": "", "plain": tag_plain, "source": "tags" if tag_plain else "", "length_differs": tag_mismatch}
    try:
        hit = _lrclib(artist, title, album, dur)
    except Exception:
        if old or tag_plain:
            return old or {"synced": "", "plain": tag_plain, "source": "tags"}
        raise
    if hit and not hit.get("syncedLyrics") and tag_plain:
        hit = dict(hit, plainLyrics=hit.get("plainLyrics") or tag_plain)
    if not hit and tag_plain:
        hit = {"plainLyrics": tag_plain}
    out = {"synced": (hit or {}).get("syncedLyrics") or "", "plain": (hit or {}).get("plainLyrics") or "",
           "instrumental": bool((hit or {}).get("instrumental")), "source": "lrclib" if hit else "", "at": time.time(),
           "len": (hit or {}).get("duration") or 0, "length_differs": bool((hit or {}).get("lengthDiffers")) or (tag_mismatch and not (hit or {}).get("syncedLyrics"))}
    os.makedirs(LYR_DIR, exist_ok=True)
    ss.write_json_atomically(cache, out)
    return out


def playlist_suggestions(name, seed=0):
    """Up to 12 songs for a playlist: the artists it has most of, the artists Deezer says are like them, and their
    popular songs, leaving out anything you already have. seed picks a different mix (the refresh button)."""
    import random
    e = engine()
    files = e.playlist_songs(name) if name else []
    with e.lock:
        songs = list(e.library.songs.values())
    have = set()
    for v in songs:
        stem = os.path.splitext(os.path.basename(v.get("path") or ""))[0]
        if " - " in stem:
            a_, t_ = stem.split(" - ", 1); have.add((ss.norm(a_), ss.norm(ss.clean_title(t_))))
    counts = {}
    for f in files:
        stem = os.path.splitext(os.path.basename(f))[0]
        if " - " in stem:
            a_ = stem.split(" - ", 1)[0].split(",")[0].strip()
            counts[a_] = counts.get(a_, 0) + 1
    if not counts:
        return []
    rnd = random.Random(f"{name}|{seed}")
    top = sorted(counts, key=lambda a: -counts[a])[:6]
    rnd.shuffle(top)
    out, seen_art, seen = [], {ss.norm(a) for a in counts}, set()
    for a in top[:4]:
        try:
            hit = next(iter(dz_get("/search/artist?" + urllib.parse.urlencode({"q": a, "limit": 1})).get("data") or []), None)
            if not hit:
                continue
            rel = (dz_get(f"/artist/{hit['id']}/related?limit=12").get("data") or [])
            rnd.shuffle(rel)
            for r in rel[:4]:
                if ss.norm(r.get("name") or "") in seen_art:
                    continue
                seen_art.add(ss.norm(r.get("name") or ""))
                tops = dz_get(f"/artist/{r['id']}/top?limit=5").get("data") or []
                for t in tops[:3]:
                    key = (ss.norm((t.get("artist") or {}).get("name") or ""), ss.norm(ss.clean_title(t.get("title") or "")))
                    if key in have or key in seen:
                        continue
                    seen.add(key)
                    al = t.get("album") or {}
                    out.append({"id": f"dz{t.get('id')}", "title": t.get("title_short") or t.get("title") or "",
                                "artist": (t.get("artist") or {}).get("name") or "", "album": al.get("title") or "",
                                "duration": t.get("duration") or 0, "image": al.get("cover_medium") or "",
                                "art": al.get("cover_xl") or al.get("cover_big") or "", "preview": t.get("preview") or ""})
                    break   # one song per artist keeps the mix varied
        except Exception:
            continue
        if len(out) >= 12:
            break
    rnd.shuffle(out)
    return out[:12]


def rank_search(query, res):
    """Put the most likely results first. Spotify no longer tells apps how popular artists and songs are, so
    this asks Deezer (fan counts for artists, a popularity rank for songs). An artist with a handful of fans
    who happens to share a hit song's name then comes after the song instead of being the top result."""
    import math
    res.setdefault("tracks", []); res.setdefault("artists", []); res.setdefault("albums", [])
    qn = ss.norm(query)
    fans, ranks = {}, {}
    try:
        for a in (dz_get("/search/artist?" + urllib.parse.urlencode({"q": query, "limit": 25})) or {}).get("data") or []:
            k = ss.norm(a.get("name") or "")
            fans[k] = max(fans.get(k, 0), int(a.get("nb_fan") or 0))
    except Exception:
        pass
    try:
        for t in (dz_get("/search?" + urllib.parse.urlencode({"q": query, "limit": 25})) or {}).get("data") or []:
            k = (ss.norm(ss.clean_title(t.get("title") or "")), ss.norm((t.get("artist") or {}).get("name") or ""))
            ranks[k] = max(ranks.get(k, 0), int(t.get("rank") or 0))
    except Exception:
        pass

    def a_pop(a):   # 0..1
        if a.get("popularity") is not None:
            return a["popularity"] / 100
        f = fans.get(ss.norm(a["name"]))
        if f is None and a.get("followers") is not None:
            f = a["followers"]
        return None if f is None else min(1.0, math.log10(f + 1) / 7)

    def t_pop(t):
        if t.get("popularity") is not None:
            return t["popularity"] / 100
        r = ranks.get((ss.norm(ss.clean_title(t["title"])), ss.norm(t["artists"][0] if t["artists"] else "")))
        return None if r is None else min(1.0, r / 1_000_000)

    def fit(name):   # how well a name matches what was typed
        n = ss.norm(name)
        return 1.0 if n == qn else .85 if n and (n in qn or qn in n) else .55

    arts = res["artists"]
    for i, a in enumerate(arts):
        p = a_pop(a)
        a["_s"] = (p if p is not None else max(0.0, .5 - i * .05)) * fit(a["name"])
    tracks = res["tracks"]
    for i, t in enumerate(tracks):
        p = t_pop(t)
        t["_s"] = (p if p is not None else max(0.0, .5 - i * .05)) * fit(ss.clean_title(t["title"]))
    arts.sort(key=lambda a: -a["_s"])
    tracks.sort(key=lambda t: -t["_s"])
    top = None
    if arts or tracks:
        if tracks and (not arts or tracks[0]["_s"] >= arts[0]["_s"]):
            top = {"type": "track", "id": tracks[0]["id"]}
        else:
            top = {"type": "artist", "id": arts[0]["id"]}
    for x in arts + tracks:
        x.pop("_s", None)
    res["top"] = top
    return res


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


_ARTIST_CACHE = {}
_ARTIST_LOCK = threading.Lock()


def artist_cached(kind, aid, fetch, ttl=1800):
    """Spotify artist data, kept for a while: artist pages ask for a lot, and asking again every few
    seconds (while songs download) got Rover rate-limited."""
    key = (kind, aid)
    with _ARTIST_LOCK:
        hit = _ARTIST_CACHE.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fetch()
    with _ARTIST_LOCK:
        _ARTIST_CACHE[key] = (time.time(), val)
        if len(_ARTIST_CACHE) > 200:
            for k, _v in sorted(_ARTIST_CACHE.items(), key=lambda kv: kv[1][0])[:50]:
                _ARTIST_CACHE.pop(k, None)
    return val


def artist_picture(name, aid=None):
    if not name:
        return None
    known = pic_index()["artists"]
    k = name.lower()
    if k not in known:
        try:
            # Deezer's photo of them (asking Spotify for every artist got Rover rate-limited); Spotify only if Deezer has none
            a = ss.deezer_find_artist(name)
            dz = a and (a.get("picture_xl") or a.get("picture_big"))
            url = dz if dz and "/artist//" not in dz else ""   # (Deezer's "no photo" picture has an empty name)
            if not url:
                c = cfg()
                sp = spotify(c) if spotify_ready(c) else None
                if sp and sp.logged_in:
                    try:
                        url = sp.artist_image(name, aid) or ""
                    except (ss.SpotifyBusy, ss.NeedLogin):
                        url = ""
            known[k] = url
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
        return self.send_path(p)

    def send_path(self, p):
        size = os.path.getsize(p)
        ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
        if p.lower().endswith(".flac"):
            ctype = "audio/flac"
        elif p.lower().endswith((".m4a", ".mp4", ".aac")):
            ctype = "audio/mp4"
        elif p.lower().endswith(".mp3"):
            ctype = "audio/mpeg"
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

    # ---------------------------------------------------------------- podcasts (only when switched on)
    def pod_stream(self, url):
        """An episode played straight from the show's server, passed through Rover so seeking works and plain-http
        feeds play too (Android won't let the page itself fetch those)."""
        if not url.startswith(("http://", "https://")):
            return self.send_error(404)
        hdr = dict(pods.UA)
        if self.headers.get("Range"):
            hdr["Range"] = self.headers["Range"]
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=20)
        except urllib.error.HTTPError as e:
            if e.code not in (200, 206):
                return self.send_error(e.code)
            r = e
        except Exception:
            return self.send_error(502)
        with r:
            status = getattr(r, "status", 200)
            rng = re.match(r"bytes=(\d+)-$", self.headers.get("Range") or "")
            total = int(r.headers.get("Content-Length") or 0)
            if status == 200 and rng and total:
                # the show's server ignored the seek: skip ahead here and answer with just that part, so seeking still works
                start = min(int(rng.group(1)), total)
                left = start
                try:
                    while left > 0:
                        got = r.read(min(256 * 1024, left))
                        if not got:
                            break
                        left -= len(got)
                except Exception:
                    return self.send_error(502)
                self.send_response(206)
                self.send_header("Content-Type", r.headers.get("Content-Type") or "audio/mpeg")
                self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
                self.send_header("Content-Length", str(total - start))
                self.send_header("Accept-Ranges", "bytes")
            else:
                self.send_response(status)
                for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                    if r.headers.get(h):
                        self.send_header(h, r.headers[h])
                if not r.headers.get("Accept-Ranges") and total:
                    self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            try:
                while True:
                    chunk = r.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def pod_get(self, what, q):
        if what == "meta":   # lists and your settings: no internet needed, works even with podcasts off
            return self.send_json({"settings": pods.settings(), "on": pods.on(), "genres": pods.GENRES,
                                   "countries": pods.COUNTRIES, "langs": pods.LANGS})
        if not pods.on():
            return self.send_json({"error": "Podcasts are switched off"}, 404)
        if what == "home":
            return self.send_json(pods.home())
        if what == "show":
            return self.send_json(pods.show_page(q.get("feed", "")))
        if what == "charts":
            shows = pods.lang_filter(pods.charts(q.get("genre", ""), q.get("cc") or None))
            return self.send_json({"shows": shows[:50], "following": list(pods.follows())})
        if what == "search":
            term = q.get("q", "").strip()
            if not term:
                return self.send_json({"shows": [], "episodes": []})
            try:
                found = pods.search(term)
            except pods.SearchBusy as e:
                return self.send_json({"error": str(e)}, 503)
            if found is None:   # you kept typing: a newer search is on its way
                return self.send_json({"stale": True})
            return self.send_json({"shows": found[0], "episodes": found[1], "following": list(pods.follows())})
        if what == "host":
            r = pods.host_page(q.get("name", ""))
            r["following"] = list(pods.follows())
            return self.send_json(r)
        if what == "downloads":
            shows = {f: {"title": x.get("title", ""), "img": bool(x.get("file"))} for f, x in pods._data().get("dlshows", {}).items()}
            return self.send_json({"episodes": pods.downloads_list(), "bytes": pods.disk_used(), "shows": shows})
        if what == "dlshow":   # a show's page from what's downloaded (works offline)
            return self.send_json(pods.dl_show(q.get("feed", "")))
        if what in ("showimg", "epimg"):   # a show's or a downloaded episode's picture, kept with the downloads
            p = pods.show_img_path(q.get("feed", "")) if what == "showimg" else pods.ep_img_path(q.get("e", ""))
            if not p:   # not kept (yet): the picture from the internet, unless offline
                x = (pods._data()["downloads"].get(q.get("e", "")) or {}) if what == "epimg" else {}
                u = x.get("image", "")
                if u and not pods.offline():
                    self.send_response(302)
                    self.send_header("Location", u if u.startswith("https://") else "/api/pod/img?u=" + urllib.parse.quote(u, safe=""))
                    self.end_headers()
                    return
                return self.send_error(404)
            with open(p, "rb") as fh:
                data = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(data)
            return
        if what == "media":
            p = pods.downloaded(q.get("e", ""))
            if not p and pods.offline():
                return self.send_json({"error": "You're offline. Only downloaded episodes play."}, 503)
            return self.send_path(p) if p else self.pod_stream(q.get("u", ""))
        if what == "img":   # a show's picture from a plain-http address
            u = q.get("u", "")
            if not u.startswith(("http://", "https://")) or pods.offline():
                return self.send_error(404)
            try:
                with urllib.request.urlopen(urllib.request.Request(u, headers=pods.UA), timeout=12) as r:
                    data, ctype = r.read(4_000_000), r.headers.get("Content-Type") or "image/jpeg"
            except Exception:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "max-age=604800")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        return self.send_error(404)

    def pod_post(self, what, data):
        if what == "choose":   # the first-start question: on (starts straight away) or not interested
            yes = bool(data.get("on"))
            ch = {"enabled": yes}
            s = pods.settings()
            if yes and not s.get("langs") and data.get("lang"):
                ch["langs"] = [str(data["lang"])[:2].lower()]
            if yes and not s.get("country") and data.get("country"):
                ch["country"] = str(data["country"])[:2].lower()
            pods.save_settings(ch)
            if yes:
                pods.start()
            return self.send_json({"ok": True, "on": pods.on()})
        if what == "settings":   # switching podcasts on or off takes effect when Rover restarts
            keep = {k: v for k, v in data.items() if k in pods.DEFAULTS}
            if "langs" in keep:
                keep["langs"] = [str(x)[:3].lower() for x in keep["langs"]][:12]
            s = pods.settings()
            if "enabled" in keep and keep["enabled"] and not s.get("langs") and data.get("lang"):
                keep["langs"] = [str(data["lang"])[:2].lower()]
            if "enabled" in keep and keep["enabled"] and not s.get("country") and data.get("country"):
                keep["country"] = str(data["country"])[:2].lower()
            s = pods.save_settings(keep)
            return self.send_json({"settings": s, "restart": bool(s.get("enabled")) != pods.on()})
        if not pods.on():
            return self.send_json({"error": "Podcasts are switched off"}, 404)
        if what == "follow":
            pods.follow(data.get("show") or {}, bool(data.get("on")))
            return self.send_json({"ok": True})
        if what == "auto":
            pods.set_auto(data.get("feed", ""), bool(data.get("on")))
            return self.send_json({"ok": True})
        if what == "download":
            pods.download(data.get("ep") or {})
            return self.send_json({"ok": True})
        if what == "remove":
            pods.remove_download(data.get("id", ""))
            return self.send_json({"ok": True})
        if what == "played":
            pods.played(data.get("id", ""), bool(data.get("played", True)))
            return self.send_json({"ok": True})
        if what == "delete_all":
            pods.delete_all_downloads()
            return self.send_json({"ok": True})
        return self.send_error(404)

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
                sp = spotify(c) if spotify_ready(c) else None
                return self.send_json({
                    "configured": is_configured(c),
                    "spotify_ready": spotify_ready(c),            # a Spotify Client ID is set, so logging in can work
                    "spotify_skip": bool(c["spotify"].get("skip")),   # you chose to use Rover without Spotify
                    "deezer_user": c.get("deezer", {}).get("user_name", "") if c.get("deezer", {}).get("user") else "",
                    "logged_in": bool(sp and sp.logged_in),
                    "login_error": (sp.login_result.get("error") if sp else None),
                    "spotify_reconnect": bool(sp and sp.needs_reconnect),
                    "spotify_busy": spotify_busy_text(sp),   # Spotify limiting requests: what to tell you (empty when it isn't)
                    "pods": {"on": pods.on(), "ask": pods.settings().get("enabled") is None,
                             "enabled": bool(pods.settings().get("enabled")),
                             "dl": {k: round(v, 2) for k, v in list(pods.PROGRESS.items())} if pods.on() else {}},
                    **engine().snapshot(),
                })
            if path == "/api/deezer_home":
                # the Playlists tab without Spotify: your public Deezer playlists (if you added your profile) and Deezer's popular ones
                c = cfg()
                uid = c.get("deezer", {}).get("user", "")
                out = {"mine": [], "chart": [], "user": c.get("deezer", {}).get("user_name", "") if uid else ""}
                try:
                    out["mine"] = artist_cached("dzuser", uid, lambda: ss.deezer_user_playlists(uid), ttl=300) if uid else []
                except Exception:
                    out["mine_error"] = True
                try:
                    out["chart"] = artist_cached("dzchart", "0", ss.deezer_chart_playlists, ttl=3600)
                except Exception:
                    out["chart_error"] = True
                e = engine()
                for p in out["mine"] + out["chart"]:
                    p["saved"] = e.saved_count(p["id"]); p["of"] = e.song_total(p["id"]); p["auto"] = False
                return self.send_json(out)
            if path == "/api/playlists":
                c = cfg()
                sp = spotify(c)
                try:
                    engine().poke_auto()   # opening your playlists also checks auto-download playlists for new songs
                except Exception:
                    pass
                stale = False
                if PLAYLIST_CACHE["data"] is None or time.time() - PLAYLIST_CACHE["at"] > 120 \
                        or "refresh" in self.path:
                    try:
                        raw = sp.my_playlists()
                        PLAYLIST_CACHE.update(at=time.time(), data=raw)
                        ss.write_json_atomically(PLAYLIST_CACHE_FILE, raw)
                    except (ss.SpotifyOffline, ss.NeedLogin, ss.SpotifyBusy):
                        # offline, Spotify wants a fresh login, or it's limiting requests: show the last list we had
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
                        try:
                            engine().auto_saw("liked", LIKED_CACHE["data"])   # new liked songs queue straight away
                        except Exception:
                            pass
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
            if path.startswith("/api/pod/"):
                return self.pod_get(path[9:], q)
            if path == "/api/song_playlists":   # the song menu's "View inclusions": which playlists have this song
                return self.send_json({"playlists": engine().playlists_with(q.get("f", ""))})
            if path == "/api/albums":
                return self.send_json(spotify().search_albums(q.get("q", "")) if q.get("q", "").strip() else [])
            if path == "/api/lyrics_dl":
                return self.send_json({"on": lyrics_dl_on()})
            if path == "/api/suggest":   # songs that might suit one of your playlists (similar artists' popular songs, from Deezer)
                return self.send_json({"songs": playlist_suggestions(q.get("name", ""), int(q.get("seed") or 0))})
            if path == "/api/cover_search":   # Change cover: covers that might belong to this song
                artist, title, album = q.get("artist", ""), q.get("title", ""), q.get("album", "")
                text = q.get("q", "").strip()   # your own search (Change cover › search for more)
                out = []
                if text:
                    try:
                        out += spotify().cover_search(text)
                    except Exception:
                        pass
                    try:
                        for al in (dz_get("/search/album?" + urllib.parse.urlencode({"q": text, "limit": 9})).get("data") or []):
                            if al.get("cover_xl"):
                                out.append({"url": al["cover_xl"], "w": 1000, "h": 1000, "source": "Deezer", "label": al.get("title") or ""})
                    except Exception:
                        pass
                    return self.send_json({"covers": out[:18], "min": int((cfg().get("art") or {}).get("min_size") or 500)})
                try:
                    out += spotify().cover_choices(artist, title, album)
                except Exception:
                    pass
                try:
                    seen = set()
                    for t in (dz_get("/search?" + urllib.parse.urlencode({"q": f"{artist} {title}", "limit": 10})).get("data") or []):
                        al = t.get("album") or {}
                        if al.get("id") in seen or not al.get("cover_xl"):
                            continue
                        seen.add(al.get("id"))
                        out.append({"url": al["cover_xl"], "w": 1000, "h": 1000, "source": "Deezer", "label": al.get("title") or ""})
                        if len(seen) >= 3:
                            break
                except Exception:
                    pass
                return self.send_json({"covers": out[:6], "min": int((cfg().get("art") or {}).get("min_size") or 500)})
            if path == "/api/img":   # a cover picture from Spotify or Deezer, passed through so the app can resize it
                u = q.get("u", "")
                host = urllib.parse.urlparse(u).hostname or ""
                if not (u.startswith("https://") and (host.endswith("scdn.co") or host.endswith("dzcdn.net") or host.endswith("spotifycdn.com"))):
                    return self.send_error(404)
                data = ss.fetch(u)
                self.send_response(200)
                self.send_header("Content-Type", "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/lyrics":
                try:
                    return self.send_json(song_lyrics(library_file(q.get("f")), q.get("artist", ""), q.get("title", ""),
                                                      q.get("album", ""), float(q.get("dur") or 0)))
                except Exception as e:
                    return self.send_json({"error": f"Couldn't get lyrics ({e})"})
            if path == "/api/preview":   # a free 30-second preview from Deezer
                try:
                    url = dz_preview(q)
                except Exception:
                    return self.send_json({"url": None, "error": "offline"}, 503)
                return self.send_json({"url": url})
            if path == "/api/search":
                if not q.get("q", "").strip():
                    return self.send_json({"artists": [], "albums": [], "tracks": []})
                # from Spotify if you're logged in; from Deezer if you use Rover without Spotify, or Spotify is busy
                c = cfg()
                sp = spotify(c) if spotify_ready(c) else None
                if sp and sp.logged_in:
                    try:
                        raw = sp.search(q["q"])
                    except (ss.SpotifyBusy, ss.NeedLogin):
                        raw = ss.deezer_search(q["q"])
                else:
                    raw = ss.deezer_search(q["q"])
                src = raw.pop("source", "spotify")
                res = rank_search(q["q"].strip(), raw)
                res["source"] = src
                e = engine()
                with e.lock:
                    for t in res["tracks"]:
                        k = e.library.find(ss.Track(id=t["id"], title=t["title"], artists=t["artists"],
                                                    album=t["album"], duration=t["duration"], art_url=None))
                        t["file"] = e.library.path_for(k) if k else None
                return self.send_json(res)
            if path == "/api/artist":
                # the artist and their albums (kept for 30 minutes, so going back and forth asks Spotify nothing).
                # Spotify busy or unreachable: the same page from Deezer instead
                aid, name = q["id"], q.get("name", "").strip()
                if aid.startswith("dzar"):
                    return self.send_json(artist_cached("dzartist", aid, lambda: ss.deezer_artist("", aid[4:])))
                if aid.startswith("dzq:"):   # opened by name while Spotify couldn't be asked
                    return self.send_json(artist_cached("dzartist:" + aid[4:].lower(), aid, lambda: ss.deezer_artist(aid[4:], keep_id=aid)))
                try:
                    a = artist_cached("artist", aid, lambda: spotify().artist(aid))
                except Exception as err:
                    if not name:
                        raise
                    try:
                        a = artist_cached("dzartist:" + name.lower(), aid, lambda: ss.deezer_artist(name, keep_id=aid))
                    except Exception:
                        raise err
                return self.send_json(a)
            if path == "/api/artist_popular":
                # their popular songs, asked separately (it's the slowest part), with which ones you already have
                aid, name, dz = q.get("id", ""), q.get("name", "").strip(), q.get("dz", "").strip()
                if aid.startswith("dzar") and not dz:
                    dz = aid[4:]
                if dz:   # an artist page that came from Deezer
                    top = artist_cached("dzpopular", dz, lambda: ss.deezer_artist_popular(dz))
                else:
                    if not name:
                        return self.send_json({"error": "name"}, 400)
                    try:
                        top = artist_cached("popular", aid, lambda: spotify().artist_popular(aid, name))
                    except Exception as err:
                        try:
                            f = ss.deezer_find_artist(name)
                            top = artist_cached("dzpopular", str(f["id"]), lambda: ss.deezer_artist_popular(f["id"])) if f else []
                        except Exception:
                            raise err
                top = [dict(t) for t in top]
                e = engine()
                with e.lock:
                    for t in top:
                        k = e.library.find(ss.Track(id=t["id"], title=t["title"], artists=t["artists"],
                                                    album=t["album"], duration=t["duration"], art_url=None))
                        t["file"] = e.library.path_for(k) if k else None
                return self.send_json({"id": aid, "popular": top})
            if path == "/api/search_playlists":
                # public playlists for Search: people's Spotify playlists, plus Deezer's (editorial ones and charts too)
                # page (0, 1, 2…) is for the full-screen list, which loads more as you scroll
                term = q.get("q", "").strip()
                page = max(0, min(20, int(q.get("page", 0) or 0)))
                out = {"spotify": [], "deezer": []}
                if term:
                    try:
                        out["spotify"] = spotify().search_playlists(term, page * 10)
                    except Exception:
                        pass
                    try:
                        for p in (dz_get("/search/playlist?" + urllib.parse.urlencode({"q": term, "limit": 10, "index": page * 10})).get("data") or []):
                            if p and p.get("id") and (p.get("nb_tracks") or 0) > 0:
                                out["deezer"].append({"id": f"dz:{p['id']}", "name": p.get("title") or "",
                                                      "owner": (p.get("user") or {}).get("name") or "Deezer",
                                                      "image": p.get("picture_medium") or p.get("picture") or "",
                                                      "total": p.get("nb_tracks") or 0, "source": "deezer"})
                    except Exception:
                        pass
                return self.send_json(out)
            if path == "/api/playlist_preview":
                # the playlist's songs (Spotify, or a public Deezer playlist from Search), before any test search or download
                if q["id"].startswith("dz:"):
                    tracks = ss.deezer_playlist_tracks(q["id"])
                else:
                    sp = spotify()
                    tracks = sp.playlist_tracks(q["id"])
                e = engine()
                try:
                    e.auto_saw(q["id"], tracks)   # opened an auto-download playlist: queue anything new right now
                except Exception:
                    pass
                out = []
                with e.lock:
                    e.library.remember_tracks(q["id"], tracks)
                    for t in tracks:
                        k = e.library.find(t)
                        out.append({"id": t.id, "alist": list(t.artists), "title": t.title, "artists": ", ".join(t.artists), "album": t.album,
                                    "album_id": getattr(t, "album_id", "") or "", "artist_ids": list(getattr(t, "artist_ids", None) or []),
                                    "duration": t.duration, "image": t.thumb or t.art_url,
                                    "file": e.library.path_for(k) if k else None})
                return self.send_json({"tracks": out, "auto": q["id"] in e.auto_ids(), "auto_status": e.auto_status(q["id"]),
                                       "auto_ok": not q["id"].startswith("dz:")})   # auto-download watches Spotify playlists only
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
            if path == "/api/find_album":   # "Go to album" for a song whose album id isn't known: found by name
                name, artist = q.get("name", "").strip(), q.get("artist", "").strip()
                song = q.get("track", "").strip()
                if not name and song:   # a song without an album tag: its album from Deezer (no login, no Spotify requests)
                    try:
                        want = ss.norm(ss.clean_title(song))
                        for x in (ss.deezer_search(f"{artist} {song}").get("tracks") or [])[:10]:
                            if ss.norm(ss.clean_title(x.get("title") or "")) == want and x.get("album_id"):
                                return self.send_json({"id": x["album_id"], "name": x.get("album") or ""})
                    except Exception:
                        pass
                    return self.send_json({"id": ""})
                c = cfg()
                sp = spotify(c) if spotify_ready(c) else None
                if sp and sp.logged_in:
                    try:
                        found = sp.search(f'album:"{name}" artist:"{artist}"')["albums"] or sp.search(f"{name} {artist}")["albums"]
                        want = ss.norm(ss.clean_title(name))
                        hit = next((a for a in found if ss.norm(ss.clean_title(a["name"])) == want), None)
                        if hit:
                            return self.send_json({"id": hit["id"]})
                    except Exception:
                        pass
                try:
                    dz = ss.deezer_find_album(name, artist)
                except Exception:
                    dz = None
                return self.send_json({"id": f"dz{dz}" if dz else ""})
            if path == "/api/album":
                if q["id"].startswith("dz"):   # an album from a Deezer artist page: the same page, from Deezer
                    card, tracks = ss.deezer_album(q["id"])
                    e = engine()
                    with e.lock:
                        saved = [bool(e.library.find(t)) for t in tracks]
                    return self.send_json({**card, "tracks": [{"id": t.id, "artist_ids": list(getattr(t, "artist_ids", None) or []), "title": t.title, "artists": ", ".join(t.artists), "duration": t.duration,
                                                               "saved": s} for t, s in zip(tracks, saved)]})
                sp = spotify()
                try:
                    raw = sp.album(q["id"])
                    tracks = sp.album_tracks(q["id"])
                except Exception as err:   # Spotify busy or unreachable: the same album from Deezer, found by name
                    dzid = None
                    try:
                        if q.get("name"):
                            dzid = ss.deezer_find_album(q["name"], q.get("artist", ""))
                    except Exception:
                        dzid = None
                    if not dzid:
                        raise err
                    card, tracks = ss.deezer_album(dzid)
                    e = engine()
                    with e.lock:
                        saved = [bool(e.library.find(t)) for t in tracks]
                    return self.send_json({**card, "tracks": [{"id": t.id, "artist_ids": list(getattr(t, "artist_ids", None) or []), "title": t.title, "artists": ", ".join(t.artists), "duration": t.duration,
                                                               "saved": s} for t, s in zip(tracks, saved)]})
                e = engine()
                with e.lock:
                    saved = [bool(e.library.find(t)) for t in tracks]
                return self.send_json({**sp._album_card(raw),
                    "label": raw.get("label", ""), "date": raw.get("release_date", ""),
                    "tracks": [{"id": t.id, "artist_ids": list(getattr(t, "artist_ids", None) or []), "title": t.title, "artists": ", ".join(t.artists), "duration": t.duration,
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
        except ss.SpotifyBusy as e:
            self.send_json({"error": str(e)}, 503)
        except ss.SpotifyOffline:
            self.send_json({"error": "offline"}, 503)
        except Exception as e:
            log_error(self.path, e)
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            data = self.body()
            if path.startswith("/api/pod/"):
                return self.pod_post(path[9:], data)
            if path == "/api/login":
                url = spotify().begin_login(return_to="spotseek://login" if ss.IN_APP else APP_URL)
                return self.send_json({"url": url})
            if path == "/api/logout":
                spotify().logout()
                PLAYLIST_CACHE["data"] = None
                LIKED_CACHE["data"] = None
                return self.send_json({"ok": True})
            if path == "/api/foryou":
                seeds = [str(x) for x in (data.get("seeds") or []) if x][:3]
                lib = engine().library

                def owned(artist, title):
                    k = eng.song_key(artist, title)
                    return k in lib.songs and lib._alive(k)
                try:
                    rows, failed = foryou(seeds, owned)
                    return self.send_json({"rows": rows, "partial": failed})
                except Exception as e:
                    return self.send_json({"rows": [], "error": str(e)}, 503)
            if path == "/api/start":
                ok = engine().add_playlist(data["id"], data["name"], data.get("image"),
                                           bool(data.get("dry_run")), bool(data.get("from_test")),
                                           data.get("only") or None, one=data.get("track"), add_to=data.get("add_to") or None)
                return self.send_json({"ok": ok}, 200 if ok else 409)
            if path == "/api/redownload":   # get a song again from someone else (it was censored, wrong version...)
                p = library_file(data.get("f"))
                reason = data.get("reason") if data.get("reason") in ("censored", "version", "quality", "broken", "wrong_song", "wrong_artist", "other") else "other"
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
            if path == "/api/lyrics_dl":   # Settings › Download lyrics with songs where possible
                os.makedirs(eng.DATA_DIR, exist_ok=True)
                ss.write_json_atomically(os.path.join(eng.DATA_DIR, "lyrics_dl.json"), {"on": bool(data.get("on"))})
                return self.send_json({"ok": True, "on": lyrics_dl_on()})
            if path == "/api/offline":   # Settings › Offline mode
                # music: on / auto_music; podcasts: pods_on / auto_pods (each optional)
                kw = {k: bool(data[k]) for k in ("on", "pods_on", "auto_music", "auto_pods") if k in data}
                if "auto" in data:   # the earlier single choice (off / all / music / pods)
                    a = str(data.get("auto"))
                    kw.update(auto_music=a in ("all", "music"), auto_pods=a in ("all", "pods"))
                engine().set_offline(**kw)
                e = engine()
                return self.send_json({"ok": True, "on": e.offline_manual, "pods_on": e.pods_manual, "auto": e.auto_offline})
            if path == "/api/network":
                # the Android app: the phone switched between Wi-Fi and mobile data
                engine().set_network(bool(data.get("mobile")))
                return self.send_json({"ok": True})
            if path == "/api/auto":
                engine().set_auto(data["id"], data.get("name", ""), data.get("image"), bool(data.get("on")))
                return self.send_json({"ok": True, "on": bool(data.get("on"))})
            if path == "/api/set_cover":   # Change cover: a square picture the app has already cropped and sized
                pth = library_file(data.get("f"))
                img = base64.b64decode((data.get("data") or "").split(",", 1)[-1] or b"")
                if not pth or len(img) < 500 or not (img[:3] == b"\xff\xd8\xff" or img[:4] == b"\x89PNG"):
                    return self.send_json({"error": "That picture couldn't be used."}, 400)
                ss.embed_art(pth, img)
                return self.send_json({"ok": True})
            if path == "/api/album_choice":   # no one had the whole album: what you'd like to do
                ok = engine().album_choice(data.get("id", ""), data.get("choice", ""))
                return self.send_json({"ok": bool(ok)})
            if path == "/api/stop":
                engine().stop_playlist(data["id"])
                return self.send_json({"ok": True})
            if path == "/api/dismiss":
                engine().dismiss(data["id"])
                return self.send_json({"ok": True})
            if path == "/api/settings":
                return self.send_json(settings_out(settings_in(data)))
            if path == "/api/spotify_skip":   # "Use without Spotify" (or, false: you want to log in after all)
                c = cfg()
                c["spotify"]["skip"] = bool(data.get("skip"))
                save_config(c)
                return self.send_json({"ok": True})
            if path == "/api/deezer_profile":   # your Deezer profile for Playlists (a link, its number or your name; empty removes it)
                c = cfg()
                c.setdefault("deezer", {})
                text = str(data.get("profile", "")).strip()
                if not text:
                    c["deezer"].update(user="", user_name="")
                    save_config(c)
                    return self.send_json({"ok": True, "name": ""})
                try:
                    u = ss.deezer_user_find(text)
                except Exception:
                    return self.send_json({"error": "Couldn't find that Deezer profile. Paste the link to your profile (Deezer › your profile › Share)."}, 400)
                c["deezer"].update(user=u["id"], user_name=u["name"])
                save_config(c)
                with _ARTIST_LOCK:
                    _ARTIST_CACHE.pop(("dzuser", u["id"]), None)
                return self.send_json({"ok": True, "name": u["name"]})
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
        except ss.SpotifyBusy as e:
            self.send_json({"error": str(e)}, 503)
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


def lyrics_dl_on():
    """Settings › Download lyrics with songs where possible (on unless switched off)."""
    try:
        return ss.read_json_safely(os.path.join(eng.DATA_DIR, "lyrics_dl.json"), {}).get("on", True)
    except Exception:
        return True


def save_lyrics_for(path):
    """Fetch a downloaded song's lyrics and keep them on the phone: timed ones as an .lrc file beside the song
    (marked with the length they were timed to, so a swapped-in live version won't use them), the rest in Rover's
    lyrics store. Either way they're there offline."""
    lrc = os.path.splitext(path)[0] + ".lrc"
    if os.path.exists(lrc):
        return True
    try:
        import mutagen
        f = mutagen.File(path); dur = f.info.length
        tags = getattr(f, "tags", None) or {}
    except Exception:
        return False
    stem = os.path.splitext(os.path.basename(path))[0]
    def tag(*keys):
        for k in keys:
            try:
                v = tags.get(k)
                v = v[0] if isinstance(v, (list, tuple)) else getattr(v, "text", v)
                v = v[0] if isinstance(v, (list, tuple)) else v
                if v:
                    return str(v)
            except Exception:
                pass
        return ""
    artist = tag("artist", "ARTIST", "TPE1", "\xa9ART") or (stem.split(" - ", 1)[0] if " - " in stem else "")
    title = tag("title", "TITLE", "TIT2", "\xa9nam") or (stem.split(" - ", 1)[1] if " - " in stem else stem)
    album = tag("album", "ALBUM", "TALB", "\xa9alb")
    r = song_lyrics(path, artist, title, album, dur)
    if r.get("synced") and r.get("source") == "lrclib":
        m, sec = divmod(int(round(r.get("len") or dur)), 60)
        try:
            with open(lrc, "w", encoding="utf-8") as fh:
                fh.write(f"[ar:{artist}]\n[ti:{title}]\n[length: {m}:{sec:02d}]\n" + r["synced"].strip() + "\n")
        except OSError:
            pass
    return True


def lyrics_keeper():
    """In the background, while online and the setting is on: save lyrics for every downloaded song that has none
    saved yet, a few at a time, so new downloads get theirs shortly after they arrive."""
    time.sleep(40)
    while True:
        try:
            e = engine()
            if lyrics_dl_on() and not e.offline:
                with e.lock:
                    paths = [v.get("path") for v in e.library.songs.values() if v.get("path")]
                tried = ss.read_json_safely(os.path.join(eng.DATA_DIR, "lyrics_tried.json"), {})
                done = 0
                for pth in paths:
                    if done >= 40:
                        break
                    if not os.path.isfile(pth) or os.path.exists(os.path.splitext(pth)[0] + ".lrc"):
                        continue
                    if tried.get(pth, 0) > time.time() - 3 * 86400:
                        continue   # looked recently (none timed, or saved in the lyrics store)
                    try:
                        save_lyrics_for(pth)
                    except Exception:
                        break      # offline: try again next round
                    tried[pth] = time.time(); done += 1
                    time.sleep(1)
                ss.write_json_atomically(os.path.join(eng.DATA_DIR, "lyrics_tried.json"), tried)
        except Exception:
            pass
        time.sleep(5 * 60)


def offline_keeper():
    """In the background, while online: save a picture of every artist you have a song by, and the
    release date of every album you have a song from, so both still show when you're offline.
    Each is only looked up once; a failed lookup (offline) just waits for the next round."""
    ss.DZ_BG.on = True   # background: a smaller share of Deezer's limit, so what's on screen always comes first
    time.sleep(20)
    while True:
        try:
            c = cfg()
            logged = spotify_ready(c) and spotify(c).logged_in
            if is_configured(c) and not engine().offline:
                e = engine()
                with e.lock:
                    songs = list(e.library.songs.items())
                # artist pictures (the same ones the Artists page shows), kept on the phone
                names, seen = [], set()
                for k, v in songs:
                    stem = os.path.splitext(os.path.basename(v.get("path") or ""))[0]
                    for n in (v.get("artists") or [stem.split(" - ", 1)[0] if " - " in stem else ""])[:3]:
                        if n and n.lower() not in seen:
                            seen.add(n.lower()); names.append((n, v.get("artist_id") if n == (v.get("artists") or [n])[0] else None))
                known = pic_index()["artists"]
                for n, aid in names:
                    p = os.path.join(PIC_DIR, hashlib.sha1((known.get(n.lower()) or "-").encode()).hexdigest() + ".jpg")
                    if known.get(n.lower()) == "" or os.path.exists(p):
                        continue   # no picture exists, or it's already saved
                    if artist_picture(n, aid) is None and n.lower() not in known:
                        break      # offline: try again next round
                    time.sleep(0.4)
                # complete albums get their official cover in every song, once (from Deezer: 1000×1000, and no Spotify)
                if not os.path.exists(os.path.join(eng.DATA_DIR, "no_official_art")):
                    albums = {}
                    for k, v in songs:
                        if v.get("album") and v.get("path") and os.path.isfile(v["path"]):
                            stem = os.path.splitext(os.path.basename(v["path"]))[0]
                            artist = (v.get("artists") or [stem.split(" - ", 1)[0] if " - " in stem else ""])[0]
                            albums.setdefault((v["album"], artist), []).append(v)
                    done_art = pic_index().setdefault("official_art", {})
                    for (album, artist), vs in list(albums.items())[:200]:
                        tk = (album + "|" + artist).lower()
                        total = max([int(x.get("album_total") or 0) for x in vs] + [0])
                        if done_art.get(tk) or not total or len(vs) < total:
                            continue   # already done, or not complete
                        try:
                            info = ss.deezer_album_info(album, artist)
                            url = info and info.get("cover")
                        except Exception:
                            break      # offline
                        done_art[tk] = url or "-"
                        if url:
                            try:
                                img = ss.fetch(url)
                                for x in vs:
                                    try:
                                        ss.embed_art(x["path"], img)
                                    except Exception:
                                        pass
                            except Exception:
                                done_art.pop(tk, None)
                        time.sleep(0.4)
                    save_pic_index()
                # album release dates for songs that don't have one yet
                todo = {}
                for k, v in songs:
                    if v.get("album") and not v.get("album_date"):
                        stem = os.path.splitext(os.path.basename(v.get("path") or ""))[0]
                        artist = (v.get("artists") or [stem.split(" - ", 1)[0] if " - " in stem else ""])[0]
                        todo.setdefault((v["album"], artist), []).append(k)
                tried = pic_index().setdefault("dates_tried", {})
                for (album, artist), keys in list(todo.items())[:60]:   # (from Deezer: no Spotify in the background)
                    tk = (album + "|" + artist).lower()
                    if tried.get(tk, 0) > time.time() - 7 * 86400:
                        continue   # looked for it recently and Spotify didn't know it
                    try:
                        info = ss.deezer_album_info(album, artist)
                        d = info and info.get("date")
                    except Exception:
                        break      # offline
                    tried[tk] = time.time()
                    if d:
                        with e.lock:
                            for k in keys:
                                if k in e.library.songs:
                                    e.library.songs[k]["album_date"] = d
                            e.library.save()
                    time.sleep(0.4)
                save_pic_index()
        except Exception:
            pass
        time.sleep(30 * 60)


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
    threading.Thread(target=offline_keeper, daemon=True).start()
    pods.engine_ref = engine
    if pods.settings().get("enabled"):   # podcasts only run when they're switched on
        pods.start()
    threading.Thread(target=lyrics_keeper, daemon=True).start()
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
