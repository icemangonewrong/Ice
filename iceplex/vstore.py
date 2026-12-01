"""Downloaded video kept on disk until it's watched.

Everything the player downloads passes through the local relay (prefetch.py), which also saves it here in
4 MB pieces, one folder per video. Close the player and open it again (even after restarting Ice) and the
part already downloaded comes straight off the disk: no waiting and no data used twice. A video's pieces
are deleted once it's watched, and when the total goes over the limit in Settings the videos played
longest ago are deleted first.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from .config import cache_dir

PIECE = 4 * 1024 * 1024

_lock = threading.Lock()
_limit_gb = 10.0
_total: Optional[int] = None      # bytes on disk (counted on first use)
_playing: set[str] = set()        # never deleted while open
_since_check = 0
_trim_busy = False                # one cleanup at a time; more requests just ask it to look again
_trim_again = False
_full = False                     # over the limit with nothing deletable but the video playing: stop saving

# The Plex server the videos come from (set by the window). A rating key only means one title on one server.
server_id = lambda: ""            # noqa: E731
VERSION = "v3"                    # bump to start fresh when the saved format or its checks change


def root() -> Path:
    d = cache_dir() / "videos"
    d.mkdir(parents=True, exist_ok=True)
    return d


def set_limit(gb: float):
    global _limit_gb
    _limit_gb = float(gb)
    request_trim()


def drop_old_format():
    """Saved by builds before 54 (no server in the name, older checks): start those fresh."""
    global _total
    n = 0
    for d in root().iterdir():
        if d.is_dir() and not d.name.endswith(VERSION):
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    if n:
        print(f"video store: removed {n} copies saved by an older build")
        with _lock:
            _total = None


def request_trim():
    """Starts the cleanup unless it's already running (then it takes one more look when it finishes)."""
    global _trim_busy, _trim_again
    with _lock:
        if _trim_busy:
            _trim_again = True
            return
        _trim_busy = True

    def run():
        global _trim_busy, _trim_again
        while True:
            try:
                trim()
            except Exception as e:  # noqa: BLE001
                print(f"video store: cleanup failed ({e})")
            with _lock:
                if not _trim_again:
                    _trim_busy = False
                    return
                _trim_again = False
    threading.Thread(target=run, daemon=True).start()


def enabled() -> bool:
    return _limit_gb > 0


def _name(key: str, size: int, ident: str = "") -> str:
    # One folder per exact file: server + rating key + size + the file's own Plex path (part id and the
    # file's timestamp), so a replaced file — even one of the same size — never reuses old pieces.
    import hashlib
    sid = hashlib.sha1((server_id() or "local").encode()).hexdigest()[:12]
    fid = hashlib.sha1(ident.encode()).hexdigest()[:10] if ident else "nofile"
    return f"{key}-{size}-{sid}{fid}{VERSION}"


def ident_of(url: str) -> str:
    """The file's identity from its Plex URL: /library/parts/<part id>/<file timestamp>/file.ext (no host,
    no token), so the same file reached through another server address is still the same."""
    from urllib.parse import urlsplit
    return urlsplit(url or "").path


def _key_of(dirname: str) -> str:
    return dirname.split("-", 1)[0]


def _count() -> int:
    global _total
    if _total is None:
        n = 0
        for f in root().glob("*/*.p"):
            try:
                n += f.stat().st_size
            except OSError:
                pass
        _total = n
    return _total


class Store:
    """One video's saved pieces."""

    def __init__(self, key: str, size: int, ident: str = ""):
        self.key, self.size = key, size
        self.dir = root() / _name(key, size, ident)
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.utime(self.dir)            # "played recently": deleted last
        except OSError:
            pass
        self.have = set()
        for f in self.dir.glob("*.p"):
            try:
                i = int(f.stem)
                if f.stat().st_size == self._piece_len(i):
                    self.have.add(i)
                else:
                    f.unlink()            # wrong length: never read it back
            except (ValueError, OSError):
                pass
        for f in self.dir.glob("*.tmp"):  # left over from a crash
            try:
                f.unlink()
            except OSError:
                pass

    def _piece_len(self, i: int) -> int:
        return min(PIECE, self.size - i * PIECE)

    def has(self, pos: int) -> bool:
        return pos // PIECE in self.have

    def next_saved(self, pos: int) -> Optional[int]:
        """Start byte of the next saved piece after pos."""
        later = [i for i in self.have if i * PIECE > pos]
        return min(later) * PIECE if later else None

    def read(self, pos: int, end: int) -> Optional[bytes]:
        """Bytes pos..end-1 (within one piece), or None if that piece isn't saved (or was deleted)."""
        i = pos // PIECE
        try:
            with open(self.dir / f"{i}.p", "rb") as f:
                f.seek(pos - i * PIECE)
                return f.read(min(end, (i + 1) * PIECE) - pos)
        except OSError:
            self.have.discard(i)
            return None

    def writer(self) -> "Writer":
        return Writer(self)

    def _save(self, i: int, data: bytes):
        global _total, _since_check
        if i in self.have or not enabled() or _full or len(data) != self._piece_len(i):
            return
        # Its own temporary name: two downloads of the same piece can't write into one file.
        tmp = self.dir / f"{i}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, self.dir / f"{i}.p")
        except OSError as e:
            print(f"video store: couldn't save ({e})")
            try:
                tmp.unlink()
            except OSError:
                pass
            return
        self.have.add(i)
        with _lock:
            _total = _count() + len(data)
            _since_check += 1
            check = _since_check >= 16 or _total > _limit_gb * 1e9
            if check:
                _since_check = 0
        if check:
            request_trim()


class Writer:
    """Collects bytes streamed from the server into whole pieces and saves each one when it's complete."""

    def __init__(self, store: Store):
        self.s = store
        self.start = -1
        self.buf = bytearray()

    def feed(self, pos: int, data: bytes):
        if not enabled():
            return
        while data:
            if self.start >= 0 and pos == self.start + len(self.buf):
                pass
            elif pos % PIECE == 0:
                self.start, self.buf = pos, bytearray()
            else:
                # Not at a piece boundary: skip to the next one (the part before it isn't kept).
                skip = PIECE - pos % PIECE
                if skip >= len(data):
                    self.start = -1
                    return
                pos, data = pos + skip, data[skip:]
                self.start, self.buf = pos, bytearray()
            i = self.start // PIECE
            want = self.s._piece_len(i) - len(self.buf)
            take, data = data[:want], data[want:]
            self.buf += take
            pos += len(take)
            if len(self.buf) == self.s._piece_len(i):
                self.s._save(i, bytes(self.buf))
                self.start, self.buf = -1, bytearray()


_stores: dict[str, Store] = {}


def get(key: str, size: int, url: str = "") -> Store:
    ident = ident_of(url)
    name = _name(key, size, ident)
    with _lock:
        s = _stores.get(name)
        if s is None or not s.dir.exists():
            s = _stores[name] = Store(key, size, ident)
    return s


def opened(key: str):
    _playing.clear()      # one player: the video it now shows is the only one in use
    _playing.add(key)


def closed(key: str):
    _playing.discard(key)


def drop(key: str):
    """Watched: delete what was saved for it."""
    global _total
    for d in root().glob(f"{key}-*"):
        shutil.rmtree(d, ignore_errors=True)
        print(f"video store: watched, deleted the saved copy of {key}")
    with _lock:
        for n in [n for n in _stores if n.startswith(f"{key}-")]:
            del _stores[n]
        _total = None


def trim():
    """Over the limit: delete the videos played longest ago until it fits (never the one playing)."""
    global _total, _full
    limit = _limit_gb * 1e9
    with _lock:
        _total = None
        total = _count()
    if total <= limit:
        _full = False
        return
    dirs = sorted((d for d in root().iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime)
    for d in dirs:
        if total <= limit * 0.95:
            break
        key = _key_of(d.name)
        if key in _playing and d.name.endswith(VERSION):
            continue
        n = sum(f.stat().st_size for f in d.glob("*.p") if f.exists())
        shutil.rmtree(d, ignore_errors=True)
        total -= n
        print(f"video store: over {_limit_gb:g} GB, deleted {key} ({n / 1e9:.1f} GB, played longest ago)")
        with _lock:
            _stores.pop(d.name, None)
    _full = total > limit           # only the playing video is left: don't keep growing past the limit
    with _lock:
        _total = None


def usage_gb() -> float:
    with _lock:
        return _count() / 1e9


def clear():
    global _total
    shutil.rmtree(root(), ignore_errors=True)
    with _lock:
        _stores.clear()
        _total = 0
    time.sleep(0)
