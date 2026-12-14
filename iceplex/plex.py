"""Talks to plex.tv and to your Plex Media Server."""
from __future__ import annotations

import json
import urllib.parse
import uuid
from typing import Callable, Optional

import requests

PRODUCT = "Ice"
VERSION = "1.0"


class PlexError(Exception):
    pass


# ---------------------------------------------------------------------------
# Item model
# ---------------------------------------------------------------------------

class VersionProblem(Exception):
    """Plex won't send any version of this video. .kind: 'dead' (Plex prefers a version whose file is gone
    and refuses the good one), 'missing' (every file is gone), 'refused', or 'other'."""

    def __init__(self, msg: str, kind: str, item=None, dead_ids=None, dead_names=None):
        super().__init__(msg)
        self.kind = kind
        self.item = item
        self.dead_ids = dead_ids or []
        self.dead_names = dead_names or []


def version_problem(item, found: dict) -> Optional[VersionProblem]:
    """None if a version plays (or the server couldn't be asked); otherwise what's wrong, in plain words."""
    if found.get("ok") or found.get("unreachable") or not (item.d.get("Media") or []):
        return None
    media = item.d.get("Media") or []

    def name(i):
        return str((media[i].get("Part") or [{}])[0].get("file") or "").replace("\\", "/").rsplit("/", 1)[-1]
    dead, refused, codes = found["dead"], found["refused"], found["codes"]
    alive = [i for i in range(len(media)) if i not in dead]
    if dead and refused:
        names = [name(i) for i in dead]
        return VersionProblem(
            "Plex is holding on to a copy of this video whose file was deleted\n(" + ", ".join(names) + "),\n"
            "so it won't send the good copy. Remove the deleted copy from Plex to play it.",
            "dead", item, [media[i].get("id") for i in dead], names)
    if not alive or all(codes.get(i) == 404 for i in alive):
        return VersionProblem("This video's file is missing on the server.\n"
                              "(If every video says this, the server's storage is down.)", "missing", item)
    if refused:
        return VersionProblem("Plex refused to send this video (503).", "refused", item)
    c = next((codes[i] for i in alive if i in codes), "?")
    return VersionProblem(f"Plex answered {c} for this video instead of sending it.", "other", item)


class Item:
    """One Plex item (movie, show, season or episode). Wraps the JSON dict."""

    def __init__(self, d: dict):
        self.d = d or {}

    def __eq__(self, other):
        return isinstance(other, Item) and other.key == self.key

    def __hash__(self):
        return hash(self.key)

    def get(self, k, default=None):
        return self.d.get(k, default)

    @property
    def key(self) -> str:
        return str(self.d.get("ratingKey", ""))

    @property
    def type(self) -> str:
        return self.d.get("type", "")

    @property
    def title(self) -> str:
        return self.d.get("title") or ""

    @property
    def is_playable(self) -> bool:
        return self.type in ("movie", "episode")

    @property
    def display_title(self) -> str:
        if self.type == "episode" and self.d.get("grandparentTitle"):
            return self.d["grandparentTitle"]
        return self.title or "Untitled"

    def show_item(self) -> Optional["Item"]:
        """The show an episode or season belongs to (enough to open its page)."""
        d = self.d
        if self.type == "episode" and d.get("grandparentRatingKey"):
            return Item({"ratingKey": d["grandparentRatingKey"], "type": "show", "title": d.get("grandparentTitle"),
                         "thumb": d.get("grandparentThumb"), "art": d.get("grandparentArt")})
        if self.type == "season" and d.get("parentRatingKey"):
            return Item({"ratingKey": d["parentRatingKey"], "type": "show", "title": d.get("parentTitle"),
                         "thumb": d.get("parentThumb"), "art": d.get("art")})
        return None

    def season_item(self) -> Optional["Item"]:
        """The season an episode belongs to (enough to open its episode list)."""
        d = self.d
        if self.type == "episode" and d.get("parentRatingKey"):
            idx = d.get("parentIndex")
            return Item({"ratingKey": d["parentRatingKey"], "type": "season",
                         "title": d.get("parentTitle") or (f"Season {idx}" if idx is not None else "Season"),
                         "index": idx, "parentTitle": d.get("grandparentTitle"),
                         "parentRatingKey": d.get("grandparentRatingKey"),
                         "thumb": d.get("parentThumb") or d.get("grandparentThumb"),
                         "art": d.get("grandparentArt")})
        return None

    @property
    def episode_code(self) -> str:
        parts = []
        if self.d.get("parentIndex") is not None:
            parts.append(f"S{self.d['parentIndex']}")
        if self.d.get("index") is not None:
            parts.append(f"E{self.d['index']}")
        return " · ".join(parts)

    @property
    def display_subtitle(self) -> str:
        t = self.type
        if t == "episode":
            parts = [self.episode_code] if self.episode_code else []
            if self.title:
                parts.append(self.title)
            return " · ".join(parts)
        if t == "season":
            return self.d.get("parentTitle") or ""
        parts = [str(self.d["year"])] if self.d.get("year") else []
        if self.d.get("contentRating"):
            parts.append(str(self.d["contentRating"]))
        return " · ".join(parts)

    @property
    def poster_path(self) -> Optional[str]:
        d = self.d
        if self.type == "episode":
            return d.get("grandparentThumb") or d.get("parentThumb") or d.get("thumb")
        return d.get("thumb") or d.get("parentThumb")

    @property
    def duration_ms(self) -> int:
        return int(self.d.get("duration") or 0)

    @property
    def offset_ms(self) -> int:
        return int(self.d.get("viewOffset") or 0)

    @property
    def progress(self) -> Optional[float]:
        off, dur = self.offset_ms, self.duration_ms
        if dur <= 0 or off <= 0:
            return None
        return max(0.0, min(off / dur, 1.0))

    @property
    def is_watched(self) -> bool:
        leaf, viewed = self.d.get("leafCount"), self.d.get("viewedLeafCount")
        if leaf is not None and viewed is not None:
            return leaf > 0 and viewed >= leaf
        return (self.d.get("viewCount") or 0) > 0

    @property
    def imdb_id(self) -> Optional[str]:
        """tt1234567, from the item's Guid list (asked for with includeGuids=1)."""
        for g in self.d.get("Guid") or []:
            gid = str(g.get("id") or "")
            if gid.startswith("imdb://"):
                return gid[7:]
        guid = str(self.d.get("guid") or "")
        if "imdb://" in guid:   # old-style agent: com.plexapp.agents.imdb://tt123?lang=en
            return guid.split("imdb://", 1)[1].split("?")[0]
        return None

    @property
    def tmdb_id(self) -> Optional[int]:
        for g in self.d.get("Guid") or []:
            gid = str(g.get("id") or "")
            if gid.startswith("tmdb://") and gid[7:].isdigit():
                return int(gid[7:])
        return None

    @property
    def air_date(self) -> str:
        """'Aug 12, 2026' (when it first aired / came out)."""
        s = str(self.d.get("originallyAvailableAt") or "")
        try:
            import datetime
            d = datetime.date.fromisoformat(s[:10])
            return f"{d.strftime('%b')} {d.day}, {d.year}"
        except ValueError:
            return ""

    @property
    def imdb_rating(self) -> Optional[float]:
        """The IMDb score: from IMDb's daily ratings file (works for every library and every episode),
        otherwise whatever the server has (library's ratings source set to IMDb)."""
        from . import imdb
        v = imdb.rating(self.imdb_id)
        if v is not None:
            return v
        for r in self.d.get("Rating") or []:
            if str(r.get("image") or "").startswith("imdb://") and r.get("value") is not None:
                try:
                    return float(r["value"])
                except (TypeError, ValueError):
                    pass
        for k, img in (("audienceRating", "audienceRatingImage"), ("rating", "ratingImage")):
            if str(self.d.get(img) or "").startswith("imdb://") and self.d.get(k) is not None:
                try:
                    return float(self.d[k])
                except (TypeError, ValueError):
                    pass
        return None

    @property
    def show_check(self) -> bool:
        """Checkmark only for finished items (a rewatch in progress shows the bar instead)."""
        return self.is_watched and self.progress is None

    @property
    def media(self) -> dict:
        """The version Ice plays: the one picked by PlexClient.choose_version (the first one until then)."""
        m = self.d.get("Media") or []
        i = self.d.get("_mi", 0)
        return m[i] if 0 <= i < len(m) else (m[0] if m else {})

    @property
    def part(self) -> dict:
        p = self.media.get("Part") or []
        return p[0] if p else {}

    @property
    def section_id(self) -> str:
        v = self.d.get("librarySectionID")
        return "" if v is None else str(v)

    def markers(self) -> list[dict]:
        """Intro / credits markers as [{'type': 'intro', 'start': secs, 'end': secs}, ...]."""
        out = []
        for m in self.d.get("Marker") or []:
            t = m.get("type")
            if t in ("intro", "credits") and m.get("startTimeOffset") is not None:
                out.append({"type": t, "start": m["startTimeOffset"] / 1000,
                            "end": (m.get("endTimeOffset") or m["startTimeOffset"]) / 1000,
                            "final": bool(m.get("final"))})
        return out

    def external_subtitles(self) -> list[dict]:
        """Subtitle files Plex has next to the video (.srt etc.), as opposed to ones inside it."""
        out = []
        for s in self.part.get("Stream") or []:
            if s.get("streamType") == 3 and s.get("key"):
                out.append({"key": s["key"], "lang": s.get("languageCode") or s.get("language") or "",
                            "title": s.get("displayTitle") or s.get("title") or s.get("language") or "External",
                            "forced": bool(s.get("forced")), "selected": bool(s.get("selected"))})
        return out

    def selected_embedded_subtitle(self) -> Optional[int]:
        """If you picked a subtitle inside the file in Plex: its position among the file's subtitle
        tracks (1 = first). None when no embedded subtitle is selected."""
        n = 0
        for s in self.part.get("Stream") or []:
            if s.get("streamType") == 3 and not s.get("key"):
                n += 1
                if s.get("selected"):
                    return n
        return None

    def tags(self, name: str) -> list[str]:
        return [t.get("tag", "") for t in (self.d.get(name) or []) if t.get("tag")]


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class PlexClient:
    def __init__(self, client_id: str):
        self.client_id = client_id
        self.token: Optional[str] = None
        self.server: Optional[dict] = None   # name, clientIdentifier, accessToken, baseURL, allURIs
        self.on_server_changed: Optional[Callable[[dict], None]] = None
        self.session = requests.Session()

    # -- headers ------------------------------------------------------------

    def headers(self, token: Optional[str] = None) -> dict:
        h = {
            "Accept": "application/json",
            "X-Plex-Client-Identifier": self.client_id,
            "X-Plex-Product": PRODUCT,
            "X-Plex-Version": VERSION,
            "X-Plex-Platform": "Windows",
            "X-Plex-Device": "PC",
            "X-Plex-Device-Name": "Ice (Windows)",
        }
        if token:
            h["X-Plex-Token"] = token
        return h

    def _req(self, method: str, url: str, token: Optional[str] = None, params=None, timeout=15):
        r = self.session.request(method, url, headers=self.headers(token), params=params, timeout=timeout)
        if not (200 <= r.status_code < 300):
            raise PlexError(f"Plex returned an error ({r.status_code}).")
        return r

    # -- sign in (PIN flow) ---------------------------------------------------

    def create_pin(self) -> dict:
        return self._req("POST", "https://plex.tv/api/v2/pins", params={"strong": "true"}).json()

    def check_pin(self, pin_id: int) -> dict:
        return self._req("GET", f"https://plex.tv/api/v2/pins/{pin_id}").json()

    def auth_url(self, pin: dict) -> str:
        q = urllib.parse.urlencode({
            "clientID": self.client_id,
            "code": pin["code"],
            "context[device][product]": PRODUCT,
        })
        return "https://app.plex.tv/auth#?" + q

    # -- servers --------------------------------------------------------------

    def servers(self) -> list[dict]:
        if not self.token:
            raise PlexError("Not signed in to Plex.")
        r = self._req("GET", "https://clients.plex.tv/api/v2/resources", token=self.token,
                      params={"includeHttps": 1, "includeRelay": 1})
        return [s for s in r.json() if "server" in (s.get("provides") or "")]

    def _first_reachable(self, uris: list[str], token: str) -> Optional[str]:
        """Asks all the addresses at once (4 s each) and returns the first in preference order that answered,
        so a dead address (e.g. the VPN tunnel being down) costs seconds, not 15 s per address in turn."""
        if not uris:
            return None
        from concurrent.futures import ThreadPoolExecutor

        def probe(uri):
            try:
                self._req("GET", uri + "/identity", token=token, timeout=(4, 6))
                return True
            except Exception:
                return False
        with ThreadPoolExecutor(max_workers=len(uris)) as ex:
            ok = list(ex.map(probe, uris))
        return next((u for u, good in zip(uris, ok) if good), None)

    def reachable_base(self) -> Optional[str]:
        """The server address that answers right now (switching to it if it isn't the current one)."""
        s = self.server
        if not s:
            return None
        uris = s.get("allURIs") or [s["baseURL"]]
        working = self._first_reachable(uris, s["accessToken"])
        if working and working != s["baseURL"]:
            self._switch(working)
        return working

    def _switch(self, working: str):
        s = dict(self.server, baseURL=working)
        self.server = s
        print(f"SERVER ADDRESS changed (the old one stopped answering): now {self.address_line()}")
        if self.on_server_changed:
            self.on_server_changed(s)

    def connect(self, resource: dict) -> dict:
        token = resource.get("accessToken") or self.token or ""

        def rank(c):
            if c.get("relay"):
                return 2
            return 0 if c.get("local") else 1

        conns = sorted(resource.get("connections") or [], key=rank)
        uris = [c["uri"] for c in conns if c.get("uri")]
        working = self._first_reachable(uris, token)
        if not working:
            raise PlexError("Couldn't reach the Plex server on any address.")
        return {
            "name": resource.get("name", "Plex"),
            "clientIdentifier": resource.get("clientIdentifier", ""),
            "accessToken": token,
            "baseURL": working,
            "allURIs": uris,
        }

    def address_line(self) -> str:
        """Which of the server's addresses is in use, for the log (host and port only, never the token)."""
        s = self.server
        if not s:
            return "no server"
        uris = s.get("allURIs") or []
        base = s.get("baseURL") or ""
        u = urllib.parse.urlsplit(base)
        where = f"{u.scheme}://{u.hostname}:{u.port}" if u.port else f"{u.scheme}://{u.hostname}"
        n = uris.index(base) + 1 if base in uris else 0
        return f"{where} (address {n or '?'} of {len(uris)}, tried in order: local, remote, relay)"

    # -- server requests (fail over between addresses) -------------------------

    def _server_req(self, method: str, path: str, params=None, timeout=15):
        """A request to the server. Can't connect (address dead, e.g. VPN down): switch to an address that
        answers and send it there. Connected but slow: wait for it, no switching (the server is just busy)."""
        s = self.server
        if not s:
            raise PlexError("No Plex server selected.")
        try:
            return self._req(method, s["baseURL"] + path, token=s["accessToken"], params=params,
                             timeout=(4, timeout))
        except (requests.ConnectionError, requests.ConnectTimeout):
            others = [u for u in s.get("allURIs", []) if u != s["baseURL"]]
            working = self._first_reachable(others, s["accessToken"])
            if not working:
                raise
            self._switch(working)
            return self._req(method, working + path, token=s["accessToken"], params=params, timeout=(4, timeout))
        except requests.ReadTimeout:
            print(f"server slow to answer {path.split('?')[0]} (over {timeout} s); asking once more")
            return self._req(method, s["baseURL"] + path, token=s["accessToken"], params=params,
                             timeout=(4, timeout * 2))

    def get(self, path: str, params=None, timeout=15) -> dict:
        params = dict(params or {})
        params.setdefault("includeGuids", 1)   # IMDb IDs, for the IMDb ratings
        return self._server_req("GET", path, params, timeout).json()

    def _fire(self, path: str, params=None) -> bool:
        """Progress reports, watched/unwatched: retried on a working address, so they aren't lost when one
        address is down (that kept Continue Watching on the server out of date). True if it got through."""
        try:
            self._server_req("GET", path, params, 10)
            return True
        except Exception as e:  # noqa: BLE001
            print(f"couldn't tell the server {path} ({type(e).__name__})")
            return False

    @staticmethod
    def _items(data: dict) -> list[Item]:
        return [Item(m) for m in (data.get("MediaContainer", {}).get("Metadata") or [])]

    @staticmethod
    def _hubs(data: dict) -> list[dict]:
        return data.get("MediaContainer", {}).get("Hub") or []

    # -- library -----------------------------------------------------------------

    def sections(self) -> list[dict]:
        dirs = self.get("/library/sections").get("MediaContainer", {}).get("Directory") or []
        return [d for d in dirs if d.get("type") in ("movie", "show")]

    def continue_watching(self) -> list[Item]:
        """On Deck (in-progress videos and the next episode of shows you're watching, newest first) plus
        anything extra the server's Continue Watching hub has. The hub on its own leaves out a next episode
        that hasn't been started (e.g. S2E9 after finishing S2E8). One entry per show."""
        hub: list[Item] = []
        try:
            hubs = self._hubs(self.get("/hubs/home/continueWatching"))
            hub = [Item(m) for h in hubs for m in (h.get("Metadata") or [])]
        except Exception:
            pass
        if not hub:
            try:
                hubs = self._hubs(self.get("/hubs", params={"count": 30}))
                match = next((h for h in hubs if "continue" in (h.get("hubIdentifier") or "")), None) \
                    or next((h for h in hubs if "ondeck" in (h.get("hubIdentifier") or "")), None)
                hub = [Item(m) for m in (match or {}).get("Metadata") or []]
            except Exception:
                pass
        try:
            deck = self._items(self.get("/library/onDeck"))
        except Exception:
            if not hub:
                raise
            deck = []
        out, seen, shows = [], set(), set()
        for it in deck + hub:
            if it.key in seen:
                continue
            seen.add(it.key)
            show = it.get("grandparentRatingKey") if it.type == "episode" else None
            if show:
                if show in shows:
                    continue
                shows.add(show)
            out.append(it)
        return out

    def recently_added(self, section: str, count: int = 30) -> list[Item]:
        return self._items(self.get(f"/library/sections/{section}/recentlyAdded", params={
            "X-Plex-Container-Start": 0, "X-Plex-Container-Size": count}))

    def items(self, section: str, sort: str, unwatched: bool, start: int, size: int):
        params = {"sort": sort, "X-Plex-Container-Start": start, "X-Plex-Container-Size": size}
        if unwatched:
            params["unwatched"] = 1
        try:
            mc = self.get(f"/library/sections/{section}/all", params=params).get("MediaContainer", {})
        except PlexError:
            if not sort.startswith("episode."):
                raise
            # Older servers without "newest episode" sorting: fall back to when the show was added.
            params["sort"] = "addedAt:desc"
            mc = self.get(f"/library/sections/{section}/all", params=params).get("MediaContainer", {})
        return [Item(m) for m in (mc.get("Metadata") or [])], mc.get("totalSize")

    def children(self, key: str) -> list[Item]:
        return self._items(self.get(f"/library/metadata/{key}/children"))

    def metadata(self, key: str, check_files: bool = False) -> Optional[Item]:
        """check_files: Plex also says, per version, whether its file is still there (exists=False when not)."""
        if str(key).startswith("live:"):
            return None
        items = self._items(self.get(f"/library/metadata/{key}", {"checkFiles": 1} if check_files else None))
        return items[0] if items else None

    # -- which version to play ------------------------------------------------------

    def probe_part(self, part_key: str) -> int:
        """Asks Plex for the first 1 KB of a file, as a player would. 206/200 = Plex sends it; 503 = Plex
        refuses it (it would play a different version); 404 = the file is gone. Raises if the server
        can't be reached."""
        s = self.server
        url = s["baseURL"] + part_key
        r = self.session.get(url, headers={**self.headers(s["accessToken"]), "Range": "bytes=0-1023"},
                             timeout=(4, 10), stream=True)
        try:
            return r.status_code
        finally:
            r.close()

    def choose_version(self, item: Item) -> dict:
        """Picks the version Plex will actually send, before playing it: versions whose file is gone are
        skipped, the rest are tried with a 1 KB request, and the first Plex sends is used. Returns what was
        found ({'ok', 'codes', 'dead', 'refused'}); item.media then points at the chosen version.
        Without Plex's file check (older item details) every version counts as present."""
        media = item.d.get("Media") or []
        out = {"ok": False, "codes": {}, "dead": [], "refused": [], "unreachable": False}
        if not media:
            return out
        alive = []
        for i, m in enumerate(media):
            p = (m.get("Part") or [{}])[0]
            if p.get("exists") is False:
                out["dead"].append(i)
                out["codes"][i] = "missing"
            else:
                alive.append(i)
        for i in alive:
            p = (media[i].get("Part") or [{}])[0]
            try:
                code = self.probe_part(p.get("key") or "")
            except Exception as e:  # noqa: BLE001
                out["codes"][i] = type(e).__name__
                out["unreachable"] = True
                break
            out["codes"][i] = code
            if code in (200, 206):
                item.d["_mi"] = i
                out["ok"] = True
                break
            if code == 503:
                out["refused"].append(i)
        if not out["ok"] and alive and not out["unreachable"]:
            item.d["_mi"] = alive[0]
        names = [str((m.get("Part") or [{}])[0].get("file") or "").replace("\\", "/").rsplit("/", 1)[-1] for m in media]
        log_line = "; ".join(f"{i}: {names[i]} -> {out['codes'].get(i, 'not tried')}" for i in range(len(media)))
        from . import log
        log.info(f"Versions of {item.display_title}: {log_line}")
        return out

    def delete_version(self, item_key: str, media_id) -> None:
        """Removes one version from Plex (Plex's own 'Delete' for a version). Only used for a version whose
        file is already gone, so nothing on disk is touched."""
        self._server_req("DELETE", f"/library/metadata/{item_key}/media/{media_id}", None, 15)

    def refresh_item(self, key: str) -> None:
        self._server_req("PUT", f"/library/metadata/{key}/refresh", None, 15)

    def next_episode(self, show_key: str) -> Optional[Item]:
        if str(show_key).startswith("live:"):
            return None
        eps = self._items(self.get(f"/library/metadata/{show_key}/allLeaves"))
        return (next((e for e in eps if e.offset_ms > 0), None)
                or next((e for e in eps if not (e.get("viewCount") or 0)), None)
                or (eps[0] if eps else None))

    def episode_after(self, item: Item) -> Optional[Item]:
        if item.key.startswith("live:"):
            return None
        show = item.get("grandparentRatingKey")
        if item.type != "episode" or not show:
            return None
        eps = self._items(self.get(f"/library/metadata/{show}/allLeaves"))
        for i, e in enumerate(eps):
            if e.key == item.key:
                return eps[i + 1] if i + 1 < len(eps) else None
        return None

    def episode_before(self, item: Item) -> Optional[Item]:
        show = item.get("grandparentRatingKey")
        if item.type != "episode" or not show:
            return None
        eps = self._items(self.get(f"/library/metadata/{show}/allLeaves"))
        for i, e in enumerate(eps):
            if e.key == item.key:
                return eps[i - 1] if i > 0 else None
        return None

    def details(self, key: str) -> Optional[Item]:
        """Full metadata including intro/credits markers and every subtitle stream."""
        if str(key).startswith("live:"):
            return None
        items = self._items(self.get(f"/library/metadata/{key}", params={"includeMarkers": 1}))
        return items[0] if items else None

    # -- online subtitles (the same search Plex's own apps use) ----------------

    def search_subtitles(self, key: str, language: str = "en", hearing_impaired: int = 0, forced: int = 0) -> list[dict]:
        """Subtitles Plex finds online (OpenSubtitles etc.) for this video, best first."""
        data = self.get(f"/library/metadata/{key}/subtitles",
                        params={"language": language, "hearingImpaired": hearing_impaired, "forced": forced},
                        timeout=40)
        mc = data.get("MediaContainer", {}) if isinstance(data, dict) else {}
        out = []
        for s in mc.get("Stream") or []:
            if not s.get("key"):
                continue
            out.append({
                "key": s["key"],
                "title": s.get("title") or s.get("displayTitle") or "Subtitle",
                "provider": s.get("providerTitle") or "",
                "score": s.get("score"),
                "perfect": bool(s.get("perfectMatch")),
                "hi": bool(s.get("hearingImpaired")),
                "forced": bool(s.get("forced")),
                "format": (s.get("format") or s.get("codec") or "").upper(),
                "lang": s.get("languageCode") or s.get("language") or language,
            })
        out.sort(key=lambda x: (not x["perfect"], -(float(x["score"]) if x["score"] is not None else 0)))
        return out

    def download_subtitle(self, key: str, stream_key: str):
        """Tells the server to fetch that subtitle and keep it with the video (it shows up a moment later)."""
        s = self.server
        if not s:
            raise PlexError("No Plex server selected.")
        self._req("PUT", s["baseURL"] + f"/library/metadata/{key}/subtitles", token=s["accessToken"],
                  params={"key": stream_key}, timeout=40)

    def stream_url(self, key: str) -> Optional[str]:
        s = self.server
        if not s or not key:
            return None
        return s["baseURL"] + key + "?" + urllib.parse.urlencode({"X-Plex-Token": s["accessToken"]})

    def fetch_subtitle(self, key: str, tries: int = 4) -> Optional[str]:
        """Downloads a subtitle file to the cache and returns its path (None if it can't be had).
        Plex's first answer for a subtitle it just downloaded can come back broken (it sends
        Content-Length twice and nginx turns that into a 502), so a failed try waits and asks again."""
        import time
        from pathlib import Path
        from .config import cache_dir
        if not self.server or not key:
            return None
        folder = Path(cache_dir()) / "subtitles"
        folder.mkdir(parents=True, exist_ok=True)
        last = ""
        for n in range(1, tries + 1):
            try:
                r = self._server_req("GET", key, timeout=20)
                data = r.content
                if data:
                    ctype = (r.headers.get("Content-Type") or "").lower()
                    head = data[:400].lstrip().lower()
                    ext = ("ass" if b"[script info]" in head else
                           "vtt" if head.startswith(b"webvtt") or "vtt" in ctype else
                           "smi" if b"<sami" in head else "srt")
                    path = folder / f"{key.strip('/').replace('/', '_')}.{ext}"
                    path.write_bytes(data)
                    if n > 1:
                        print(f"subtitle {key}: got it on try {n} ({last})")
                    return str(path)
                last = "empty answer"
            except Exception as e:  # noqa: BLE001
                last = str(e)
            print(f"subtitle {key}: try {n} failed ({last})")
            if n < tries:
                time.sleep(1.5 * n)
        return None

    def search(self, text: str) -> list[Item]:
        hubs = self._hubs(self.get("/hubs/search", params={"query": text, "limit": 20}))
        return [Item(m) for h in hubs if h.get("type") in ("movie", "show", "episode")
                for m in (h.get("Metadata") or [])]

    # -- watch state -------------------------------------------------------------

    def report_timeline(self, item: Item, state: str, time_ms: int, duration_ms: int):
        """Tells Plex where you are. Reports for one title go out one at a time, newest wins: an older report
        that is still waiting (or was saved for later) is never sent after a newer one got through, so
        Continue Watching can't jump backward."""
        if getattr(item, "live", False):
            return            # Live TV: nothing to tell Plex
        params = {"ratingKey": item.key, "key": f"/library/metadata/{item.key}",
                  "state": state, "time": int(time_ms), "duration": int(duration_ms)}
        pkey = self._pkey(item.key)
        seq = self._next_seq()
        with self._item_lock(pkey):
            if seq < self._sent_seq.get(pkey, 0):
                return                    # a newer report for this title already got through
            ok = self._fire("/:/timeline", params)
            with self._plock:
                if ok:
                    self._sent_seq[pkey] = seq
                    old = self._pending.get(pkey)
                    if old is not None and old.get("seq", 0) < seq:
                        self._pending.pop(pkey, None)     # superseded: never replay it
                        self._save_pending()
                elif state in ("stopped", "paused"):
                    # No address answered: keep this spot and send it when the server is back (or next launch).
                    old = self._pending.get(pkey)
                    if old is None or old.get("seq", 0) < seq:
                        self._pending[pkey] = {"params": params, "seq": seq, "server": self._server_id()}
                        self._save_pending()
                        print(f"saved the spot for {item.key} to send later")
        if ok and self._pending:
            self.flush_pending()

    def save_spot(self, item: Item, time_ms: int, duration_ms: int):
        """Keeps this spot on disk to send later (used when Ice closes, before trying the server)."""
        if getattr(item, "live", False):
            return            # Live TV: nothing to tell Plex
        params = {"ratingKey": item.key, "key": f"/library/metadata/{item.key}",
                  "state": "stopped", "time": int(time_ms), "duration": int(duration_ms)}
        pkey = self._pkey(item.key)
        seq = self._next_seq()
        with self._plock:
            self._pending[pkey] = {"params": params, "seq": seq, "server": self._server_id()}
            self._save_pending()

    # -- progress that couldn't be sent yet ------------------------------------------------

    def _next_seq(self) -> int:
        """Report order that holds across restarts: the clock in microseconds, always above anything saved
        (a saved spot from an earlier run can never look newer than a report made now)."""
        import time
        with self._plock:
            floor = max([self._seq] + [e.get("seq", 0) for e in self._pending.values()])
            self._seq = max(int(time.time() * 1e6), floor + 1)
            return self._seq

    def _server_id(self) -> str:
        return (self.server or {}).get("clientIdentifier", "") or ""

    def _pkey(self, rating_key: str) -> str:
        # Saved spots belong to one server: a rating key means a different title on another server.
        return f"{self._server_id()}:{rating_key}"

    @property
    def _plock(self):
        if "_plock_obj" not in self.__dict__:
            import threading
            self.__dict__["_plock_obj"] = threading.RLock()
            self.__dict__["_item_locks"] = {}
            self.__dict__["_sent_seq"] = {}
            self.__dict__["_seq"] = 0
            self.__dict__["_flush_lock"] = threading.Lock()
        return self.__dict__["_plock_obj"]

    @property
    def _sent_seq(self) -> dict:
        self._plock
        return self.__dict__["_sent_seq"]

    def _item_lock(self, pkey: str):
        import threading
        with self._plock:
            return self.__dict__["_item_locks"].setdefault(pkey, threading.Lock())

    @property
    def _pending(self) -> dict:
        if not hasattr(self, "_pending_data"):
            with self._plock:
                try:
                    raw = json.loads(self._pending_file().read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    raw = {}
                data = {}
                for k, v in (raw or {}).items():
                    if isinstance(v, dict) and "params" in v:
                        data[k] = v
                    # Saved by build 53 ({ratingKey: params}): no server or order recorded, so it can't be
                    # trusted not to be older than what Plex has, or to belong to this server. Dropped.
                self._pending_data = data
        return self._pending_data

    @staticmethod
    def _pending_file():
        from pathlib import Path
        from .config import cache_dir
        return Path(cache_dir()) / "pending_progress.json"

    def _save_pending(self):
        """Writes a new file and swaps it in, so closing Ice mid-write can't leave a broken file."""
        import os
        with self._plock:
            data = json.dumps(self._pending)
        f = self._pending_file()
        tmp = f.with_name(f"{f.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(data, encoding="utf-8")
            os.replace(tmp, f)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    def flush_pending(self) -> int:
        """Sends saved spots for the current server; returns how many are still waiting. One flush at a time."""
        if not self.server:
            return len(self._pending)
        self._plock
        lock = self.__dict__["_flush_lock"]
        if not lock.acquire(blocking=False):
            return len(self._pending)
        try:
            sid = self._server_id()
            with self._plock:
                todo = [(k, e) for k, e in self._pending.items() if sid and e.get("server") == sid]
            for k, e in todo:
                pkey = self._pkey(e["params"]["ratingKey"])
                with self._item_lock(pkey):
                    if e.get("seq", 0) and e["seq"] < self._sent_seq.get(pkey, 0):
                        ok = True                       # a newer report already went through
                    else:
                        ok = self._fire("/:/timeline", dict(e["params"], state="stopped"))
                    with self._plock:
                        if ok:
                            if self._pending.get(k) is e:        # only what was actually sent
                                self._pending.pop(k, None)
                            self._sent_seq[pkey] = max(self._sent_seq.get(pkey, 0), e.get("seq", 0))
                            print(f"sent the saved spot for {e['params']['ratingKey']}")
                if not ok:
                    break
            self._save_pending()
            return len(self._pending)
        finally:
            lock.release()

    def mark_watched(self, key: str):
        if str(key).startswith("live:"):
            return
        self._fire("/:/scrobble", {"identifier": "com.plexapp.plugins.library", "key": key})

    def mark_unwatched(self, key: str):
        self._fire("/:/unscrobble", {"identifier": "com.plexapp.plugins.library", "key": key})

    # -- URLs ---------------------------------------------------------------------

    def image_url(self, path: Optional[str], width=300, height=450) -> Optional[str]:
        s = self.server
        if not path or not s:
            return None
        q = urllib.parse.urlencode({
            "width": width, "height": height, "minSize": 1, "upscale": 1,
            "url": path, "X-Plex-Token": s["accessToken"]})
        return s["baseURL"] + "/photo/:/transcode?" + q

    def direct_url(self, item: Item) -> Optional[str]:
        """Original file, no server-side conversion (true direct play)."""
        if getattr(item, "live", False):
            return getattr(item, "url", None)
        s = self.server
        key = item.part.get("key")
        if not s or not key:
            return None
        q = urllib.parse.urlencode({
            "X-Plex-Token": s["accessToken"],
            "X-Plex-Client-Identifier": self.client_id,
            "X-Plex-Product": PRODUCT})
        return s["baseURL"] + key + "?" + q


def new_client_id() -> str:
    return str(uuid.uuid4())
