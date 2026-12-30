"""
engine - the shared download engine behind spotseek.

* One Soulseek connection, several songs downloading at once.
* Any number of playlists/albums can be queued; they take turns.
* Every song is downloaded once and stored once. Where it goes depends on the storage setting:
    library  - one music folder, plus an .m3u playlist file per playlist
    folders  - a folder per playlist. A song in several playlists lives in one folder and
               the other playlists point to that same file from their .m3u file.
* A test search remembers the sources it found, so "Download now" doesn't search again.
* Unfinished downloads are saved and resume automatically after a restart.
"""

import asyncio
import hashlib
import collections
import concurrent.futures
import json
import os
import shutil
import threading
import time
from types import SimpleNamespace

import spotseek as ss

AUDIO = {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".alac", ".ape", ".wv", ".aac"}
ACTIVE_STATES = ("searching", "connecting", "queued", "downloading")
# a song that times out or isn't found goes to the back of the line and is tried again 5 minutes later,
# when other people may be online. With "second try: flexible search" on in Settings, it gets one more
# try 15 minutes after that, loosening the rules in your order. Only then does it show as not found.
AUTO_RETRY_DELAYS = (5 * 60, 15 * 60)
DATA_DIR = os.path.join(ss.DATA_HOME, "data")
TEST_RESULTS_KEEP = 3 * 3600   # found sources from a test search are reused for 3 hours


def song_key(artist, title):
    return ss.norm(artist) + "|" + ss.norm(ss.clean_title(title))


def is_audio(path):
    return os.path.splitext(path)[1].lower() in AUDIO


def atomic_json(path, data):
    ss.write_json_atomically(path, data)


# ───────────────────────────── library ─────────────────────────────

def _track_total(mf):
    """How many songs the file's album has, from its tags: TRACKTOTAL/TOTALTRACKS, '3/12', or M4A's (3, 12)."""
    tags = getattr(mf, "tags", None)
    if not tags:
        return 0
    try:
        items = list(tags.items())
    except Exception:
        return 0
    for k, v in items:
        key = str(k).lower()
        v = v[0] if isinstance(v, (list, tuple)) and v else v
        if key in ("tracktotal", "totaltracks", "txxx:tracktotal", "txxx:totaltracks"):
            try:
                return int(str(getattr(v, "text", [v])[0] if hasattr(v, "text") else v))
            except ValueError:
                pass
        if key in ("tracknumber", "trck"):
            t = str(v.text[0]) if hasattr(v, "text") else str(v)
            if "/" in t:
                try:
                    return int(t.split("/")[1])
                except ValueError:
                    pass
        if key == "trkn" and isinstance(v, tuple) and len(v) > 1:
            return int(v[1] or 0)
    return 0


class Library:
    """Index of every song spotseek has saved (by full path), and the playlists."""

    def __init__(self, cfg):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.path = os.path.join(DATA_DIR, "library.json")
        self.songs = {}      # key -> {"path": full path, "ids": [spotify ids]}
        self.playlists = {}  # spotify playlist/album id -> [spotify track ids saved for it]
        self.names = {}      # spotify playlist/album id -> your local name (after renaming)
        self.auto_covers = set()   # playlists whose Spotify cover was already applied once
        self.pl_tracks = {}  # spotify playlist/album id -> {"snap": snapshot id, "t": [[id, artist, title], ...]}
        self.counts_ver = 0  # goes up when a playlist's song list is updated, so the app refreshes its counts
        self.configure(cfg)
        src = self.path if os.path.exists(self.path) else os.path.join(self.root, ".library.json")
        if os.path.exists(src):
            try:
                d = ss.read_json_safely(src)
                if not isinstance(d, dict):
                    raise ValueError("damaged library index")
                self.songs, self.playlists = d.get("songs", {}), d.get("playlists", {})
                self.names = d.get("names", {})
                self.auto_covers = set(d.get("auto_covers", []))
                self.pl_tracks = d.get("pl_tracks", {}) if isinstance(d.get("pl_tracks"), dict) else {}
            except Exception:
                pass
        for v in self.songs.values():   # older versions stored names inside the music folder
            if "path" not in v and "file" in v:
                v["path"] = os.path.join(self.root, v.pop("file"))
        if self.mode != "folders":
            self.migrate_old_folders()
        self.album_fixup()
        self.rescan()
        self.dedupe()   # clean up copies older versions made
        self.save()

    def album_fixup(self):
        """Albums downloaded before Rover kept them apart: their songs take the album's name (from the download's
        name, "Artist - Album"), so the album shows in Albums."""
        for pid, ids in list(self.playlists.items()):
            if not pid.startswith("album:"):
                continue
            n = self.names.get(pid) or ""
            if " - " not in n:
                continue
            album = n.split(" - ", 1)[1].strip()
            kept = (self.pl_tracks.get(pid) or {}).get("t") or []   # the whole album's song list, when kept
            total = len(kept)
            # the album's songs: by the ids it remembered, and also by artist and title from its song list
            # (songs you already had before the album was downloaded aren't always linked by id)
            by_key = {}
            for row in kept:
                try:
                    _, ar, ti = row
                    by_key[song_key(ar, ti)] = True
                except Exception:
                    pass
            ids = list(ids) + [("key", k) for k in by_key if k in self.songs]
            for i in ids:
                if isinstance(i, tuple):
                    k = i[1]
                    v = self.songs[k]
                    if v.get("album") != album:
                        v["album"] = album
                        v.pop("album_type", None)
                        if total:
                            v["album_total"] = total
                    continue
                k = self.by_id.get(i) if hasattr(self, "by_id") else None
                if k is None:
                    k = next((k for k, v in self.songs.items() if i in (v.get("ids") or [])), None)
                if k and k in self.songs and album:
                    v = self.songs[k]
                    if v.get("album") != album:
                        v["album"] = album
                        v.pop("album_type", None)   # (the other album's type no longer applies)
                        if total:
                            v["album_total"] = total
                        else:
                            v.pop("album_total", None)

    def configure(self, cfg):
        self.mode = cfg["storage"]
        self.root = cfg["download_dir"]
        self.pf_base = cfg["playlist_folders"]["path"]
        if self.mode != "folders":
            os.makedirs(self.root, exist_ok=True)
        if self.mode == "folders":
            os.makedirs(self.pf_base, exist_ok=True)

    def save(self):
        atomic_json(self.path, {"songs": self.songs, "playlists": self.playlists, "names": self.names,
                                "auto_covers": sorted(self.auto_covers), "pl_tracks": self.pl_tracks})

    # ---- where things live ----
    def allowed_roots(self):
        return [os.path.realpath(p) for p in (self.root, self.pf_base) if os.path.isdir(p)]

    def playlist_dir(self, name):
        return os.path.join(self.pf_base, ss.safe_name(name))

    def song_dirs(self):
        """Folders that can hold songs: the music folder and each playlist folder."""
        dirs = [self.root] if os.path.isdir(self.root) else []
        if os.path.isdir(self.pf_base):
            dirs += [os.path.join(self.pf_base, d) for d in sorted(os.listdir(self.pf_base))
                     if not d.startswith(".") and os.path.isdir(os.path.join(self.pf_base, d))]
        return dirs

    def copies(self, basename):
        return [os.path.join(d, basename) for d in self.song_dirs() if os.path.isfile(os.path.join(d, basename))]

    # ---- songs ----
    def _reindex(self):
        self.by_id = {i: k for k, v in self.songs.items() for i in v.get("ids", [])}

    def _alive(self, key):
        s = self.songs.get(key)
        if not s:
            return False
        if os.path.exists(s["path"]):
            return True
        other = self.copies(os.path.basename(s["path"]))   # moved/deleted: use another copy
        if other:
            s["path"] = other[0]
            return True
        return False

    def find(self, track):
        k = self.by_id.get(track.id)
        if k and self._alive(k):
            return k
        k = song_key(track.artist, track.title)
        return k if self._alive(k) else None

    def path_for(self, key):
        return self.songs[key]["path"]

    def entry_for_path(self, path):
        p = os.path.normpath(path)
        b = os.path.basename(p)
        for v in self.songs.values():
            if os.path.normpath(v["path"]) == p:
                return v
        for v in self.songs.values():   # a hard link / reference with the same name
            if os.path.basename(v["path"]) == b:
                return v
        return None

    def add(self, track, path):
        k = song_key(track.artist, track.title)
        s = self.songs.setdefault(k, {"path": path, "ids": []})
        s["path"] = path
        self.link(track, k)
        return k

    def link(self, track, key):
        s = self.songs[key]
        if track.id not in s["ids"]:
            s["ids"].append(track.id)
        self.by_id[track.id] = key
        if getattr(track, "artists", None):
            s["artists"] = list(track.artists)   # Spotify's own artist list (so "Earth, Wind & Fire" stays one band)
        # remember the Spotify cover, album and artist so the app can show real pictures
        if getattr(track, "art_url", None):
            s["cover"] = track.art_url
        if getattr(track, "from_album", False) and getattr(track, "album", ""):
            # you downloaded this album: its songs show under it in Albums, even ones you already had from a
            # playlist (they used to keep that playlist's album, often a compilation, so the album never appeared)
            s["album"] = track.album
            for f in ("album_total", "album_type", "album_date"):
                if getattr(track, f, None):
                    s[f] = getattr(track, f)
        elif getattr(track, "album", ""):
            s.setdefault("album", track.album)
        if getattr(track, "album_total", 0) and (getattr(track, "from_album", False) or s.get("album") == track.album):
            s["album_total"] = track.album_total
        if getattr(track, "album_type", ""):
            s["album_type"] = track.album_type
        if getattr(track, "album_date", ""):
            s["album_date"] = track.album_date   # so album dates show even offline
        ids = [i for i in getattr(track, "artist_ids", []) if i]
        if ids:
            s["artist_id"] = ids[0]

    def mark_playlist(self, pid, track):
        ids = self.playlists.setdefault(pid, [])
        if track.id not in ids:
            ids.append(track.id)

    def remember_tracks(self, pid, tracks, snap=None):
        """Keep a playlist's song list, so its "N saved" can be counted the same way its page shows songs."""
        self.pl_tracks[pid] = {"snap": snap or (self.pl_tracks.get(pid) or {}).get("snap"),
                               "t": [[t.id, t.artist, t.title] for t in tracks if t and t.title]}
        for t in tracks:   # fill in Spotify's artist list for songs downloaded before Rover kept it
            k = t and t.artists and self.find(t)
            if k and not self.songs[k].get("artists"):
                self.songs[k]["artists"] = list(t.artists)
            if k and getattr(t, "album_date", "") and not self.songs[k].get("album_date"):
                self.songs[k]["album_date"] = t.album_date
        self.counts_ver += 1

    def saved_count(self, pid):
        known = self.pl_tracks.get(pid)
        if known and known.get("t"):
            # every song of the playlist you have, however it got here (this playlist, another one, Liked Songs...)
            return sum(1 for i, a, ti in known["t"] if self.find(SimpleNamespace(id=i, artist=a, title=ti)))
        return sum(1 for i in self.playlists.get(pid, []) if self.by_id.get(i) and self._alive(self.by_id[i]))

    def rescan(self):
        """Drop songs with no copy left; index songs found in the folders but not the list."""
        self.songs = {k: v for k, v in self.songs.items() if self._alive(k)}
        known = {os.path.basename(v["path"]) for v in self.songs.values()}
        for d in self.song_dirs():
            for f in sorted(os.listdir(d)):
                stem, ext = os.path.splitext(f)
                if ext.lower() in AUDIO and f not in known and " - " in stem:
                    artist, title = stem.split(" - ", 1)
                    self.songs.setdefault(song_key(artist, title), {"path": os.path.join(d, f), "ids": []})
                    known.add(f)
        self._reindex()

    _qcache = {}

    def quality(self, p, st):
        """Quality label for the colour-coded tag next to each song (read once per file, then cached)."""
        key = (p, st.st_size, int(st.st_mtime))
        hit = Library._qcache.get(key)
        if hit:
            return hit
        ext = os.path.splitext(p)[1][1:].lower()
        # q: colour tier · fmt | num: what the tag shows (FLAC | 24, MP3 | 320) · bits/rate/kbps: for sorting
        q = {"q": "low", "fmt": ext.upper(), "num": "", "bits": 0, "rate": 0, "kbps": 0}
        try:
            import mutagen
            mf = mutagen.File(p)
            info = mf.info
            q["of"] = _track_total(mf)   # songs on its album, from the file's tags (0 = not saved)
            bits = getattr(info, "bits_per_sample", 0) or 0
            rate = getattr(info, "sample_rate", 0) or 0
            br = getattr(info, "bitrate", 0) or 0
            length = getattr(info, "length", 0) or 0
            if not br and length:
                br = int(st.st_size * 8 / length)
            k = round(br / 1000)
            q.update(bits=bits, rate=rate, kbps=k, secs=round(length))
            # m4a can be ALAC (lossless, has a bit depth) or AAC (lossy)
            if ext in ss.LOSSLESS or (ext == "m4a" and bits):
                if ext == "m4a":
                    q["fmt"] = "ALAC"
                q.update(q="hires" if bits > 16 or rate > 48000 else "lossless", num=str(bits or 16))
            else:
                if ext == "m4a":
                    q["fmt"] = "AAC"
                q.update(q="high" if k >= 250 else "low", num=str(320 if 310 <= k <= 330 else k) if k else "")
        except Exception:
            pass
        Library._qcache[key] = q
        return q

    def storage(self):
        """Space used by downloaded music (each file counted once, even if linked into several folders)."""
        seen, total, count = set(), 0, 0
        for v in list(self.songs.values()):
            for p in [v.get("path")] + list(v.get("paths") or []):
                if not p:
                    continue
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen:
                    continue
                seen.add(key)
                total += st.st_size
                if p == v.get("path"):
                    count += 1
        free = disk = None
        try:
            du = shutil.disk_usage(self.root)
            free, disk = du.free, du.total
        except Exception:
            pass
        return {"bytes": total, "songs": count, "free": free, "disk": disk, "folder": self.root}

    def song_list(self):
        self.rescan()
        out = []
        for v in self.songs.values():
            p = v["path"]
            stem, ext = os.path.splitext(os.path.basename(p))
            artist, title = stem.split(" - ", 1) if " - " in stem else ("", stem)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append({"file": p, "artist": artist, "title": title, "ext": ext[1:].lower(),
                        "size": st.st_size, "mtime": int(st.st_mtime), "album": v.get("album", ""),
                        "artist_id": v.get("artist_id"), "artists": v.get("artists") or None, **self.quality(p, st)})
            if v.get("album_total"):
                out[-1]["of"] = v["album_total"]   # Spotify knows best how many songs the album has
            if v.get("album_type"):
                out[-1]["atype"] = v["album_type"]
            if v.get("album_date"):
                out[-1]["adate"] = v["album_date"]
        out.sort(key=lambda x: (x["artist"].lower(), x["title"].lower()))
        return out

    # ---- playlists ----
    def m3u_path(self, name):
        if self.mode == "folders":
            return os.path.join(self.playlist_dir(name), ss.safe_name(name) + ".m3u")
        return os.path.join(self.root, ss.safe_name(name) + ".m3u")

    def playlist_names(self):
        names = []
        if self.mode == "folders":
            if os.path.isdir(self.pf_base):
                names = [d for d in os.listdir(self.pf_base)
                         if not d.startswith(".") and os.path.isdir(os.path.join(self.pf_base, d))]
        elif os.path.isdir(self.root):
            names = [f[:-4] for f in os.listdir(self.root) if f.lower().endswith(".m3u")]
        # albums you downloaded show in Albums, not as playlists
        albums = {ss.safe_name(n).lower() for p, n in self.names.items() if p.startswith("album:")}
        return [n for n in sorted(names, key=str.lower) if ss.safe_name(n).lower() not in albums]

    def list_playlists(self):
        out = []
        for n in self.playlist_names():
            c = self.cover_path(n)
            songs = self.read_playlist(n)
            out.append({"name": n, "count": len(songs),
                        "cover": int(os.path.getmtime(c)) if os.path.isfile(c) else 0,
                        "art": songs[:4]})   # for a 2x2 collage when the playlist has no photo of its own
        return out

    # ---- playlist photos: saved next to the playlist so file managers and players show it ----
    def cover_path(self, name):
        if self.mode == "folders":
            return os.path.join(self.playlist_dir(name), "cover.jpg")   # the folder's picture
        return os.path.join(self.root, ss.safe_name(name) + ".jpg")     # beside <name>.m3u

    def set_cover(self, name, data):
        p = self.cover_path(name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "wb") as f:
            f.write(data)
        os.replace(p + ".tmp", p)
        self.write_playlist(name, self.read_playlist(name))   # adds the picture to the playlist file

    def remove_cover(self, name):
        try:
            os.remove(self.cover_path(name))
        except OSError:
            pass
        self.auto_covers.add(name)
        self.write_playlist(name, self.read_playlist(name))

    def _read_m3u(self, path):
        try:
            with open(path, encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip() and not l.startswith("#")]
        except OSError:
            return []
        base = os.path.dirname(path)
        return [os.path.normpath(os.path.join(base, l)) for l in lines]

    def read_playlist(self, name):
        paths = [p for p in self._read_m3u(self.m3u_path(name)) if os.path.isfile(p)]
        if self.mode == "folders":   # the folder is the playlist: include songs added by hand
            d = self.playlist_dir(name)
            if os.path.isdir(d):
                listed = set(paths)
                paths += [os.path.join(d, f) for f in sorted(os.listdir(d))
                          if is_audio(f) and os.path.join(d, f) not in listed]
        seen, out = set(), []
        for p in paths:
            if p not in seen:
                seen.add(p)
                out.append(p)
        return out

    def write_playlist(self, name, paths):
        m3u = self.m3u_path(name)
        os.makedirs(os.path.dirname(m3u), exist_ok=True)
        base = os.path.dirname(m3u)
        seen, lines = set(), []
        for p in paths:
            if p not in seen:
                seen.add(p)
                lines.append(os.path.relpath(p, base))
        head = []
        cover = self.cover_path(name)
        if os.path.isfile(cover):   # extended playlist header: players that support it show the picture
            head = ["#EXTM3U", f"#PLAYLIST:{name}", f"#EXTIMG:{os.path.relpath(cover, base)}"]
        with open(m3u, "w", encoding="utf-8") as f:
            f.write("\n".join(head + lines) + ("\n" if head or lines else ""))

    def _all_m3us(self):
        """Every playlist file, as (name, path)."""
        return [(p["name"], self.m3u_path(p["name"])) for p in self.list_playlists()]

    def references(self, path, exclude=None):
        """Names of playlists (other than `exclude`) whose playlist file points at `path`."""
        path = os.path.normpath(path)
        return [n for n, m in self._all_m3us() if n != exclude and path in self._read_m3u(m)]

    def relocate(self, path, new_dir):
        """Move one stored song and update every playlist file and the index to match."""
        new = os.path.join(new_dir, os.path.basename(path))
        os.makedirs(new_dir, exist_ok=True)
        if os.path.exists(new):
            os.remove(path)          # a second copy already there: keep just one
        else:
            shutil.move(path, new)
        old = os.path.normpath(path)
        for n, m in self._all_m3us():
            entries = self._read_m3u(m)
            if old in entries:
                self.write_playlist(n, [new if p == old else p for p in entries])
        for v in self.songs.values():
            if os.path.normpath(v["path"]) == old:
                v["path"] = new
        return new

    def _release(self, name, path):
        """A song file in this playlist's folder is leaving the playlist. If another
        playlist still uses it, move it into that playlist's folder; otherwise delete it."""
        others = self.references(path, exclude=name)
        if others:
            self.relocate(path, self.playlist_dir(others[0]))
        else:
            try:
                os.remove(path)
            except OSError:
                pass

    def remove_from_playlist(self, name, paths):
        drop = {os.path.normpath(p) for p in paths}
        current = self.read_playlist(name)
        self.write_playlist(name, [p for p in current if os.path.normpath(p) not in drop])
        if self.mode == "folders":
            d = os.path.normpath(self.playlist_dir(name))
            for p in drop:
                if os.path.dirname(p) == d and os.path.exists(p):
                    self._release(name, p)
        self.rescan()

    def delete_playlist(self, name):
        if self.mode == "folders":
            d = self.playlist_dir(name)
            try:
                os.remove(self.m3u_path(name))
            except OSError:
                pass
            if os.path.isdir(d):
                for f in os.listdir(d):
                    p = os.path.join(d, f)
                    if is_audio(f):
                        self._release(name, p)
                    elif f.lower().endswith(".part") or f.lower() == "cover.jpg":
                        os.remove(p)
                try:
                    os.rmdir(d)   # only if empty: never deletes anything else you put there
                except OSError:
                    pass
        else:
            for p in (self.m3u_path(name), self.cover_path(name)):
                try:
                    os.remove(p)
                except OSError:
                    pass
        self.auto_covers.discard(name)
        for pid, n in list(self.names.items()):
            if n == name:
                del self.names[pid]
        self.rescan()

    def rename_playlist(self, old, new):
        new = ss.safe_name(new)
        if not new or new == old:
            return old
        if any(p["name"].lower() == new.lower() for p in self.list_playlists()):
            raise ValueError("there's already a playlist with that name")
        if self.mode == "folders":
            od, nd = self.playlist_dir(old), self.playlist_dir(new)
            old_m3u = self.m3u_path(old)
            entries = self._read_m3u(old_m3u)
            if os.path.isdir(od):
                os.rename(od, nd)
            moved = lambda p: os.path.join(nd, p[len(od) + 1:]) if p.startswith(od + os.sep) else p
            try:
                os.remove(os.path.join(nd, ss.safe_name(old) + ".m3u"))
            except OSError:
                pass
            self.write_playlist(new, [moved(p) for p in entries])
            for n, m in self._all_m3us():          # other playlists pointing into the renamed folder
                if n != new:
                    es = self._read_m3u(m)
                    if any(p.startswith(od + os.sep) for p in es):
                        self.write_playlist(n, [moved(p) for p in es])
            for v in self.songs.values():
                v["path"] = moved(v["path"])
        else:
            if os.path.isfile(self.cover_path(old)):
                os.rename(self.cover_path(old), self.cover_path(new))
            entries = self._read_m3u(self.m3u_path(old))
            os.remove(self.m3u_path(old))
            self.write_playlist(new, [p for p in entries if os.path.isfile(p)])
        if old in self.auto_covers:
            self.auto_covers.discard(old)
            self.auto_covers.add(new)
        for pid, n in list(self.names.items()):
            if n == old:
                self.names[pid] = new
        return new

    def dedupe(self):
        """Remove extra copies made by older versions: keep one file per song and
        point every playlist at it. Returns (files removed, bytes freed)."""
        by_name = collections.defaultdict(list)
        for d in self.song_dirs():
            for f in os.listdir(d):
                if is_audio(f):
                    by_name[f].append(os.path.join(d, f))
        removed = freed = 0
        indexed = {os.path.normpath(v["path"]) for v in self.songs.values()}
        for f, paths in by_name.items():
            if len(paths) < 2:
                continue
            # keep the copy the index already uses, else the music folder's, else the first
            keep = next((p for p in paths if os.path.normpath(p) in indexed), paths[0])
            for p in paths:
                if p == keep:
                    continue
                try:
                    if os.path.samefile(p, keep):
                        continue    # a hard link: already one shared file
                    if os.path.getsize(p) != os.path.getsize(keep):
                        continue    # a different file that happens to have the same name
                except OSError:
                    continue
                old = os.path.normpath(p)
                for n, m in self._all_m3us():
                    es = self._read_m3u(m)
                    if old in es:
                        self.write_playlist(n, [keep if x == old else x for x in es])
                try:
                    freed += os.path.getsize(p)
                    os.remove(p)
                    removed += 1
                except OSError:
                    pass
        self.rescan()
        return removed, freed

    def delete_song(self, path):
        """Delete a song everywhere (every copy) and take it out of every playlist."""
        b = os.path.basename(path)
        for p in self.copies(b):
            try:
                os.remove(p)
            except OSError:
                pass
        for pl in self.list_playlists():
            raw = self._read_m3u(self.m3u_path(pl["name"]))
            if any(os.path.basename(p) == b for p in raw):
                self.write_playlist(pl["name"], [p for p in raw if os.path.basename(p) != b and os.path.isfile(p)])
        self.songs = {k: v for k, v in self.songs.items() if os.path.basename(v["path"]) != b}
        self._reindex()

    def migrate_old_folders(self):
        """The first versions saved each playlist in its own folder inside the music
        folder. Move those songs into the music folder (removing duplicates)."""
        if not os.path.isdir(self.root):
            return
        for d in os.listdir(self.root):
            p = os.path.join(self.root, d)
            if d.startswith(".") or not os.path.isdir(p) or not os.path.exists(os.path.join(p, ".done.json")):
                continue
            for f in os.listdir(p):
                src, dest = os.path.join(p, f), os.path.join(self.root, f)
                if is_audio(f) or f.lower().endswith(".m3u"):
                    if os.path.exists(dest):
                        if is_audio(f):
                            os.remove(src)
                    else:
                        shutil.move(src, dest)
            for junk in (".done.json", "failed.txt"):
                try:
                    os.remove(os.path.join(p, junk))
                except OSError:
                    pass
            try:
                os.rmdir(p)
            except OSError:
                pass


class _Either:
    """A stop signal that fires when either of two events is set."""
    def __init__(self, a, b):
        self.a, self.b = a, b

    def is_set(self):
        return self.a.is_set() or self.b.is_set()


# ───────────────────────────── downloading one song ─────────────────────────────

async def wait_for_transfer(client, transfer, cfg, rep, stop):
    from aioslsk.transfer.state import TransferState as TS
    S = TS.State if hasattr(TS, "State") else TS
    s = cfg["search"]
    started = time.time()
    last_bytes, last_change = -1, time.time()
    min_bps = int(s.get("min_speed", 0) or 0) * 1024
    window = []            # (time, bytes) over the last ~20 s of downloading
    stopped = False
    while True:
        await asyncio.sleep(1)
        if stop.is_set():
            stopped = True
            break
        state = transfer.state.VALUE
        if state == S.COMPLETE:
            return True
        if state in (S.FAILED, S.ABORTED):
            rep("status", msg="that source failed, trying another")
            return False
        got = transfer.bytes_transfered or 0
        if got != last_bytes:
            last_bytes, last_change = got, time.time()
            if transfer.filesize and got:
                rep("progress", pct=100 * got / transfer.filesize, got=got, total=transfer.filesize)
        if state == S.DOWNLOADING:
            now = time.time()
            if now - last_change > s["stall_timeout"]:
                rep("status", msg="download stalled, trying another source")
                break
            if min_bps:
                window.append((now, got))
                while window and now - window[0][0] > 20:
                    window.pop(0)
                span = now - window[0][0]
                if span >= 15:   # give it 15 s to get going before judging
                    bps = (got - window[0][1]) / span
                    left = (transfer.filesize or 0) - got
                    # too slow, and not about to finish anyway
                    if bps < min_bps and (not bps or left / bps > 20):
                        rep("status", msg=f"too slow ({bps / 1024:.0f} KB/s, minimum {min_bps // 1024} KB/s), trying another source")
                        break
        else:
            waited = int(time.time() - started)
            if state == S.QUEUED or getattr(transfer, "remotely_queued", False):
                place = getattr(transfer, "place_in_queue", None)
                rep("queued", msg=f"in their queue{f' (#{place})' if place else ''} · {waited}s")
            else:
                rep("connecting", msg=f"connecting to {getattr(transfer, 'username', 'them')} · {waited}s")
            if waited > s["queue_timeout"]:
                rep("status", msg="didn't start in time, trying another source")
                break
    try:
        await client.transfers.remove(transfer)
    except Exception:
        pass
    if stopped:
        raise ss.Stopped()
    return False


def format_order(q):
    """Your file-type priority (only the types you allow), or None if you haven't turned it on."""
    if not q.get("format_priority"):
        return None
    allowed = [f.lower() for f in q.get("formats") or []]
    order = [f for f in (q.get("format_order") or []) if f in allowed]
    return order + [f for f in allowed if f not in order]


async def find_sources(client, track, cfg, rep, stop):
    """Search Soulseek and return the sources to try, best first."""
    q, s = cfg["quality"], cfg["search"]
    tgt = (getattr(track, "redo", None) or {}).get("target") or {}
    if tgt:   # downloading again at a quality you picked: your usual upper limits don't stop it
        q = dict(q, max_sample_rate=max(q["max_sample_rate"], tgt.get("rate") or 0),
                 max_bit_depth=max(q["max_bit_depth"], tgt.get("bits") or 0))
    seen, pool = set(), []
    excluded = getattr(client.searches, "excluded_search_phrases", None) or []
    for query in ss.search_queries(track, excluded):
        rep("searching", msg=f"searching “{query}”")
        req = await client.searches.search(query)
        for _ in range(s["wait_seconds"]):
            if stop.is_set():
                raise ss.Stopped()
            await asyncio.sleep(1)
        for c in ss.candidates_from_results(list(req.results)):
            key = (c.username, c.filename)
            if key in seen:
                continue
            seen.add(key)
            if ss.matches_track(c, track, s["skip_words"]) and ss.passes_quality(c, track, q) is None:
                c.score = ss.score(c, track, q)
                pool.append(c)
        if pool and not q.get("best_first", True):
            if sum(1 for c in pool if c.free_slot) >= 2:
                break  # minimum-quality mode: two free sources are enough
        elif pool:
            best = max(ss.tier(c) for c in pool)
            top_possible = 6 if q["max_sample_rate"] > 48000 or q["max_bit_depth"] > 16 else 5
            lossless_ok = any(f in ss.LOSSLESS for f in q["formats"])
            enough = sum(1 for c in pool if ss.tier(c) == best and c.free_slot) >= 2
            fo = format_order(q)
            if fo:   # file-type priority: keep looking until your first choice has been found too
                enough = enough and sum(1 for c in pool if c.ext == fo[0] and c.free_slot) >= 2
            if enough and (best >= top_possible or (not lossless_ok and best >= 4)):
                break
    # minimum speed: leave out people whose Soulseek speed is known to be below it (unless that's everyone)
    mn = int(s.get("min_speed", 0) or 0) * 1024
    if mn and pool:
        fast = [c for c in pool if not c.speed or c.speed >= mn]
        if fast:
            pool = fast
    return ss.try_order(pool, best_first=q.get("best_first", True), format_order=format_order(q)) if pool else []


async def gather_all(client, track, cfg, rep, stop):
    """Flexible search: run every search for the song and keep everything that came back."""
    seen, raw = set(), []
    excluded = getattr(client.searches, "excluded_search_phrases", None) or []
    queries = ss.search_queries(track, excluded)
    extra = [ss.norm(ss.clean_title(track.title))]
    if track.album and ss.norm(track.album) != extra[0]:
        extra.append(f"{ss.norm(track.artist)} {ss.norm(ss.clean_title(track.album))}")
    queries += [x for x in extra if x and x not in queries and not ss.blocked(x, excluded)]
    for query in queries:
        rep("searching", msg=f"searching “{query}”")
        req = await client.searches.search(query)
        for _ in range(cfg["search"]["wait_seconds"]):
            if stop.is_set():
                raise ss.Stopped()
            await asyncio.sleep(1)
        for c in ss.candidates_from_results(list(req.results)):
            if (c.username, c.filename) not in seen:
                seen.add((c.username, c.filename))
                raw.append(c)
    return raw


def flex_steps(order):
    """Your order of importance, top first -> the rules to loosen at each step:
    nothing, then the bottom one, then the bottom two, and so on."""
    return [set(order[len(order) - k:]) if k else set() for k in range(len(order) + 1)]


def flex_ok(c, track, cfg, keys):
    # keep to your minimum speed where Soulseek says how fast people are (loosened: the flexible minimum)
    mn = int(cfg["search"].get("flex_min_speed" if "speed" in keys else "min_speed", 0) or 0) * 1024
    if mn and c.speed and c.speed < mn:
        return False
    return (ss.matches_track(c, track, cfg["search"]["skip_words"], loose_title="title" in keys,
                             loose_artist="artist" in keys)
            and ss.passes_quality(c, track, ss.loosen(cfg["quality"], keys)) is None)


def flex_pick(raw, track, cfg, keys):
    q = ss.loosen(cfg["quality"], keys)
    pool = []
    for c in raw:
        if flex_ok(c, track, cfg, keys):
            c.score = ss.score(c, track, q)
            c.needed = [k for k in keys if not flex_ok(c, track, cfg, keys - {k})]   # what this file really needed
            pool.append(c)
    return ss.try_order(pool, best_first=q.get("best_first", True), format_order=format_order(q)) if pool else []


async def try_sources(client, track, cfg, order, dest_dir, rep, stop, tried, got=None):
    q, a, s = cfg["quality"], cfg["album_art"], cfg["search"]
    order = [c for c in order if c.username not in tried][:s["max_attempts_per_track"]]
    for n, c in enumerate(order):
        tried.add(c.username)
        if n and q.get("best_first", True) and ss.tier(c) < ss.tier(order[n - 1]):
            rep("status", msg=f"no {ss.TIER_NAMES[ss.tier(order[n - 1])]} source started, "
                              f"trying {ss.TIER_NAMES[ss.tier(c)]}")
        rep("source", desc=c.describe())
        try:
            transfer = await client.transfers.download(c.username, c.filename)
        except Exception as e:
            rep("status", msg=f"couldn't start: {e}")
            continue
        if not await wait_for_transfer(client, transfer, cfg, rep, stop):
            continue
        path = transfer.local_path
        if not path or not os.path.exists(path):
            continue
        has_art, px = ss.art_info(path)
        if not (has_art and (px == 0 or px >= a["min_size"])):
            if a["mode"] == "require":
                rep("status", msg="no album art in file, trying another source")
                os.remove(path)
                continue
            if a["mode"] == "embed_if_missing" and track.art_url:
                try:
                    ss.embed_art(path, ss.fetch(track.art_url))
                except Exception:
                    pass
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, ss.safe_name(f"{track.artist} - {track.title}") + os.path.splitext(path)[1].lower())
        shutil.move(path, dest)
        rep("saved", desc=c.describe())
        if got is not None:
            got["c"] = c
        return dest
    return None


async def flex_download(client, track, cfg, dest_dir, dry_run, rep, stop, order, got=None):
    """Returns (path or None, error or None, sources, what was loosened or None)."""
    raw = await gather_all(client, track, cfg, rep, stop)
    tried, last = set(), []
    got = {} if got is None else got
    what = lambda c: ", ".join(ss.FLEX_DONE[k] for k in order if k in getattr(c, "needed", ())) or None
    for keys in flex_steps(order):
        picks = [c for c in flex_pick(raw, track, cfg, keys) if c.username not in tried]
        if not picks:
            continue
        if dry_run:
            rep("picked", desc=picks[0].describe())
            return None, None, picks, what(picks[0])
        last = picks
        got.clear()
        tcfg = dict(cfg, search=ss.loosen_search(cfg["search"], keys))
        path = await try_sources(client, track, tcfg, picks, dest_dir, rep, stop, tried, got)
        if path:
            return path, None, picks, what(got.get("c"))
    if last:
        return None, "every source failed, even with a flexible search", last, None
    return None, "not found, even with a flexible search", [], None


async def download_song(client, track, cfg, dest_dir, dry_run, rep, stop, preset=None, got=None, preset_note=None):
    """Returns (saved path or None, error or None, sources found). got["c"]: the file that was saved."""
    tried = set()
    order = preset or await find_sources(client, track, cfg, rep, stop)
    if not order:
        return None, "no match that meets your quality rules", []
    if dry_run:
        rep("picked", desc=order[0].describe())
        return None, None, order
    if preset:
        rep("status", msg=preset_note or "using the sources from your test search")
    path = await try_sources(client, track, cfg, order, dest_dir, rep, stop, tried, got)
    if not path and preset:   # those people went offline: look again
        rep("status", msg="that didn't work, searching again" if preset_note else "sources from the test search didn't work, searching again")
        if preset_note:
            tried.clear()   # the album's person can still be picked again (their other copy, or after their queue)
        order = await find_sources(client, track, cfg, rep, stop)
        path = await try_sources(client, track, cfg, order, dest_dir, rep, stop, tried, got)
    if path:
        return path, None, order
    return None, "every source failed or didn't start in time", order


# ───────────────────────────── engine ─────────────────────────────

class Engine:
    def __init__(self, load_cfg, get_spotify):
        self.load_cfg = load_cfg
        self.get_spotify = get_spotify
        self.lock = threading.RLock()
        self.cfg = load_cfg()
        self.library = Library(self.cfg)
        self.jobs = {}       # id -> public state (shown in the app)
        self.rt = {}         # id -> runtime bits (pending queue, Track objects, stop flag)
        self.inflight = {}   # song key -> SimpleNamespace(fut, owner)
        self.tests = {}      # id -> {"at", "found": {song key: sources}, "missing": {song keys}}
        self.auto_path = os.path.join(DATA_DIR, "auto.json")
        try:
            self.auto = ss.read_json_safely(self.auto_path, {})   # playlist id -> {"name", "image", "snapshot", "seen": [track ids]}
        except Exception:
            self.auto = {}
        self.client = None
        self.client_info = {"state": "offline", "error": None}
        self.on_change = None
        self.rr = 0
        self.seq = 0         # order you pressed Download in: songs are searched for in this order
        self.workers = {}
        self.copier = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.ready = threading.Event()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._thread, daemon=True).start()
        self.ready.wait()

    # ---- called from other threads ----
    def add_playlist(self, pid, name, image=None, dry_run=False, from_test=False, only=None, one=None, add_to=None):
        with self.lock:
            j = self.jobs.get(pid)
            stuck = j and j["phase"] == "loading" and time.time() - j.get("started", 0) > 180
            if j and j["phase"] in ("loading", "running") and not stuck:
                return False
            self.seq += 1
            self.jobs[pid] = {"id": pid, "name": name, "image": image, "dry_run": bool(dry_run), "seq": self.seq,
                              "from_test": bool(from_test), "only": list(only) if only else None, "one": one,
                              "phase": "loading", "tracks": [], "add_to": add_to or None,
                              "error": None, "started": time.time()}
        self._persist()
        asyncio.run_coroutine_threadsafe(self._load(pid), self.loop)
        return True

    def redownload(self, file, reason, target=None):
        """Get a song you already have again, from someone else, with stricter rules for what was wrong
        (reason: censored | version | quality | broken | wrong_song | wrong_artist | other). The new file replaces the old one everywhere."""
        with self.lock:
            k = next((k for k, v in self.library.songs.items()
                      if v.get("path") == file or file in (v.get("paths") or [])), None)
            if not k:
                return None
            v = self.library.songs[k]
            st = os.stat(v["path"])
            stem = os.path.splitext(os.path.basename(v["path"]))[0]
            artist, title = stem.split(" - ", 1) if " - " in stem else ("", stem)
        q = self.library.quality(v["path"], st)
        cur = ss.Candidate(username="", filename=v["path"], size=st.st_size, ext=os.path.splitext(v["path"])[1][1:].lower(),
                           bitrate=q.get("kbps") or None, duration=None, sample_rate=q.get("rate") or None,
                           bit_depth=q.get("bits") or None, free_slot=True, queue=0, speed=0)
        dur = 0
        try:
            import mutagen
            dur = mutagen.File(v["path"]).info.length
        except Exception:
            pass
        sid = (v.get("ids") or [None])[0]
        sid = sid if sid and "-" not in sid and len(sid) == 22 else None   # a real Spotify id
        wrong = reason in ("wrong_song", "wrong_artist")
        real = 0
        if wrong or reason == "broken":
            # this file is a different song (or a broken one that may be cut short), so its length can't be trusted:
            # get the real one from Deezer (no login needed)
            try:
                want = ss.norm(ss.clean_title(title))
                for x in (ss.deezer_search(f"{artist} {title}").get("tracks") or [])[:10]:
                    if ss.norm(ss.clean_title(x.get("title") or "")) == want and \
                            (not artist or any(ss.norm(artist) == ss.norm(a) for a in x.get("artists") or [])):
                        real = x.get("duration") or 0
                        break
            except Exception:
                real = 0
        one = {"id": sid, "title": title, "artists": [artist] if artist else [], "album": v.get("album", ""),
               "duration": real if (wrong or reason == "broken") else dur, "image": v.get("cover"),
               "redo": {"key": k, "file": v["path"], "reason": reason, "size": st.st_size, "tier": ss.tier(cur),
                        "target": target or None, "bad_dur": dur if (wrong or reason == "broken") else 0}}
        pid = "redo:" + hashlib.md5(v["path"].encode()).hexdigest()[:12]
        return pid if self.add_playlist(pid, title, v.get("cover"), one=one) else None

    async def _finish_redo(self, t, path):
        """The new copy is in: put it where the old one was, in every playlist and folder."""
        redo = t.redo
        old = redo["file"]
        with self.lock:
            v = self.library.songs.get(redo["key"])
            if not v:
                return path
            links = [p for p in (v.get("paths") or []) if p != old]
            if os.path.splitext(path)[1].lower() == os.path.splitext(old)[1].lower() and path != old:
                os.replace(path, old)   # same kind of file: simply takes the old one's place
                path = old
            elif path != old:
                try:
                    os.remove(old)
                except OSError:
                    pass
                for name in [p["name"] for p in self.library.list_playlists()]:
                    songs = self.library.read_playlist(name)
                    if old in songs:
                        self.library.write_playlist(name, [path if s == old else s for s in songs])
            # copies of it in playlist folders: point them at the new file
            new_links = []
            for p in links:
                try:
                    if os.path.exists(p):
                        os.remove(p)
                    p2 = os.path.splitext(p)[0] + os.path.splitext(path)[1]
                    try:
                        os.link(path, p2)
                    except OSError:
                        shutil.copy2(path, p2)
                    new_links.append(p2)
                except OSError:
                    pass
            v["path"] = path
            if links:
                v["paths"] = new_links
            self.library.link(t, redo["key"])
            self.library.save()
        return path

    # ---- auto-download (optional, per playlist) ----
    AUTO_EVERY = 15 * 60   # look for new or missing songs every 15 minutes while Rover runs (and when you open Playlists)

    def auto_ids(self):
        with self.lock:
            return list(self.auto)

    def auto_status(self, pid):
        with self.lock:
            a = self.auto.get(pid) or {}
            return {"checked": a.get("checked"), "result": a.get("result"), "ok": a.get("ok", True)} if a else None

    def _save_auto(self):
        with self.lock:
            try:
                atomic_json(self.auto_path, self.auto)
            except Exception:
                pass

    def set_auto(self, pid, name, image, on):
        with self.lock:
            if not on:
                self.auto.pop(pid, None)
            else:
                self.auto[pid] = {"name": name, "image": image, "snapshot": None, "seen": [], "seeded": False}
        self._save_auto()
        if on:   # remember what's in the playlist now, so only songs added from here on download
            asyncio.run_coroutine_threadsafe(self._auto_seed(pid), self.loop)

    def _auto_note(self, pid, msg, ok=True):
        """Remember how the last check went, so the playlist page can say (and problems show up)."""
        with self.lock:
            a = self.auto.get(pid)
            if a is not None:
                a.update(checked=time.time(), result=msg, ok=ok)

    async def _auto_seed(self, pid):
        try:
            sp = self.get_spotify()
            snap = await self.loop.run_in_executor(None, sp.playlist_snapshot, pid)
            tracks = await self.loop.run_in_executor(None, sp.any_playlist_tracks, pid)
        except Exception as e:
            self._auto_note(pid, f"Couldn't read the playlist yet ({e})", False)
            self._save_auto()
            return   # try again at the next check
        with self.lock:
            a = self.auto.get(pid)
            if a is None:
                return
            a.update(snapshot=snap, seen=[t.id for t in tracks], seeded=True)
            self.library.remember_tracks(pid, tracks, snap)
        self._auto_note(pid, "Watching for new songs")
        self._save_auto()
        self.auto_saw(pid, tracks, snap)   # anything not on the phone yet: search for it now

    def poke_auto(self):
        """Look for new songs now (when you open your playlists), rather than waiting up to 15 minutes.
        At most once a minute."""
        if not self.auto or time.time() - getattr(self, "_auto_at", 0) < 60:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._auto_check(), self.loop)
        except Exception:
            pass

    def _auto_missing(self, pid, a):
        """Does this auto-download playlist have songs that aren't on the phone and are due a search?
        Uses the song list Rover already keeps, so it needn't ask Spotify when nothing's missing."""
        with self.lock:
            known = (self.library.pl_tracks.get(pid) or {}).get("t")
            if not known:
                return True   # no list kept yet: read it
            tried, now = a.get("tried") or {}, time.time()
            return any(not self.library.find(SimpleNamespace(id=i, artist=ar, title=ti))
                       and now - tried.get(i, 0) > self.AUTO_RETRY_GAP for i, ar, ti in known)

    async def _auto_check(self):
        self._auto_at = time.time()
        for pid in self.auto_ids():
            with self.lock:
                a = dict(self.auto.get(pid) or {})
                jj = self.jobs.get(pid) or {}
                loading = jj.get("phase") == "loading" and time.time() - jj.get("started", 0) < 180
            if not a or loading:
                continue
            if not a.get("seeded"):
                await self._auto_seed(pid)
                continue
            try:
                sp = self.get_spotify()
                snap = await self.loop.run_in_executor(None, sp.playlist_snapshot, pid)
                if snap and snap == a.get("snapshot") and not self._auto_missing(pid, a):
                    self._auto_note(pid, "All saved")
                    continue   # playlist unchanged and every song is on the phone
                tracks = await self.loop.run_in_executor(None, sp.any_playlist_tracks, pid)
            except Exception as e:
                self._auto_note(pid, f"Couldn't check ({e})", False)
                self._save_auto()
                continue       # offline or logged out: next time
            self.auto_saw(pid, tracks, snap)

    AUTO_RETRY_GAP = 3 * 3600   # a song Rover searched for and couldn't get: try it again after this long

    def auto_saw(self, pid, tracks, snap=None):
        """Rover has just read an auto-download playlist's songs (its regular check, you opening the playlist,
        or Spotify saying the playlist changed). Every song of it that isn't on the phone yet is searched for
        straight away, whether it's new or was there before (it used to only queue songs added after the
        switch went on, and a song that missed its one chance was never tried again, so a playlist could sit
        at "x of y" for ever). A song that was searched for and not found waits a few hours before the next try."""
        if self.offline:
            return 0
        with self.lock:
            a = self.auto.get(pid)
            if not a or not tracks:
                return 0
            j = self.jobs.get(pid)
            if j and j["phase"] == "loading" and time.time() - j.get("started", 0) < 180:
                return 0   # it's reading the playlist right now: look again next time
            if snap:
                a["snapshot"] = snap
            a["seen"] = sorted(set(a.get("seen", [])) | {t.id for t in tracks if t and t.id})
            a["seeded"] = True
            tried = a.setdefault("tried", {})
            now = time.time()
            missing = [t for t in tracks if t and t.id and not self.library.find(t)]
            running = bool(j and j["phase"] == "running" and self.rt.get(pid))
            have = set()
            if running:   # already downloading: songs it hasn't got in its line join it
                have = {getattr(t, "id", None) for t in self.rt[pid].tracks}
                due = [t for t in missing if t.id not in have and now - tried.get(t.id, 0) > self.AUTO_RETRY_GAP]
            else:
                due = [t for t in missing if now - tried.get(t.id, 0) > self.AUTO_RETRY_GAP]
            name = self.library.names.get(pid, a.get("name") or pid)
            image = a.get("image")
            for k in [k for k, t in tried.items() if now - t > 7 * 86400]:
                tried.pop(k, None)   # forget old tries
        if not due:
            busy = running and any(t.id in have for t in missing)
            self._auto_note(pid, "All saved" if not missing else
                            f"Downloading {len(missing)} song{'s' if len(missing) != 1 else ''}" if busy else
                            f"{len(missing)} not found yet · trying again soon")
            self._save_auto()
            return 0
        ok = True
        if running:
            self._append_tracks(pid, due)
        else:
            ok = self.add_playlist(pid, name, image, only=[t.id for t in due])
        if ok:
            with self.lock:
                a = self.auto.get(pid)
                if a is not None:
                    for t in due:
                        a.setdefault("tried", {})[t.id] = now
        self._auto_note(pid, f"Searching for {len(due)} song{'s' if len(due) != 1 else ''}" if ok
                        else "Waiting to start", True)
        self._save_auto()
        return len(due) if ok else 0

    def _append_tracks(self, pid, tracks):
        """Add songs to a playlist that's downloading right now; they go to the back of its line."""
        with self.lock:
            j, rt = self.jobs.get(pid), self.rt.get(pid)
            if not j or not rt or j["phase"] != "running":
                return
            have = {getattr(t, "id", None) for t in rt.tracks}
            for t in tracks:
                if t.id in have:
                    continue
                i = len(rt.tracks)
                rt.tracks.append(t)
                row = {"title": t.title, "artists": ", ".join(t.artists), "thumb": t.thumb,
                       "state": "pending", "detail": "", "pct": 0}
                k = self.library.find(t)
                if k:
                    self.library.link(t, k)
                    self.library.mark_playlist(pid, t)
                    row.update(state="skipped", detail="already downloaded", file=self.library.path_for(k), had=True)
                    if getattr(t, "from_album", False):   # a song you already had, now part of this album
                        self.copier.submit(self._album_tags, self.library.path_for(k), t)
                else:
                    rt.order[i] = (j["seq"], i)
                    rt.pending.append(i)
                j["tracks"].append(row)
                if j.get("only") is not None:
                    j["only"].append(t.id)   # so a restart picks these up too
            self.library.save()
        self._sync_job(pid)
        self._persist()
        self.wake.set()
        self._changed()

    def has_test(self, pid):
        t = self.tests.get(pid)
        return bool(t and time.time() - t["at"] < TEST_RESULTS_KEEP)

    def retry_now(self, pid, idxs):
        """A song waiting for its automatic retry: try it straight away, ahead of the line."""
        with self.lock:
            j, rt = self.jobs.get(pid), self.rt.get(pid)
            if not j or not rt:
                return False
            idxs = [i for i in idxs if i in rt.later]
            for i in idxs:
                rt.later.pop(i)
                rt.order[i] = (0, i)   # front of the line
                if i not in rt.pending:
                    rt.pending.append(i)
                j["tracks"][i].update(state="pending", detail="trying again now", pct=0)
            if not idxs:
                return False
        self.loop.call_soon_threadsafe(self.wake.set)
        self._changed()
        return True

    def retry(self, pid, idxs, flex=False):
        """Search again for songs that weren't found. flex: loosen the rules in your order."""
        with self.lock:
            j, rt = self.jobs.get(pid), self.rt.get(pid)
            if not j or not rt or j["phase"] in ("loading",):
                return False
            idxs = [i for i in idxs if 0 <= i < len(j["tracks"]) and j["tracks"][i]["state"] == "failed"]
            if not idxs:
                return False
            if rt.stop.is_set():
                rt.stop = asyncio.Event()
            for i in idxs:
                row = j["tracks"][i]
                row.update(state="pending", detail="flexible search" if flex else "searching again", pct=0,
                           retried=row.get("retried", 0) + 1, flex=bool(flex))
                rt.missing.discard(i)
                rt.preset.pop(i, None)
                rt.flex[i] = bool(flex)
                rt.auto[i] = 9   # you're retrying it yourself: no more automatic tries
                rt.later.pop(i, None)
                self.seq += 1
                rt.order[i] = (self.seq, 0)
                if i not in rt.pending:
                    rt.pending.append(i)
            j["phase"] = "running"
        self.loop.call_soon_threadsafe(self.wake.set)
        self._persist()
        self._changed()
        return True

    def stop_playlist(self, pid):
        self.loop.call_soon_threadsafe(self._stop, pid)

    def dismiss(self, pid):
        with self.lock:
            j = self.jobs.get(pid)
            if j and j["phase"] not in ("loading", "running"):
                del self.jobs[pid]
                self.rt.pop(pid, None)

    def busy(self):
        with self.lock:
            return any(j["phase"] in ("loading", "running") for j in self.jobs.values())

    # ---- Wi-Fi only ----
    on_mobile = False
    sched_override = False   # "Download now" pressed: ignore the schedule until the queue is empty

    def outside_schedule(self):
        s = self.cfg["search"]
        if not s.get("schedule_on") or self.sched_override:
            return False
        h, a, b = time.localtime().tm_hour, int(s.get("schedule_from", 1)) % 24, int(s.get("schedule_to", 7)) % 24
        inside = (a <= h < b) if a < b else (h >= a or h < b) if a != b else True
        return not inside

    # ---- offline mode (Settings): no downloading, no sharing, nothing fetched; just play what you have ----
    OFFLINE_FILE = os.path.join(DATA_DIR, "offline.json")

    # Music and podcasts each have their own Offline mode, and each can also come on by itself on mobile data.
    def _offline_load(self):
        if not hasattr(self, "_offline"):
            try:
                with open(self.OFFLINE_FILE) as f:
                    d = json.load(f)
            except Exception:
                d = {}
            self._offline = bool(d.get("on"))
            old = d.get("auto")   # the earlier single choice: off / all / music / pods
            self._offline_pods = bool(d.get("pods_on", self._offline))   # before, Offline mode covered podcasts too
            self._auto_music = bool(d.get("auto_music", old in ("all", "music")))
            self._auto_pods = bool(d.get("auto_pods", old in ("all", "pods")))

    @property
    def offline_manual(self):
        self._offline_load()
        return self._offline

    @property
    def pods_manual(self):
        self._offline_load()
        return self._offline_pods

    @property
    def auto_offline(self):   # {"music": bool, "pods": bool}
        self._offline_load()
        return {"music": self._auto_music, "pods": self._auto_pods}

    @property
    def offline(self):
        """Music offline: switched on in Settings, or on mobile data with 'Go offline on mobile data'."""
        self._offline_load()
        return self._offline or (self.on_mobile and self._auto_music)

    @property
    def pods_offline(self):
        """Podcasts offline: their own Offline mode, or on mobile data with their 'Go offline on mobile data'."""
        self._offline_load()
        return self._offline_pods or (self.on_mobile and self._auto_pods)

    def _offline_save(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(self.OFFLINE_FILE, "w") as f:
                json.dump({"on": self._offline, "pods_on": self._offline_pods,
                           "auto_music": self._auto_music, "auto_pods": self._auto_pods}, f)
        except Exception:
            pass
        self._net_update()
        self._shares_changed()

    def set_offline(self, on=None, pods_on=None, auto_music=None, auto_pods=None):
        self._offline_load()
        if on is not None:
            self._offline = bool(on)
        if pods_on is not None:
            self._offline_pods = bool(pods_on)
        if auto_music is not None:
            self._auto_music = bool(auto_music)
        if auto_pods is not None:
            self._auto_pods = bool(auto_pods)
        self._offline_save()

    def block_reason(self):
        if self.offline:
            return "offline"
        if bool(self.cfg["search"].get("wifi_only")) and self.on_mobile:
            return "mobile"
        if self.outside_schedule():
            return "schedule"
        return None

    def downloads_blocked(self):
        return self.block_reason() is not None

    def ignore_schedule(self):
        self.sched_override = True
        self._net_update()

    def set_network(self, mobile):
        """Called when the phone switches between Wi-Fi and mobile data."""
        self.on_mobile = bool(mobile)
        self._net_update()
        self._shares_changed()

    # ---- sharing ----
    _shared = {}          # folder path -> aioslsk shared directory, while connected
    _share_lock = None

    def share_dirs(self):
        """The folders to share right now: none if sharing is off, or on mobile data with 'Only on Wi-Fi'."""
        sl = self.cfg["soulseek"]
        if not sl.get("share_downloads") or self.offline:
            return []
        if sl.get("share_wifi_only", False) and self.on_mobile:
            return []
        with self.lock:
            default = [self.library.root] + ([self.library.pf_base] if self.cfg.get("storage") == "folders" else [])
        dirs = [os.path.expanduser(d) for d in (sl.get("share_dirs") or []) if str(d).strip()] or default
        return sorted({os.path.realpath(d) for d in dirs if os.path.isdir(d)})

    def sharing_state(self):
        sl = self.cfg["soulseek"]
        if not sl.get("share_downloads"):
            return "off"
        if sl.get("share_wifi_only", False) and self.on_mobile:
            return "paused"
        return "on" if self._shared else "waiting"

    def _shares_changed(self):
        if getattr(self, "loop", None) is not None:
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._apply_shares()))

    async def _apply_shares(self):
        """Make the folders shared on Soulseek match share_dirs(): add new ones (and scan them), drop the rest."""
        if self._share_lock is None:
            self._share_lock = asyncio.Lock()
        async with self._share_lock:
            c = self.client
            if not c:
                return
            try:
                from aioslsk.shares.model import DirectoryShareMode
            except Exception:
                return
            want = set(self.share_dirs())
            shared = dict(self._shared)
            for path in [p for p in shared if p not in want]:
                try:
                    c.shares.remove_shared_directory(shared.pop(path))
                except Exception as e:
                    print(f"[share] couldn't stop sharing {path}: {e}")
            added = []
            for path in sorted(want - set(shared)):
                try:
                    shared[path] = c.shares.add_shared_directory(path, share_mode=DirectoryShareMode.EVERYONE)
                    added.append(shared[path])
                except Exception as e:
                    print(f"[share] couldn't share {path}: {e}")
            self._shared = shared
            self._changed()
            for d in added:
                try:
                    await c.shares.scan_directory_files(d)
                    await c.shares.scan_directory_file_attributes(d)
                except Exception as e:
                    print(f"[share] couldn't scan {getattr(d, 'directory', d)}: {e}")

    def _net_update(self):
        blocked = self.downloads_blocked()
        def apply():
            if blocked:
                self.netblock.set()          # stops songs that are downloading: they go back to waiting
            else:
                self.netblock.clear()
                self.wake.set()              # and pick up again here
        if getattr(self, "netblock", None) is not None:
            self.loop.call_soon_threadsafe(apply)
        self._changed()

    def reload_config(self):
        new, old = self.load_cfg(), self.cfg
        self.cfg = new
        self._net_update()
        with self.lock:
            self.library.configure(new)
            self.library.rescan()
            self.library.dedupe()
            self.library.save()
        login = lambda c: {k: v for k, v in c["soulseek"].items() if not k.startswith("share")}
        if login(new) != login(old) and not self.busy():
            asyncio.run_coroutine_threadsafe(self._close_client(), self.loop)
        self._shares_changed()   # sharing changes apply straight away, without logging in again
        self.loop.call_soon_threadsafe(self._ensure_workers)

    def snapshot(self):
        with self.lock:
            jobs = []
            for j in sorted(self.jobs.values(), key=lambda j: j["started"]):
                tr = j["tracks"]
                c = collections.Counter(t["state"] for t in tr)
                jobs.append({**{k: v for k, v in j.items() if k != "tracks"},
                             "tracks": [dict(t) for t in tr], "total": len(tr),
                             "ok": c["done"], "skipped": c["skipped"], "failed": c["failed"],
                             "active": sum(c[s] for s in ACTIVE_STATES) + c["waiting"],
                             "has_test": self.has_test(j["id"])})
            # downloads that haven't started yet, in the order they'll start
            line = sorted((min(rt.order.get(i, (0, i)) for i in rt.pending), pid) for pid, rt in self.rt.items()
                          if rt.pending and not rt.active and not rt.stop.is_set()
                          and self.jobs.get(pid, {}).get("phase") == "running")
            busy = any(rt.active for rt in self.rt.values())
            pos = {pid: n + (1 if busy else 0) for n, (_, pid) in enumerate(line)}
            for jj in jobs:
                jj["line"] = pos.get(jj["id"]) or 0
            return {"jobs": jobs, "client": dict(self.client_info), "parallel": self.parallel(), "counts_ver": self.library.counts_ver,
                    "network": {"offline": self.offline, "offline_manual": self.offline_manual, "pods_manual": self.pods_manual, "auto_offline": self.auto_offline, "pods_offline": self.pods_offline, "mobile": self.on_mobile, "sharing": self.sharing_state(), "waiting": self.downloads_blocked(), "reason": self.block_reason(),
                                "schedule": {"on": bool(self.cfg["search"].get("schedule_on")),
                                             "from": self.cfg["search"].get("schedule_from", 1), "to": self.cfg["search"].get("schedule_to", 7)}},
                    "storage": self.cfg["storage"]}

    def saved_count(self, pid):
        with self.lock:
            return self.library.saved_count(pid)

    def song_total(self, pid):
        """How many playable songs the playlist had when Rover last read it (None if never read)."""
        with self.lock:
            k = self.library.pl_tracks.get(pid)
            return len(k["t"]) if k and k.get("t") else None

    _lists_busy = False

    def refresh_song_lists(self, playlists, sp):
        """In the background, read the song list of each playlist that changed on Spotify (or was never read),
        so every card's "N saved" is right without opening it. One at a time, gently."""
        if self._lists_busy:
            return
        todo = [(p["id"], p.get("snapshot_id")) for p in playlists if p and p.get("id")
                and (p["id"] not in self.library.pl_tracks
                     or (self.library.pl_tracks[p["id"]] or {}).get("snap") != p.get("snapshot_id"))]
        if not todo:
            return
        self._lists_busy = True

        def run():
            try:
                for pid, snap in todo:
                    try:
                        tracks = sp.playlist_tracks(pid)
                    except Exception:
                        break   # offline or Spotify said no: try again next time
                    with self.lock:
                        self.library.remember_tracks(pid, tracks, snap)
                        self.library.save()
                    self._changed()
                    self.auto_saw(pid, tracks, snap)   # the playlist changed: queue new songs straight away
                    time.sleep(0.4)
            finally:
                self._lists_busy = False
        threading.Thread(target=run, daemon=True).start()

    # ---- library editing (from the app); songs are identified by full path ----
    def songs(self):
        with self.lock:
            return self.library.song_list()

    def playlists(self):
        with self.lock:
            return self.library.list_playlists()

    def playlist_songs(self, name):
        with self.lock:
            return self.library.read_playlist(name)

    def playlists_with(self, path):
        """The playlists a song is in: the same file (in folder mode, a copy with the same file name counts too).
        Reads only the playlist files, so it's quick even with a big library."""
        want = os.path.normpath(path or "")
        base = os.path.basename(want)
        out = []
        with self.lock:
            lib = self.library
            for n in lib.playlist_names():
                hit = any(os.path.normpath(f) == want or (lib.mode == "folders" and os.path.basename(f) == base)
                          for f in lib._read_m3u(lib.m3u_path(n)))
                if not hit and lib.mode == "folders":
                    d = lib.playlist_dir(n)
                    hit = os.path.isfile(os.path.join(d, base))
                if hit:
                    out.append(n)
        return out

    def allowed(self, path):
        p = os.path.realpath(path or "")
        with self.lock:
            roots = self.library.allowed_roots()
        return os.path.isfile(p) and is_audio(p) and any(p.startswith(r + os.sep) for r in roots)

    def delete_songs(self, paths):
        with self.lock:
            for p in paths:
                if self.allowed(p):
                    self.library.delete_song(p)
            self.library.save()

    def playlist_add(self, name, paths):
        """Adds songs by reference: the file itself stays where it is (never copied)."""
        paths = [os.path.normpath(p) for p in paths if self.allowed(p)]
        with self.lock:
            lib = self.library
            lib.write_playlist(name, lib.read_playlist(name) + paths)

    def playlist_rename(self, old, new):
        with self.lock:
            name = self.library.rename_playlist(old, new)
            for j in self.jobs.values():
                if j["name"] == old:
                    j["name"] = name
            self.library.save()
            return name

    def dedupe(self):
        with self.lock:
            r = self.library.dedupe()
            self.library.save()
            return r

    def playlist_cover(self, name):
        with self.lock:
            p = self.library.cover_path(name)
        return p if os.path.isfile(p) else None

    def set_playlist_cover(self, name, data):
        with self.lock:
            if data:
                self.library.set_cover(name, data)
                self.library.auto_covers.add(name)
            else:
                self.library.remove_cover(name)
            self.library.save()

    def playlist_remove(self, name, paths):
        with self.lock:
            self.library.remove_from_playlist(name, paths)
            self.library.save()

    def playlist_delete(self, name):
        with self.lock:
            self.library.delete_playlist(name)
            self.library.save()

    # ---- loop thread ----
    def _thread(self):
        asyncio.set_event_loop(self.loop)
        self.wake = asyncio.Event()
        self.netblock = asyncio.Event()   # set while downloads must wait (Wi-Fi only, and on mobile data)
        self.client_lock = asyncio.Lock()
        self.ready.set()
        self.loop.run_until_complete(self._main())

    def parallel(self):
        return max(1, min(int(self.cfg["search"].get("parallel_downloads", 3)), 10))

    def _ensure_workers(self):
        for i in range(self.parallel()):
            if i not in self.workers or self.workers[i].done():
                self.workers[i] = self.loop.create_task(self._worker(i))

    async def _main(self):
        self._ensure_workers()
        self._resume()
        idle_since = None
        next_auto = time.time() + 45
        while True:
            await asyncio.sleep(5)
            if self.auto and time.time() >= next_auto:
                next_auto = time.time() + self.AUTO_EVERY
                self.loop.create_task(self._auto_check())
            # the download schedule: open or close the window as the clock moves on
            if bool(self.netblock.is_set()) != self.downloads_blocked():
                self._net_update()
            if self.busy():
                idle_since = None
            else:
                if self.sched_override and not any(j["phase"] == "running" for j in self.jobs.values()):
                    self.sched_override = False   # queue finished: the schedule applies again
                    self._net_update()
                idle_since = idle_since or time.time()
                if self.client and time.time() - idle_since > 180:
                    await self._close_client()

    def _changed(self):
        if self.on_change:
            try:
                self.on_change(self.snapshot())
            except Exception:
                pass

    def _set(self, pid, idx, **kw):
        with self.lock:
            j = self.jobs.get(pid)
            if j and idx < len(j["tracks"]):
                j["tracks"][idx].update(kw)
        self._changed()

    def _persist(self):
        with self.lock:
            todo = [{"id": j["id"], "name": j["name"], "image": j["image"], "only": j.get("only"), "one": j.get("one"), "add_to": j.get("add_to")}
                    for j in self.jobs.values() if j["phase"] in ("loading", "running") and not j["dry_run"]]
        try:
            atomic_json(os.path.join(DATA_DIR, "queue.json"), todo)
        except Exception:
            pass

    def _resume(self):
        for p in (os.path.join(DATA_DIR, "queue.json"), os.path.join(self.library.root, ".queue.json")):
            try:
                with open(p) as f:
                    saved = json.load(f)
            except Exception:
                continue
            for j in saved:
                self.add_playlist(j["id"], j["name"], j.get("image"), only=j.get("only"), one=j.get("one"), add_to=j.get("add_to"))
            return

    async def _load(self, pid):
        """Read the songs and start. Any problem ends the job with a message: it used to be able to stop
        half-way through starting, and then sat at "loading" for ever, so Download, Test search and
        auto-download all did nothing for that playlist until Rover was restarted."""
        try:
            await self._load_inner(pid)
        except Exception as e:
            with self.lock:
                stuck = (self.jobs.get(pid) or {}).get("phase") == "loading"
            if stuck:
                self._fail_job(pid, f"Couldn't start: {e}")

    async def _load_inner(self, pid):
        try:
            sp = None if pid.startswith(("dz:", "track:dz", "album:dz")) else self.get_spotify()   # Deezer playlists, albums and songs need no Spotify
            one = (self.jobs.get(pid) or {}).get("one")
            if pid.startswith("redo:") and one:
                def fetch():
                    t = None
                    if one.get("id"):
                        try:
                            t = sp.track(one["id"])
                        except Exception:
                            t = None
                    if t is None:
                        t = ss.Track(id=one.get("id") or one["redo"]["key"], title=one["title"], artists=one["artists"],
                                     album=one.get("album", ""), duration=one.get("duration", 0),
                                     art_url=one.get("image"), thumb=one.get("image"))
                    t.redo = dict(one["redo"])
                    return [t]
            elif pid.startswith("track:") and one:
                fetch = lambda: [ss.Track(id=one["id"], title=one["title"], artists=one["artists"],
                                          album=one.get("album", ""), duration=one.get("duration", 0),
                                          art_url=one.get("image_large") or one.get("image"),
                                          thumb=one.get("image"), artist_ids=one.get("artist_ids", []))]
            elif pid == "liked":
                fetch = sp.liked_tracks
            elif pid.startswith("album:dz"):   # an album from a Deezer artist page
                fetch = lambda: ss.deezer_album(pid[6:])[1]
            elif pid.startswith("album:"):
                fetch = lambda: sp.album_tracks(pid[6:])
            elif pid.startswith("dz:"):   # a public Deezer playlist from Search
                fetch = lambda: ss.deezer_playlist_tracks(pid)
            else:
                fetch = lambda: sp.playlist_tracks(pid)
            tracks = await asyncio.wait_for(self.loop.run_in_executor(None, fetch), 150)
            if not pid.startswith(("redo:", "track:")):
                with self.lock:
                    self.library.remember_tracks(pid, tracks)   # for the playlist cards' "N saved"
            only = (self.jobs.get(pid) or {}).get("only")
            if only:   # you picked which songs to download
                wanted = set(only)
                tracks = [t for t in tracks if t.id in wanted]
        except asyncio.TimeoutError:
            return self._fail_job(pid, "Spotify took too long to send the song list. Try again in a moment.")
        except ss.NeedLogin:
            return self._fail_job(pid, "Spotify needs you to log in again (Settings › Spotify). Your downloaded music still works.")
        except ss.SpotifyOffline:
            return self._fail_job(pid, "You're offline, so Rover couldn't get the song list from Spotify. Try again once you're connected.")
        except Exception as e:
            if "403" in str(e) and pid == "liked":
                return self._fail_job(pid, "Spotify needs you to log in again to allow access to your Liked Songs.")
            return self._fail_job(pid, f"Couldn't read it from Spotify: {e}")
        if pid.startswith("album:"):
            for t in tracks:
                t.from_album = True
        rt = SimpleNamespace(tracks=tracks, pending=collections.deque(), active=0, stop=asyncio.Event(),
                             preset={}, found={}, missing=set(), flex={}, order={}, later={}, auto={}, src={})
        test = self.tests.get(pid) if self.has_test(pid) else None
        with self.lock:
            j = self.jobs.get(pid)
            if not j:
                return
            use_test = j["from_test"] and test and not j["dry_run"]
            if not j["dry_run"]:
                j["name"] = self.library.names.get(pid, j["name"])   # keep your renamed name
                self.library.names[pid] = j["name"]
            rows = []
            for i, t in enumerate(tracks):
                row = {"title": t.title, "artists": ", ".join(t.artists), "thumb": t.thumb,
                       "state": "pending", "detail": "", "pct": 0}
                k = None if getattr(t, "redo", None) else self.library.find(t)   # downloading again: never skip
                key = song_key(t.artist, t.title)
                if k:
                    self.library.link(t, k)
                    self.library.mark_playlist(pid, t)
                    row.update(state="skipped", detail="already downloaded", file=self.library.path_for(k), had=True)
                elif use_test and key in test["missing"]:
                    row.update(state="failed", detail="not found in the test search")
                else:
                    if use_test and key in test["found"]:
                        rt.preset[i] = test["found"][key]
                    rt.order[i] = (j["seq"], i)
                    rt.pending.append(i)
                rows.append(row)
            j["tracks"] = rows
            j["phase"] = "running"
            j.pop("ask", None); j.pop("album_src", None)
            self.rt[pid] = rt
            # an album: first look for one person who has every song still needed, so it all comes from one copy
            album_first = pid.startswith("album:") and len(rt.pending) >= 2 and not use_test
            rt.hold = album_first
            self.library.save()
        if album_first:
            self.loop.create_task(self._album_source(pid))
        self._sync_job(pid)
        self._maybe_finish(pid)
        self.wake.set()
        self._changed()

    def _fail_job(self, pid, msg):
        with self.lock:
            if pid in self.jobs:
                self.jobs[pid].update(phase="error", error=msg)
        self._persist()
        self._changed()

    def _stop(self, pid):
        rt = self.rt.get(pid)
        with self.lock:
            j = self.jobs.get(pid)
            if not j:
                return
            if not rt:
                j["phase"] = "stopped"
            else:
                rt.stop.set()
                rt.pending.clear()
                for i in list(rt.later):   # songs waiting to be tried again: stop those too
                    rt.later.pop(i)
                    j["tracks"][i].update(state="pending", detail="", pct=0)
        self._maybe_finish(pid)
        self._persist()
        self._changed()

    def _next_item(self):
        """The next song to look for: the one you asked for first (first come, first served)."""
        with self.lock:
            now = time.time()
            for pid, rt in self.rt.items():   # songs whose wait before another try is over join the line
                for i, at in list(rt.later.items()):
                    if at <= now and not rt.stop.is_set():
                        rt.later.pop(i)
                        self.seq += 1
                        rt.order[i] = (self.seq, 0)
                        rt.pending.append(i)
                        self.jobs[pid]["tracks"][i].update(state="pending", detail="trying again")
            best = None
            for pid, rt in self.rt.items():
                if not rt.pending or rt.stop.is_set() or self.jobs.get(pid, {}).get("phase") != "running" or getattr(rt, "hold", False):
                    continue
                cand = rt.pending
                if getattr(rt, "album_active", 0) and getattr(rt, "album_set", None):
                    # a song is already coming from the person with the whole album: the rest of theirs wait their turn
                    cand = [x for x in rt.pending if not (x in rt.album_set and rt.preset.get(x))]
                    if not cand:
                        continue
                i = min(cand, key=lambda x: rt.order.get(x, (0, x)))
                k = rt.order.get(i, (0, i))
                if best is None or k < best[0]:
                    best = (k, pid, i)
            if not best:
                return None
            _, pid, i = best
            self.rt[pid].pending.remove(i)
            return pid, i

    def _try_later(self, pid, idx, rt, reason):
        """Not found or timed out: try again later instead of giving up. True if it will be tried again."""
        job = self.jobs.get(pid) or {}
        if job.get("dry_run") or rt.stop.is_set():
            return False
        n = rt.auto.get(idx, 0)
        tries = 2 if self.cfg["search"].get("auto_flex") else 1
        if n >= tries:
            return False
        rt.auto[idx] = n + 1
        wait = AUTO_RETRY_DELAYS[n]
        rt.later[idx] = time.time() + wait
        rt.flex[idx] = n == 1   # the second try is the flexible one
        if n == 1:
            reason += ", flexible search next"
        self._set(pid, idx, state="later", pct=0, retry_at=rt.later[idx],
                  detail=reason[:1].upper() + reason[1:])
        return True

    async def _album_source(self, pid):
        """Album downloads: search for the album and look for one person who has every song still needed
        (in one folder, at your quality). Found: every song comes from them. Not found: the download waits and
        asks you whether to change your quality settings and look again, use the closest match and search for
        the rest one by one, or search for every song one by one."""
        rt, j = self.rt.get(pid), self.jobs.get(pid)
        if not rt or not j:
            return
        idxs = list(rt.pending)
        tracks = [rt.tracks[i] for i in idxs]
        with self.lock:
            j["album_src"] = "Looking for one person with the whole album…"
        self._changed()
        best = (0, 0, None, {})
        try:
            await self._ensure_client()
            cfg = self._search_cfg(rt, idxs[0])
            q, sc = cfg["quality"], cfg["search"]
            t0 = tracks[0]
            artist = ss.norm(t0.artist or ""); album = ss.norm(ss.clean_title(t0.album or ""))
            queries = [x for x in (f"{artist} {album}".strip(), album if len(album.split()) >= 2 else "") if x]
            excluded = getattr(self.client.searches, "excluded_search_phrases", None) or []
            seen, groups = set(), {}
            for query in queries:
                if ss.blocked(query, excluded):
                    continue
                req = await self.client.searches.search(query)
                for _ in range(sc["wait_seconds"] + 2):
                    if rt.stop.is_set():
                        raise ss.Stopped()
                    await asyncio.sleep(1)
                for c in ss.candidates_from_results(list(req.results)):
                    if (c.username, c.filename) in seen:
                        continue
                    seen.add((c.username, c.filename))
                    groups.setdefault((c.username, os.path.dirname(c.filename.replace("\\", "/"))), []).append(c)
            for where, cs in groups.items():
                picks, total = {}, 0.0
                for i, t in zip(idxs, tracks):
                    ok = [c for c in cs if ss.matches_track(c, t, sc["skip_words"]) and ss.passes_quality(c, t, q) is None]
                    if ok:
                        for c in ok:
                            c.score = ss.score(c, t, q)
                        picks[i] = max(ok, key=lambda c: (c.score, c.free_slot))
                        total += picks[i].score
                if picks and (len(picks), total) > (best[0], best[1]):
                    best = (len(picks), total, where, picks)
        except ss.Stopped:
            with self.lock:
                rt.hold = False
            self._maybe_finish(pid)
            return
        except Exception:
            best = (0, 0, None, {})   # couldn't search: carry on song by song
            with self.lock:
                rt.album_best = best
            return self.album_choice(pid, "single")
        with self.lock:
            rt.album_best = best
            n = len(idxs)
            if best[0] == n:
                j["album_src"] = f"All {n} songs from one person ({best[2][0]})"
        if best[0] == n:
            return self.album_choice(pid, "best", note=False)
        with self.lock:
            j["ask"] = {"have": best[0], "of": n, "user": best[2][0] if best[2] else ""}
            j["album_src"] = (f"No one has the whole album at your quality. Closest: {best[0]} of {n} songs from one person."
                              if best[0] else "No one has the whole album at your quality.")
        self._changed()

    def album_choice(self, pid, choice, note=True):
        """Your answer to "no one has the whole album": "retry" (look again, e.g. after changing your quality
        settings), "best" (the closest match for what they have, the rest one by one) or "single" (every song
        one by one)."""
        rt, j = self.rt.get(pid), self.jobs.get(pid)
        if not rt or not j:
            return False
        if choice == "retry":
            with self.lock:
                j.pop("ask", None)
            self.loop.call_soon_threadsafe(lambda: self.loop.create_task(self._album_source(pid)))
            self._changed()
            return True
        with self.lock:
            best = getattr(rt, "album_best", (0, 0, None, {}))
            if choice == "best" and best[3]:
                rt.album_user = best[3][next(iter(best[3]))].username
                rt.album_set = set()
                for i, c in best[3].items():
                    if i in rt.pending:
                        rt.preset[i] = [c]
                        rt.album_set.add(i)
                akey = (rt.tracks[next(iter(best[3]))].album or "").lower()
                if akey and best[2]:
                    rt.src[akey] = [best[2]]
                if note and best[0]:
                    j["album_src"] = f"{best[0]} songs from one person; looking for the rest one by one"
            elif note:
                j["album_src"] = "Looking for each song one by one"
            j.pop("ask", None)
            rt.hold = False
        self.loop.call_soon_threadsafe(self.wake.set)   # (also called from the app's request threads)
        self.loop.call_soon_threadsafe(self._ensure_workers)
        self.loop.call_soon_threadsafe(self._maybe_finish, pid)
        self._changed()
        return True

    def _search_cfg(self, rt, idx):
        """The rules for this search. The second search (an automatic retry after a song wasn't found)
        may accept a lower quality, if you set one in Settings."""
        q = self.cfg["quality"]
        if not 1 <= rt.auto.get(idx, 0) < 9 or not (q.get("second_min_tier") or q.get("second_min_kbps")):
            return self.cfg
        q2 = dict(q)
        if q.get("second_min_tier") in ss.MIN_TIERS:
            q2["min_tier"] = q["second_min_tier"]
        q2["min_kbps"] = int(q.get("second_min_kbps") or 0)
        return dict(self.cfg, quality=q2)

    def _give_up(self, pid, idx, rt, reason):
        rt.missing.add(idx)
        # tried automatically already: offer the flexible search straight away
        extra = {"retried": max(1, (self.jobs[pid]["tracks"][idx].get("retried") or 0))} if rt.auto.get(idx) else {}
        self._set(pid, idx, state="failed", detail=reason, **extra)

    async def _worker(self, i):
        while True:
            if i >= self.parallel():
                return
            if self.netblock.is_set():       # Wi-Fi only, and the phone is on mobile data
                await asyncio.sleep(2)
                continue
            item = self._next_item()
            if not item:
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), 5)
                except asyncio.TimeoutError:
                    pass
                continue
            pid, idx = item
            rt = self.rt[pid]
            rt.active += 1
            try:
                await self._do(pid, idx, rt)
            except ss.Stopped:
                self._set(pid, idx, state="pending", detail="", pct=0)
            except Exception as e:
                if not self._try_later(pid, idx, rt, "something went wrong"):
                    self._give_up(pid, idx, rt, f"error: {e}")
            finally:
                rt.active -= 1
                self._maybe_finish(pid)

    def _dest_dir(self, job):
        if self.library.mode == "folders":
            return self.library.playlist_dir(job["name"])
        return self.library.root

    async def _do(self, pid, idx, rt):
        t = rt.tracks[idx]
        job = self.jobs[pid]
        key = song_key(t.artist, t.title)
        k = None if getattr(t, "redo", None) else self.library.find(t)
        if k:  # another playlist got it meanwhile
            with self.lock:
                self.library.link(t, k)
                self.library.mark_playlist(pid, t)
                self.library.save()
            self._set(pid, idx, state="skipped", detail="already downloaded", file=self.library.path_for(k))
            self._sync_job(pid)
            return

        other = None if getattr(t, "redo", None) else self.inflight.get(key)
        if other:  # same song is downloading for another playlist: share it
            self._set(pid, idx, state="waiting", detail=f"being downloaded for “{other.owner}”")
            res = await asyncio.shield(other.fut)
            if res.get("path"):
                with self.lock:
                    self.library.link(t, self.library.find(t) or key)
                    self.library.mark_playlist(pid, t)
                    self.library.save()
                k2 = self.library.find(t)
                self._set(pid, idx, state="done", detail=f"shared with “{other.owner}”", pct=100,
                          file=self.library.path_for(k2) if k2 else res.get("path"))
                self._sync_job(pid)
            elif res.get("dry"):
                rt.found[idx] = res["sources"]
                self._set(pid, idx, state="done", detail=res["detail"], pct=100)
            elif res.get("stopped"):
                rt.pending.appendleft(idx)
                self._set(pid, idx, state="pending", detail="")
                self.wake.set()
            else:
                if not self._try_later(pid, idx, rt, "not found yet"):
                    self._give_up(pid, idx, rt, res.get("reason") or "not found")
            return

        fut = self.loop.create_future()
        self.inflight[key] = SimpleNamespace(fut=fut, owner=job["name"])
        result = {}
        album_counted = False
        try:
            self._set(pid, idx, state="searching", detail="connecting to Soulseek…", pct=0)
            await self._ensure_client()
            stop = _Either(rt.stop, self.netblock)
            # songs from the same album: look first where its other songs came from, so it stays one version
            akey = (t.album or "").lower()
            t.prefer = list(rt.src.get(akey, [])) if akey else []
            got = {}
            cfg = self._search_cfg(rt, idx)
            from_album = idx in (getattr(rt, "album_set", None) or ()) and bool(rt.preset.get(idx))
            if from_album:
                with self.lock:
                    rt.album_active = getattr(rt, "album_active", 0) + 1
                album_counted = True
                srch = dict(cfg["search"])
                srch["queue_timeout"] = max(600, int(srch.get("queue_timeout", 45)))   # their queue: they're sending us the album
                cfg = dict(cfg, search=srch)
            if rt.flex.get(idx):
                path, err, sources, what = await flex_download(self.client, t, cfg,
                                                               os.path.dirname(t.redo["file"]) if getattr(t, "redo", None) else self._dest_dir(job), job["dry_run"],
                                                               self._reporter(pid, idx), stop, self.cfg["search"]["flex_order"], got=got)
                self._set(pid, idx, loosened=what)
            else:
                path, err, sources = await download_song(self.client, t, cfg,
                                                         os.path.dirname(t.redo["file"]) if getattr(t, "redo", None) else self._dest_dir(job),
                                                         job["dry_run"], self._reporter(pid, idx), stop,
                                                         preset=rt.preset.get(idx), got=got,
                                                         preset_note=f"from {rt.album_user}, who has the whole album" if from_album else None)
            c = got.get("c")
            if path and c is not None and akey:
                rt.src.setdefault(akey, [])
                where = (c.username, os.path.dirname(c.filename.replace("\\", "/")))
                if where not in rt.src[akey]:
                    rt.src[akey].append(where)
            if path and getattr(t, "redo", None):
                path = await self._finish_redo(t, path)
                result = {"path": path}
                self._set(pid, idx, file=path)
            elif path:
                with self.lock:
                    self.library.add(t, path)
                    self.library.mark_playlist(pid, t)
                    self.library.save()
                self.copier.submit(self._album_tags, path, t)
                if job.get("add_to"):   # a suggested song you added to one of your playlists: it joins it once it's here
                    try:
                        self.playlist_add(job["add_to"], [path])
                    except Exception:
                        pass
                result = {"path": path}
                self._set(pid, idx, file=path)   # playable from the download screen
                self._sync_job(pid)
            elif err:
                result = {"reason": err}
                if not self._try_later(pid, idx, rt, "not found yet" if "no match" in err or "not found" in err else "didn't start in time"):
                    self._give_up(pid, idx, rt, err)
            else:
                rt.found[idx] = sources
                result = {"dry": True, "sources": sources, "detail": job["tracks"][idx]["detail"]}
        except ss.Stopped:
            result = {"stopped": True}
            raise
        except Exception as e:
            result = {"reason": f"error: {e}"}
            raise
        finally:
            self.inflight.pop(key, None)
            if album_counted:
                with self.lock:
                    rt.album_active = max(0, getattr(rt, "album_active", 1) - 1)
                self.wake.set()   # the next song from them can start
            if not fut.done():
                fut.set_result(result)

    def _reporter(self, pid, idx):
        speed = {"t": None, "b": 0, "v": 0.0}

        def rep(kind, **d):
            if kind in ("searching", "connecting", "queued"):
                self._set(pid, idx, state=kind, detail=d["msg"])
            elif kind == "status":
                self._set(pid, idx, detail=d["msg"])
            elif kind == "progress":
                now, got = time.time(), d.get("got", 0)
                if speed["t"] and now > speed["t"] and got >= speed["b"]:
                    inst = (got - speed["b"]) / (now - speed["t"])
                    speed["v"] = inst if not speed["v"] else 0.6 * speed["v"] + 0.4 * inst   # smoothed
                speed["t"], speed["b"] = now, got
                with self.lock:
                    src = self.jobs[pid]["tracks"][idx].get("source", "")
                self._set(pid, idx, state="downloading", pct=round(d["pct"], 1), detail=src,
                          bytes=got, total=d.get("total", 0), speed=int(speed["v"]))
            elif kind == "source":
                speed.update(t=None, b=0, v=0.0)
                self._set(pid, idx, state="connecting", detail=d["desc"], pct=0, source=d["desc"],
                          bytes=0, total=0, speed=0)
            elif kind == "picked":
                self._set(pid, idx, state="done", detail="would get " + d["desc"], pct=100)
            elif kind == "saved":
                self._set(pid, idx, state="done", detail=d["desc"], pct=100)
        return rep

    def _maybe_finish(self, pid):
        rt = self.rt.get(pid)
        with self.lock:
            j = self.jobs.get(pid)
            if not j or j["phase"] != "running" or not rt:
                return
            if rt.pending or rt.active or rt.later or getattr(rt, "hold", False):
                return
            j["phase"] = "stopped" if rt.stop.is_set() else "finished"
            for t in j["tracks"]:
                if t["state"] in ACTIVE_STATES + ("waiting",):
                    t.update(state="pending", detail="", pct=0)
            if j["dry_run"] and j["phase"] == "finished":   # remember what the test search found
                keys = lambda idxs: {song_key(rt.tracks[i].artist, rt.tracks[i].title) for i in idxs}
                self.tests[pid] = {"at": time.time(),
                                   "found": {song_key(rt.tracks[i].artist, rt.tracks[i].title): src
                                             for i, src in rt.found.items()},
                                   "missing": keys(rt.missing)}
        self._sync_job(pid)
        self._persist()
        self._changed()

    # ---- playlist files and folders ----
    def _sync_job(self, pid):
        with self.lock:
            j, rt = self.jobs.get(pid), self.rt.get(pid)
            if not j or not rt or j["dry_run"] or pid.startswith(("track:", "redo:")):
                return   # (albums still get a playlist file for other music players; Rover shows them in Albums instead)
            paths = []
            for t in rt.tracks:
                k = self.library.find(t)
                if k:
                    paths.append(self.library.path_for(k))
            name, image = j["name"], j.get("image")
        self.copier.submit(self._write_job_playlist, name, paths, image)

    def _album_tags(self, path, track):
        """(in the background) the album's details into a song file from an album download"""
        if not path or not getattr(track, "from_album", False) or not self.cfg.get("album_tags", True):
            return
        try:
            ss.write_album_tags(path, track)
        except Exception:
            pass

    def _write_job_playlist(self, name, paths, image=None):
        try:
            with self.lock:
                lib = self.library
                existing = lib.read_playlist(name)
                ours = {os.path.normpath(p) for p in paths}
                extra = [p for p in existing if os.path.normpath(p) not in ours]   # songs you added yourself
                lib.write_playlist(name, paths + extra)
                want_cover = image and name not in lib.auto_covers and not os.path.isfile(lib.cover_path(name))
            if want_cover:   # first download: use the Spotify cover until you pick your own
                data = ss.fetch(image)
                with self.lock:
                    lib.set_cover(name, data)
                    lib.auto_covers.add(name)
                    lib.save()
        except Exception:
            pass

    # ---- Soulseek connection ----
    async def _ensure_client(self):
        async with self.client_lock:
            if self.client:
                return
            from aioslsk.client import SoulSeekClient
            from aioslsk.settings import (CredentialsSettings, Settings, SharedDirectorySettingEntry,
                                          SharesSettings)
            cfg = self.cfg
            sl = cfg["soulseek"]
            incoming = os.path.join(DATA_DIR, "incoming")
            os.makedirs(incoming, exist_ok=True)
            shares = []   # shared folders are added once connected (see _apply_shares), so they can follow Wi-Fi
            try:
                settings = Settings(
                    credentials=CredentialsSettings(username=sl["username"], password=sl["password"]),
                    shares=SharesSettings(scan_on_start=bool(shares), download=incoming, directories=shares),
                )
            except Exception as e:
                with self.lock:
                    self.client_info = {"state": "error", "error": f"Soulseek settings problem: {e}"}
                self._changed()
                raise RuntimeError("couldn't set up Soulseek")
            for setter in (
                lambda: setattr(settings.network.listening, "port", int(sl.get("port", 60000))),
                lambda: setattr(settings.network.listening, "obfuscated_port", int(sl.get("port", 60000)) + 1),
                lambda: setattr(settings.network.server.reconnect, "auto", True),
                lambda: setattr(settings.network.upnp, "enabled", True),
            ):
                try:
                    setter()
                except Exception:
                    pass
            with self.lock:
                self.client_info = {"state": "connecting", "error": None}
            self._changed()
            # The Soulseek server sometimes hangs up without answering: when it's busy, when the same
            # account logs in from somewhere else at the same moment, or after too many quick logins.
            # That isn't a wrong password, so wait a bit and try again rather than giving up.
            waits = [20, 60, 120, 300]
            attempt = 0
            while True:
                client = SoulSeekClient(settings)
                try:
                    await client.__aenter__()
                    await client.login()
                    break
                except Exception as e:
                    try:
                        await client.__aexit__(None, None, None)
                    except Exception:
                        pass
                    msg = str(e) or e.__class__.__name__
                    low = msg.upper()
                    if "INVALIDPASS" in low or "INVALIDUSERNAME" in low or "EMPTYPASSWORD" in low:
                        err = ("Soulseek says the username or password is wrong. Check them in Settings. "
                               "(New usernames are created on first login, so a typo makes a different account.)")
                        with self.lock:
                            self.client_info = {"state": "error", "error": err}
                        self._changed()
                        raise RuntimeError("couldn't connect to Soulseek")
                    if attempt >= len(waits):
                        err = (f"The Soulseek server keeps hanging up without answering ({msg}). This isn't your "
                               "password. It usually means the server is busy, or your account is logged in "
                               "somewhere else (another spotseek, Nicotine+ or SoulseekQt). Close the others and try again in a few minutes.")
                        with self.lock:
                            self.client_info = {"state": "error", "error": err}
                        self._changed()
                        raise RuntimeError("couldn't connect to Soulseek")
                    wait = waits[attempt]; attempt += 1
                    with self.lock:
                        self.client_info = {"state": "connecting", "error": None,
                                            "note": f"Soulseek server didn't answer, trying again in {wait} s (attempt {attempt + 1} of {len(waits) + 1})"}
                    self._changed()
                    await asyncio.sleep(wait)
            self.client = client
            self._shared = {}
            with self.lock:
                self.client_info = {"state": "connected", "error": None}
            self._changed()
        await self._apply_shares()

    async def _close_client(self):
        async with self.client_lock:
            if self.client:
                try:
                    await self.client.__aexit__(None, None, None)
                except Exception:
                    pass
                self.client = None
                self._shared = {}
                with self.lock:
                    self.client_info = {"state": "offline", "error": None}
                self._changed()
