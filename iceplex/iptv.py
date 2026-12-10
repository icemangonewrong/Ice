"""Live TV from an IPTV provider (Xtream Codes login): channels, groups, favorites and the TV guide.

The channel list is kept on disk so Live TV opens at once, and refreshed from the provider in the
background. Guide data (what's on now / next) is fetched per channel, only for channels on screen, and
kept until the current show ends. The password is never written to the log (stream links contain it).
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import requests
from PySide6.QtCore import QObject, Signal

from . import log
from .config import cache_dir
from .plex import Item

UA = "Ice/1.0 (Windows) IPTV"
REFRESH_SECS = 6 * 3600         # channel list from the provider at most every 6 hours (or when asked)
FAV = "__fav__"
ALL = "__all__"
RECENT = "__recent__"


class XtreamError(Exception):
    pass


class Channel:
    __slots__ = ("id", "num", "name", "logo", "group", "epg_id", "archive", "ext")

    def __init__(self, d: dict):
        self.id = str(d.get("stream_id") or "")
        try:
            self.num = int(d.get("num") or 0)
        except (TypeError, ValueError):
            self.num = 0
        self.name = (d.get("name") or "").strip() or f"Channel {self.id}"
        self.logo = (d.get("stream_icon") or "").strip() or None
        self.group = str(d.get("category_id") or "")
        self.epg_id = d.get("epg_channel_id") or ""
        self.archive = bool(int(d.get("tv_archive") or 0)) if str(d.get("tv_archive") or "0").isdigit() else False
        self.ext = d.get("container_extension") or ""

    def to_dict(self) -> dict:
        return {"stream_id": self.id, "num": self.num, "name": self.name, "stream_icon": self.logo or "",
                "category_id": self.group, "epg_channel_id": self.epg_id, "tv_archive": int(self.archive)}


class Program:
    __slots__ = ("title", "desc", "start", "end")

    def __init__(self, title: str, desc: str, start: float, end: float):
        self.title, self.desc, self.start, self.end = title, desc, start, end

    def left_secs(self, now: Optional[float] = None) -> float:
        return max(0.0, self.end - (now or time.time()))

    def progress(self, now: Optional[float] = None) -> float:
        n = now or time.time()
        if self.end <= self.start:
            return 0.0
        return max(0.0, min(1.0, (n - self.start) / (self.end - self.start)))


def _b64(s) -> str:
    if not s:
        return ""
    try:
        return base64.b64decode(s).decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001 - some providers send plain text
        return str(s).strip()


def _why(e: Exception, host: str) -> str:
    """Why a request failed, in plain words (never the link itself: it holds the password)."""
    t = str(e)
    if isinstance(e, requests.exceptions.SSLError):
        return f"{host} has no working https (secure) connection."
    if any(k in t for k in ("getaddrinfo failed", "Name or service not known", "NameResolutionError",
                            "nodename nor servname", "No address associated", "Temporary failure in name resolution")):
        return f"The PC couldn't find {host}: the name didn't look up. Check the address; a DNS filter or VPN may also be blocking it."
    if isinstance(e, requests.exceptions.Timeout):
        return f"{host} didn't answer in time."
    if "Connection refused" in t or "10061" in t:
        return f"{host} refused the connection (wrong port, or the server is down)."
    if "Connection aborted" in t or "reset" in t.lower() or "RemoteDisconnected" in t:
        return f"{host} dropped the connection."
    return f"Couldn't reach {host} ({type(e).__name__})."


def normalize_server(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    if not re.match(r"^https?://", s, re.I):
        s = "http://" + s
    s = re.sub(r"/(player_api\.php|get\.php|xmltv\.php).*$", "", s, flags=re.I)
    return s.rstrip("/")


class Xtream:
    """The provider's Xtream Codes API."""

    def __init__(self, server: str, user: str, password: str):
        self.server = normalize_server(server)
        self.user = user.strip()
        self.password = password.strip()
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.formats: list[str] = []

    def _get(self, timeout: float = 25, **params):
        q = {"username": self.user, "password": self.password}
        q.update({k: v for k, v in params.items() if v is not None})
        try:
            r = self.s.get(self.server + "/player_api.php", params=q, timeout=timeout)
        except requests.RequestException as e:
            raise XtreamError(_why(e, urllib.parse.urlsplit(self.server).hostname or "the server")) from None
        if r.status_code in (401, 403):
            raise XtreamError("The provider turned down the username or password.")
        if r.status_code != 200:
            raise XtreamError(f"The provider answered HTTP {r.status_code}.")
        try:
            return r.json()
        except ValueError:
            raise XtreamError("The provider's answer wasn't readable (is the server address right?).") from None

    def login(self) -> dict:
        d = self._get(timeout=20)
        ui = (d or {}).get("user_info") if isinstance(d, dict) else None
        if not ui or str(ui.get("auth", "0")) != "1":
            raise XtreamError("The provider turned down the username or password.")
        self.formats = [str(f) for f in (ui.get("allowed_output_formats") or [])]
        return d

    def categories(self) -> list[dict]:
        d = self._get(action="get_live_categories")
        return d if isinstance(d, list) else []

    def streams(self) -> list[dict]:
        d = self._get(timeout=60, action="get_live_streams")
        return d if isinstance(d, list) else []

    def short_epg(self, stream_id: str, limit: int = 12) -> list[Program]:
        d = self._get(timeout=15, action="get_short_epg", stream_id=stream_id, limit=limit)
        rows = (d or {}).get("epg_listings") if isinstance(d, dict) else None
        out = []
        for e in rows or []:
            try:
                start = float(e.get("start_timestamp"))
                end = float(e.get("stop_timestamp") or e.get("end_timestamp"))
            except (TypeError, ValueError):
                continue
            out.append(Program(_b64(e.get("title")) or "No information", _b64(e.get("description")), start, end))
        out.sort(key=lambda p: p.start)
        return out

    def stream_url(self, ch: Channel) -> str:
        fmt = "ts" if (not self.formats or "ts" in self.formats) else ("m3u8" if "m3u8" in self.formats else self.formats[0])
        u, p = urllib.parse.quote(self.user, safe=""), urllib.parse.quote(self.password, safe="")
        return f"{self.server}/live/{u}/{p}/{ch.id}.{fmt}"


def split_link(text: str) -> tuple[str, str, str]:
    """A pasted playlist link (…/get.php?username=U&password=P&type=m3u_plus, or …/player_api.php?…):
    the server, username and password in it. Anything else comes back as (text, "", "")."""
    t = (text or "").strip()
    try:
        u = urllib.parse.urlsplit(t if re.match(r"^https?://", t, re.I) else "http://" + t)
        q = urllib.parse.parse_qs(u.query)
        if q.get("username") and q.get("password"):
            return f"{u.scheme}://{u.netloc}{u.path}", q["username"][0], q["password"][0]
    except ValueError:
        pass
    return t, "", ""


def address_tries(text: str) -> list[str]:
    """The server address as typed (made tidy), then the likely fixes: without the extra path, and the other
    of http / https. Like Fred TV's "Correct URL automatically", but it tries them all for you."""
    t = (text or "").strip()
    if not t:
        return []
    typed_scheme = re.match(r"^(https?)://", t, re.I)
    if not typed_scheme:
        t = "http://" + t
    u = urllib.parse.urlsplit(t)
    host = u.netloc
    path = re.sub(r"/(player_api|get|xmltv|panel_api)\.php$", "", u.path.rstrip("/"), flags=re.I).rstrip("/")
    path = re.sub(r"/(c|stalker_portal(/c)?|portal\.php)$", "", path, flags=re.I)   # portal addresses
    scheme = u.scheme.lower()
    other = "https" if scheme == "http" else "http"
    out = []
    for sc in (scheme, other):
        for pth in ((path, "") if path else ("",)):
            a = f"{sc}://{host}{pth}"
            if a not in out:
                out.append(a)
    return out


def connect(server: str, user: str, password: str) -> tuple["Xtream", dict, str]:
    """Background thread. Signs in, trying the likely fixes of the address in turn.
    Returns the client that worked, the account details and a note of what was corrected ("" if nothing)."""
    srv, u2, p2 = split_link(server)
    if u2 and not user.strip():
        user, password = u2, p2
    tries = address_tries(srv)
    if not tries:
        raise XtreamError("Fill in the server address.")
    first_err = None
    for i, addr in enumerate(tries):
        c = Xtream(addr, user, password)
        try:
            info = c.login()
        except XtreamError as e:
            log.info(f"Live TV: sign-in at {urllib.parse.urlsplit(addr).scheme}://{urllib.parse.urlsplit(addr).netloc}"
                     f"{urllib.parse.urlsplit(addr).path} failed: {e}")
            first_err = first_err or e
            if "turned down" in str(e) and i == 0:
                # The server answered and refused the login: a different address won't help.
                raise
            continue
        had_scheme = bool(re.match(r"^https?://", srv.strip(), re.I))
        typed = normalize_server(srv if had_scheme else "http://" + srv.strip())
        if c.server != typed:
            note = f"Ice corrected the server address to {c.server}"
        elif not had_scheme:
            note = "The address had no http:// or https://, so http:// was used"
        else:
            note = ""
        return c, info, note
    raise first_err or XtreamError("Couldn't reach the provider.")


class LiveItem(Item):
    """A channel, dressed as an Item so the player can play it (no Plex involved)."""

    def __init__(self, ch: Channel, url: str):
        super().__init__({"ratingKey": f"live:{ch.id}", "type": "live", "title": ch.name})
        self.channel = ch
        self.url = url
        self.live = True


class LiveTV(QObject):
    """Everything the Live TV page and the player need. One per app (`manager`)."""

    channels_changed = Signal()
    guide_changed = Signal(str)          # stream id whose guide arrived
    status_changed = Signal(str)

    def __init__(self):
        super().__init__()
        self.settings = None
        self.client: Optional[Xtream] = None
        self.groups: list[tuple[str, str]] = []       # (id, name) in the provider's order
        self.channels: list[Channel] = []
        self.by_id: dict[str, Channel] = {}
        self.account: dict = {}
        self.error = ""
        self.loading = False
        self._guide: dict[str, tuple[float, list[Program]]] = {}
        self._asked: dict[str, float] = {}
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="epg")
        self._lock = threading.Lock()

    # -- playlists (several logins, one active) ----------------------------------

    def setup(self, settings):
        self.settings = settings
        self._make_client()
        self._read_disk()

    def playlists(self) -> list[dict]:
        v = self.settings["iptvPlaylists"] if self.settings else None
        return [dict(p) for p in v] if isinstance(v, list) else []

    def active(self) -> Optional[dict]:
        pls = self.playlists()
        aid = self.settings["iptvActive"] if self.settings else None
        return next((p for p in pls if p.get("id") == aid), pls[0] if pls else None)

    def _make_client(self):
        p = self.active()
        self.client = Xtream(p["server"], p["user"], p["pass"]) if p else None

    @property
    def configured(self) -> bool:
        return self.client is not None

    def _pid(self) -> str:
        p = self.active()
        return p["id"] if p else ""

    def save_playlist(self, name: str, server: str, user: str, password: str, pid: Optional[str] = None,
                      autocorrect: bool = True) -> dict:
        """Background thread. Checks the login (trying the likely fixes of the address if `autocorrect`),
        then saves the playlist and makes it the active one. The account details get "note": what was corrected."""
        if autocorrect:
            c, info, note = connect(server, user, password)
        else:
            c = Xtream(server, user, password)
            info, note = c.login(), ""
        info = dict(info or {})
        info["note"] = note
        pls = self.playlists()
        if not pid:
            pid = f"p{int(time.time() * 1000)}"
        entry = {"id": pid, "name": name.strip() or urllib.parse.urlsplit(c.server).hostname or "Playlist",
                 "server": c.server, "user": c.user, "pass": c.password}
        pls = [x for x in pls if x.get("id") != pid] + [entry]
        self.settings.data["iptvPlaylists"] = pls
        self.settings["iptvActive"] = pid
        self.client = c
        self.account = info
        self._guide.clear()
        log.info(f"Live TV: signed in to playlist '{entry['name']}' ({urllib.parse.urlsplit(c.server).netloc})")
        self._fetch_all(c)
        self.channels_changed.emit()
        return info

    def use(self, pid: str):
        """Make another playlist the active one."""
        self.settings["iptvActive"] = pid
        self._make_client()
        self.account = {}
        self.groups, self.channels, self.by_id = [], [], {}
        self._guide.clear()
        self._read_disk()
        self.channels_changed.emit()
        self.refresh()

    def remove(self, pid: str):
        pls = [x for x in self.playlists() if x.get("id") != pid]
        self.settings.data["iptvPlaylists"] = pls
        for key in ("iptvFavorites", "iptvPinned", "iptvRecent", "iptvLast", "iptvGroup"):
            d = self.settings[key]
            if isinstance(d, dict):
                d.pop(pid, None)
                self.settings.data[key] = d
        try:
            (cache_dir() / f"livetv-{pid}.json").unlink()
        except OSError:
            pass
        was = self.settings["iptvActive"] == pid
        self.settings["iptvActive"] = pls[0]["id"] if pls else ""
        if was or not pls:
            self.use(self.settings["iptvActive"])

    def channel_count(self, pid: str) -> Optional[int]:
        if pid == self._pid():
            return len(self.channels) or None
        try:
            return int(json.loads((cache_dir() / f"livetv-{pid}.json").read_text(encoding="utf-8")).get("count") or 0) or None
        except Exception:  # noqa: BLE001
            return None

    # -- channel list ----------------------------------------------------------

    def _read_disk(self):
        try:
            d = json.loads((cache_dir() / f"livetv-{self._pid()}.json").read_text(encoding="utf-8"))
            if self.client and d.get("server") == self.client.server and d.get("user") == self.client.user:
                self._set(d.get("groups") or [], [Channel(c) for c in d.get("channels") or []])
                self._fetched_at = float(d.get("at") or 0)
                self.client.formats = d.get("formats") or []
        except Exception:  # noqa: BLE001 - none saved yet
            self._fetched_at = 0.0

    def _set(self, groups, channels):
        self.groups = [(str(g[0]), str(g[1])) for g in groups]
        self.channels = channels
        self.by_id = {c.id: c for c in channels}

    def refresh(self, force: bool = False):
        """Load the channel list from the provider (in the background) if it's old or `force`."""
        c = self.client
        if not c or self.loading:
            return
        if not force and self.channels and time.time() - getattr(self, "_fetched_at", 0) < REFRESH_SECS:
            return
        self.loading = True
        self.status_changed.emit("Loading channels…")

        def work():
            try:
                if not c.formats or not self.account:
                    self.account = c.login()
                self._fetch_all(c)
                self.error = ""
            except XtreamError as e:
                self.error = str(e)
                log.warn(f"Live TV: {e}")
            except Exception as e:  # noqa: BLE001
                self.error = f"Couldn't load channels ({type(e).__name__})."
                log.warn(f"Live TV: channel list failed: {e!r}"[:300])
            finally:
                self.loading = False
                self.status_changed.emit(self.error)
                self.channels_changed.emit()
        threading.Thread(target=work, daemon=True, name="livetv").start()

    def _fetch_all(self, c: Xtream):
        cats = c.categories()
        streams = c.streams()
        groups = [(str(g.get("category_id")), (g.get("category_name") or "").strip() or "Other") for g in cats]
        chans = [Channel(s) for s in streams if str(s.get("stream_type") or "live") in ("live", "created_live", "radio_streams")]
        if self.client is not c:
            return
        self._set(groups, chans)
        self._fetched_at = time.time()
        log.info(f"Live TV: {len(chans)} channels in {len(groups)} groups")
        try:
            (cache_dir() / f"livetv-{self._pid()}.json").write_text(json.dumps({
                "server": c.server, "user": c.user, "at": self._fetched_at, "formats": c.formats, "count": len(chans),
                "groups": groups, "channels": [ch.to_dict() for ch in chans]}), encoding="utf-8")
        except OSError as e:
            print("Live TV: couldn't save the channel list:", e)

    def group_name(self, gid: str) -> str:
        if gid == FAV:
            return "Favorites"
        if gid == ALL:
            return "All channels"
        if gid == RECENT:
            return "Recently watched"
        return next((n for i, n in self.groups if i == gid), "Channels")

    def group_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for c in self.channels:
            out[c.group] = out.get(c.group, 0) + 1
        return out

    def channels_in(self, gid: str, sort: str = "number", text: str = "") -> list[Channel]:
        if gid == FAV:
            fav = self.favorites()
            items = [self.by_id[i] for i in fav if i in self.by_id]
        elif gid == RECENT:
            items = [self.by_id[i] for i in self.recent() if i in self.by_id]
        elif gid == ALL or not gid:
            items = list(self.channels)
        else:
            items = [c for c in self.channels if c.group == gid]
        if text:
            t = text.lower()
            pool = self.channels if gid not in (FAV, RECENT) and len(t) >= 2 else items
            items = [c for c in pool if t in c.name.lower()]
        if sort == "name":
            items.sort(key=lambda c: c.name.lower())
        elif sort == "number" and gid not in (FAV, RECENT):
            items.sort(key=lambda c: (c.num or 10 ** 9, c.name.lower()))
        return items

    # -- favorites, pinned groups, recent ---------------------------------------

    def _list(self, key) -> list[str]:
        d = self.settings[key] if self.settings else None
        v = d.get(self._pid()) if isinstance(d, dict) else None
        return list(v) if isinstance(v, list) else []

    def _put(self, key, value):
        d = self.settings[key]
        d = dict(d) if isinstance(d, dict) else {}
        d[self._pid()] = value
        self.settings[key] = d

    def get(self, key, default=None):
        d = self.settings[key] if self.settings else None
        return d.get(self._pid(), default) if isinstance(d, dict) else default

    def put(self, key, value):
        self._put(key, value)

    def favorites(self) -> list[str]:
        return self._list("iptvFavorites")

    def is_favorite(self, cid: str) -> bool:
        return cid in self.favorites()

    def toggle_favorite(self, cid: str):
        f = self.favorites()
        if cid in f:
            f.remove(cid)
        else:
            f.append(cid)
        self._put("iptvFavorites", f)

    def pinned(self) -> list[str]:
        return self._list("iptvPinned")

    def toggle_pin(self, gid: str):
        p = self.pinned()
        if gid in p:
            p.remove(gid)
        else:
            p.insert(0, gid)
        self._put("iptvPinned", p)

    def ordered_groups(self) -> list[str]:
        """Favorites, All, then pinned groups, then the provider's order."""
        pins = [g for g in self.pinned() if g in dict(self.groups) or g in (FAV, ALL, RECENT)]
        rest = [g for g, _ in self.groups if g not in pins]
        top = [g for g in (FAV, RECENT, ALL) if g not in pins]
        return pins + top + rest

    def recent(self) -> list[str]:
        return self._list("iptvRecent")

    def watched(self, cid: str):
        r = [x for x in self.recent() if x != cid]
        r.insert(0, cid)
        self._put("iptvRecent", r[:30])
        self._put("iptvLast", cid)

    # -- playing ----------------------------------------------------------------

    def item_for(self, ch: Channel) -> Optional[LiveItem]:
        if not self.client:
            return None
        return LiveItem(ch, self.client.stream_url(ch))

    # -- guide --------------------------------------------------------------------

    def guide(self, cid: str) -> list[Program]:
        g = self._guide.get(cid)
        now = time.time()
        return [p for p in (g[1] if g else []) if p.end > now]

    def has_guide(self, cid: str) -> bool:
        return cid in self._guide

    def now_next(self, cid: str) -> tuple[Optional[Program], Optional[Program]]:
        g = self.guide(cid)
        now = time.time()
        cur = next((p for p in g if p.start <= now < p.end), None)
        nxt = next((p for p in g if p.start >= (cur.end if cur else now)), None)
        return cur, nxt

    def want_guide(self, ids, limit: int = 12):
        """Fetch the guide for these channels (on screen) if missing or the current show has ended."""
        c = self.client
        if not c:
            return
        now = time.time()
        for cid in ids:
            g = self._guide.get(cid)
            stale = g is None or now - g[0] > 1800 or (g[1] and not any(p.end > now + 60 for p in g[1][:2]))
            if g is not None and g[1] == [] and now - g[0] < 1800:
                stale = False          # this channel has no guide: don't keep asking
            if not stale or now - self._asked.get(cid, 0) < 60:
                continue
            self._asked[cid] = now
            self._pool.submit(self._fetch_guide, c, cid, limit)

    def _fetch_guide(self, c: Xtream, cid: str, limit: int):
        try:
            progs = c.short_epg(cid, limit)
        except Exception:  # noqa: BLE001 - no guide for this one right now
            progs = []
        if c is not self.client:
            return
        self._guide[cid] = (time.time(), progs)
        self.guide_changed.emit(cid)


manager = LiveTV()


def setup(settings):
    manager.setup(settings)


def time_left(secs: float) -> str:
    m = int(secs // 60)
    if m >= 60:
        return f"{m // 60}h {m % 60:02d}m"
    return f"{max(m, 1)}m"


def clock(ts: float) -> str:
    t = time.localtime(ts)
    h = t.tm_hour % 12 or 12
    return f"{h}:{t.tm_min:02d} {'AM' if t.tm_hour < 12 else 'PM'}"
