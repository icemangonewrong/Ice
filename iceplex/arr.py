"""Replace a bad copy: Radarr (movies) and Sonarr (episodes), straight from Ice.

What "Replace this copy" does, in this order (each step is checked, nothing is guessed):

1. Find the movie / episode in Radarr or Sonarr and the exact file Plex is playing (matched by file name).
2. Find the download that file came from (Radarr/Sonarr's history: the import of this file and the grab with
   the same download id). If it can't be found, nothing is marked failed: Ice says so and stops.
3. Delete the file (Radarr/Sonarr delete the link; AltMount cleans up its side).
4. Mark that download failed: Radarr/Sonarr add it to the blocklist so it's never grabbed again.
5. Check the blocklist really has it (so it's not a false "done").
6. Get another copy: either search (Radarr/Sonarr pick the best one that isn't blocklisted) or grab the
   release picked from the list.

The order matters: the file goes first, because with upgrades off Radarr/Sonarr won't grab or import a new
copy while one is still there.

The addresses and API keys come from Seerr (Ice is already signed in there and Seerr knows them); the
address Seerr uses inside the server (a container name) is swapped for Seerr's own address. Settings can
override them.
"""
from __future__ import annotations

import os
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Optional

import requests

from . import log


class ArrError(Exception):
    pass


@dataclass
class Arr:
    kind: str          # "radarr" or "sonarr"
    name: str
    base: str          # http://10.66.66.1:7878
    key: str
    is4k: bool = False

    def call(self, method: str, path: str, params=None, json=None, timeout=20):
        try:
            r = requests.request(method, f"{self.base}/api/v3{path}", params=params, json=json,
                                 headers={"X-Api-Key": self.key, "Accept": "application/json"},
                                 timeout=(5, timeout))
        except requests.RequestException as e:
            raise ArrError(f"Can't reach {self.name} at {self.base}.") from e
        if r.status_code == 401:
            raise ArrError(f"{self.name} didn't accept the API key.")
        if r.status_code >= 400:
            msg = ""
            try:
                j = r.json()
                msg = (j[0].get("errorMessage") if isinstance(j, list) and j else j.get("message")) or ""
            except Exception:
                pass
            raise ArrError(f"{self.name} said {r.status_code}{': ' + msg if msg else ''}.")
        return r.json() if r.content else None


# ---------------------------------------------------------------------------------------------- finding them

def _base_from(host: str, port, ssl: bool, url_base: str, seerr_base: str) -> list[str]:
    """Addresses to try for a server Seerr knows. Seerr talks to it inside the server (often by container
    name, e.g. "radarr"), which this PC can't use, so Seerr's own host comes first."""
    scheme = "https" if ssl else "http"
    path = "/" + url_base.strip("/") if url_base and url_base.strip("/") else ""
    out = []
    sh = urllib.parse.urlparse(seerr_base).hostname if seerr_base else None
    for h in (sh, host):
        if h:
            u = f"{scheme}://{h}:{port}{path}"
            if u not in out:
                out.append(u)
    return out


def servers_from_seerr(seerr) -> list[Arr]:
    """Radarr and Sonarr servers as Seerr has them (needs a Seerr admin, which the owner is)."""
    out: list[Arr] = []
    for kind in ("radarr", "sonarr"):
        try:
            rows = seerr._call("GET", f"/settings/{kind}") or []
        except Exception as e:  # noqa: BLE001
            log.info(f"Replace: couldn't read {kind} settings from Seerr ({e})")
            continue
        for r in rows:
            key = r.get("apiKey") or ""
            if not key:
                continue
            for base in _base_from(r.get("hostname") or "", r.get("port") or (7878 if kind == "radarr" else 8989),
                                   bool(r.get("useSsl")), r.get("baseUrl") or "", seerr.base):
                a = Arr(kind, r.get("name") or kind.capitalize(), base, key, bool(r.get("is4k")))
                try:
                    a.call("GET", "/system/status", timeout=6)
                except ArrError:
                    continue
                out.append(a)
                break
            else:
                log.info(f"Replace: {r.get('name') or kind} (from Seerr) didn't answer at any address")
    return out


def servers_from_settings(settings) -> list[Arr]:
    out = []
    for kind, name in (("radarr", "Radarr"), ("sonarr", "Sonarr")):
        url = (settings[f"{kind}Url"] or "").strip().rstrip("/")
        key = (settings[f"{kind}Key"] or "").strip()
        if url and key:
            if "://" not in url:
                url = "http://" + url
            out.append(Arr(kind, name, url, key))
    return out


_cache: dict = {"at": 0.0, "list": []}


def servers(settings, seerr) -> list[Arr]:
    """Settings first (if filled in), then whatever Seerr knows. Remembered for 10 minutes."""
    if _cache["list"] and time.monotonic() - _cache["at"] < 600:
        return _cache["list"]
    found = servers_from_settings(settings)
    have = {a.kind for a in found}
    if seerr is not None and getattr(seerr, "base", ""):
        found += [a for a in servers_from_seerr(seerr) if a.kind not in have]
    _cache.update(at=time.monotonic(), list=found)
    log.info("Replace: servers " + (", ".join(f"{a.name} {a.base}" for a in found) or "none"))
    return found


def forget_servers():
    _cache.update(at=0.0, list=[])


# ---------------------------------------------------------------------------------------------- the plan

def _name(p: str) -> str:
    return os.path.basename(str(p or "").replace("\\", "/"))


@dataclass
class Target:
    """The exact file to replace, as Radarr/Sonarr know it."""
    arr: Arr
    title: str                    # "Bonnie Scotland (1935)" / "Tulsa King S02E09"
    file_id: int
    file_name: str
    movie_id: int = 0             # Radarr
    series_id: int = 0            # Sonarr
    episode_id: int = 0
    season: int = 0
    grab: Optional[dict] = None   # the history record of the download this file came from
    grab_count: int = 1           # episodes in that download (a season pack is more than one)
    note: str = ""                # why the download couldn't be found (then nothing is blocklisted)

    @property
    def release(self) -> str:
        return (self.grab or {}).get("sourceTitle") or ""


def _find_grab(history: list[dict], file_name: str, file_scene: str, episode_id: int = 0):
    """The grab this file came from: the import of this file name, then the grab with its download id."""
    imports = [h for h in history
               if str(h.get("eventType")) in ("downloadFolderImported", "3")
               and (not episode_id or h.get("episodeId") == episode_id)]
    want = file_name.lower()
    imp = next((h for h in imports
                if _name((h.get("data") or {}).get("importedPath")).lower() == want), None)
    grabs = [h for h in history if str(h.get("eventType")) in ("grabbed", "1")]
    if imp and imp.get("downloadId"):
        g = [h for h in grabs if h.get("downloadId") == imp["downloadId"]]
        if g:
            return g[0], len({h.get("episodeId") for h in g}) or 1, ""
        return None, 1, "Radarr/Sonarr has the import of this file but not the grab it came from."
    if file_scene:
        g = [h for h in grabs if (h.get("sourceTitle") or "").lower() == file_scene.lower()]
        if g:
            return g[0], len({h.get("episodeId") for h in g}) or 1, ""
    if imp:
        return None, 1, "This file's download has no download id, so it can't be traced to a grab."
    return None, 1, "There's no record of the download this file came from (added by hand?)."


def find(item, client, settings, seerr) -> Target:
    """Item is the Plex movie/episode being replaced (with its Media/Part)."""
    if item.type not in ("movie", "episode"):
        raise ArrError("Only movies and episodes can be replaced.")
    # Every version Plex has (the one playing first): Radarr/Sonarr's file must be one of them.
    names = [_name(item.part.get("file"))] + [_name((m.get("Part") or [{}])[0].get("file"))
                                              for m in item.d.get("Media") or []]
    names = [n for i, n in enumerate(names) if n and n not in names[:i]]
    if not names:
        raise ArrError("Plex didn't say which file this is.")
    all_arrs = servers(settings, seerr)
    kind = "radarr" if item.type == "movie" else "sonarr"
    arrs = [a for a in all_arrs if a.kind == kind]
    if not arrs:
        raise ArrError(f"No {kind.capitalize()} found. Ice gets it from Seerr (set Seerr up in Settings), "
                       f"or fill in {kind.capitalize()} under Settings → Replace copies.")
    if item.type == "movie":
        return _find_movie(item, arrs, names)
    return _find_episode(item, client, arrs, names)


def _find_movie(item, arrs, names) -> Target:
    low = {n.lower() for n in names}
    tmdb = item.tmdb_id
    if not tmdb:
        raise ArrError("Plex has no TMDB id for this movie, so Radarr can't be matched to it.")
    hits = []
    for a in arrs:
        try:
            for m in a.call("GET", "/movie", params={"tmdbId": tmdb}) or []:
                hits.append((a, m))
        except ArrError as e:
            log.info(f"Replace: {e}")
    if not hits:
        raise ArrError("Radarr doesn't have this movie.")
    for a, m in hits:
        f = m.get("movieFile") or {}
        if f and _name(f.get("relativePath") or f.get("path")).lower() in low:
            t = Target(a, f"{m.get('title')} ({m.get('year')})", int(f["id"]), _name(f.get("relativePath") or f.get("path")),
                       movie_id=int(m["id"]))
            hist = a.call("GET", "/history/movie", params={"movieId": m["id"]}) or []
            t.grab, t.grab_count, t.note = _find_grab(hist, t.file_name, f.get("sceneName") or "")
            return t
    have = [_name((m.get("movieFile") or {}).get("relativePath")) for _, m in hits if m.get("movieFile")]
    if have:
        raise ArrError(f"Radarr's file for this movie ({have[0]}) isn't one Plex has ({', '.join(names)}). "
                       f"Plex may not have caught up yet.")
    raise ArrError("Radarr has this movie but no file for it.")


def _find_episode(item, client, arrs, names) -> Target:
    low = {n.lower() for n in names}
    show = None
    try:
        show = client.metadata(str(item.get("grandparentRatingKey")))
    except Exception:  # noqa: BLE001
        pass
    tvdb = None
    for g in (show.d.get("Guid") if show else None) or []:
        gid = str(g.get("id") or "")
        if gid.startswith("tvdb://") and gid[7:].isdigit():
            tvdb = int(gid[7:])
    if not tvdb:
        raise ArrError("Plex has no TVDB id for this show, so Sonarr can't be matched to it.")
    season, number = item.get("parentIndex"), item.get("index")
    for a in arrs:
        try:
            series = a.call("GET", "/series", params={"tvdbId": tvdb}) or []
        except ArrError as e:
            log.info(f"Replace: {e}")
            continue
        for s in series:
            eps = a.call("GET", "/episode", params={"seriesId": s["id"], "seasonNumber": season}) or []
            ep = next((e for e in eps if e.get("episodeNumber") == number), None)
            if not ep or not ep.get("episodeFileId"):
                continue
            f = a.call("GET", f"/episodefile/{ep['episodeFileId']}") or {}
            fname = _name(f.get("relativePath") or f.get("path"))
            if fname.lower() not in low:
                raise ArrError(f"Sonarr's file for this episode ({fname}) isn't one Plex has "
                               f"({', '.join(names)}). Plex may not have caught up yet.")
            t = Target(a, f"{s.get('title')} S{int(season):02d}E{int(number):02d}", int(f["id"]), fname,
                       series_id=int(s["id"]), episode_id=int(ep["id"]), season=int(season))
            hist = a.call("GET", "/history/series", params={"seriesId": s["id"], "seasonNumber": season}) or []
            t.grab, t.grab_count, t.note = _find_grab(hist, fname, f.get("sceneName") or "", t.episode_id)
            if t.grab:
                # A season pack: every episode in it was grabbed in the same download.
                t.grab_count = len({h.get("episodeId") for h in hist
                                    if h.get("downloadId") == t.grab.get("downloadId")
                                    and str(h.get("eventType")) in ("grabbed", "1")}) or 1
            return t
    raise ArrError("Sonarr doesn't have a file for this episode.")


# ---------------------------------------------------------------------------------------------- doing it

def releases(t: Target) -> list[dict]:
    """Search the indexers now (takes up to a couple of minutes) and return what was found, best first."""
    p = {"movieId": t.movie_id} if t.arr.kind == "radarr" else {"episodeId": t.episode_id}
    rows = t.arr.call("GET", "/release", params=p, timeout=240) or []
    for r in rows:
        r["_blocked"] = any("blocklist" in str(x).lower() for x in r.get("rejections") or [])
        r["_same"] = bool(t.release) and (r.get("title") or "").lower() == t.release.lower()
    rows.sort(key=lambda r: (r["_blocked"] or r["_same"], not r.get("approved"),
                             -(r.get("qualityWeight") or 0), -(r.get("size") or 0)))
    return rows


def replace(t: Target, pick: Optional[dict] = None, say: Callable[[str], None] = lambda s: None) -> list[str]:
    """Delete the file, blocklist its download, check the blocklist, then search (or grab `pick`).
    Returns the steps done, in plain words. Raises ArrError at the first step that fails."""
    a = t.arr
    done: list[str] = []
    started = time.time()

    # 1. The file (first: with upgrades off, nothing new is grabbed or imported while it's there).
    say("Deleting the file…")
    path = "/moviefile/" if a.kind == "radarr" else "/episodefile/"
    a.call("DELETE", f"{path}{t.file_id}")
    done.append(f"Deleted {t.file_name}")
    log.info(f"Replace: {a.name} deleted file {t.file_id} ({t.file_name})")

    # 2. The picked release goes in first, so the search that marking failed sets off finds it already
    # queued and doesn't grab a second one.
    if pick:
        say("Grabbing the copy you picked…")
        a.call("POST", "/release", json={"guid": pick.get("guid"), "indexerId": pick.get("indexerId")}, timeout=60)
        done.append(f"Grabbed {pick.get('title')}")
        log.info(f"Replace: grabbed picked release {pick.get('title')}")

    # 3. Blocklist the download it came from, and check that it's really there.
    if t.grab:
        say("Marking the download failed…")
        a.call("POST", f"/history/failed/{t.grab['id']}")
        log.info(f"Replace: {a.name} marked failed history {t.grab['id']} ({t.release})")
        ok = False
        for _ in range(10):
            time.sleep(1.0)
            if _on_blocklist(t):
                ok = True
                break
        if not ok:
            raise ArrError(f"{a.name} was told to mark it failed, but \"{t.release}\" isn't on its blocklist. "
                           f"The file is already deleted; nothing new was searched for.")
        done.append(f"Blocklisted {t.release}")
    else:
        done.append("Not blocklisted: " + (t.note or "its download wasn't found"))

    # 4. Another copy.
    if not pick:
        say("Searching for another copy…")
        if a.kind == "radarr":
            a.call("POST", "/command", json={"name": "MoviesSearch", "movieIds": [t.movie_id]})
        else:
            a.call("POST", "/command", json={"name": "EpisodeSearch", "episodeIds": [t.episode_id]})
        done.append("Searching for another copy")
    log.info(f"Replace: done in {time.time() - started:.1f} s: " + "; ".join(done))
    return done


def _on_blocklist(t: Target) -> bool:
    rows = t.arr.call("GET", "/blocklist", params={"page": 1, "pageSize": 50, "sortKey": "date",
                                                   "sortDirection": "descending"}) or {}
    want = t.release.lower()
    for r in rows.get("records") or []:
        if (r.get("sourceTitle") or "").lower() != want:
            continue
        if t.arr.kind == "radarr" and r.get("movieId") not in (None, t.movie_id):
            continue
        if t.arr.kind == "sonarr" and r.get("seriesId") not in (None, t.series_id):
            continue
        return True
    return False


def status(t: Target, since: float) -> str:
    """Where the new copy is: '' (nothing yet), 'Grabbed …', or 'Ready: …' once imported."""
    a = t.arr
    try:
        if a.kind == "radarr":
            m = a.call("GET", f"/movie/{t.movie_id}") or {}
            f = m.get("movieFile") or {}
            if f and int(f.get("id") or 0) != t.file_id:
                return "Ready: " + _name(f.get("relativePath"))
            hist = a.call("GET", "/history/movie", params={"movieId": t.movie_id, "eventType": 1}) or []
        else:
            e = a.call("GET", f"/episode/{t.episode_id}") or {}
            if e.get("episodeFileId") and int(e["episodeFileId"]) != t.file_id:
                f = a.call("GET", f"/episodefile/{e['episodeFileId']}") or {}
                return "Ready: " + _name(f.get("relativePath"))
            hist = [h for h in (a.call("GET", "/history/series", params={"seriesId": t.series_id,
                                                                          "seasonNumber": t.season}) or [])
                    if h.get("episodeId") == t.episode_id]
    except ArrError:
        return ""
    for h in hist:
        if str(h.get("eventType")) not in ("grabbed", "1"):
            continue
        when = _ts(h.get("date"))
        if when and when >= since - 5:
            return "Grabbed: " + (h.get("sourceTitle") or "")
    return ""


def _ts(s) -> Optional[float]:
    import datetime
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def size_text(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"
