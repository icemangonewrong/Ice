"""Ice's log file, for tracking down playback problems.

Everything goes to %LOCALAPPDATA%\\Ice\\logs\\ice.log (older runs roll over to ice.log.1 … ice.log.4), including
anything the app prints and any crash. Settings → "Open log folder" opens it.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import platform
import re
import sys
import threading
from pathlib import Path

_log = logging.getLogger("ice")
_ready = False

# The Plex token must never reach the log (the log gets shared when tracking down a problem).
_TOKEN = re.compile(r"""(X-Plex-Token(?:=|%3D|['"]?:\s*['"]?))[^&\s"'<>]+""", re.IGNORECASE)


# Live TV links carry the IPTV login: /live/USER/PASS/123.ts and ...?username=USER&password=PASS
_LIVE_PATH = re.compile(r"(/(?:live|movie|series|timeshift)/)[^/\s]+/[^/\s]+/", re.IGNORECASE)
_LIVE_QUERY = re.compile(r"((?:username|password)=)[^&\s\"'<>]+", re.IGNORECASE)


def scrub(text: str) -> str:
    text = _TOKEN.sub(r"\1***", text)
    text = _LIVE_PATH.sub(r"\1***/***/", text)
    return _LIVE_QUERY.sub(r"\1***", text)


class _Scrubbed(logging.Formatter):
    """Formats a line (crash tracebacks included), then blanks out any Plex token in it."""

    def format(self, record):
        return scrub(super().format(record))


def log_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    d = Path(os.environ.get("ICEPLEX_LOGS") or base / "Ice" / "logs")
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_file() -> Path:
    return log_dir() / "ice.log"


class _Lines:
    """Stands in for stdout/stderr (a windowed exe has none), sending each printed line to the log."""

    def __init__(self, level, keep=None):
        self.level, self.keep, self.buf = level, keep, ""

    def write(self, s):
        if self.keep:
            try:
                self.keep.write(s)
            except Exception:  # noqa: BLE001
                pass
        self.buf += str(s)
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                _log.log(self.level, line.rstrip())
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False


def setup():
    global _ready
    if _ready:
        return
    _ready = True
    _log.setLevel(logging.DEBUG)
    try:
        h = logging.handlers.RotatingFileHandler(log_file(), maxBytes=3_000_000, backupCount=4, encoding="utf-8")
        h.setFormatter(_Scrubbed("%(asctime)s.%(msecs)03d  %(message)s", "%Y-%m-%d %H:%M:%S"))
        _log.addHandler(h)
    except Exception:  # noqa: BLE001  (no log is better than no app)
        return
    sys.stdout = _Lines(logging.INFO, sys.stdout)
    sys.stderr = _Lines(logging.WARNING, sys.stderr)

    def crash(t, v, tb):
        _log.error("CRASH", exc_info=(t, v, tb))
    sys.excepthook = crash
    threading.excepthook = lambda a: _log.error(f"CRASH in thread {a.thread.name if a.thread else '?'}",
                                                exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    try:
        from .version import BUILD
    except Exception:  # noqa: BLE001
        BUILD = "dev"
    _log.info("=" * 70)
    _log.info(f"Ice build {BUILD} starting  ·  {platform.platform()}  ·  Python {platform.python_version()}")
    _native_crashes()


_crash_fh = None


def _native_crashes():
    """A crash below Python (mpv, Qt, a driver, or an abort()) kills Ice without a word in this log. So:
    - faulthandler writes what the crashing thread was doing into crash-<pid>.txt. Only that thread: Windows also
      reports errors that are caught and harmless, and listing every thread while the others keep running can
      itself crash (Dec 27: "Go to live" closed Ice that way; reproduced on a test PC with build 80's settings);
    - on the next start, Windows' own record of the crash (which part failed) is copied into this log;
    - the process's real stderr (where mpv / Qt / the C runtime print their last words before aborting) goes
      to the same file.
    A normal close deletes the file. On the next start, any file left behind (one per run, so a second Ice
    starting up can't wipe the first one's) is copied into this log under "Last run crashed", then deleted."""
    global _crash_fh, _crash_path
    import faulthandler
    import glob
    folder = os.path.dirname(log_file())
    crashed = False
    try:
        for old in glob.glob(os.path.join(folder, "crash-*.txt")):
            try:
                with open(old, encoding="utf-8", errors="replace") as f:
                    text = f.read()[-20000:]
                os.remove(old)            # fails while that Ice is still running: then it isn't a crash
            except OSError:
                continue
            crashed = True
            if text.strip():
                _log.error("Last run crashed below Python. What it left behind:\n" + text.rstrip())
            else:
                _log.error("Last run ended without closing normally (nothing was left behind; "
                           "Windows' Application log has the details)")
        _crash_path = os.path.join(folder, f"crash-{os.getpid()}.txt")
        _crash_fh = open(_crash_path, "w", encoding="utf-8")
        faulthandler.enable(file=_crash_fh, all_threads=False)
        try:
            os.dup2(_crash_fh.fileno(), 2)              # C-level stderr
            if sys.platform == "win32":
                import ctypes
                import msvcrt
                ctypes.windll.kernel32.SetStdHandle(-12, msvcrt.get_osfhandle(_crash_fh.fileno()))  # STD_ERROR_HANDLE
        except Exception as e:  # noqa: BLE001
            _log.info(f"crash capture: stderr not redirected ({e})")
    except Exception as e:  # noqa: BLE001
        _log.info(f"crash capture off ({e})")
    if crashed and sys.platform == "win32":
        threading.Thread(target=_windows_record, daemon=True, name="crash-record").start()


def _windows_record():
    """Windows' Application log says which file failed and with what code: note its latest entry about Ice."""
    import subprocess
    try:
        out = subprocess.run(
            ["wevtutil", "qe", "Application", "/c:10", "/rd:true", "/f:text",
             "/q:*[System[(EventID=1000) and TimeCreated[timediff(@SystemTime) <= 604800000]]]"],
            capture_output=True, text=True, errors="replace", timeout=20, creationflags=0x08000000).stdout or ""
        name = os.path.basename(sys.executable).lower()
        for ev in out.split("Event[")[1:]:
            if name in ev.lower():
                keep = [ln.strip() for ln in ev.splitlines()
                        if any(k in ln for k in ("Date:", "Faulting", "Exception code", "Fault offset"))]
                _log.info("Windows' last crash record for Ice: " + " · ".join(keep))
                return
        _log.info("Windows has no crash record for Ice from the last 7 days")
    except Exception as e:  # noqa: BLE001
        _log.info(f"couldn't read Windows' crash records ({e})")


_crash_path = ""


def clean_exit():
    """Ice closed normally: no crash file means 'no crash' on the next start."""
    try:
        import faulthandler
        faulthandler.disable()
        if _crash_fh:
            try:                                   # let go of the copy held as stderr, or Windows won't delete it
                nul = os.open(os.devnull, os.O_WRONLY)
                os.dup2(nul, 2)
                if sys.platform == "win32":
                    import ctypes
                    import msvcrt
                    ctypes.windll.kernel32.SetStdHandle(-12, msvcrt.get_osfhandle(nul))
            except Exception:  # noqa: BLE001
                pass
            _crash_fh.close()
            os.remove(_crash_path)
    except Exception:  # noqa: BLE001
        pass


def info(msg: str):
    _log.info(msg)


def warn(msg: str):
    _log.warning("WARNING " + msg)
