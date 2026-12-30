"""Podcasts for Rover. Entirely optional: nothing in here runs, and no request is made, unless podcasts are
switched on (start() is only called then, and every endpoint checks it).

Shows and charts come from Apple's free podcast directory (no account). Episodes stream or download straight
from each show's own feed. Downloads live in Rover's own data folder, never in your music folder, so they
don't show up among your songs.
"""
import concurrent.futures
import hashlib
import html
import json
import os
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import spotseek as ss

DIR = os.path.join(ss.DATA_HOME, "data", "podcasts")
FILES = os.path.join(DIR, "episodes")
SETTINGS_PATH = os.path.join(DIR, "settings.json")
DATA_PATH = os.path.join(DIR, "data.json")
UA = {"User-Agent": "Rover/2 (podcast app; +https://github.com/thebigpimpchimp/rover)"}

DEFAULTS = {"enabled": None, "langs": [], "country": "", "auto_wifi": True, "keep": 3,
            "remove_played": True, "skip_back": 15, "skip_fwd": 30}

# Apple's podcast categories (the ids its charts use)
GENRES = [("1489", "News"), ("1303", "Comedy"), ("1324", "Society & Culture"), ("1488", "True Crime"), ("1545", "Sports"),
          ("1321", "Business"), ("1533", "Science"), ("1487", "History"), ("1512", "Health & Fitness"), ("1318", "Technology"),
          ("1309", "TV & Film"), ("1310", "Music"), ("1301", "Arts"), ("1304", "Education"), ("1483", "Fiction"),
          ("1502", "Leisure"), ("1305", "Kids & Family"), ("1314", "Religion & Spirituality"), ("1511", "Government")]
COUNTRIES = [("gb", "United Kingdom"), ("us", "United States"), ("ie", "Ireland"), ("ca", "Canada"), ("au", "Australia"),
             ("nz", "New Zealand"), ("za", "South Africa"), ("in", "India"), ("de", "Germany"), ("at", "Austria"),
             ("ch", "Switzerland"), ("fr", "France"), ("be", "Belgium"), ("nl", "Netherlands"), ("es", "Spain"),
             ("mx", "Mexico"), ("ar", "Argentina"), ("co", "Colombia"), ("cl", "Chile"), ("it", "Italy"), ("pt", "Portugal"),
             ("br", "Brazil"), ("se", "Sweden"), ("no", "Norway"), ("dk", "Denmark"), ("fi", "Finland"), ("pl", "Poland"),
             ("cz", "Czechia"), ("tr", "Turkey"), ("jp", "Japan"), ("kr", "South Korea"), ("sg", "Singapore"), ("ph", "Philippines")]
LANGS = [("en", "English"), ("es", "Spanish"), ("fr", "French"), ("de", "German"), ("it", "Italian"), ("pt", "Portuguese"),
         ("nl", "Dutch"), ("sv", "Swedish"), ("no", "Norwegian"), ("da", "Danish"), ("fi", "Finnish"), ("pl", "Polish"),
         ("cs", "Czech"), ("tr", "Turkish"), ("ru", "Russian"), ("uk", "Ukrainian"), ("ar", "Arabic"), ("hi", "Hindi"),
         ("ja", "Japanese"), ("ko", "Korean"), ("zh", "Chinese")]

_lock = threading.RLock()
_feeds = {}          # feed url -> (time, parsed)
_apple = {}          # Apple request -> (time, data)
_started = False     # podcasts were on when Rover started (switching needs a restart)
_dl_queue = []
_dl_wake = threading.Event()
PROGRESS = {}        # episode id -> 0..1 while downloading
engine_ref = None    # set by the server: to know when you're on mobile data


# ---------------------------------------------------------------- settings and saved data
def _read(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def settings():
    s = dict(DEFAULTS)
    s.update(_read(SETTINGS_PATH, {}))
    return s


def save_settings(changes):
    with _lock:
        s = settings()
        for k, v in changes.items():
            if k in DEFAULTS:
                s[k] = v
        _write(SETTINGS_PATH, s)
        return s


def _data():
    d = _read(DATA_PATH, {})
    for k, v in (("follows", {}), ("downloads", {}), ("played", []), ("langs", {})):
        d.setdefault(k, v)
    return d


def _save(d):
    _write(DATA_PATH, d)


def on():
    """Podcasts are running (they were on when Rover started, or you turned them on at the first-start question)."""
    return _started


# ---------------------------------------------------------------- web requests
def offline():
    """Offline mode for podcasts (Settings › Downloads): only what's downloaded plays; nothing is fetched."""
    try:
        return bool(engine_ref and getattr(engine_ref(), "pods_offline", False))
    except Exception:
        return False


def _get(url, timeout=15, limit=12 * 1024 * 1024):
    if offline() and not url.startswith("http://127.0.0.1"):
        raise OSError("You're offline")
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit)


class SearchBusy(Exception):
    pass


class Overtaken(Exception):
    pass


_asks = []   # when Apple's search/lookup was last asked (it allows about 20 a minute)


def _apple_slot(still=None):
    """Wait for room under Apple's limit (search as you type can ask often). Gives up if a newer search
    has come in meanwhile, or if the wait would be long."""
    while True:
        with _lock:
            now = time.time()
            _asks[:] = [t for t in _asks if now - t < 60]
            if len(_asks) < 18:
                _asks.append(now)
                return
            wait = 60 - (now - _asks[0]) + 0.05
        if wait > 8:
            raise SearchBusy("Too many requests to Apple. Try again in a few seconds.")
        if still and not still():
            raise Overtaken()
        time.sleep(min(wait, 0.5))


def _json(url, ttl=3600, still=None):
    now = time.time()
    with _lock:
        hit = _apple.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
    if "itunes.apple.com/search" in url or "itunes.apple.com/lookup" in url:
        _apple_slot(still)
        if still and not still():
            raise Overtaken()
    data = json.loads(_get(url).decode("utf-8", "replace"))
    with _lock:
        _apple[url] = (now, data)
        if len(_apple) > 300:
            for k in sorted(_apple, key=lambda k: _apple[k][0])[:100]:
                _apple.pop(k, None)
    return data


def country():
    return (settings().get("country") or "gb").lower()


def eid(feed, guid):
    return hashlib.sha1(f"{feed}\n{guid}".encode()).hexdigest()[:16]


def _txt(s, n=0):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n].rstrip() + "…" if n and len(s) > n else s


# ---------------------------------------------------------------- Apple's directory
def _show_from_apple(r):
    feed = r.get("feedUrl") or ""
    gids = [g for g in (r.get("genreIds") or []) if g != "26"]
    return {"feed": feed, "apple_id": str(r.get("collectionId") or r.get("trackId") or ""),
            "title": r.get("collectionName") or r.get("trackName") or "", "author": r.get("artistName") or "",
            "image": r.get("artworkUrl600") or r.get("artworkUrl100") or "", "genre": r.get("primaryGenreName") or "",
            "genre_id": gids[0] if gids else "", "count": r.get("trackCount") or 0}


def lookup(ids):
    """Apple ids -> shows (with their feeds). Asked in batches."""
    out = {}
    ids = [i for i in ids if i]
    for i in range(0, len(ids), 100):
        q = urllib.parse.urlencode({"id": ",".join(ids[i:i + 100]), "entity": "podcast", "country": country()})
        for r in (_json("https://itunes.apple.com/lookup?" + q, 86400).get("results") or []):
            s = _show_from_apple(r)
            if s["feed"]:
                out[s["apple_id"]] = s
    return out


def search_shows(term, limit=30, still=None):
    q = urllib.parse.urlencode({"media": "podcast", "entity": "podcast", "term": term, "limit": limit, "country": country()})
    return [s for s in (_show_from_apple(r) for r in (_json("https://itunes.apple.com/search?" + q, 3600, still).get("results") or [])) if s["feed"]]


def search_episodes(term, limit=30, still=None):
    q = urllib.parse.urlencode({"media": "podcast", "entity": "podcastEpisode", "term": term, "limit": limit, "country": country()})
    out = []
    for r in _json("https://itunes.apple.com/search?" + q, 3600, still).get("results") or []:
        url = r.get("episodeUrl") or ""
        feed = r.get("feedUrl") or ""
        if not url:
            continue
        guid = r.get("episodeGuid") or url
        out.append({"id": eid(feed, guid), "guid": guid, "feed": feed, "title": r.get("trackName") or "",
                    "show": r.get("collectionName") or "", "url": url, "date": _iso(r.get("releaseDate")),
                    "dur": int((r.get("trackTimeMillis") or 0) / 1000), "image": r.get("artworkUrl600") or r.get("artworkUrl160") or "",
                    "desc": _txt(r.get("description") or r.get("shortDescription") or "", 300), "apple_id": str(r.get("collectionId") or "")})
    return out


def _iso(s):
    try:
        return int(time.mktime(time.strptime((s or "")[:19], "%Y-%m-%dT%H:%M:%S")))
    except Exception:
        return 0


def charts(genre="", cc=None, limit=50):
    """Top podcasts for a country, overall or in one category."""
    cc = (cc or country()).lower()
    ids = []
    if not genre:
        try:   # Apple's current chart service
            res = _json(f"https://rss.applemarketingtools.com/api/v2/{cc}/podcasts/top/{limit}/podcasts.json", 3 * 3600)
            ids = [str(r.get("id")) for r in (res.get("feed") or {}).get("results") or [] if r.get("id")]
        except Exception:
            ids = []
    if not ids:   # the older chart service (it has the category charts)
        path = f"https://itunes.apple.com/{cc}/rss/toppodcasts/limit={limit}" + (f"/genre={genre}" if genre else "") + "/json"
        entries = (_json(path, 3 * 3600).get("feed") or {}).get("entry") or []
        if isinstance(entries, dict):
            entries = [entries]
        ids = [((e.get("id") or {}).get("attributes") or {}).get("im:id") for e in entries]
    found = lookup([i for i in ids if i])
    return [found[i] for i in ids if i in found]


# ---------------------------------------------------------------- languages (read from each show's own feed)
def feed_lang(feed):
    d = _data()
    if feed in d["langs"]:
        return d["langs"][feed]
    lang = None
    try:
        head = _get(feed, timeout=8, limit=48 * 1024).decode("utf-8", "replace")
        m = re.search(r"<language>\s*([A-Za-z]{2,3})", head)
        lang = m.group(1).lower() if m else ""
    except Exception:
        return None   # couldn't ask: not remembered, asked again next time
    with _lock:
        d = _data()
        d["langs"][feed] = lang
        _save(d)
    return lang


_lang_pool = concurrent.futures.ThreadPoolExecutor(10)


def lang_filter(shows, budget=None):
    """Only shows in your podcast languages (a show whose feed doesn't say, or couldn't be read, is kept).
    With a budget (seconds), shows whose language isn't known by then are kept; their feeds are still read
    in the background, so the next search knows."""
    want = [l.lower() for l in settings().get("langs") or []]
    if not want or not shows:
        return shows
    futs = [_lang_pool.submit(feed_lang, s["feed"]) if s.get("feed") else None for s in shows]
    if budget is not None:
        concurrent.futures.wait([f for f in futs if f], timeout=budget)
    langs = []
    for f in futs:
        try:
            langs.append(f.result(timeout=None if budget is None else 0) if f else None)
        except Exception:
            langs.append(None)
    return [s for s, l in zip(shows, langs) if not l or l[:2] in want]


_search_n = [0]
_search_pool = concurrent.futures.ThreadPoolExecutor(4)   # its own, so searches never wait behind feeds being read


def search(term):
    """Shows and episodes for what you've typed, both asked at once. A search overtaken by a newer one
    (you kept typing) stops before asking Apple, and gives None."""
    with _lock:
        _search_n[0] += 1
        mine = _search_n[0]
    still = lambda: _search_n[0] == mine
    try:
        fs = _search_pool.submit(search_shows, term, 30, still)
        eps = search_episodes(term, 25, still)
        shows = fs.result()
    except Overtaken:
        return None
    if not still():
        return None
    return lang_filter(shows, budget=2.5)[:20], _status(eps)


# ---------------------------------------------------------------- feeds
NS = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd", "podcast": "https://podcastindex.org/namespace/1.0",
      "content": "http://purl.org/rss/1.0/modules/content/"}


def _dur(s):
    s = (s or "").strip()
    if not s:
        return 0
    try:
        parts = [float(p) for p in s.split(":")]
    except ValueError:
        return 0
    secs = 0
    for p in parts:
        secs = secs * 60 + p
    return int(secs)


def _date(s):
    try:
        return int(parsedate_to_datetime(s).timestamp())
    except Exception:
        return 0


def parse_feed(raw, feed):
    root = ET.fromstring(raw)
    ch = root.find("channel")
    if ch is None:
        raise ValueError("not a podcast feed")
    g = lambda el, tag: (el.findtext(tag, default="", namespaces=NS) or "").strip()
    img = ch.find("itunes:image", NS)
    image = (img.get("href") if img is not None else "") or g(ch, "image/url")
    persons = [{"name": (p.text or "").strip(), "role": (p.get("role") or "host").lower()} for p in ch.findall("podcast:person", NS) if (p.text or "").strip()]
    cats = [c.get("text") for c in ch.findall("itunes:category", NS) if c.get("text")]
    show = {"feed": feed, "title": g(ch, "title"), "author": g(ch, "itunes:author") or g(ch, "managingEditor"),
            "desc": _txt(g(ch, "description") or g(ch, "itunes:summary"), 600), "image": image,
            "lang": g(ch, "language").lower()[:5], "genre": cats[0] if cats else "", "persons": persons}
    eps = []
    for it in ch.findall("item"):   # every episode in the feed (long-running shows have hundreds)
        enc = it.find("enclosure")
        url = enc.get("url") if enc is not None else ""
        if not url:
            continue
        guid = g(it, "guid") or url
        ii = it.find("itunes:image", NS)
        eps.append({"id": eid(feed, guid), "guid": guid, "feed": feed, "title": g(it, "title"), "url": url,
                    "type": (enc.get("type") if enc is not None else "") or "audio/mpeg",
                    "date": _date(g(it, "pubDate")), "dur": _dur(g(it, "itunes:duration")),
                    "desc": _txt(g(it, "itunes:summary") or g(it, "description") or g(it, "content:encoded"), 400),
                    "image": (ii.get("href") if ii is not None else "") or image, "show": show["title"],
                    "persons": [(p.text or "").strip() for p in it.findall("podcast:person", NS) if (p.text or "").strip()]})
    eps.sort(key=lambda e: -e["date"])
    show["episodes"] = eps
    return show


def feed(url, ttl=1800):
    now = time.time()
    with _lock:
        hit = _feeds.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
    try:
        show = parse_feed(_get(url, timeout=40, limit=80 * 1024 * 1024), url)   # big feeds are tens of MB
    except Exception:
        if hit:   # offline or the feed didn't answer: the last copy we had
            return hit[1]
        raise
    with _lock:
        _feeds[url] = (now, show)
        d = _data()
        if show.get("lang") and d["langs"].get(url) != show["lang"][:2]:
            d["langs"][url] = show["lang"][:2]
            _save(d)
    return show


# ---------------------------------------------------------------- your shows
def follows():
    return _data()["follows"]


def follow(show, yes):
    with _lock:
        d = _data()
        f = show.get("feed")
        if not f:
            raise ValueError("no feed")
        if yes:
            old = d["follows"].get(f, {})
            d["follows"][f] = {**old, **{k: show.get(k, old.get(k, "")) for k in ("title", "author", "image", "apple_id", "genre", "genre_id")},
                               "added": old.get("added") or time.time(), "seen": old.get("seen") or time.time(), "auto": bool(old.get("auto"))}
        else:
            d["follows"].pop(f, None)
        _save(d)


def set_auto(f, yes):
    with _lock:
        d = _data()
        if f in d["follows"]:
            d["follows"][f]["auto"] = bool(yes)
            _save(d)
    if yes:
        threading.Thread(target=_auto_one, args=(f,), daemon=True).start()


def mark_seen(f):
    with _lock:
        d = _data()
        if f in d["follows"]:
            d["follows"][f]["seen"] = time.time()
            _save(d)


def played(ep_id, yes=True):
    with _lock:
        d = _data()
        p = set(d["played"])
        (p.add if yes else p.discard)(ep_id)
        d["played"] = list(p)[-5000:]
        _save(d)
    if yes and settings().get("remove_played"):
        remove_download(ep_id)


def _status(eps):
    d = _data()
    pl = set(d["played"])
    for e in eps:
        e["played"] = e["id"] in pl
        dl = d["downloads"].get(e["id"])
        e["downloaded"] = bool(dl and dl.get("done") and os.path.exists(dl.get("path", "")))
        e["downloading"] = e["id"] in PROGRESS
    return eps


def show_page(url):
    s = dict(feed(url))
    s["episodes"] = _status([dict(e) for e in s["episodes"]])   # all of them: the page shows 50 at a time
    f = follows().get(url)
    s["following"] = bool(f)
    s["auto"] = bool(f and f.get("auto"))
    if f:
        mark_seen(url)
    return s


def home():
    d = _data()
    fl = d["follows"]
    out = {"shows": [], "episodes": [], "similar": None, "hosts": None, "country": dict(COUNTRIES).get(country(), country().upper())}

    def load(u):
        try:
            return u, feed(u)
        except Exception:
            return u, None
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        parsed = dict(ex.map(load, list(fl)))
    pl = set(d["played"])
    eps = []
    for u, f in sorted(fl.items(), key=lambda kv: -kv[1].get("added", 0)):
        sh = parsed.get(u)
        new = 0
        if sh:
            new = sum(1 for e in sh["episodes"][:30] if e["date"] > f.get("seen", 0) and e["id"] not in pl)
            eps += [dict(e) for e in sh["episodes"][:6]]
        out["shows"].append({"feed": u, "title": f.get("title") or (sh or {}).get("title", ""), "author": f.get("author", ""),
                             "image": f.get("image") or (sh or {}).get("image", ""), "new": new})
    eps.sort(key=lambda e: -e["date"])
    out["episodes"] = _status(eps[:40])
    # "Because you listen to …": the newest show you follow, then more from its category's chart
    for u, f in sorted(fl.items(), key=lambda kv: -kv[1].get("added", 0)):
        if f.get("genre_id"):
            try:
                more = [s for s in charts(f["genre_id"], limit=40) if s["feed"] not in fl][:24]
                more = lang_filter(more)[:12]
                if more:
                    out["similar"] = {"because": f.get("title", ""), "shows": more}
            except Exception:
                pass
            break
    # "More with …": a host of one of your shows, on other shows
    for u in fl:
        sh = parsed.get(u)
        hosts = [p["name"] for p in (sh or {}).get("persons", []) if p["role"] in ("host", "co-host", "")]
        if hosts:
            try:
                other = [s for s in search_shows(hosts[0], 20) if s["feed"] not in fl]
                other = lang_filter(other)[:10]
                if other:
                    out["hosts"] = {"name": hosts[0], "from": sh["title"], "shows": other}
                    break
            except Exception:
                pass
    out["downloads"] = sum(1 for v in d["downloads"].values() if v.get("done"))   # for the Downloads entry on the tab
    return out


def host_page(name):
    shows = lang_filter(search_shows(name, 20))[:15]
    eps = search_episodes(f'"{name}"', 25)
    return {"name": name, "shows": shows, "episodes": _status(eps)}


# ---------------------------------------------------------------- downloads (Rover's own folder)
def _ext(url, typ):
    m = re.search(r"\.(mp3|m4a|aac|ogg|opus|mp4|wav)(?:[?#]|$)", url, re.I)
    return (m.group(1).lower() if m else {"audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac", "audio/ogg": "ogg"}.get(typ, "mp3"))


def download(ep):
    with _lock:
        d = _data()
        cur = d["downloads"].get(ep["id"])
        if cur and cur.get("done") and os.path.exists(cur.get("path", "")):
            return
        d["downloads"][ep["id"]] = {"feed": ep.get("feed", ""), "guid": ep.get("guid", ""), "title": ep.get("title", ""),
                                    "show": ep.get("show", ""), "image": ep.get("image", ""), "date": ep.get("date", 0),
                                    "dur": ep.get("dur", 0), "url": ep["url"], "type": ep.get("type", ""), "done": False,
                                    "path": os.path.join(FILES, ep["id"] + "." + _ext(ep["url"], ep.get("type", ""))),
                                    "added": time.time()}
        _save(d)
        if ep["id"] not in _dl_queue:
            _dl_queue.append(ep["id"])
        PROGRESS.setdefault(ep["id"], 0.0)
    _dl_wake.set()


def remove_download(ep_id):
    with _lock:
        d = _data()
        x = d["downloads"].pop(ep_id, None)
        _save(d)
        if ep_id in _dl_queue:
            _dl_queue.remove(ep_id)
        PROGRESS.pop(ep_id, None)
    if x:
        for f in (x.get("path"), x.get("art")):   # the episode and its picture
            try:
                if f:
                    os.remove(f)
            except OSError:
                pass
    forget_shows()


# ---- a show's details kept with its downloads (picture, name, summary), so its page works offline.
# Kept while at least one of its episodes is downloaded; deleted with the last one (and kept again next time).
def _shows_dir():
    return os.path.join(FILES, "shows")


def keep_show(f, ep=None):
    if not f or f in _data().get("dlshows", {}):
        return
    ep = ep or {}
    info = {"title": ep.get("show", ""), "author": "", "desc": "", "image": ep.get("image", "")}
    try:
        sh = feed(f)
        for k in ("title", "author", "desc", "image"):
            info[k] = sh.get(k) or info[k]
    except Exception:
        pass
    path = ""
    if info["image"]:
        try:
            data = _get(info["image"], timeout=20, limit=6 * 1024 * 1024)
            os.makedirs(_shows_dir(), exist_ok=True)
            path = os.path.join(_shows_dir(), hashlib.sha1(f.encode()).hexdigest()[:16] + ".img")
            with open(path, "wb") as out:
                out.write(data)
        except Exception:
            path = ""
    with _lock:
        d = _data()
        if any(v.get("feed") == f for v in d["downloads"].values()):   # still has a download (not removed meanwhile)
            d.setdefault("dlshows", {})[f] = dict(info, feed=f, file=path, at=time.time())
            _save(d)
        elif path:
            try:
                os.remove(path)
            except OSError:
                pass


def keep_ep_art(ep_id):
    """A downloaded episode's own picture, kept with it (deleted with the download)."""
    x = _data()["downloads"].get(ep_id)
    if not x or not x.get("image") or (x.get("art") and os.path.exists(x["art"])):
        return
    try:
        data = _get(x["image"], timeout=20, limit=6 * 1024 * 1024)
        os.makedirs(os.path.join(FILES, "art"), exist_ok=True)
        path = os.path.join(FILES, "art", ep_id + ".img")
        with open(path, "wb") as out:
            out.write(data)
    except Exception:
        return
    with _lock:
        d = _data()
        if ep_id in d["downloads"]:
            d["downloads"][ep_id]["art"] = path
            _save(d)
        else:
            try:
                os.remove(path)
            except OSError:
                pass


def ep_img_path(ep_id):
    """An episode's kept picture, or its show's kept picture."""
    x = _data()["downloads"].get(ep_id) or {}
    if x.get("art") and os.path.exists(x["art"]):
        return x["art"]
    return show_img_path(x.get("feed", "")) if x else None


def forget_shows():
    with _lock:
        d = _data()
        have = {v.get("feed") for v in d["downloads"].values()}
        gone = [f for f in d.get("dlshows", {}) if f not in have]
        for f in gone:
            x = d["dlshows"].pop(f)
            try:
                if x.get("file"):
                    os.remove(x["file"])
            except OSError:
                pass
        if gone:
            _save(d)


def dl_show(f):
    """A show's page from what's on the phone: its kept details and its downloaded episodes."""
    d = _data()
    info = dict(d.get("dlshows", {}).get(f) or {"feed": f, "title": "", "author": "", "desc": "", "image": ""})
    eps = [e for e in downloads_list() if e.get("feed") == f and e.get("done")]
    if not info.get("title") and eps:
        info["title"] = eps[0].get("show", "")
    info["has_file"] = bool(info.get("file") and os.path.exists(info["file"]))
    info.pop("file", None)
    return {"show": info, "episodes": eps}


def show_img_path(f):
    x = _data().get("dlshows", {}).get(f)
    return x["file"] if x and x.get("file") and os.path.exists(x["file"]) else None


def downloaded(ep_id):
    x = _data()["downloads"].get(ep_id)
    return x["path"] if x and x.get("done") and os.path.exists(x.get("path", "")) else None


def downloads_list():
    d = _data()
    out = [dict(v, id=k) for k, v in d["downloads"].items()]
    out.sort(key=lambda e: -(e.get("date") or 0))
    return _status([{**e, "url": e.get("url", "")} for e in out])


def _dl_worker():
    while True:
        _dl_wake.wait(30)
        _dl_wake.clear()
        while True:
            with _lock:
                if not _dl_queue:
                    break
                ep_id = _dl_queue[0]
                x = _data()["downloads"].get(ep_id)
            if not x:
                with _lock:
                    if ep_id in _dl_queue:
                        _dl_queue.remove(ep_id)
                continue
            if offline():   # carries on once you're back online
                break
            ok = False
            try:
                os.makedirs(FILES, exist_ok=True)
                tmp = x["path"] + ".part"
                req = urllib.request.Request(x["url"], headers=UA)
                with urllib.request.urlopen(req, timeout=30) as r, open(tmp, "wb") as out:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        chunk = r.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        got += len(chunk)
                        if total:
                            PROGRESS[ep_id] = got / total
                        if ep_id not in _dl_queue:   # removed while downloading
                            raise InterruptedError
                os.replace(tmp, x["path"])
                ok = True
            except Exception:
                try:
                    os.remove(x["path"] + ".part")
                except OSError:
                    pass
            with _lock:
                d = _data()
                if ep_id in d["downloads"]:
                    if ok:
                        d["downloads"][ep_id]["done"] = True
                        d["downloads"][ep_id]["done_at"] = time.time()   # for "Recently downloaded"
                        d["downloads"][ep_id]["size"] = os.path.getsize(x["path"])
                    else:
                        d["downloads"].pop(ep_id, None)
                    _save(d)
                if ep_id in _dl_queue:
                    _dl_queue.remove(ep_id)
                PROGRESS.pop(ep_id, None)
            if ok:
                keep_show(x.get("feed"), {"show": x.get("show"), "image": x.get("image")})
                keep_ep_art(ep_id)
            else:
                forget_shows()


# ---------------------------------------------------------------- auto-download (only for shows you set to it)
def _auto_one(f):
    s = settings()
    if offline():
        return
    if s.get("auto_wifi") and engine_ref and getattr(engine_ref(), "on_mobile", False):
        return
    try:
        sh = feed(f, ttl=600)
    except Exception:
        return
    d = _data()
    pl = set(d["played"])
    keep = int(s.get("keep") or 3)
    newest = [e for e in sh["episodes"] if e["id"] not in pl][:keep] if keep > 0 else [e for e in sh["episodes"] if e["id"] not in pl]
    for e in newest:
        download(e)
    if keep > 0:   # older automatic downloads of this show go once newer ones arrive
        want = {e["id"] for e in newest}
        for k, v in list(d["downloads"].items()):
            if v.get("feed") == f and v.get("auto") and k not in want:
                remove_download(k)
    with _lock:
        d = _data()
        for e in newest:
            if e["id"] in d["downloads"]:
                d["downloads"][e["id"]]["auto"] = True
        _save(d)


def _auto_loop():
    time.sleep(60)
    while True:
        for f, v in list(follows().items()):
            if v.get("auto"):
                _auto_one(f)
                time.sleep(2)
        time.sleep(3600)


def start():
    """Called once at startup, only when podcasts are switched on (or when you turn them on at the first-start question)."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    os.makedirs(FILES, exist_ok=True)
    with _lock:   # downloads that were cut off last time start again
        d = _data()
        for k, v in d["downloads"].items():
            if not v.get("done") and k not in _dl_queue:
                _dl_queue.append(k)
                PROGRESS.setdefault(k, 0.0)
    threading.Thread(target=_dl_worker, daemon=True).start()
    threading.Thread(target=_auto_loop, daemon=True).start()
    _dl_wake.set()

    def tidy():   # details for shows downloaded before they were kept; none for shows with nothing left
        forget_shows()
        for k, v in list(_data()["downloads"].items()):
            if v.get("done"):
                keep_show(v.get("feed"), {"show": v.get("show"), "image": v.get("image")})
                keep_ep_art(k)
    threading.Thread(target=tidy, daemon=True).start()


def disk_used():
    total = 0
    for root, _, fs in os.walk(FILES):
        for f in fs:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def delete_all_downloads():
    with _lock:
        d = _data()
        d["downloads"] = {}
        _save(d)
        _dl_queue.clear()
        PROGRESS.clear()
    shutil.rmtree(FILES, ignore_errors=True)
    forget_shows()
