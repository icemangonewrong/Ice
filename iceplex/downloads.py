"""Downloads (like Plex's): videos kept on this PC so they play with no connection.

One download at a time, in exactly the order you add them (reorder in the Downloads page). A dropped
connection waits 30 s and carries on from the byte where it stopped. Anything downloaded always plays from the
PC's copy, wherever in Ice you press Play.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

import requests
from PySide6.QtCore import QObject, Signal

from .config import cache_dir
from .plex import Item

CHUNK = 1 << 20
RETRY_SECS = 30


_moved = False


def folder() -> Path:
    global _moved
    d = Path(os.environ.get("ICE_DOWNLOADS") or cache_dir() / "Downloads")
    d.mkdir(parents=True, exist_ok=True)
    if not _moved and not os.environ.get("ICE_DOWNLOADS"):
        _moved = True
        _bring_old(d)
    return d


def _bring_old(d: Path):
    """Builds 62-65 kept downloads one folder too high (AppData\\Local\\Downloads). Move Ice's own files (only
    the ones its list names) into Ice's folder."""
    old = cache_dir().parent / "Downloads"
    lst = old / "downloads.json"
    if not lst.exists() or (d / "downloads.json").exists():
        return
    try:
        entries = json.loads(lst.read_text(encoding="utf-8"))
        n = 0
        for e in entries:
            for name in (f"{e['key']}.{e.get('ext') or 'mkv'}", f"{e['key']}.{e.get('ext') or 'mkv'}.part"):
                src = old / name
                if src.exists():
                    shutil.move(str(src), str(d / name))
                    n += 1
        shutil.move(str(lst), str(d / "downloads.json"))
        print(f"Downloads: moved {n} file(s) into {d}")
    except Exception as ex:  # noqa: BLE001
        print(f"Downloads: couldn't move the old downloads: {ex}")


def size_str(n: int) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB", "MB") else f"{n:.1f} {unit}"
        n /= 1000
    return ""


class Manager(QObject):
    changed = Signal()                 # something added / removed / finished / reordered
    progress = Signal(str, int, int)   # key, bytes so far, total

    def __init__(self):
        super().__init__()
        self.client = None
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._cancel: set[str] = set()
        self.current: Optional[str] = None
        self.entries: list[dict] = []
        try:
            self.entries = json.loads((folder() / "downloads.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            self.entries = []
        for e in self.entries:
            if e.get("state") == "downloading":
                e["state"] = "queued"
            if e.get("state") == "done" and not self.path(e).exists():
                e.update(state="queued", received=0)
        threading.Thread(target=self._run, daemon=True, name="downloads").start()

    # -- asking ------------------------------------------------------------------------------
    def path(self, e: dict) -> Path:
        return folder() / f"{e['key']}.{e.get('ext') or 'mkv'}"

    def entry(self, key: str) -> Optional[dict]:
        with self._lock:
            return next((e for e in self.entries if e["key"] == key), None)

    def local_file(self, key: str) -> Optional[str]:
        e = self.entry(key)
        if e and e.get("state") == "done":
            p = self.path(e)
            if p.exists():
                return str(p)
        return None

    def used(self) -> int:
        with self._lock:
            return sum(e.get("size", 0) for e in self.entries if e.get("state") == "done")

    def waiting(self) -> list[dict]:
        with self._lock:
            return [e for e in self.entries if e.get("state") != "done"]

    # -- changing ----------------------------------------------------------------------------
    def add(self, item: Item, show: Optional[Item] = None, quiet: bool = False):
        part = item.part
        if self.entry(item.key) or not part.get("key"):
            return
        d = dict(item.d)
        d.pop("viewOffset", None)
        e = {"key": item.key, "type": item.type or "movie", "title": item.title or "Video",
             "show": item.get("grandparentTitle") or (show.title if show else None),
             "show_key": str(item.get("grandparentRatingKey") or (show.key if show else "") or ""),
             "season": item.get("parentIndex"), "episode": item.get("index"),
             "size": int(part.get("size") or 0), "ext": (part.get("container") or item.media.get("container") or "mkv"),
             "state": "queued", "received": 0, "note": "", "added": time.time(), "item": d,
             "offset": item.offset_ms}
        with self._lock:
            self.entries.append(e)
            self._save()
        if not quiet:
            print(f"Download: added {self.describe(e)}")
            self.changed.emit()
        self._wake.set()

    def add_all(self, items: list[Item], show: Optional[Item] = None):
        for it in items:
            self.add(it, show, quiet=True)
        print(f"Download: added {len(items)} episode(s) in episode order")
        self.changed.emit()

    def remove(self, key: str):
        with self._lock:
            e = self.entry(key)
            if not e:
                return
            self.entries.remove(e)
            self._save()
            if self.current == key:
                self._cancel.add(key)
        for p in (self.path(e), self.path(e).with_suffix(self.path(e).suffix + ".part")):
            try:
                p.unlink()
            except OSError:
                pass
        print(f"Download: removed {self.describe(e)}")
        self.changed.emit()
        self._wake.set()

    def remove_all(self):
        for e in list(self.entries):
            self.remove(e["key"])

    def move(self, key: str, step: int):
        """Moves one waiting video up (-1) or down (+1) in the line."""
        with self._lock:
            waiting = [e for e in self.entries if e.get("state") != "done"]
            done = [e for e in self.entries if e.get("state") == "done"]
            i = next((n for n, e in enumerate(waiting) if e["key"] == key), None)
            if i is None or not 0 <= i + step < len(waiting):
                return
            waiting[i], waiting[i + step] = waiting[i + step], waiting[i]
            self.entries = done + waiting
            self._save()
        self.changed.emit()

    def retry(self, key: str):
        e = self.entry(key)
        if e:
            e.update(state="queued", note="", fail_pos=None, fail_count=0)
            self._save()
            self.changed.emit()
            self._wake.set()

    def note_progress(self, key: str, offset_ms: int):
        e = self.entry(key)
        if e:
            e["offset"] = offset_ms
            self._save()

    def item_of(self, e: dict) -> Item:
        d = dict(e.get("item") or {})
        if e.get("offset"):
            d["viewOffset"] = e["offset"]
        return Item(d)

    @staticmethod
    def describe(e: dict) -> str:
        if e.get("type") == "episode":
            return f"{e.get('show') or ''} S{e.get('season') or 0}E{e.get('episode') or 0} {e.get('title')}"
        return e.get("title") or e.get("key")

    def _save(self):
        with self._lock:
            data = json.dumps(self.entries)
        f = folder() / "downloads.json"
        tmp = f.with_name(f"downloads.{os.getpid()}.tmp")
        try:
            tmp.write_text(data, encoding="utf-8")
            os.replace(tmp, f)
        except OSError:
            pass

    # -- the downloading thread ---------------------------------------------------------------
    def _run(self):
        while True:
            e = None
            with self._lock:
                e = next((x for x in self.entries if x.get("state") == "queued"), None)
                if e and self.client and self.client.server:
                    e["state"] = "downloading"
                    e["note"] = ""
                    self.current = e["key"]
                    self._cancel.discard(e["key"])
                else:
                    e = None
            if not e:
                self._wake.wait(5)
                self._wake.clear()
                continue
            self.changed.emit()
            ok, note = self._download(e)
            with self._lock:
                self.current = None
                still = e in self.entries
                if still:
                    if ok:
                        e.update(state="done", received=e["size"], note="")
                        print(f"Download: done {self.describe(e)}")
                    elif note == "cancelled":
                        pass
                    elif note.startswith("broke off"):
                        # Plex answered but the file stops at the same spot again and again: damaged on the server
                        # (missing articles). After 5 times it's marked failed so it doesn't hold up the line.
                        pos = e.get("received") or 0
                        if e.get("fail_pos") is not None and abs(e["fail_pos"] - pos) < 4_000_000:
                            e["fail_count"] = e.get("fail_count", 1) + 1
                        else:
                            e["fail_pos"], e["fail_count"] = pos, 1
                        if e["fail_count"] >= 5:
                            e.update(state="failed", note=f"Failed – file damaged on the server ({note})")
                            print(f"Download: {self.describe(e)} keeps stopping at {size_str(pos)}; marked damaged, next in line")
                        else:
                            e.update(state="queued", note="Plex had a problem with this file; trying again")
                    else:
                        e.update(state="queued", note=note)
                self._save()
            self.changed.emit()
            if still and not ok and note != "cancelled" and e.get("state") != "failed":
                print(f"Download: interrupted {self.describe(e)} ({note}); trying again in {RETRY_SECS} s")
                self._wake.wait(RETRY_SECS)
                self._wake.clear()

    @staticmethod
    def _same_start(url: str, part, have: int):
        """Resuming without a validator: the first 64 KB on the server must still match the saved start (a
        replaced video has a different header). True = same, False = replaced, None = couldn't check (any answer
        other than the bytes, or no answer): then nothing is resumed."""
        n = min(65536, have)
        try:
            with requests.get(url, headers={"Range": f"bytes=0-{n - 1}"}, stream=True, timeout=(10, 20)) as r:
                if r.status_code not in (200, 206):
                    return None
                got = b""
                for chunk in r.iter_content(16384):     # never more than n bytes, even if it sends the whole file
                    got += chunk
                    if len(got) >= n:
                        break
            if len(got) < n:
                return None
            with open(part, "rb") as f:
                return got[:n] == f.read(n)
        except (requests.RequestException, OSError):
            return None

    def _download(self, e: dict) -> tuple[bool, str]:
        final = self.path(e)
        part = final.with_suffix(final.suffix + ".part")
        url = self.client.direct_url(Item(e["item"]))
        if not url:
            return False, "No server"
        have = part.stat().st_size if part.exists() else 0
        total = e.get("size") or 0
        if total and have == total:
            os.replace(part, final)
            return True, ""
        if have and total and have > total:
            print(f"Download: {self.describe(e)}: partial file is bigger than the video; starting over")
            part.unlink(missing_ok=True)
            have = 0
        same = self._same_start(url, part, have) if have and not e.get("validator") else True
        if same is None:
            # Couldn't ask the server whether it's still the same file: resuming blind could stitch two versions
            # together, so this try stops here and the usual retry asks again.
            return False, "couldn't check the file on the server; trying again"
        if not same:
            # No ETag/Last-Modified to ask "same file?" with, and the file's first bytes on the server no longer
            # match what's saved: it was replaced. Carrying on would mix two versions.
            print(f"Download: {self.describe(e)} changed on the server; starting over")
            part.unlink(missing_ok=True)
            have = 0
        print(f"Download: {'carrying on with' if have else 'starting'} {self.describe(e)}"
              + (f" from {size_str(have)}" if have else ""))
        try:
            headers = {}
            if have:
                headers["Range"] = f"bytes={have}-"
                # Only carry on if it's still the same file; if Plex has a different one now, it sends the whole
                # new file instead and the download starts over (no mixing old and new bytes).
                if e.get("validator"):
                    headers["If-Range"] = e["validator"]
            e["_answered"] = False
            with requests.get(url, headers=headers, stream=True, timeout=(15, 60)) as r:
                e["_answered"] = True       # Plex answered: a break from here on isn't lost service
                if r.status_code >= 500:
                    return False, f"broke off at {size_str(have)} (Plex answered {r.status_code})"
                if r.status_code == 200:
                    if have:
                        print(f"Download: {self.describe(e)} changed on the server or can't resume; starting over")
                    have = 0                      # whole file from the start
                    # Its size is the size of what's coming now (it may be a replacement of another size).
                    n = int(r.headers.get("Content-Length") or 0)
                    if n and n != total:
                        if total:
                            print(f"Download: {self.describe(e)} is {size_str(n)} now (was {size_str(total)})")
                        total = n
                        e["size"] = total
                elif have and r.status_code == 206:
                    from .prefetch import check_range
                    cr = r.headers.get("Content-Range", "")
                    rng = check_range(cr, have, (total - 1) if total else (1 << 62), total or None)
                    if not rng:
                        # Not the part asked for (or the file's size changed): the next try starts over.
                        print(f"Download: {self.describe(e)}: server sent the wrong part ({cr or 'no Content-Range'}); "
                              "starting over next try")
                        part.unlink(missing_ok=True)
                        e.pop("validator", None)
                        return False, "Server sent the wrong part; starting over"
                    if not total:
                        import re as _re
                        m = _re.search(r"/(\d+)\s*$", cr)
                        if m:
                            total = int(m.group(1))
                            e["size"] = total
                elif r.status_code not in (200, 206):
                    return False, f"Plex answered {r.status_code}"
                if have == 0:
                    v = r.headers.get("ETag") or r.headers.get("Last-Modified")
                    if v and not v.startswith("W/"):
                        e["validator"] = v    # remembered for resuming
                    elif "validator" in e:
                        del e["validator"]
                if not total:
                    total = int(r.headers.get("Content-Length") or 0) + have
                    e["size"] = total
                last = 0.0
                with open(part, "ab" if have else "wb") as f:
                    for chunk in r.iter_content(CHUNK):
                        if e["key"] in self._cancel:
                            return False, "cancelled"
                        f.write(chunk)
                        have += len(chunk)
                        e["received"] = have
                        now = time.monotonic()
                        if now - last > 0.5:
                            last = now
                            self.progress.emit(e["key"], have, total)
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as ex:
            if e.get("_answered"):
                return False, f"broke off at {size_str(have)} ({type(ex).__name__})"
            return False, f"Waiting for a connection ({type(ex).__name__})"
        except (requests.RequestException, OSError) as ex:
            return False, f"Waiting for a connection ({type(ex).__name__})"
        if total and have < total:
            return False, f"broke off at {size_str(have)} (ended early)"
        if have == 0:
            # Nothing came (an empty answer, size unknown): never a finished download.
            part.unlink(missing_ok=True)
            e["received"] = 0
            return False, "broke off at 0 B (the server sent an empty file)"   # 5 in a row: marked failed
        if total and have > total:
            # More than the video's size: something mixed in. Never kept as finished.
            part.unlink(missing_ok=True)
            e.pop("validator", None)
            return False, f"got {size_str(have)}, more than the video's {size_str(total)}; starting over"
        if not total:
            e["size"] = have          # size wasn't known: it's what arrived
        try:
            os.replace(part, final)
        except OSError as ex:
            return False, f"Couldn't save ({ex})"
        return True, ""


manager = Manager()


def setup(client):
    manager.client = client
    manager._wake.set()


def free_space() -> int:
    try:
        return shutil.disk_usage(folder()).free
    except OSError:
        return 0
