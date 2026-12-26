"""Settings saved between launches (in %APPDATA%\\Ice on Windows)."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

from .plex import new_client_id

BUFFER_CHOICES = [2, 5, 10, 20, 30]


def app_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    d = Path(os.environ.get("ICEPLEX_HOME") or base / "Ice")
    if not d.exists() and not os.environ.get("ICEPLEX_HOME"):
        # The app used to be called IcePlex: bring the sign-in and settings over.
        old = base / "IcePlex"
        if (old / "settings.json").exists():
            try:
                d.mkdir(parents=True, exist_ok=True)
                shutil.copy2(old / "settings.json", d / "settings.json")
            except Exception:
                pass
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    if not os.environ.get("ICEPLEX_CACHE"):
        shutil.rmtree(base / "IcePlex", ignore_errors=True)   # old name's video cache
    d = Path(os.environ.get("ICEPLEX_CACHE") or base / "Ice")
    d.mkdir(parents=True, exist_ok=True)
    return d


class Settings:
    _defaults = {
        "clientIdentifier": None,
        "token": None,
        "server": None,
        "excludedSections": [],
        "bufferMinutes": 2,
        "videoStoreGB": 10,        # downloaded video kept on disk until watched (0 = off)
        "volume": 100,
        "tapToPause": False,
        "accent": "#ff8c00",
        "audioDelays": {},          # audio device name -> delay in ms (negative = sound earlier)
        "muted": False,
        "geometry": None,
        "maximized": False,
        "mirrorDevice": "",   # second headphones that also get the sound ("" = off)
        "mirrorDelayMs": 0,
        # AirPods test switches. Defaults = build 52 playback, except the Bluetooth sound buffer (test 44).
        "videoSync": "audio",       # audio (build 52) / display-resample
        "reportSwap": False,        # tell mpv when frames reach the screen (build 52: off)
        "blockForTarget": True,     # mpv waits on the drawing thread until a frame is due (build 52: on)
        "btBuffer": True,           # 0.6 s sound buffer for Bluetooth (build 52: 0.2 s)
        "gcTuned": False,           # Python memory cleanup kept short during playback (build 52: off)
        "videoOutput": "direct3d",  # direct3d: mpv's own window, like Plex (build 66) / opengl: drawn inside Ice
        "asyncProps": True,         # read player status from mpv's own updates, never wait on it (build 52: off)
        "ratingsShown": ["rt", "pop", "imdb", "tmdb"],   # badges on title pages
        "posterRating": "imdb",                          # the one on posters ("none" = no badge)
        "iptvPlaylists": [],   # Live TV: Xtream Codes logins [{id, name, server, user, pass}]
        "iptvActive": "",      # id of the playlist shown
        "iptvSort": "number",  # number / name
        "iptvFavorites": {}, "iptvPinned": {}, "iptvRecent": {}, "iptvLast": {}, "iptvGroup": {},   # per playlist
        "startTab": "home",    # which tab Ice opens on (names: MainWindow._start_tab)
        "radarrUrl": "", "radarrKey": "", "sonarrUrl": "", "sonarrKey": "",   # only if Seerr can't supply them
        "seerrUrl": "",   # Seerr, for Discover and requesting things not in the library (none until it's set up)
    }

    def __init__(self):
        self.path = app_dir() / "settings.json"
        self.data = dict(self._defaults)
        try:
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))
        except Exception:
            pass
        if not self.data.get("clientIdentifier"):
            self.data["clientIdentifier"] = new_client_id()
            self.save()
        if not self.data.get("bufferDefault2"):
            # The default changed from 10 to 2 minutes; move anyone still on the old default.
            if self.data.get("bufferMinutes") == 10:
                self.data["bufferMinutes"] = 2
            self.data["bufferDefault2"] = True
            self.save()
        if self.data.get("bufferMinutes") not in BUFFER_CHOICES:
            self.data["bufferMinutes"] = 2

    def __getitem__(self, k):
        return self.data.get(k)

    def __setitem__(self, k, v):
        self.data[k] = v
        self.save()

    def save(self):
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception:
            pass
