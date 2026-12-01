"""Preloading (the next episode near the end of one, and whatever info page is open).

Near the end of an episode, the first ~20 seconds of the next one (plus the last few MB of the file,
where some formats keep their index) are downloaded into memory. When the next episode starts, mpv
reads it through a tiny local server on 127.0.0.1: the preloaded part comes straight from memory, so
playback starts at once, and everything after it is passed through from the Plex server as usual.
"""
from __future__ import annotations

import re
import secrets
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

import requests

PRELOAD_SECS = 20          # how much of the next episode to fetch
START_WHEN_LEFT = 300      # start preloading with this many seconds left (5 minutes)
MIN_CUSHION = 60           # ...but only while the current episode has this much buffered ahead
HEAD_MIN = 4_000_000
HEAD_MAX = 80_000_000      # cap (very high bitrate files get fewer seconds)
TAIL_BYTES = 4_000_000
CHUNK = 256 * 1024
RETRY_WAITS = [2, 5, 10]   # then every 10 s, for as long as the video is open
# Set by the player: given the video's server URL, returns the same video on another of the server's
# addresses that answers right now (or None). Used when the current address goes dead (VPN down).
rebase = None


class Preload:
    """Pieces of one video file held in memory: (start byte, data) ranges, downloaded in order."""

    def __init__(self, key: str, url: str, size: Optional[int], bitrate_kbps: Optional[int],
                 seconds: float = PRELOAD_SECS, at_seconds: float = 0.0, duration: float = 0.0):
        self.key, self.url, self.size = key, url, size
        bps = (bitrate_kbps or 8000) * 1000 / 8
        want = int(min(max(bps * seconds * 1.1, HEAD_MIN), HEAD_MAX))
        plan: list[tuple[int, int]] = []
        if at_seconds > 1 and size and duration > 0:
            # Resuming partway: the file's start (headers), then a window around the resume point
            # (its byte position is estimated from the average bitrate, so leave some room before it).
            plan.append((0, 2_000_000))
            est = int(size * at_seconds / duration)
            before = int(bps * 10)
            plan.append((max(est - before, 0), want + before))
        else:
            plan.append((0, want))
        if size:
            plan.append((size - TAIL_BYTES, TAIL_BYTES))
            plan = [(a, min(n, size - a)) for a, n in plan if a < size]
        self.plan = plan
        self.parts: list[list] = []          # [start, bytearray], in plan order
        self.head_want = plan[0][1]
        self.allowed = threading.Event()     # cleared = pause (current episode needs the bandwidth)
        self.cancelled = threading.Event()
        self.done = False
        self.token = secrets.token_hex(8)
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    @classmethod
    def relay(cls, key: str, url: str, size: int) -> "Preload":
        """Nothing preloaded: just passes the video through from the server, and if the connection drops
        it keeps retrying in the background (every 10 s) and carries on from the exact byte where it stopped."""
        p = cls(key, url, size, None)
        from . import vstore
        p.store = vstore.get(key, size, url) if vstore.enabled() else None
        p.plan = []
        p.head_want = 0
        p.done = True
        return p

    def cancel(self):
        self.cancelled.set()
        self.allowed.set()

    def head_len(self) -> int:
        return len(self.parts[0][1]) if self.parts else 0

    def part_at(self, pos: int):
        """(start, data) of the downloaded piece containing pos, or None."""
        for st, buf in list(self.parts):
            if st <= pos < st + len(buf):
                return st, buf
        return None

    def next_start(self, pos: int) -> Optional[int]:
        """Where the next downloaded piece after pos begins."""
        later = [st for st, buf in list(self.parts) if st > pos and len(buf)]
        return min(later) if later else None

    # -- download ---------------------------------------------------------------

    def _wait_allowed(self) -> bool:
        while not self.allowed.wait(0.5):
            if self.cancelled.is_set():
                return False
        return not self.cancelled.is_set()

    def _run(self):
        try:
            for i, (a, n) in enumerate(self.plan):
                if not self._wait_allowed():
                    return
                if self.size and i > 0 and any(st <= a < st + len(b) for st, b in self.parts):
                    continue
                buf = bytearray()
                self.parts.append([a, buf])
                with requests.get(self.url, headers={"Range": f"bytes={a}-{a + n - 1}"},
                                  stream=True, timeout=(10, 30)) as r:
                    if r.status_code not in (200, 206):
                        return
                    if r.status_code == 200 and a > 0:
                        return
                    if r.status_code == 206:
                        rng = check_range(r.headers.get("Content-Range", ""), a, a + n - 1, self.size)
                        if not rng:
                            print(f"preload: wrong part from server ({r.headers.get('Content-Range')}) for byte {a}")
                            self.parts.remove([a, buf])
                            return
                        n = min(n, rng[1] - a + 1)
                    m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
                    if m:
                        self.size = int(m.group(1))
                    elif r.status_code == 200 and r.headers.get("Content-Length"):
                        self.size = int(r.headers["Content-Length"])
                    for chunk in r.iter_content(CHUNK):
                        if not self._wait_allowed():
                            return
                        buf += chunk[:n - len(buf)]
                        if len(buf) >= n:
                            break
            self.done = True
        except Exception as e:  # noqa: BLE001  (a failed preload just means a normal start)
            print("preload:", e)


# ---------------------------------------------------------------------------
# Local server mpv reads from
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_preloads: dict[str, Preload] = {}
_server: Optional[ThreadingHTTPServer] = None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.do_GET(head_only=True)

    def do_GET(self, head_only=False):
        token = self.path.strip("/").split("/")[-1]
        with _lock:
            p = _preloads.get(token)
        if not p or not p.size:
            self.send_error(404)
            return
        size = p.size
        rng = self.headers.get("Range")
        a, b = 0, size - 1
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    a = int(m.group(1))
                    if m.group(2):
                        b = min(int(m.group(2)), size - 1)
                elif m.group(2):
                    a = max(0, size - int(m.group(2)))
        if a >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(b - a + 1))
        if rng:
            self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        self.end_headers()
        if head_only:
            return
        sent_all = False
        try:
            sent_all = self._send(p, a, b)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:  # noqa: BLE001
            print(f"preload serve: lost the server at byte {a}: {e}")
        if not sent_all:
            # Hang up so the player notices at once and reconnects, instead of waiting on this connection for
            # bytes that will never come.
            self.close_connection = True

    def _send(self, p: Preload, a: int, b: int):
        self._up = None
        try:
            return self._send_range(p, a, b)
        finally:
            if self._up:
                self._up.close()   # mpv hung up before using it

    def _send_range(self, p: Preload, a: int, b: int):
        pos = a
        upstream = None
        store = getattr(p, "store", None)    # saved video on disk (never reuse this name for a byte offset)
        writer = store.writer() if store else None
        while pos <= b:
            if store and store.has(pos):
                # Saved on disk from an earlier time: no download needed.
                data = store.read(pos, b + 1)
                if data:
                    self.wfile.write(data)
                    pos += len(data)
                    continue
            part = p.part_at(pos)
            if part:
                part_start, buf = part
                end = min(part_start + len(buf), b + 1)
                if end <= b and upstream is None and p.part_at(end) is None:
                    # Open the connection for what follows while this piece is sent.
                    nxt = p.next_start(end)
                    upstream = self._up = _Opener(p.url, end, min(b, nxt - 1) if nxt else b, p.size)
                for i in range(pos, end, CHUNK):
                    piece = buf[i - part_start:min(i + CHUNK, end) - part_start]
                    if writer:
                        writer.feed(i, piece)     # preloaded bytes go into the saved video too
                    self.wfile.write(piece)
                pos = end
                continue
            nxt = p.next_start(pos)
            saved = store.next_saved(pos) if store else None
            nxt = min(x for x in (nxt, saved) if x) if (nxt or saved) else None
            up_end = min(b, nxt - 1) if nxt else b
            began, failed = pos, False
            try:
                if upstream and upstream.start == pos:
                    r = upstream.get()
                else:
                    if upstream:
                        upstream.close()
                    r = _open(p.url, pos, up_end, p.size)
                upstream = self._up = None
                ans_end = min(up_end, getattr(r, "ice_end", up_end))   # what this answer actually covers
                with r:
                    for chunk in r.iter_content(CHUNK):
                        take = chunk[:ans_end + 1 - pos]
                        if writer:
                            writer.feed(pos, take)
                        self.wfile.write(take)
                        pos += len(take)
                        if pos > ans_end:
                            break
                if pos <= ans_end:
                    raise IOError(f"answer ended early at byte {pos} (promised up to {ans_end})")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                raise          # the player hung up (seek, stop): nothing to do
            except Exception as e:  # noqa: BLE001  (lost the server: retry below)
                upstream = self._up = None
                failed = True
                print(f"relay: lost the server at byte {pos}: {type(e).__name__}")
            if pos <= up_end and not failed and pos > began:
                continue       # the server sent a shorter part than asked (allowed): ask for the rest right away
            if pos <= up_end:
                # Connection to the server dropped (dead zone, hotspot lost service...). Keep the player's
                # connection open and keep trying the server in the background until it answers, then carry
                # on from this exact byte. The player keeps playing what it already has meanwhile.
                if not self._wait_for_server(p, pos):
                    return False
        return True

    def _player_gone(self) -> bool:
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            return bool(r) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except Exception:  # noqa: BLE001
            return True

    def _wait_for_server(self, p: Preload, pos: int) -> bool:
        """Retry until the server answers. False if the video was closed or the player hung up first."""
        t0, n = time.monotonic(), 0
        while True:
            wait = RETRY_WAITS[min(n, len(RETRY_WAITS) - 1)]
            n += 1
            end = time.monotonic() + wait
            while time.monotonic() < end:
                if not alive(p) or self._player_gone():
                    print("relay: stopped retrying (video closed)")
                    return False
                time.sleep(0.5)
            if n >= 2 and rebase:
                try:
                    alt = rebase(p.url)
                except Exception:  # noqa: BLE001
                    alt = None
                if alt and alt != p.url:
                    p.url = alt
                    print("relay: switched to another server address that answers")
            try:
                r = _open(p.url, pos, pos, p.size)
                try:
                    got = next(r.iter_content(1), b"")
                finally:
                    r.close()
                if not got:
                    raise IOError("server answered but sent no data")
                print(f"relay: server back after {time.monotonic() - t0:.0f} s ({n} tries); continuing from byte {pos}")
                return True
            except Exception as e:  # noqa: BLE001
                if n == 1 or n % 6 == 0:
                    print(f"relay: server still unreachable after {time.monotonic() - t0:.0f} s ({type(e).__name__}); "
                          f"trying every {RETRY_WAITS[-1]} s")


def check_range(cr: str, start: int, end: int, size=None):
    """Content-Range 'bytes a-b/total' must start exactly at start, end inside what was asked, and (when the
    file size is known) give that size. Returns (a, b) or None. A shorter part than asked is fine (HTTP allows
    it): the caller only uses the bytes that actually arrive and asks again from there."""
    m = re.fullmatch(r"\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*", cr or "")
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    total = None if m.group(3) == "*" else int(m.group(3))
    if a != start or b < a or b > end:
        return None
    if size and total is not None and total != size:
        return None
    if total is not None and b >= total:
        return None
    return a, b


def _open(url, start, end, size=None):
    """The bytes start..end from the server. Refuses any answer that isn't exactly those bytes, so wrong data
    never reaches the player or the saved video."""
    r = requests.get(url, headers={"Range": f"bytes={start}-{end}"}, stream=True, timeout=(10, 15))
    if r.status_code == 206:
        cr = r.headers.get("Content-Range", "")
        rng = check_range(cr, start, end, size)
        if not rng:
            r.close()
            raise IOError(f"server sent the wrong part ({cr or 'no Content-Range'} for bytes {start}-{end})")
        r.ice_end = rng[1]          # last byte this answer promises: nothing past it is used
        return r
    if r.status_code == 200 and start == 0:
        r.ice_end = end              # the whole file from the start: use what was asked for
        return r
    r.close()
    raise IOError(f"server returned {r.status_code} for byte {start}")


class _Opener:
    """Opens an upstream connection in the background."""

    def __init__(self, url, start, end, size=None):
        self.start = start
        self._r = None
        self._err = None
        self._t = threading.Thread(target=self._go, args=(url, start, end, size), daemon=True)
        self._t.start()

    def _go(self, url, start, end, size=None):
        try:
            self._r = _open(url, start, end, size)
        except Exception as e:  # noqa: BLE001
            self._err = e

    def get(self):
        self._t.join()
        if self._err:
            raise self._err
        return self._r

    def close(self):
        def _c():
            self._t.join()
            if self._r is not None:
                self._r.close()
        threading.Thread(target=_c, daemon=True).start()


def _ensure_server() -> ThreadingHTTPServer:
    global _server
    if _server is None:
        ThreadingHTTPServer.daemon_threads = True
        _server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=_server.serve_forever, daemon=True).start()
    return _server


def register(p: Preload) -> str:
    srv = _ensure_server()
    from . import vstore
    if getattr(p, "store", None) is None and vstore.enabled() and p.size:
        p.store = vstore.get(p.key, p.size, p.url)
    with _lock:
        _preloads[p.token] = p
    return f"http://127.0.0.1:{srv.server_address[1]}/ice/{p.token}"


def keep_only(keys: set[str]):
    """Forget preloads for anything except these items."""
    with _lock:
        for t, p in list(_preloads.items()):
            if p.key not in keys:
                p.cancel()
                del _preloads[t]


def alive(p: Preload) -> bool:
    with _lock:
        return _preloads.get(p.token) is p


def forget(p: Preload):
    with _lock:
        if _preloads.get(p.token) is p:
            del _preloads[p.token]
    p.cancel()


def find(key: str) -> Optional[Preload]:
    """The most recent preload for this video, if any."""
    with _lock:
        found = [p for p in _preloads.values() if p.key == key and not p.cancelled.is_set()]
    return found[-1] if found else None


def url_for(p: Preload) -> Optional[str]:
    with _lock:
        if _preloads.get(p.token) is not p:
            return None
    return f"http://127.0.0.1:{_ensure_server().server_address[1]}/ice/{p.token}"
