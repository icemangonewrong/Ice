"""Ratings the way Seerr shows them: Rotten Tomatoes critics (tomato) and audience (popcorn), IMDb and TMDB.

IMDb comes from IMDb's own ratings file (imdb.py). The rest come from the Plex item when the server has them,
otherwise from Seerr, kept on disk for a week. Settings pick which ones title pages show and which one (if any)
goes on posters. Every badge opens that site's page for the title (IMDb opens imdb.com).
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QWidget

from . import imdb, theme
from .config import cache_dir

KINDS = ("rt", "pop", "imdb", "tmdb")
NAMES = {"rt": "Rotten Tomatoes (critics)", "pop": "Rotten Tomatoes (audience)", "imdb": "IMDb", "tmdb": "TMDB"}
WEEK = 7 * 24 * 3600

_ctx = None


def setup(ctx):
    global _ctx
    _ctx = ctx


def shown() -> list[str]:
    v = _ctx.settings["ratingsShown"] if _ctx else None
    return [k for k in KINDS if k in (v if isinstance(v, list) else KINDS)]


def poster_kind() -> str:
    v = _ctx.settings["posterRating"] if _ctx else "imdb"
    return v if v in KINDS or v == "none" else "imdb"


def text(kind: str, v) -> str:
    if kind == "rt":
        return f"🍅 {int(v)}%"
    if kind == "pop":
        return f"🍿 {int(v)}%"
    if kind == "imdb":
        return f"IMDb  {float(v):.1f}"
    return f"TMDB  {round(float(v) * 10)}%"


STYLE = {   # (background, text)
    "rt": ("#3a1410", "#ffffff"),
    "pop": ("#3a2a10", "#ffffff"),
    "imdb": ("#f5c518", "#000000"),
    "tmdb": ("#0d253f", "#90cea1"),
}


# ---------------------------------------------------------------------------
# Seerr scores, cached on disk

class Store(QObject):
    """Rotten Tomatoes + TMDB scores per title (key "movie:603" / "tv:1399"), fetched from Seerr in the background."""
    ready = Signal(str)

    def __init__(self):
        super().__init__()
        self.path = Path(cache_dir()) / "ratings.json"
        try:
            self.data: dict = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            self.data = {}
        self.busy: set = set()
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(3)
        self._dirty = 0

    @staticmethod
    def key(kind: str, tmdb_id) -> str:
        return f"{kind}:{tmdb_id}"

    def get(self, kind: str, tmdb_id) -> Optional[dict]:
        if not tmdb_id:
            return None
        with self.lock:
            e = self.data.get(self.key(kind, tmdb_id))
        return e if e and time.time() - e.get("t", 0) < WEEK else None

    def want(self, kind: str, tmdb_id):
        """Fetch in the background if missing; `ready` fires with the key when it's in."""
        if not tmdb_id or kind not in ("movie", "tv") or self.get(kind, tmdb_id) is not None:
            return
        sr = _ctx.seerr() if _ctx else None
        k = self.key(kind, tmdb_id)
        if not sr or k in self.busy:
            return
        self.busy.add(k)

        def job():
            try:
                self.fetch_now(sr, kind, tmdb_id)
            except Exception as e:  # noqa: BLE001
                print(f"ratings {k}: {e}")
            finally:
                self.busy.discard(k)
            self.ready.emit(k)
        self.pool.submit(job)

    def fetch_now(self, sr, kind: str, tmdb_id) -> dict:
        """Blocking (call from a background thread)."""
        from .seerr import SeerrError
        d = sr._call("GET", f"/{kind}/{tmdb_id}")
        e = {"t": time.time(), "tmdb": d.get("voteAverage") or None, "imdb_id": sr._imdb_id(d),
             "rt": None, "pop": None, "rt_url": None, "imdb": None, "title": d.get("title") or d.get("name")}
        try:
            if kind == "movie":
                c = sr._call("GET", f"/movie/{tmdb_id}/ratingscombined") or {}
                rt = c.get("rt") or {}
                e["imdb"] = (c.get("imdb") or {}).get("criticsScore") or None
            else:
                rt = sr._call("GET", f"/tv/{tmdb_id}/ratings") or {}
            e["rt"] = rt.get("criticsScore")
            e["pop"] = rt.get("audienceScore")
            e["rt_url"] = rt.get("url")
        except (SeerrError, ValueError, TypeError):
            pass
        with self.lock:
            self.data[self.key(kind, tmdb_id)] = e
            self._dirty += 1
        self.save()
        return e

    def save(self):
        with self.lock:
            if not self._dirty:
                return
            self._dirty = 0
            blob = json.dumps(self.data)
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(blob, encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass


_store: Optional[Store] = None


def store() -> Store:
    global _store
    if _store is None:
        _store = Store()
    return _store


# ---------------------------------------------------------------------------
# Scores + links for one title

def ids_of(item) -> tuple[Optional[str], Optional[int]]:
    """(Seerr kind, TMDB id) of a Plex item; seasons and episodes use their show's when the item has it."""
    kind = {"movie": "movie", "show": "tv"}.get(item.type)
    return (kind, item.tmdb_id) if kind else (None, None)


def plex_scores(item) -> dict:
    """What the Plex item itself carries (the server fills these in when its agent fetches them)."""
    out = {}
    for r in item.get("Rating") or []:
        img, val = str(r.get("image") or ""), r.get("value")
        try:
            val = float(val)
        except (TypeError, ValueError):
            continue
        if img.startswith("rottentomatoes://"):
            out["rt" if r.get("type") == "critic" else "pop"] = round(val * 10)
        elif img.startswith("themoviedb://"):
            out["tmdb"] = val
    # List views only carry the library's chosen source as rating/audienceRating + image.
    for field, img_field in (("rating", "ratingImage"), ("audienceRating", "audienceRatingImage")):
        img, val = str(item.get(img_field) or ""), item.get(field)
        if val is None:
            continue
        if img.startswith("rottentomatoes://"):
            out.setdefault("rt" if field == "rating" else "pop", round(float(val) * 10))
        elif img.startswith("themoviedb://"):
            out.setdefault("tmdb", float(val))
    return out


def scores(kind: Optional[str], tmdb_id, imdb_id: Optional[str] = None, have: Optional[dict] = None,
           fetch: bool = True) -> dict:
    """{kind: value} for whatever is known now; missing Seerr scores are fetched (store().ready fires)."""
    out = dict(have or {})
    e = store().get(kind, tmdb_id) if kind else None
    if e is None and fetch and kind:
        store().want(kind, tmdb_id)
    e = e or {}
    imdb_id = imdb_id or e.get("imdb_id")
    v = imdb.rating(imdb_id) or e.get("imdb")
    if v:
        out.setdefault("imdb", v)
    for k in ("rt", "pop", "tmdb"):
        if e.get(k) is not None:
            out.setdefault(k, e[k])
    return out


def link(kind: str, s_kind: Optional[str], tmdb_id, imdb_id: Optional[str], title: str = "") -> Optional[str]:
    e = store().get(s_kind, tmdb_id) if s_kind else None
    e = e or {}
    imdb_id = imdb_id or e.get("imdb_id")
    if kind == "imdb":
        if imdb_id:
            return f"https://www.imdb.com/title/{imdb_id}/"
        return f"https://www.imdb.com/find/?q={quote(title)}" if title else None
    if kind in ("rt", "pop"):
        if e.get("rt_url"):
            return e["rt_url"]
        return f"https://www.rottentomatoes.com/search?search={quote(title)}" if title else None
    if kind == "tmdb" and tmdb_id and s_kind:
        return f"https://www.themoviedb.org/{s_kind}/{tmdb_id}"
    return None


# ---------------------------------------------------------------------------
# Widgets

class Badge(QLabel):
    def __init__(self, kind: str, value, url: Optional[str], size: float = 10.5):
        super().__init__(text(kind, value))
        bg, fg = STYLE[kind]
        self.setFont(theme.font(size, QFont.Bold))
        self.setStyleSheet(f"background: {bg}; color: {fg}; border-radius: 4px; padding: 2px 7px;")
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.url = url
        if url:
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip(f"Open on {NAMES[kind].split(' (')[0]}")

    def mousePressEvent(self, e):
        e.accept()

    def mouseReleaseEvent(self, e):
        if self.url and e.button() == Qt.LeftButton:
            QDesktopServices.openUrl(QUrl(self.url))


class RatingRow(QWidget):
    """The badges the settings say to show, in Seerr's order; fills in as Seerr answers."""

    def __init__(self, s_kind: Optional[str], tmdb_id, imdb_id: Optional[str] = None, have: Optional[dict] = None,
                 title: str = "", extra: Optional[list[QWidget]] = None):
        super().__init__()
        self.args = (s_kind, tmdb_id, imdb_id, have, title)
        self.extra = extra or []
        self.h = QHBoxLayout(self)
        self.h.setContentsMargins(0, 0, 0, 0)
        self.h.setSpacing(8)
        self.key = Store.key(s_kind, tmdb_id) if s_kind and tmdb_id else None
        store().ready.connect(self._ready)
        self._build(fetch=True)

    def _ready(self, key):
        if key == self.key:
            self._build(fetch=False)

    def _build(self, fetch: bool):
        while self.h.count():
            w = self.h.takeAt(0).widget()
            if w and w not in self.extra:
                w.deleteLater()
        s_kind, tmdb_id, imdb_id, have, title = self.args
        sc = scores(s_kind, tmdb_id, imdb_id, have, fetch=fetch)
        for w in self.extra:
            self.h.addWidget(w)
        for k in shown():
            if sc.get(k) is not None:
                self.h.addWidget(Badge(k, sc[k], link(k, s_kind, tmdb_id, imdb_id, title)))
        self.h.addStretch()
        if self.h.count() <= 1:
            self.hide()
        elif self.parent() is not None:
            # Only once it sits on a page: showing a widget with no parent yet opens it as its own
            # little "Ice" window for a moment (the flash when an info page opens).
            self.show()


def open_person_imdb(ctx, tmdb_id: Optional[int], name: str):
    """IMDb page of a person (TMDB id known, or found by name through Seerr); IMDb search if all else fails."""
    from .util import run_bg

    def find():
        sr = ctx.seerr()
        if not sr:
            return None
        pid = tmdb_id or sr.find_person(name)
        if not pid:
            return None
        return (sr._call("GET", f"/person/{pid}") or {}).get("imdbId")

    def go(imdb_id):
        url = (f"https://www.imdb.com/name/{imdb_id}/" if imdb_id
               else f"https://www.imdb.com/find/?q={quote(name)}&s=nm")
        QDesktopServices.openUrl(QUrl(url))
    run_bg(find, go, lambda e: go(None))


def poster_text(img) -> Optional[tuple[str, str]]:
    """For ImageBox: (kind, badge text) of the poster badge, or None. Asks Seerr when the score isn't known yet."""
    k = poster_kind()
    if k == "none":
        return None
    if k == "imdb":
        return ("imdb", text("imdb", img.rating)) if img.rating is not None else None
    s_kind, tmdb_id = img.ids or (None, None)
    v = (img.plex_scores or {}).get(k)
    if v is None and s_kind and tmdb_id:
        e = store().get(s_kind, tmdb_id)
        if e is None:
            img.watch_ratings(Store.key(s_kind, tmdb_id))
            store().want(s_kind, tmdb_id)
        else:
            v = e.get(k)
    return (k, text(k, v)) if v is not None else None
