"""Full-window video player built on mpv (true direct play of every format, MKV included).

Video is drawn by mpv into an OpenGL widget, so the controls can float on top of it.
mpv keeps minutes of video cached on disk ahead of where you're watching, and reconnects
on its own if the connection drops, so a flaky hotspot doesn't stop playback.
"""
from __future__ import annotations

import ctypes
import locale
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QAction, QActionGroup, QColor, QCursor, QFont, QIcon, QLinearGradient, QOpenGLContext, QPainter,
                           QPen, QRegion)
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import (QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QMenu, QSlider, QToolButton, QVBoxLayout, QWidget, QPushButton)

from . import audiodev, log, prefetch, theme, vstore
from .config import cache_dir
from .plex import Item
from .util import run_bg, time_str
from .widgets import Spinner, label

import mpv  # noqa: E402  (needs libmpv on PATH; main.py takes care of that)

END_EOF = 0
END_ERROR = 4


# ---------------------------------------------------------------------------
# mpv drawing into an OpenGL widget
# ---------------------------------------------------------------------------

def _apply_mpv_options(m):
    opts = {
        "hwdec": "auto-safe",
        "cache": "yes",
        # Look-ahead kept in memory, like plain mpv. Writing it to a file on disk (builds up to 66)
        # stalled playback now and then: sound gaps and dropped frames on the desktop.
        "cache-on-disk": "no",
        "demuxer-max-back-bytes": "150MiB",
        "cache-pause-initial": "no",
        "cache-pause-wait": "2",
        "network-timeout": "20",
        "stream-lavf-o": "reconnect=1,reconnect_streamed=1,reconnect_on_network_error=1,reconnect_delay_max=30",
        "user-agent": "Ice",
        "sub-auto": "fuzzy",
        "audio-file-auto": "no",
        # English audio first, whatever the file marks as default (falls back to the default if none).
        "alang": "en,eng,english",
        "video-sync": "audio",
        # Resume at the nearest keyframe instead of decoding forward to the exact second: starts
        # much faster on big files. Seeks you make yourself are still exact (see seek()).
        "hr-seek": "no",
    }
    for k, v in opts.items():
        try:
            m[k] = v
        except Exception as e:  # noqa: BLE001  (older mpv may lack an option; skip it)
            print(f"mpv option {k} not set: {e}")


def ram_cap(held: int = 0) -> int:
    """Most memory the look-ahead may use: a quarter of the free RAM, 2 GiB at most.
    held: bytes the player already holds and is about to let go (counts as free)."""
    cap = 2 * 1024 ** 3
    try:
        if sys.platform == "win32":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            ("total", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong),
                            ("tpage", ctypes.c_ulonglong), ("apage", ctypes.c_ulonglong),
                            ("tvirt", ctypes.c_ulonglong), ("avirt", ctypes.c_ulonglong),
                            ("ext", ctypes.c_ulonglong)]
            ms = MS()
            ms.len = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                cap = min(cap, (ms.avail + held) // 4)
        else:
            cap = min(cap, (os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") + held) // 4)
    except Exception:
        pass
    return max(cap, 150_000_000)


def clear_old_stream_cache():
    """Builds up to 66 kept the look-ahead in %LOCALAPPDATA%\\Ice\\stream; remove what is left."""
    shutil.rmtree(str(cache_dir() / "stream"), ignore_errors=True)


def _log_end(event, reason):
    log.info(f"mpv: file ended, reason {reason} ({ {0: 'end', 2: 'stopped', 3: 'quit', 4: 'ERROR', 5: 'replaced'}.get(reason, '?') })"
             + (f", error {getattr(event.data, 'error', '')}" if reason == 4 else ""))


# mpv's built-in scripts (console, stats, menus…). Ice draws its own controls and uses none of them, but they still
# ran, and every jump made them raise small internal errors (see log._native_crashes for the crash that led to).
NO_SCRIPTS = dict(load_scripts="no", load_stats_overlay="no", load_console="no", load_auto_profiles="no",
                  load_select="no", load_positioning="no", load_commands="no", load_context_menu="no")


def native_video_wanted(settings) -> bool:
    """mpv's own Direct3D window (like Plex and plain mpv) unless Settings says the older in-window drawing."""
    if os.environ.get("ICE_NATIVE") in ("0", "1"):
        return os.environ["ICE_NATIVE"] == "1"
    return sys.platform == "win32" and (settings["videoOutput"] or "direct3d") != "opengl"


class NativeVideo(QWidget):
    """A plain window that mpv draws into itself, with its own Direct3D output and frame timing, exactly like
    plain mpv. Nothing in Ice ever waits on it or makes it wait: Dec 6 test, same file and PC, plain mpv
    dropped 0 frames where the old in-window drawing dropped 15 in 3 minutes (each time the window's drawing
    call stalled 200-300 ms, the sound underran too)."""
    mpv_event = Signal(int, int)        # event id, end-file reason
    mouse = Signal(str)                 # move / click / dbl / up / down, on the picture

    def __init__(self, parent=None):
        super().__init__(parent)
        locale.setlocale(locale.LC_NUMERIC, "C")
        self.setAttribute(Qt.WA_NativeWindow)
        self.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WA_PaintOnScreen)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setMouseTracking(True)
        vo = os.environ.get("ICE_VO") or ("gpu-next,gpu,direct3d" if sys.platform == "win32" else "gpu-next,gpu,x11")
        self.mpv = mpv.MPV(wid=str(int(self.winId())), vo=vo, keep_open="yes", idle="yes",
                           force_window="yes", osc="no", osd_level="0", input_default_bindings="no",
                           input_vo_keyboard="no", input_cursor="yes", cursor_autohide="no", ytdl="no",
                           terminal="no", audio_client_name="Ice",
                           log_handler=MpvWidget._mpv_log, loglevel="warn", **NO_SCRIPTS)
        try:
            log.info(f"player engine: {self.mpv.mpv_version} · drawing: mpv's own window ({vo})")
        except Exception:  # noqa: BLE001
            pass
        _apply_mpv_options(self.mpv)
        self.renderer = "mpv's own window"
        # Kept so the rest of the player (and the smoothness test) can treat both kinds of video the same.
        self.report_swap = False
        self.block_target = False
        self.swaps = 0
        self.render_ms_max = 0.0
        # While nothing is shown over the picture, the controls layer is off the screen, so the mouse is over
        # mpv's own window: it passes moves, clicks and the wheel on as messages.
        for key, what in (("MOUSE_MOVE", "move"), ("MBTN_LEFT", "click"), ("MBTN_LEFT_DBL", "dbl"),
                          ("WHEEL_UP", "up"), ("WHEEL_DOWN", "down")):
            try:
                self.mpv.keybind(key, f"script-message ice-mouse {what}")
            except Exception as e:  # noqa: BLE001
                print("mpv keybind:", e)
        self.mpv.register_message_handler("ice-mouse", self._mouse_msg)
        self.mpv.register_event_callback(self._on_event)

    def _mouse_msg(self, what=None, *_):
        if isinstance(what, bytes):
            what = what.decode("utf-8", "replace")
        self.mouse.emit(what or "")

    def paintEngine(self):
        return None   # mpv paints this window, not Qt

    def _on_event(self, event):
        eid = event.event_id.value
        if eid == mpv.MpvEventID.END_FILE:
            reason = int(event.data.reason)
            _log_end(event, reason)
            self.mpv_event.emit(eid, reason)
        elif eid in (mpv.MpvEventID.FILE_LOADED, mpv.MpvEventID.PLAYBACK_RESTART):
            self.mpv_event.emit(eid, -1)

    def shutdown(self):
        self.mpv.terminate()


class Overlay(QWidget):
    """The see-through layer holding the player's controls, floating exactly over the video (a separate
    window, because nothing can paint on top of mpv's Direct3D window). It never takes the keyboard (keys
    keep going to the player) and catches every mouse event on the picture: its background is almost, not
    fully, transparent."""

    def __init__(self, owner: QWidget):
        super().__init__(owner, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
                         | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setMouseTracking(True)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.fillRect(self.rect(), QColor(0, 0, 0, 1))


class MpvWidget(QOpenGLWidget):
    frame_ready = Signal()
    mpv_event = Signal(int, int)        # event id, end-file reason

    def __init__(self, parent=None):
        super().__init__(parent)
        locale.setlocale(locale.LC_NUMERIC, "C")
        self.mpv = mpv.MPV(vo="libmpv", keep_open="yes", idle="yes", osc="no", osd_level="0",
                           input_default_bindings="no", input_vo_keyboard="no", ytdl="no",
                           terminal="no", audio_client_name="Ice",
                           log_handler=self._mpv_log, loglevel="warn", **NO_SCRIPTS)
        try:
            log.info(f"player engine: {self.mpv.mpv_version} · drawing: inside Ice (OpenGL)")
        except Exception:  # noqa: BLE001
            pass
        _apply_mpv_options(self.mpv)
        self.ctx = None
        self._proc = mpv.MpvGlGetProcAddressFn(self._get_proc)
        self.frame_ready.connect(self.update, Qt.QueuedConnection)
        self.mpv.register_event_callback(self._on_event)
        self.setMouseTracking(True)

    underruns = 0   # "Audio device underrun" warnings from mpv (counted for the test log)

    @staticmethod
    def _mpv_log(level, component, message):
        msg = str(message).strip()
        if "underrun" in msg.lower():
            MpvWidget.underruns += 1
        log.info(f"mpv [{level}] {component}: {msg}")

    @staticmethod
    def _get_proc(_ctx, name):
        glctx = QOpenGLContext.currentContext()
        if glctx is None:
            return 0
        addr = glctx.getProcAddress(name)
        return int(addr) if addr else 0

    def _on_event(self, event):
        eid = event.event_id.value
        if eid == mpv.MpvEventID.END_FILE:
            reason = int(event.data.reason)
            _log_end(event, reason)
            self.mpv_event.emit(eid, reason)
        elif eid in (mpv.MpvEventID.FILE_LOADED, mpv.MpvEventID.PLAYBACK_RESTART):
            self.mpv_event.emit(eid, -1)

    def initializeGL(self):
        # Software OpenGL (no proper GPU driver, remote desktop, VMs) draws black with mpv's default
        # high-precision buffers; plain 8-bit buffers work everywhere.
        try:
            renderer = (QOpenGLContext.currentContext().functions().glGetString(0x1F01) or "").lower()
        except Exception:
            renderer = ""
        self.renderer = renderer
        if any(k in renderer for k in ("llvmpipe", "softpipe", "swrast", "basic render", "gdi generic")):
            try:
                self.mpv["fbo-format"] = "rgba8"
            except Exception:
                pass
        self.ctx = mpv.MpvRenderContext(self.mpv, "opengl", opengl_init_params={"get_proc_address": self._proc})
        self.ctx.update_cb = self.frame_ready.emit
        # TEST: tell mpv each time a drawn frame actually reached the screen, so its frame timing is measured
        # instead of guessed (Settings → Player → "Report shown frames").
        self.report_swap = False
        self.block_target = True
        self.swaps = 0
        self.render_ms_max = 0.0   # slowest render call since the last status line
        self.frameSwapped.connect(self._swapped)

    def _swapped(self):
        if self.report_swap and self.ctx is not None:
            try:
                self.ctx.report_swap()
                self.swaps += 1
            except Exception as e:  # noqa: BLE001
                log.warn(f"report_swap unavailable ({e}); turning it off")
                self.report_swap = False

    def paintGL(self):
        if not self.ctx:
            return
        r = self.devicePixelRatioF()
        t0 = time.perf_counter()
        # block_for_target_time: whether mpv waits here (on the thread that runs the whole window) until the
        # frame is due. mpv's default and build 52 = wait; the test switch turns it off.
        self.ctx.render(flip_y=True, block_for_target_time=self.block_target,
                        opengl_fbo={"w": int(self.width() * r), "h": int(self.height() * r),
                                    "fbo": self.defaultFramebufferObject()})
        ms = (time.perf_counter() - t0) * 1000
        if ms > self.render_ms_max:
            self.render_ms_max = ms

    def shutdown(self):
        try:
            self.makeCurrent()
            if self.ctx:
                self.ctx.free()
                self.ctx = None
            self.doneCurrent()
        finally:
            self.mpv.terminate()


# ---------------------------------------------------------------------------
# Scrub bar along the top edge of the control bar: played (orange), loaded (light), rest (dim)
# ---------------------------------------------------------------------------

class ScrubBar(QWidget):
    seek_requested = Signal(float)
    dragging_changed = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(22)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.current = 0.0
        self.buffered = 0.0
        self.duration = 0.0
        self.markers: list[dict] = []
        self.drag: Optional[float] = None
        self.hover: Optional[float] = None
        self.tip = QLabel(parent)
        self.tip.setStyleSheet("background: rgba(20,20,26,0.95); border-radius: 6px; padding: 4px 9px;"
                               "font-weight: 600;")
        self.tip.hide()

    def set_state(self, current, buffered, duration):
        self.current, self.buffered, self.duration = current, buffered, duration
        self.update()

    def _time_at(self, x):
        return max(0.0, min(x / max(self.width(), 1), 1.0)) * self.duration

    def _x_for(self, t):
        if self.duration <= 0:
            return 0
        return self.width() * max(0.0, min(t / self.duration, 1.0))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.duration > 0:
            self.drag = self._time_at(e.position().x())
            self.dragging_changed.emit(True)
            self.update()

    def mouseMoveEvent(self, e):
        t = self._time_at(e.position().x())
        if self.drag is not None:
            self.drag = t
        self.hover = t
        self._show_tip(e.position().x(), t)
        self.update()

    def mouseReleaseEvent(self, e):
        if self.drag is not None:
            t = self.drag
            self.drag = None
            self.dragging_changed.emit(False)
            self.seek_requested.emit(t)
            self.update()

    def leaveEvent(self, e):
        self.hover = None
        self.tip.hide()
        self.update()

    def _show_tip(self, x, t):
        if self.duration <= 0:
            return
        self.tip.setText(time_str(t))
        self.tip.adjustSize()
        gp = self.mapTo(self.tip.parentWidget(), QPointF(x, 0).toPoint())
        px = max(4, min(int(gp.x() - self.tip.width() / 2), self.tip.parentWidget().width() - self.tip.width() - 4))
        self.tip.move(px, gp.y() - self.tip.height() - 4)
        self.tip.show()
        self.tip.raise_()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        active = self.drag is not None or self.hover is not None
        th = 7 if active else 4
        y = self.height() / 2 - th / 2
        w = self.width()
        shown = self.drag if self.drag is not None else self.current
        px = self._x_for(shown)
        bx = max(self._x_for(self.current + self.buffered), px)
        p.setPen(Qt.NoPen)
        p.fillRect(QRectF(0, y, w, th), QColor(255, 255, 255, 55))
        p.fillRect(QRectF(0, y, bx, th), QColor(255, 255, 255, 120))
        p.fillRect(QRectF(0, y, px, th), QColor(theme.ORANGE))
        # little ticks where the intro / credits are
        for m in self.markers:
            p.fillRect(QRectF(self._x_for(m["start"]) - 1, y, 2, th), QColor(255, 255, 255, 170))
        if active:
            p.setBrush(QColor(theme.ORANGE))
            p.drawEllipse(QPointF(px, self.height() / 2), 8, 8)


def tool(icon_name: str, size: int = 26, tip: str = "", pad: int = 8) -> QToolButton:
    b = QToolButton()
    b.setIcon(theme.icon(icon_name, "white", size))
    b.setIconSize(QSize(size, size))
    b.setCursor(Qt.PointingHandCursor)
    b.setFocusPolicy(Qt.NoFocus)
    b.setStyleSheet(f"QToolButton {{ border-radius: {(size + 2 * pad) // 2}px; padding: {pad}px; }}"
                    "QToolButton:hover { background: rgba(255,255,255,0.12); }"
                    "QToolButton:disabled { background: transparent; }")
    if tip:
        b.setToolTip(tip)
    return b


def divider() -> QWidget:
    d = QWidget()
    d.setFixedSize(2, 34)
    d.setStyleSheet("background: rgba(255,255,255,0.22); border-radius: 1px;")
    return d


class Pill(QLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: rgba(10,10,14,0.85); border-radius: 14px; padding: 7px 16px;"
                           "font-weight: 600; font-size: 10.5pt;")
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.hide()


class VolumeBar(QWidget):
    """The small upright bar at the right edge for volume keys and the wheel, so the big bar can stay away."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFixedSize(48, 220)
        self.level, self.muted = 100, False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.hide)
        self.hide()

    def flash(self, level: int, muted: bool):
        self.level, self.muted = level, muted
        self.show()
        self.raise_()
        self.update()
        self.timer.start(1200)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(10, 10, 14, 217))
        p.drawRoundedRect(self.rect(), 16, 16)
        p.setPen(QColor("white"))
        p.setFont(theme.font(10, QFont.DemiBold))
        p.drawText(QRect(0, 8, self.width(), 22), Qt.AlignCenter, str(self.level))
        x, top, h = self.width() // 2 - 4, 38, self.height() - 38 - 42
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 64))
        p.drawRoundedRect(QRect(x, top, 8, h), 4, 4)
        fill = round(h * self.level / 100)
        if fill > 0:
            p.setBrush(QColor(255, 255, 255, 110) if self.muted else QColor(theme.ORANGE))
            p.drawRoundedRect(QRect(x, top + h - fill, 8, fill), 4, 4)
        off = self.muted or self.level == 0
        theme.icon("mute" if off else "volume", "white", 20).paint(p, QRect(self.width() // 2 - 10, self.height() - 32, 20, 20))
        p.end()


def overlay_btn_style() -> str:
    return ("QPushButton { background: rgba(20,20,26,0.85); border: 1.5px solid rgba(255,255,255,0.8);"
            " border-radius: 8px; padding: 10px 22px; font-size: 11.5pt; font-weight: 700; color: white; }"
            f"QPushButton:hover {{ background: {theme.accent_rgba(0.95)}; border-color: {theme.ORANGE};"
            f" color: {theme.on_accent_text()}; }}")


def volume_style() -> str:
    return ("QSlider::groove:horizontal { height: 4px; background: rgba(255,255,255,0.25); border-radius: 2px; }"
            f"QSlider::sub-page:horizontal {{ background: {theme.ORANGE}; border-radius: 2px; }}"
            "QSlider::handle:horizontal { background: white; width: 12px; height: 12px; margin: -4px 0;"
            " border-radius: 6px; }")


# ---------------------------------------------------------------------------
# Up Next card
# ---------------------------------------------------------------------------

class UpNextCard(QFrame):
    play_now = Signal()
    cancel = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("UpNext")
        self.setStyleSheet("QFrame#UpNext { background: rgba(18,18,22,0.94); border: 1px solid rgba(255,255,255,0.15);"
                           " border-radius: 12px; }")
        self.setFixedWidth(340)
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 14, 18, 16)
        v.setSpacing(4)
        self.head = label("UP NEXT", "Accent")
        self.head.setFont(theme.font(9.5, QFont.Bold))
        v.addWidget(self.head)
        self.title = label("", bold=True)
        self.title.setFont(theme.font(12.5, QFont.Bold))
        v.addWidget(self.title)
        self.sub = label("", "Muted")
        v.addWidget(self.sub)
        v.addSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.play_btn = QPushButton("Play now")
        self.play_btn.setObjectName("Primary")
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setFocusPolicy(Qt.NoFocus)
        self.play_btn.clicked.connect(self.play_now.emit)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.setFocusPolicy(Qt.NoFocus)
        self.cancel_btn.clicked.connect(self.cancel.emit)
        row.addWidget(self.play_btn, 1)
        row.addWidget(self.cancel_btn)
        v.addLayout(row)
        self.hide()

    def show_for(self, nxt: Item, seconds_left: int):
        self.title.setText(nxt.title or "Next episode")
        self.sub.setText(nxt.episode_code)
        self.set_countdown(seconds_left)
        self.adjustSize()
        self.show()
        self.raise_()

    def set_countdown(self, secs: int):
        self.head.setText(f"UP NEXT · PLAYING IN {max(secs, 0)}")


# ---------------------------------------------------------------------------
# Small popup with − / + for audio delay and subtitle timing
# ---------------------------------------------------------------------------

SUB_LANGS = [("English", "en"), ("Spanish", "es"), ("French", "fr"), ("German", "de"), ("Italian", "it"),
             ("Portuguese", "pt"), ("Dutch", "nl"), ("Swedish", "sv"), ("Norwegian", "no"), ("Danish", "da"),
             ("Finnish", "fi"), ("Polish", "pl"), ("Russian", "ru"), ("Ukrainian", "uk"), ("Czech", "cs"),
             ("Hungarian", "hu"), ("Romanian", "ro"), ("Greek", "el"), ("Turkish", "tr"), ("Arabic", "ar"),
             ("Hebrew", "he"), ("Hindi", "hi"), ("Japanese", "ja"), ("Korean", "ko"), ("Chinese", "zh"),
             ("Vietnamese", "vi"), ("Thai", "th"), ("Indonesian", "id")]


class SubtitleSearchPopup(QFrame):
    """Find subtitles online through the Plex server (it searches OpenSubtitles, like Plex's own apps)."""

    def __init__(self, parent, client, item_key: str, language: str, on_pick, on_language):
        super().__init__(parent, Qt.Popup)
        self.setObjectName("SubSearch")
        self.setStyleSheet("QFrame#SubSearch { background: #1d1d23; border: 1px solid #2a2a32; border-radius: 12px; }"
                           "QListWidget { background: #15151a; border: 1px solid #2a2a32; border-radius: 8px; }"
                           "QListWidget::item { padding: 7px 6px; }"
                           f"QListWidget::item:selected {{ background: {theme.ORANGE}; color: black; }}")
        self.client, self.key, self.on_pick, self.on_language = client, item_key, on_pick, on_language
        self.alive = True
        self.destroyed.connect(lambda *_: setattr(self, "alive", False))
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 14, 18, 16)
        v.setSpacing(8)
        v.addWidget(label("Search for subtitles", "H3"))
        n = label("Your Plex server looks them up online (OpenSubtitles) and saves the one you pick with the video.",
                  "Muted", wrap=True)
        n.setMaximumWidth(420)
        v.addWidget(n)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.lang = QComboBox()
        self.lang.setFocusPolicy(Qt.StrongFocus)
        for name, code in SUB_LANGS:
            self.lang.addItem(name, code)
        i = self.lang.findData(language)
        self.lang.setCurrentIndex(i if i >= 0 else 0)
        self.lang.currentIndexChanged.connect(lambda *_: self.search())
        row.addWidget(self.lang, 1)
        self.hi = QComboBox()
        for text, val in (("Regular", 0), ("Hearing impaired (SDH)", 1)):
            self.hi.addItem(text, val)
        self.hi.currentIndexChanged.connect(lambda *_: self.search())
        row.addWidget(self.hi, 1)
        v.addLayout(row)
        self.list = QListWidget()
        self.list.setMinimumSize(420, 260)
        self.list.setCursor(Qt.PointingHandCursor)
        self.list.itemActivated.connect(self._picked)
        self.list.itemClicked.connect(lambda it: self.get_btn.setEnabled(it.data(Qt.UserRole) is not None))
        v.addWidget(self.list)
        self.status = label("", "Muted", wrap=True)
        v.addWidget(self.status)
        self.get_btn = QPushButton("Download and use")
        self.get_btn.setObjectName("Primary")
        self.get_btn.setCursor(Qt.PointingHandCursor)
        self.get_btn.setEnabled(False)
        self.get_btn.clicked.connect(lambda: self.list.currentItem() and self._picked(self.list.currentItem()))
        v.addWidget(self.get_btn)
        self.search()

    def search(self):
        code = self.lang.currentData()
        hi = self.hi.currentData()
        self.on_language(code)
        self.list.clear()
        self.get_btn.setEnabled(False)
        self.status.setText("Searching…")
        token = object()
        self._token = token

        def done(results):
            if not self.alive or self._token is not token:
                return
            self.list.clear()
            if not results:
                self.status.setText("Nothing found in that language.")
                return
            self.status.setText(f"{len(results)} found · double-click one to use it.")
            for r in results:
                bits = [b for b in (r["provider"], r["format"], "SDH" if r["hi"] else "", "Forced" if r["forced"] else "") if b]
                if r["score"] is not None:
                    bits.append(f"match {r['score']}")
                text = ("★ " if r["perfect"] else "") + r["title"] + ("\n" + "  ·  ".join(bits) if bits else "")
                it = QListWidgetItem(text)
                it.setData(Qt.UserRole, r)
                self.list.addItem(it)
            self.list.setCurrentRow(0)
            self.get_btn.setEnabled(True)

        def failed(e):
            if self.alive and self._token is token:
                self.status.setText(f"Couldn't search: {e}")

        run_bg(lambda: self.client.search_subtitles(self.key, code, hi), done, failed)

    def _picked(self, it):
        r = it.data(Qt.UserRole) if it else None
        if r:
            self.on_pick(r)
            self.close()


class AdjustPopup(QFrame):
    def __init__(self, parent, title: str, note: str, value_ms: int, minus_text: str, plus_text: str,
                 describe, on_change, step: int = 50):
        super().__init__(parent, Qt.Popup)
        self.setObjectName("Adjust")
        self.setStyleSheet("QFrame#Adjust { background: #1d1d23; border: 1px solid #2a2a32; border-radius: 12px; }")
        self.value, self.step, self.describe, self.on_change = value_ms, step, describe, on_change
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 14, 18, 16)
        v.setSpacing(6)
        t = label(title, "H3")
        v.addWidget(t)
        n = label(note, "Muted", wrap=True)
        n.setMaximumWidth(300)
        v.addWidget(n)
        self.val = label("")
        self.val.setFont(theme.font(16, QFont.Bold))
        self.val.setAlignment(Qt.AlignCenter)
        v.addSpacing(4)
        v.addWidget(self.val)
        self.desc = label("", "Muted")
        self.desc.setAlignment(Qt.AlignCenter)
        v.addWidget(self.desc)
        row = QHBoxLayout()
        row.setSpacing(8)
        for text, delta in ((minus_text, -1), (plus_text, 1)):
            b = QPushButton(text)
            b.setCursor(Qt.PointingHandCursor)
            b.setAutoRepeat(True)
            b.setAutoRepeatDelay(400)
            b.setAutoRepeatInterval(120)
            b.clicked.connect(lambda _=False, d=delta: self._bump(d))
            row.addWidget(b)
        v.addLayout(row)
        reset = QPushButton("Reset to 0")
        reset.setCursor(Qt.PointingHandCursor)
        reset.clicked.connect(lambda: self._set(0))
        v.addWidget(reset)
        self._render()

    def _bump(self, d):
        self._set(self.value + d * self.step)

    def _set(self, v):
        self.value = max(-5000, min(5000, int(v)))
        self.on_change(self.value)
        self._render()

    def _render(self):
        self.val.setText(f"{self.value:+d} ms" if self.value else "0 ms")
        self.desc.setText(self.describe(self.value))


# ---------------------------------------------------------------------------
# Player page
# ---------------------------------------------------------------------------

BAR_H = 112
MINI_H = 100            # height of the mini player along the bottom of the app
UP_NEXT_SECS = 10


_DEVICE_POOL = ThreadPoolExecutor(1)   # one thread for sound-device lookups (keeps its COM setup)

# --- TEST: Python memory cleanup (garbage collection) pauses everything, the video drawing included ---------------
import gc as _gc
import sys as _sys
import threading as _threading
import traceback as _traceback

GC_STATS = {"t0": 0.0, "max": 0.0, "n": 0, "full": 0}


def _gc_timer(phase, info):
    if phase == "start":
        GC_STATS["t0"] = time.perf_counter()
        return
    ms = (time.perf_counter() - GC_STATS["t0"]) * 1000
    GC_STATS["n"] += 1
    GC_STATS["max"] = max(GC_STATS["max"], ms)
    if info.get("generation") == 2:
        GC_STATS["full"] += 1
    if ms >= 50:
        log.warn(f"memory cleanup (generation {info.get('generation')}) paused everything for {ms:.0f} ms")


_gc.callbacks.append(_gc_timer)


def set_gc_tuned(on: bool):
    """On: clean up once now, then set everything that exists aside (gc.freeze) so later cleanups only look at new
    objects and stay short; fewer small cleanups too. Off: Python's normal behaviour (build 52)."""
    if on:
        _gc.collect()
        _gc.freeze()
        _gc.set_threshold(10000, 50, 100)
    else:
        _gc.unfreeze()
        _gc.set_threshold(700, 10, 10)


class _StallSampler:
    """Looks at the window's thread from the side: if it hasn't come back for 120 ms, logs what it's doing."""

    def __init__(self):
        self.main_id = _threading.main_thread().ident
        self.beat = time.perf_counter()
        self.active = False
        self._reported = False
        _threading.Thread(target=self._run, daemon=True, name="stall-sampler").start()

    def _run(self):
        while True:
            time.sleep(0.02)
            if not self.active:
                continue
            busy = time.perf_counter() - self.beat
            if busy < 0.12:
                self._reported = False
                continue
            if self._reported:
                continue
            self._reported = True
            fr = _sys._current_frames().get(self.main_id)
            where = " > ".join(f"{f.name}:{f.lineno}" for f in _traceback.extract_stack(fr)[-6:]) if fr else "?"
            log.warn(f"window busy {busy * 1000:.0f} ms+ in {where}")


_SAMPLER = None

SWITCH_KEYS = ("videoSync", "reportSwap", "blockForTarget", "btBuffer", "gcTuned", "asyncProps")
_B52 = {"videoSync": "audio", "reportSwap": False, "blockForTarget": True, "btBuffer": False, "gcTuned": False,
        "asyncProps": False}
# The automatic test: each step adds one change to the one before it (except the first two), so the log shows
# what each change did. Simpler steps win ties.
# Build 57 test: never waiting on status removed every freeze and sound gap, but turning off "wait for each frame's
# time" doubled the dropped frames (they came with no freeze at all). So New keeps the frame-time wait on.
_NEW = dict(_B52, asyncProps=True, blockForTarget=True, btBuffer=True)
# Old and new take turns (twice each) so a calm or busy stretch of the movie can't decide it. Screen-timed video and
# frame reports are left out: they never helped, and switching frame reports off mid-video made mpv drop most frames.
TEST_STEPS = [
    ("Build 52", dict(_B52)),
    ("New", dict(_NEW)),
    ("Build 52", dict(_B52)),
    ("New", dict(_NEW)),
]
TEST_SETTLE = 6      # seconds of playing before each step is measured (settings settle in)
TEST_MEASURE = 90    # seconds measured per step


class PlayerPage(QWidget):
    device_found = Signal(str, float)   # sound device name, ms the lookup took (comes from a worker thread)
    closed = Signal()
    stopped_at = Signal(str, float)   # item key, how far in (0-1): Continue Watching bars move right away
    toggle_fullscreen = Signal()
    mode_changed = Signal(str)      # "full" or "mini"
    mirror_msg = Signal(str)        # second headphones status (from the copy thread)

    HIDE_AFTER_MS = 3000

    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setObjectName("Player")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("QWidget#Player { background: black; }")

        self.native = native_video_wanted(ctx.settings)
        if self.native:
            self.video = NativeVideo(self)
            self.ui = Overlay(self)          # the controls float over the video in here
            self.video.mouse.connect(self._video_mouse, Qt.QueuedConnection)
            self._vt = self.ui               # where mouse events on the picture arrive
        else:
            self.video = MpvWidget(self)
            self.ui = self
            self._vt = self.video
        self.video.mpv_event.connect(self._mpv_event)
        m = self.video.mpv
        vol = ctx.settings["volume"]
        m.volume = int(vol) if vol is not None else 100   # 0 is a real choice, not "unset"
        m.mute = bool(ctx.settings["muted"])

        # --- close button (top left) ----------------------------------------
        self.close_btn = tool("down", 26, "Minimize player (Esc)", 9)
        self.close_btn.setParent(self)
        self.close_btn.setStyleSheet("QToolButton { background: rgba(18,18,22,0.75); border-radius: 22px; padding: 9px; }"
                                     "QToolButton:hover { background: rgba(60,60,70,0.95); }")
        self.close_btn.clicked.connect(self.minimize)

        # --- bottom bar ------------------------------------------------------
        self.bar = QFrame(self)
        self.bar.setObjectName("Bar")
        self.bar.setStyleSheet("QFrame#Bar { background: rgba(16,16,20,0.90); }")

        self.info = QWidget(self.bar)
        iv = QVBoxLayout(self.info)
        iv.setContentsMargins(0, 0, 0, 0)
        iv.setSpacing(1)
        self.title = label("")
        self.title.setFont(theme.font(13, QFont.Bold))
        self.subtitle = label("", "Muted")
        self.time_lbl = label("", "Muted")
        self.time_lbl.setFont(theme.font(10, QFont.DemiBold))
        for w in (self.title, self.subtitle, self.time_lbl):
            iv.addWidget(w)

        self.center = QWidget(self.bar)
        ch = QHBoxLayout(self.center)
        ch.setContentsMargins(0, 0, 0, 0)
        ch.setSpacing(0)
        self.prev_btn = tool("prev", 26, "Restart / previous episode (Shift+P)")
        self.back_btn = tool("back10", 34, "Back 10 seconds (←)")
        self.play_btn = tool("pause", 30, "Play / pause (Space)", 11)
        self.play_btn.setStyleSheet("QToolButton { background: rgba(255,255,255,0.14); border-radius: 26px; padding: 11px; }"
                                    "QToolButton:hover { background: rgba(255,255,255,0.24); }")
        self.fwd_btn = tool("fwd10", 34, "Forward 10 seconds (→)")
        self.next_btn = tool("next", 26, "Next episode (Shift+N)")
        # Previous / next sit apart from the main controls, behind a divider, so they're hard to hit by accident.
        ch.addWidget(self.prev_btn)
        ch.addSpacing(26)
        self.div_l = divider()
        ch.addWidget(self.div_l)
        ch.addSpacing(30)
        ch.addWidget(self.back_btn)
        ch.addSpacing(18)
        ch.addWidget(self.play_btn)
        ch.addSpacing(18)
        ch.addWidget(self.fwd_btn)
        ch.addSpacing(30)
        self.div_r = divider()
        ch.addWidget(self.div_r)
        ch.addSpacing(26)
        ch.addWidget(self.next_btn)
        # Mini player only: stop
        self.stop_wrap = QWidget()
        sw = QHBoxLayout(self.stop_wrap)
        sw.setContentsMargins(18, 0, 0, 0)
        self.stop_btn = tool("stop", 24, "Stop")
        self.stop_btn.clicked.connect(self.stop)
        sw.addWidget(self.stop_btn)
        ch.addWidget(self.stop_wrap)
        self.stop_wrap.hide()
        # Keep the play button dead center even on movies, where there's no Next button.
        for w in (self.next_btn, self.div_r):
            sp = w.sizePolicy()
            sp.setRetainSizeWhenHidden(True)
            w.setSizePolicy(sp)
        self.prev_btn.clicked.connect(self.previous)
        self.back_btn.clicked.connect(lambda: self.skip(-10))
        self.play_btn.clicked.connect(self.toggle_pause)
        self.fwd_btn.clicked.connect(lambda: self.skip(10))
        self.next_btn.clicked.connect(self.next_episode)

        # Close (X): sits on its own between Next and the right-hand buttons so it isn't hit by accident.
        self.x_btn = tool("close", 22, "Close the video")
        self.x_btn.setParent(self.bar)
        self.x_btn.clicked.connect(self.stop)

        self.right = QWidget(self.bar)
        rh = QHBoxLayout(self.right)
        rh.setContentsMargins(0, 0, 0, 0)
        rh.setSpacing(6)
        self.test_btn = QToolButton()
        self.test_btn.setText("Test")
        self.test_btn.setCursor(Qt.PointingHandCursor)
        self.test_btn.setFocusPolicy(Qt.NoFocus)
        self.test_btn.setToolTip("Smoothness test (T): Build 52 vs new, taking turns, about 6½ minutes and keeps the best")
        self.test_btn.setStyleSheet("QToolButton { color: white; font-weight: 600; border: 1px solid rgba(255,255,255,0.5);"
                                    " border-radius: 12px; padding: 4px 12px; }"
                                    "QToolButton:hover { background: rgba(255,255,255,0.14); }")
        self.test_btn.clicked.connect(self.start_smooth_test)
        self.tracks_btn = tool("tracks", 24, "Audio language & subtitles")
        self.tracks_btn.clicked.connect(self._show_tracks)
        self.delay_btn = tool("audiodelay", 24, "Audio delay (for Bluetooth lag)")
        self.delay_btn.clicked.connect(self._show_audio_delay)
        self.mute_btn = tool("volume", 22, "Mute (M)")
        self.mute_btn.clicked.connect(self.toggle_mute)
        self.vol = QSlider(Qt.Horizontal)
        self.vol.setRange(0, 100)
        self.vol.setValue(int(m.volume))
        self.vol.setFixedWidth(90)
        self.vol.setFocusPolicy(Qt.NoFocus)
        self.vol.setStyleSheet(volume_style())
        self.vol.valueChanged.connect(self._volume_changed)
        self.fs_btn = tool("fullscreen", 22, "Full screen (F)")
        self.fs_btn.clicked.connect(self.toggle_fullscreen.emit)
        self.expand_btn = tool("up", 26, "Open player")
        self.expand_btn.clicked.connect(self.expand)
        self.expand_btn.hide()
        self.test_btn.hide()      # off the bar; the test runs with the T key (see Settings → Playback (advanced))
        for w in (self.tracks_btn, self.delay_btn, self.mute_btn, self.vol, self.fs_btn, self.expand_btn):
            rh.addWidget(w)

        self.scrub = ScrubBar(self)
        self.scrub.seek_requested.connect(self.seek)
        self.scrub.dragging_changed.connect(self._dragging)

        # --- floating pieces ----------------------------------------------
        self.skip_btn = QPushButton("Skip Intro", self)
        self.skip_btn.setStyleSheet(overlay_btn_style())
        self.skip_btn.setCursor(Qt.PointingHandCursor)
        self.skip_btn.setFocusPolicy(Qt.NoFocus)
        self.skip_btn.clicked.connect(self._skip_marker)
        self.skip_btn.hide()

        # Live TV, while watching behind live (after a pause or going back).
        self.live_btn = QPushButton("Go to live", self)
        self.live_btn.setStyleSheet(overlay_btn_style())
        self.live_btn.setCursor(Qt.PointingHandCursor)
        self.live_btn.setFocusPolicy(Qt.NoFocus)
        self.live_btn.setToolTip("Jump to what's on right now (End)")
        self.live_btn.clicked.connect(self.go_live)
        self.live_btn.hide()

        self.up_next = UpNextCard(self)
        self.up_next.play_now.connect(lambda: self._advance(user=True))
        self.up_next.cancel.connect(self._cancel_up_next)

        self.spinner = Spinner(64, self)
        self.status = Pill(self)
        self.signal_pill = Pill(self)
        self.toast = Pill(self)
        self.toast_timer = QTimer(self)
        self.toast_timer.setSingleShot(True)
        self.toast_timer.timeout.connect(self.toast.hide)

        self.vol_bar = VolumeBar(self)
        self.vol_bar.timer.timeout.connect(self._sync_ui)
        self._quiet_until = 0.0      # a jump with the keys: no spinner before this
        self._mouse_at = None        # where the mouse was when the controls went away

        self.error_box = QWidget(self)
        ev = QVBoxLayout(self.error_box)
        self.error_lbl = label("", wrap=True)
        self.error_lbl.setAlignment(Qt.AlignCenter)
        self.error_lbl.setFont(theme.font(12, QFont.DemiBold))
        ev.addWidget(self.error_lbl)
        erow = QHBoxLayout()
        erow.addStretch()
        self.err_action = QPushButton("")
        self.err_action.setObjectName("Primary")
        self.err_action.clicked.connect(lambda: self._err_cb and self._err_cb())
        self.err_action.hide()
        self.err_replace = QPushButton("Replace this copy…")
        self.err_replace.clicked.connect(self._replace_from_error)
        self.err_replace.hide()
        eb = QPushButton("Close")
        eb.setObjectName("Primary")
        eb.clicked.connect(self.stop)
        self._err_close = eb
        for b_ in (self.err_action, self.err_replace, eb):
            erow.addWidget(b_)
        erow.addStretch()
        ev.addLayout(erow)
        self._err_cb = None
        self._err_item = None
        self.error_box.hide()

        self.controls = [self.close_btn, self.bar, self.scrub]

        # --- timers ---------------------------------------------------------
        self.poll = QTimer(self)
        self.poll.setInterval(250)
        self.poll.timeout.connect(self._tick)
        self.report_timer = QTimer(self)
        self.report_timer.setInterval(10000)
        self.report_timer.timeout.connect(self._report)
        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self._auto_hide)
        self.click_timer = QTimer(self)
        self.click_timer.setSingleShot(True)
        self.click_timer.setInterval(QApplication.doubleClickInterval())
        self.click_timer.timeout.connect(self._single_click)
        self.retry_timer = QTimer(self)
        self.retry_timer.setSingleShot(True)
        self.retry_timer.timeout.connect(self._retry)
        self.device_timer = QTimer(self)
        self.device_timer.setInterval(3000)
        self.device_timer.timeout.connect(self._check_audio_device)
        self.device_found.connect(self._device_found)
        # TEST: window-thread stall watcher. A 50 ms timer; if it fires >30 ms late, the thread that draws the
        # video was busy that long. Counted per 5 s (logged individually only when ≥100 ms).
        self._stalls, self._stall_ms_max = 0, 0.0
        self._stall_last = None
        self.stall_timer = QTimer(self)
        self.stall_timer.setTimerType(Qt.PreciseTimer)
        self.stall_timer.setInterval(50)
        self.stall_timer.timeout.connect(self._stall_check)
        self.stall_timer.start()
        self._dev_busy = False
        self._dev_ms_max = 0.0     # slowest device check since the last status line
        self._dev_ms_n = 0

        # --- state ----------------------------------------------------------
        self.item: Optional[Item] = None
        self.live = False            # a Live TV channel is playing
        self.live_list = []          # the channel list it was picked from (Page Up / Page Down)
        self.next_item: Optional[Item] = None
        self.markers: list[dict] = []
        self.pending_subs: list[dict] = []
        self.zoom_scale = 1.0
        self.preload: Optional[prefetch.Preload] = None
        self._preload_extras: Optional[tuple] = None   # (key, details, episode after it)
        self._preload_pending: Optional[str] = None
        self.file_loaded = False
        self.active = False
        self.cur = 0.0
        self.dur = 0.0
        self.buffered = 0.0
        self.readahead = 600.0
        self.dragging = False
        self.user_paused = False
        self._log_state = None
        self._beat_at = 0.0
        self._last_drops = 0
        self._stall_reset()
        self.controls_shown = True
        self.has_played = False
        self.failures = 0
        self.last_data = time.monotonic()
        self.offline = False
        self.reloading = False
        self.finishing = False
        self.switching = False
        self.up_next_cancelled = False
        self.up_next_deadline: Optional[float] = None
        self._up_next_left = float(UP_NEXT_SECS)
        self.skipped_markers: set = set()
        self.sub_delay_ms = 0
        self.audio_device = None
        self.buffering = False
        self.mode = "full"

        for w in self.findChildren(QWidget):
            w.setMouseTracking(True)
        self._vt.installEventFilter(self)
        self.info.installEventFilter(self)

        # Playback info overlay (press I).
        self.stats = QLabel(self)
        self.stats.setStyleSheet("background: rgba(10,10,14,0.82); color: #e8e8e8; border-radius: 8px;"
                                 "padding: 10px 14px; font-family: Consolas, monospace; font-size: 12px;")
        self.stats.hide()

        # Button hints are drawn inside the player. Windows' own tooltips are separate little windows, and
        # one popping up over the video makes the whole screen flash.
        self.hint = QLabel(self)
        self.hint.setStyleSheet("background: rgba(20,20,26,0.95); color: white; border-radius: 6px;"
                                "padding: 4px 9px; font-weight: 600;")
        self.hint.hide()
        self._hint_for = None
        if self.native:
            # Everything that floats over the picture lives in the controls layer (same coordinates: the layer
            # is always exactly the player's size and place).
            for w in [c for c in self.children() if isinstance(c, QWidget) and c is not self.video and c is not self.ui]:
                shown = not w.isHidden()
                w.setParent(self.ui)
                w.setVisible(shown)
            # Keep the layer glued to the player as the window moves, resizes, minimizes, goes full screen.
            QTimer.singleShot(0, lambda: self.window().installEventFilter(self))
        for w in self._all_children():
            if w is not self.hint and w is not self.video:
                w.installEventFilter(self)

    # ------------------------------------------------------------------ the controls layer (Direct3D video)

    def _all_children(self):
        kids = self.findChildren(QWidget)
        if self.ui is not self:
            kids += self.ui.findChildren(QWidget)
        return kids

    def _set_mpv_cursor(self, visible: bool):
        if self.native:
            try:
                self.video.mpv["cursor-autohide"] = "no" if visible else "always"
            except Exception:  # noqa: BLE001
                pass

    def _overlay_needed(self) -> bool:
        """Is anything showing over the picture? If not, the controls layer comes off the screen and mpv's
        window has the picture all to itself."""
        if self.mode == "mini" or self.controls_shown:
            return True
        floating = [self.skip_btn, self.live_btn, self.up_next, self.spinner, self.status, self.signal_pill, self.toast,
                    self.error_box, self.stats, self.vol_bar]
        if getattr(self, "test_box", None) is not None:
            floating.append(self.test_box)
        return any(not w.isHidden() for w in floating)

    def _sync_ui(self):
        """Direct3D video: put the controls layer exactly over the player, or take it away."""
        if self.ui is self:
            return
        win = self.window()
        if self.isVisible() and win.isVisible() and not win.isMinimized() and self._overlay_needed():
            r = QRect(self.mapToGlobal(QPoint(0, 0)), self.size())
            if self.ui.geometry() != r:
                self.ui.setGeometry(r)
            if not self.ui.isVisible():
                self.ui.show()
                self.ui.raise_()
        elif self.ui.isVisible():
            self.ui.hide()

    def _video_mouse(self, what: str):
        """Mouse on the picture while the controls layer is off the screen (reported by mpv's window)."""
        if not self.active:
            return
        if what in ("click", "dbl"):
            self._take_keyboard()
        if self.mode == "mini":
            if what == "click":
                self.expand()
            elif what in ("up", "down"):
                self.change_volume(5 if what == "up" else -5)
            return
        if what == "move":
            if self._mouse_moved():
                self.show_controls()
        elif what == "click":
            self.show_controls()
            self.click_timer.start()
        elif what == "dbl":
            self.click_timer.stop()
            self.toggle_fullscreen.emit()
        elif what in ("up", "down"):
            self.change_volume(5 if what == "up" else -5)

    def _take_keyboard(self):
        """A click on mpv's window gives it the keyboard; hand it back so the shortcuts keep working."""
        if sys.platform == "win32":
            try:
                ctypes.windll.user32.SetFocus(int(self.window().winId()))
            except Exception:  # noqa: BLE001
                pass
        self.setFocus()

    def moveEvent(self, e):
        super().moveEvent(e)
        self._sync_ui()

    def showEvent(self, e):
        super().showEvent(e)
        self._sync_ui()

    def hideEvent(self, e):
        super().hideEvent(e)
        self._sync_ui()

    # ------------------------------------------------------------------ layout

    def resizeEvent(self, e):
        if self.ui is not self:
            self.ui.resize(self.size())
            self._sync_ui()
        self._layout()

    def _layout(self):
        w, h = self.width(), self.height()
        if self.mode == "mini":
            self._layout_mini(w, h)
            return
        self.video.setGeometry(0, 0, w, h)
        if self.ui is not self:
            self.bar.clearMask()
        self.close_btn.adjustSize()
        self.close_btn.move(18, 18)
        self.bar.setGeometry(0, h - BAR_H, w, BAR_H)
        self.scrub.setGeometry(0, h - BAR_H - self.scrub.height() // 2, w, self.scrub.height())
        # Narrow window: drop the volume slider (mute and ↑/↓ still work) to make room.
        self.vol.setVisible(w >= 1180)
        cs = self.center.sizeHint()
        rs = self.right.sizeHint()
        xs = self.x_btn.sizeHint()
        rx = w - rs.width() - 24
        cy = (BAR_H - cs.height()) // 2 + 6
        cx = (w - cs.width()) // 2
        # The X sits halfway between Next and the right-hand buttons. If the window is too narrow for that,
        # slide the middle buttons left so the X always has clear space on both sides.
        gap = 28
        cx = min(cx, rx - 2 * gap - xs.width() - cs.width())
        show_x = cx >= 150
        if not show_x:
            cx = (w - cs.width()) // 2
        self.x_btn.setVisible(show_x and self.mode == "full")
        self.center.setGeometry(cx, cy, cs.width(), cs.height())
        self.right.setGeometry(rx, (BAR_H - rs.height()) // 2 + 6, rs.width(), rs.height())
        mid = (cx + cs.width() + rx) // 2
        self.x_btn.setGeometry(mid - xs.width() // 2, (BAR_H - xs.height()) // 2 + 6, xs.width(), xs.height())
        left_w = max(100, cx - 24)
        self.info.setGeometry(28, 22, left_w - 28, BAR_H - 30)
        self.spinner.move((w - self.spinner.width()) // 2, (h - self.spinner.height()) // 2)
        self.error_box.setGeometry(w // 2 - 320, h // 2 - 100, 640, 200)
        self._place_floating()

    def _layout_mini(self, w, h):
        self.vol.show()
        top = self.scrub.height() // 2
        bh = h - top
        self.bar.setGeometry(0, top, w, bh)
        self.scrub.setGeometry(0, 0, w, self.scrub.height())
        th = bh - 16
        tw = int(th * 16 / 9)
        self.video.setGeometry(10, top + 8, tw, th)
        if self.ui is not self:
            # The bar is in the layer above the video: leave a hole where the picture is.
            self.bar.setMask(QRegion(self.bar.rect()).subtracted(QRegion(QRect(10, 8, tw, th))))
        cs = self.center.sizeHint()
        self.center.setGeometry((w - cs.width()) // 2, (bh - cs.height()) // 2, cs.width(), cs.height())
        rs = self.right.sizeHint()
        self.right.setGeometry(w - rs.width() - 18, (bh - rs.height()) // 2, rs.width(), rs.height())
        x = 10 + tw + 16
        self.info.setGeometry(x, (bh - 66) // 2, max(self.center.x() - 24 - x, 80), 66)
        self._elide_info()
        sp = self.spinner
        sp.move(10 + (tw - sp.width()) // 2, top + 8 + (th - sp.height()) // 2)

    # ------------------------------------------------------------------ mini player

    def minimize(self):
        """Pause and shrink to the mini player along the bottom (Esc / back)."""
        if not self.active or self.mode == "mini":
            return
        log.info(f"Minimized at {time_str(self.cur)}")
        self.user_paused = True
        if not self._prop("pause", False):
            try:
                self.video.mpv.pause = True
            except Exception:
                pass
            self._set_play_icon(False)
            self._report()
        self.set_mode("mini")

    def expand(self):
        if self.active and self.mode != "full":
            self.set_mode("full")

    def set_mode(self, mode: str):
        self.mode = mode
        mini = mode == "mini"
        self.hide_timer.stop()
        for w in (self.tracks_btn, self.delay_btn, self.fs_btn, self.x_btn):
            w.setVisible(not mini)
        for w in (self.stop_wrap, self.expand_btn):
            w.setVisible(mini)
        self.title.setFont(theme.font(12 if mini else 13, QFont.Bold))
        if mini:
            for w in (self.close_btn, self.skip_btn, self.live_btn, self.up_next, self.status, self.signal_pill, self.toast,
                      self.error_box, self.vol_bar):
                w.hide()
            self.scrub.tip.hide()
            self.setStyleSheet("QWidget#Player { background: transparent; }")
            self.video.raise_()
            self.spinner.raise_()
        else:
            self.setStyleSheet("QWidget#Player { background: black; }")
            self.video.lower()
        self.controls_shown = False
        self.show_controls()
        self.mode_changed.emit(mode)
        self._layout()
        if not mini:
            self.setFocus()

    def restyle(self):
        """The accent color changed."""
        self.vol.setStyleSheet(volume_style())
        self.skip_btn.setStyleSheet(overlay_btn_style())
        self.live_btn.setStyleSheet(overlay_btn_style())
        self.scrub.update()
        self.spinner.update()

    def _place_floating(self):
        if self.mode == "mini":
            return
        w, h = self.width(), self.height()
        self.vol_bar.move(w - self.vol_bar.width() - 28, max(0, (h - self.vol_bar.height()) // 2))
        above = h - BAR_H - 24 if self.controls_shown else h - 36
        self.skip_btn.adjustSize()
        self.skip_btn.move(w - self.skip_btn.width() - 28, above - self.skip_btn.height())
        self.live_btn.adjustSize()
        self.live_btn.move(w - self.live_btn.width() - 28, above - self.live_btn.height())
        self.up_next.adjustSize()
        self.up_next.move(w - self.up_next.width() - 28, above - self.up_next.height())
        for pill, y in ((self.status, h // 2 + 56), (self.signal_pill, 24), (self.toast, 76)):
            pill.adjustSize()
            pill.move((w - pill.width()) // 2, y)

    def _elide_info(self):
        for lbl in (self.title, self.subtitle):
            full = lbl.property("full") or lbl.text()
            lbl.setProperty("full", full)
            lbl.setText(lbl.fontMetrics().elidedText(full, Qt.ElideRight, max(self.info.width() - 4, 60)))

    def _set_info(self, title: str, sub: str):
        self.title.setProperty("full", title)
        self.subtitle.setProperty("full", sub)
        self.title.setText(title)
        self.subtitle.setText(sub)
        self._elide_info()

    # ------------------------------------------------------------------ start / stop

    def start(self, item: Item, from_start: bool = False):
        """Plays a movie or episode (or a show's next episode)."""
        if self.active and self.item:
            # Something else was playing (e.g. in the mini player): save its spot first.
            old, t, d = self.item, self.cur, self.dur
            client0 = self.ctx.client
            run_bg(lambda: client0.report_timeline(old, "stopped", int(t * 1000), int(d * 1000)),
                   lambda _: self.ctx.data_changed.emit())
            self.item = None
        self.active = True
        self.error_box.hide()
        self.status.hide()
        self.signal_pill.hide()
        self.spinner.show()
        self.spinner.raise_()
        self._set_info(item.display_title, "")
        self.show_controls()
        self.setFocus()
        client = self.ctx.client
        # Latest click wins: if you start something else before this one's details arrive, this one is dropped.
        self._start_gen = getattr(self, "_start_gen", 0) + 1
        gen = self._start_gen
        if getattr(item, "live", False):
            self._load(item, True)
            return

        def prepare():
            target = item
            if target.type == "show":
                target = client.next_episode(target.key)
                if not target:
                    raise Exception("No episodes found.")
            from .downloads import manager as _downloads
            if _downloads.local_file(target.key):
                # Downloaded: play from the PC right away with the saved details and resume spot (Plex may be
                # out of reach); the latest resume spot from Plex is used only if it answers within 3 s.
                saved = _downloads.item_of(_downloads.entry(target.key))
                box = {}
                import threading as _th
                th = _th.Thread(target=lambda: box.update(v=client.metadata(target.key)), daemon=True)
                th.start()
                th.join(3.0)
                fresh = box.get("v")
                return fresh or saved
            # Always the latest details: the list this came from may be minutes old, and its resume point with it.
            # With Plex's file check, so a version whose file is gone is never the one tried.
            try:
                target = client.metadata(target.key, check_files=True) or target
            except Exception as e:  # noqa: BLE001
                print("fresh details failed, using the list's:", e)
                return target
            # The version Plex will really send (it refuses the others with 503).
            from .plex import version_problem
            problem = version_problem(target, client.choose_version(target))
            if problem:
                raise problem
            return target

        def ready(t):
            if gen == self._start_gen:
                self._load(t, from_start)
            else:
                log.info(f"dropped an older start ({t.display_title}): something newer was picked")

        def failed(e):
            if gen != self._start_gen:
                return
            from .plex import VersionProblem
            if isinstance(e, VersionProblem) and e.kind == "dead":
                def remove():
                    self.error_box.hide()
                    self.spinner.show()
                    ids, key = list(e.dead_ids), e.item.key

                    def work():
                        for mid in ids:
                            client.delete_version(key, mid)
                            log.info(f"Removed the deleted copy (media {mid}) of {e.item.display_title} from Plex")
                    run_bg(work, lambda _: self.start(e.item, from_start),
                           lambda err: self._fatal(f"Couldn't remove it from Plex: {err}"))
                self._fatal(str(e), ("Remove the deleted copy", remove))
            elif isinstance(e, VersionProblem):
                # Not for "missing": that's also what a storage outage looks like, and replacing then would
                # delete a good file.
                self._fatal(str(e), replace_for=e.item if e.kind != "missing" else None)
            else:
                self._fatal(str(e))
        run_bg(prepare, ready, failed)

    def _load(self, item: Item, from_start: bool):
        if not self.active:
            return
        from .downloads import manager as _downloads
        url = self.ctx.client.direct_url(item) or _downloads.local_file(item.key)
        if not url:
            self._fatal("Couldn't find the file for this video.")
            return
        if not self.item or self.item.key != item.key:
            self._reset_zoom_silently()
        self.item = item
        self.next_item = None
        self.markers = []
        self.scrub.markers = []
        self.pending_subs = []
        self.file_loaded = False
        self.skipped_markers = set()
        self.up_next_cancelled = False
        self.up_next_deadline = None
        self._up_next_left = float(UP_NEXT_SECS)
        self.up_next.hide()
        self.skip_btn.hide()
        self.sub_delay_ms = 0
        self._user_picked_sub = False
        self._user_picked_audio = False
        self._audio_checked_until = time.monotonic() + 20
        self._embedded_subs = 0
        self.switching = False
        self.user_paused = False
        self.dur = item.duration_ms / 1000
        resume = 0.0 if from_start else item.offset_ms / 1000
        if self.dur and resume > self.dur - 120:
            resume = 0.0
        self.cur = resume
        self.has_played = False
        self.failures = 0
        self.finishing = False
        self.offline = False
        self.last_data = time.monotonic()
        self.live = bool(getattr(item, "live", False))
        self.scrub.setVisible(not self.live)
        self.live_btn.hide()
        if self.live:
            self._set_info(item.title, self._live_line())
        elif item.type == "episode":
            self._set_info(item.display_title, f"{item.episode_code}  ·  {item.title}")
        else:
            self._set_info(item.display_title, str(item.get("year") or ""))
        is_ep = item.type == "episode"
        self._show_next(False)   # shown once we know there's a next episode
        self._layout()
        self._configure_cache(item)
        try:
            self.video.mpv["sub-delay"] = 0
        except Exception:
            pass
        self._open(resume)
        self._apply_audio_delay(force=True)
        self.poll.start()
        self.device_timer.start()
        self._stall_reset()
        self._log_state = None
        self._beat_at = time.monotonic() + 20
        self._last_drops = 0
        if self.live:
            ch = item.channel
            log.info(f"PLAY Live TV: {ch.name}  (channel {ch.num or '-'}, id {ch.id}, room to pause {self.live_max / 1e6:.0f} MB)")
            from . import iptv
            iptv.manager.watched(ch.id)
            iptv.manager.want_guide([ch.id])
            self._show_next(len(self.live_list) > 1)
            self.next_btn.setToolTip("Next channel (Page Down)")
            return
        self.report_timer.start()
        vstore.opened(item.key)
        prefetch.rebase = self._rebase_url
        self._fetch_extras(item)
        log.info(f"PLAY {item.display_title}" + (f" {item.episode_code} {item.title}" if is_ep else "")
                 + f"  (key {item.key}, from {time_str(resume)}, {item.media.get('videoResolution', '?')} "
                 f"{item.media.get('videoCodec', '?')}/{item.media.get('audioCodec', '?')}, "
                 f"{item.media.get('bitrate', '?')} kbps, {item.part.get('container', '?')}, buffer {int(self.readahead) // 60} min)")
        log.info(f"Server address: {self.ctx.client.address_line()}")

    def _fetch_extras(self, item: Item):
        """Markers, external subtitles and the next episode, fetched while the video starts."""
        client = self.ctx.client

        pre = self._preload_extras
        if pre and pre[0] == item.key:
            self._preload_extras = None
            got_early = (pre[1], pre[2])
        else:
            got_early = None

        def fetch():
            if got_early:
                return got_early
            full = None
            try:
                full = client.details(item.key)
            except Exception:
                pass
            nxt = None
            if item.type == "episode":
                try:
                    nxt = client.episode_after(item)
                except Exception:
                    pass
            return full, nxt

        def got(result):
            full, nxt = result
            if not self.active or self.item is None or self.item.key != item.key:
                return
            if full:
                self.markers = full.markers()
                self.scrub.markers = self.markers
                self.pending_subs = full.external_subtitles()
                self._embedded_subs = sum(1 for st in full.part.get("Stream") or []
                                          if st.get("streamType") == 3 and not st.get("key"))
                self._add_external_subs()
            self.next_item = nxt
            self._show_next(nxt is not None)
            if nxt:
                self.next_btn.setToolTip(f"Next episode: {nxt.episode_code} · {nxt.title} (Shift+N)")

        run_bg(fetch, got)

    def _show_next(self, on: bool):
        """The next-episode button is only there when there is a next episode."""
        for w in (self.next_btn, self.div_r):
            w.setVisible(on)
        self.next_btn.setEnabled(on)
        self._layout()

    def _add_external_subs(self):
        # Wait until the video is actually playing so fetching subtitle files never delays the start.
        if not self.file_loaded or not self.has_played or not self.pending_subs:
            return
        subs, self.pending_subs = self.pending_subs, []
        item = self.item
        client = self.ctx.client

        def fetch():
            # Fetched here (with retries) and handed to mpv as a local file: Plex's first answer for a
            # freshly downloaded subtitle can be broken, and mpv gives up on the first error.
            return [(s, client.fetch_subtitle(s["key"]) or client.stream_url(s["key"])) for s in subs]

        def done(found):
            if self.item is not item:
                return
            for s, where in found:
                if not where:
                    continue
                try:
                    # "auto" = add it to the menu without switching to it
                    self.video.mpv.command_async("sub-add", where, "auto", s["title"], s["lang"])
                except Exception as e:  # noqa: BLE001
                    print("sub-add failed:", e)

        run_bg(fetch, done, lambda e: print("subtitles:", e))

    def _configure_cache(self, item: Item):
        minutes = int(self.ctx.settings["bufferMinutes"] or 2)
        secs = minutes * 60
        if getattr(item, "live", False):
            # Everything the channel sends is kept in memory, as far as the memory limit allows: that is what
            # pausing live TV and going back live off. (Memory the player holds now is let go for this channel.)
            m = self.video.mpv
            held = int((self._prop("demuxer-cache-state", {}) or {}).get("total-bytes") or 0)
            self.live_max = max(ram_cap(held), 400 * 1024 * 1024)
            self.readahead = 6 * 3600
            for k, v in (("demuxer-max-bytes", str(self.live_max)), ("demuxer-readahead-secs", str(self.readahead)),
                         ("cache-secs", str(self.readahead))):
                try:
                    m[k] = v
                except Exception as e:  # noqa: BLE001
                    print(f"mpv option {k}: {e}")
            return
        kbps = item.media.get("bitrate")
        size = item.part.get("size")
        if kbps:
            bps = kbps * 1000 / 8
        elif size and self.dur:
            bps = size / self.dur
        else:
            bps = 2_500_000
        want = int(bps * secs * 1.2)
        held = int((self._prop("demuxer-cache-state", {}) or {}).get("total-bytes") or 0)   # e.g. a live channel's
        want = max(min(want, ram_cap(held)), 150_000_000)
        self.readahead = secs
        m = self.video.mpv
        for k, v in (("demuxer-max-bytes", str(want)), ("demuxer-readahead-secs", str(secs)),
                     ("cache-secs", str(secs))):
            try:
                m[k] = v
            except Exception as e:  # noqa: BLE001
                print(f"mpv option {k}: {e}")

    def _open(self, at: float, direct: bool = False):
        m = self.video.mpv
        self.file_loaded = False
        self._opened_at = time.monotonic()
        if getattr(self.item, "live", False):
            self._apply_switches({k: self.ctx.settings[k] for k in SWITCH_KEYS}, reload_audio=False)
            log.info("open live channel" + (" again" if direct else ""))
            self._live_base = None
            self._live_opened = time.monotonic()
            self._live_full = False
            m.loadfile(self.item.url, **{"network-timeout": "20", "sid": "no"})
            m.pause = False
            self.user_paused = False
            self._set_play_icon(True)
            return
        url = self.ctx.client.direct_url(self.item)
        from .downloads import manager as _downloads
        dl = _downloads.local_file(self.item.key)
        if dl:
            # Downloaded: always the copy on this PC (no server, no relay).
            opts = {"start": f"{at:.3f}"} if at > 1 else {}
            opts["sid"] = self._reopen_sid()
            log.info(f"open the downloaded copy at {time_str(at)}")
            self._apply_switches({k: self.ctx.settings[k] for k in SWITCH_KEYS}, reload_audio=False)
            keep_paused = direct and bool(getattr(self, "user_paused", False))
            m.loadfile(dl, **opts)
            m.pause = keep_paused
            if keep_paused:
                self._set_play_icon(False)
            else:
                self.user_paused = False
                self._set_play_icon(True)
            return
        p = self.preload
        if not (p and p.key == self.item.key):
            p = prefetch.find(self.item.key)    # warmed up from its info page
            if p:
                self.preload = p
        local = None
        if not direct and p and p.key == self.item.key and p.head_len() > 0 and p.size:
            local = prefetch.url_for(p)
            if local:
                p.cancel()   # use what's there; the rest streams from the server
        size = self.item.part.get("size")
        if not local and url and size:
            # Nothing preloaded (or reopening): still go through the local relay, which keeps retrying the
            # server every 10 s when the connection drops and carries on downloading from where it stopped.
            old = getattr(self, "_relay", None)
            if old:
                prefetch.forget(old)
            r = prefetch.Preload.relay(self.item.key, url, int(size))
            prefetch.register(r)
            self._relay = r
            local = prefetch.url_for(r)
        if local:
            url = local
        opts = {"start": f"{at:.3f}"} if at > 1 else {}
        if url.startswith("http://127."):
            # The relay is on this PC and does the retrying itself: never give up waiting on it.
            opts["network-timeout"] = "0"
        # Subtitles start off (like Plex), whatever the file marks as default. Plex's own choice for this
        # video is applied once its details arrive. On a reopen, keep whatever was showing.
        opts["sid"] = self._reopen_sid()
        log.info(f"open {'local preload' if p and url == prefetch.url_for(p) else 'relay' if url.startswith('http://127.') else 'server'} at {time_str(at)}")
        # TEST switches (Settings → AirPods playback test), read each time a video opens.
        self._apply_switches({k: self.ctx.settings[k] for k in SWITCH_KEYS}, reload_audio=False)
        keep_paused = direct and bool(getattr(self, "user_paused", False))
        m.loadfile(url, **opts)
        if keep_paused:
            # A reconnect while you had it paused: stay paused.
            m.pause = True
            self._set_play_icon(False)
            return
        m.pause = False
        self.user_paused = False
        self._set_play_icon(True)

    # ------------------------------------------------------------------ next-episode preload

    def warm(self, item: Item):
        """An info page is open: fetch ~10 s from where Play would start, so it starts at once.
        Skipped while something else is playing, so it never takes that video's bandwidth."""
        if self.active and self.item and not self._prop("pause", True):
            return
        if not item or item.type not in ("movie", "episode") or not item.part.get("key"):
            return
        size = item.part.get("size")
        dur = item.duration_ms / 1000
        if not size or dur <= 0:
            return
        at = item.offset_ms / 1000
        if at > dur - 120:
            at = 0.0
        w = getattr(self, "_warm", None)
        if w and w.key == item.key and abs(getattr(w, "at", 0) - at) < 5 and not w.cancelled.is_set():
            return
        if w:
            w.cancel()
        url = self.ctx.client.direct_url(item)
        if not url:
            return
        p = prefetch.Preload(item.key, url, int(size), item.media.get("bitrate"), seconds=10,
                             at_seconds=at, duration=dur)
        p.at = at
        keep = {k for k in (self.item.key if self.item else None,
                            self.next_item.key if self.next_item else None, item.key) if k}
        prefetch.keep_only(keep)
        prefetch.register(p)
        p.allowed.set()
        p.start()
        self._warm = p

    def _preload_next(self, stream_done: bool):
        """With 5 minutes or less left, fetch the first ~20 s of the next episode so it starts at once.
        Only while the current episode has a comfortable cushion buffered, so it never stalls this one."""
        nxt = self.next_item
        keep = {k for k in (self.item.key if self.item else None, nxt.key if nxt else None) if k}
        p = self.preload
        if p and p.key not in keep:
            self.preload = None
            p = None
        left = self.dur - self.cur if self.dur else 0
        if not self.has_played or not self.dur or left > prefetch.START_WHEN_LEFT:
            return
        # Last 5 minutes: keep loading this episode all the way to its end, whatever the buffer setting.
        self._load_to_end(left)
        if not nxt:
            return
        if p is None or p.key != nxt.key:
            if self._preload_pending == nxt.key:
                return
            self._preload_pending = nxt.key
            client = self.ctx.client
            cur_key = self.item.key

            def prepare():
                full = client.details(nxt.key) or nxt
                after = None
                try:
                    after = client.episode_after(full)
                except Exception:
                    pass
                return full, after

            def ready(res):
                self._preload_pending = None
                full, after = res
                if not self.active or not self.item or self.item.key != cur_key or not self.next_item \
                        or self.next_item.key != nxt.key:
                    return
                url = client.direct_url(full)
                size = full.part.get("size")
                if not url or not size:
                    return
                self.next_item = full
                self._preload_extras = (full.key, full, after)
                pl = prefetch.Preload(full.key, url, int(size), full.media.get("bitrate"))
                prefetch.keep_only(keep)
                prefetch.register(pl)
                self.preload = pl
                pl.start()

            def failed(_e):
                self._preload_pending = None

            run_bg(prepare, ready, failed)
            return
        # The next episode only loads once this one is loaded to the end, so it never takes bandwidth from it.
        if stream_done or self.buffered >= max(left - 2, 0):
            p.allowed.set()
        else:
            p.allowed.clear()

    def _load_to_end(self, left: float):
        want = left + 60
        if want <= self.readahead:
            return
        self.readahead = want
        item = self.item
        kbps = item.media.get("bitrate") if item else None
        size = item.part.get("size") if item else None
        bps = kbps * 1000 / 8 if kbps else (size / self.dur if size and self.dur else 2_500_000)
        m = self.video.mpv
        for k, v in (("demuxer-readahead-secs", str(int(want))), ("cache-secs", str(int(want)))):
            try:
                m[k] = v
            except Exception:
                pass
        try:
            cur_max = int(m["demuxer-max-bytes"] or 0)
        except Exception:
            cur_max = 0
        need = min(int(bps * want * 1.2), ram_cap())
        if need > cur_max:
            try:
                m["demuxer-max-bytes"] = str(need)
            except Exception:
                pass

    def stop(self):
        if not self.active:
            return
        self.active = False
        log.info(f"STOP at {time_str(self.cur)}")
        for t in (self.poll, self.report_timer, self.retry_timer, self.hide_timer, self.device_timer):
            t.stop()
        item, t, d = self.item, self.cur, self.dur
        try:
            self.video.mpv.command("stop")
        except Exception:
            pass
        self._keep_awake(False)
        self.stats.hide()
        self.item = None
        self.next_item = None
        self.preload = None
        self._preload_extras = None
        self.live = False
        self.live_btn.hide()
        self.scrub.setVisible(True)
        prefetch.keep_only(set())
        if item:
            vstore.closed(item.key)
        self.spinner.hide()
        self.up_next.hide()
        self.skip_btn.hide()
        self.toast.hide()
        self.setCursor(Qt.ArrowCursor)
        if self.mode != "full":
            self.mode = "full"
            self.set_mode("full")
        if item:
            client = self.ctx.client

            def report():
                client.report_timeline(item, "stopped", int(t * 1000), int(d * 1000))
                if d and t / d > 0.9:
                    client.mark_watched(item.key); vstore.drop(item.key)
            run_bg(report, lambda _: self.ctx.data_changed.emit())
            if d:
                self.stopped_at.emit(item.key, t / d)
                from .downloads import manager as _downloads
                _downloads.note_progress(item.key, 0 if t / d > 0.9 else int(t * 1000))
        self.closed.emit()

    def begin_shutdown(self):
        """App is closing, step 1 (on the window thread, no waiting): stop everything that could still run,
        save the spot on disk, and start sending it to the server in the background. Returns that thread."""
        self.closing = True
        for name in ("poll", "report_timer", "retry_timer", "hide_timer", "device_timer", "stall_timer",
                     "test_timer", "click_timer"):
            t = getattr(self, name, None)
            if t is not None:
                t.stop()
        th = None
        if self.active and self.item:
            import threading
            item, t, d = self.item, self.cur, self.dur
            c = self.ctx.client
            try:
                c.save_spot(item, int(t * 1000), int(d * 1000))     # sent next launch if the server doesn't answer
            except Exception:  # noqa: BLE001
                pass
            th = threading.Thread(target=lambda: c.report_timeline(item, "stopped", int(t * 1000), int(d * 1000)),
                                  daemon=True)
            th.start()
        self.active = False
        return th

    def finish_shutdown(self):
        """App is closing, step 2: once the send finished (or 3 s passed)."""
        log.info("App closing")
        self.video.shutdown()

    def shutdown(self):
        self.begin_shutdown()
        self.finish_shutdown()

    def _fatal(self, msg: str, action=None, replace_for=None):
        """Shows an error over the video. action: (button text, callback) for a fix Ice can do right there.
        replace_for: the movie/episode to offer 'Replace this copy…' for (Radarr/Sonarr)."""
        log.warn("ERROR shown: " + msg.replace("\n", " "))
        self._err_cb = action[1] if action else None
        self.err_action.setText(action[0] if action else "")
        self.err_action.setVisible(bool(action))
        self._err_close.setObjectName("" if action else "Primary")
        self._err_close.style().unpolish(self._err_close)
        self._err_close.style().polish(self._err_close)
        rep = replace_for if replace_for is not None and getattr(replace_for, "type", "") in ("movie", "episode") \
            and not getattr(replace_for, "live", False) else None
        self._err_item = rep
        self.err_replace.setVisible(rep is not None)
        if self.mode == "mini":
            self.set_mode("full")
        self.spinner.hide()
        self.status.hide()
        self.error_lbl.setText(msg)
        self.error_box.show()
        self.error_box.raise_()
        self.show_controls()

    def _explain_failure(self):
        """The video never started: ask Plex for it again (1 KB) to say why, instead of a guess."""
        item = self.item
        client = self.ctx.client
        if not item:
            self._fatal("This video couldn't be played.")
            return
        from .downloads import manager as _downloads
        if _downloads.local_file(item.key):
            self._fatal("This downloaded video couldn't be played.\nThe file on this PC may be damaged.")
            return

        def ask():
            return client.probe_part(item.part.get("key") or "")

        def told(code):
            if not self.active or self.item is not item:
                return
            log.info(f"Never started: Plex answers {code} for the file")
            if code in (200, 206):
                self._fatal("Your server is reachable but isn't sending this video.\n"
                            "The file may be damaged.", replace_for=item)
            elif code == 404:
                self._fatal("This video's file is missing on the server.\n"
                            "(If every video says this, the server's storage is down.)")
            elif code == 503:
                self._fatal("Plex refused to send this video (503).", replace_for=item)
            else:
                self._fatal(f"Plex answered {code} for this video instead of sending it.", replace_for=item)

        def unreachable(e):
            if self.active and self.item is item:
                log.info(f"Never started: can't reach the server ({type(e).__name__})")
                self._fatal("Can't reach your Plex server.\nCheck the connection (WireGuard) and try again.")
        run_bg(ask, told, unreachable)

    def _replace_from_error(self):
        item = self._err_item
        if not item:
            return
        from .replace_ui import ReplaceDialog
        ReplaceDialog(self.ctx, item, self.window()).exec()

    # ------------------------------------------------------------------ previous / next

    def previous(self):
        """More than 5 seconds in: back to the start. Within the first 5 seconds: previous episode."""
        if not self.active or not self.item or self.switching:
            return
        if getattr(self, "live", False):
            self.channel_step(-1)
            return
        if self.cur > 5 or self.item.type != "episode":
            self.seek(0)
            if self._prop("pause", False):
                self.toggle_pause()
            return
        item = self.item
        self.switching = True
        self.spinner.show()

        def got(prev):
            self.switching = False
            if not self.active:
                return
            if prev:
                self._switch_to(prev)
            else:
                self.spinner.hide()
                self.seek(0)
                self._toast("This is the first episode")
        run_bg(lambda: self.ctx.client.episode_before(item), got, lambda e: setattr(self, "switching", False))

    def channel_step(self, step: int):
        """Live TV: the next or previous channel in the list it was picked from."""
        from . import iptv
        lst = getattr(self, "live_list", None) or []
        cur = self.item.channel.id if getattr(self.item, "live", False) else None
        ids = [c.id for c in lst]
        if not ids or cur not in ids:
            return
        ch = lst[(ids.index(cur) + step) % len(ids)]
        it = iptv.manager.item_for(ch)
        if it:
            self.spinner.show()
            self._load(it, from_start=True)

    def _live_line(self) -> str:
        from . import iptv
        ch = self.item.channel if getattr(self.item, "live", False) else None
        if not ch:
            return ""
        cur, nxt = iptv.manager.now_next(ch.id)
        parts = [f"Ch {ch.num}" if ch.num else ""]
        if cur:
            parts.append(f"{cur.title}  ({iptv.time_left(cur.left_secs())} left)")
        if nxt:
            parts.append(f"Next {iptv.clock(nxt.start)}: {nxt.title}")
        return "  ·  ".join(p for p in parts if p)

    def next_episode(self):
        if self.active and getattr(self, "live", False) and not self.switching:
            self.channel_step(1)
            return
        if self.active and self.next_item and not self.switching:
            self._switch_to(self.next_item)

    def _switch_to(self, other: Item, mark_current_watched: bool = False):
        """Leave the current episode (saving its spot) and start another one from the beginning."""
        item, t, d = self.item, self.cur, self.dur
        client = self.ctx.client

        def report():
            if mark_current_watched:
                client.report_timeline(item, "stopped", int(d * 1000), int(d * 1000))
                client.mark_watched(item.key); vstore.drop(item.key)
            else:
                client.report_timeline(item, "stopped", int(t * 1000), int(d * 1000))
        if item:
            run_bg(report, lambda _: self.ctx.data_changed.emit())
        self.spinner.show()
        self._load(other, from_start=True)

    # ------------------------------------------------------------------ skip intro / credits / up next

    def _current_marker(self) -> Optional[dict]:
        for m in self.markers:
            if m["start"] - 0.5 <= self.cur < m["end"] - 1:
                return m
        return None

    def _update_markers(self):
        if self.finishing or self.switching:
            self.skip_btn.hide()
            return
        m = self._current_marker()
        has_next = self.next_item is not None
        # Up Next: when the credits start, or 30 seconds from the end if Plex hasn't marked credits.
        credits = next((x for x in self.markers if x["type"] == "credits" and x["end"] >= self.dur - 15), None)
        start_at = credits["start"] if credits else (self.dur - 30 if self.dur > 180 else None)
        in_up_next = (has_next and not self.up_next_cancelled and start_at is not None
                      and self.cur >= start_at and self.dur - self.cur > 1)
        if in_up_next:
            if self.up_next_deadline is None:
                self._up_next_left = float(UP_NEXT_SECS)
                self.up_next_deadline = time.monotonic() + UP_NEXT_SECS
            if self._prop("pause", False) or self.buffering:
                # don't count down while paused or loading
                self.up_next_deadline = time.monotonic() + self._up_next_left
            left = self.up_next_deadline - time.monotonic()
            self._up_next_left = max(left, 0)
            if self.mode == "mini":
                self.up_next.hide()
            elif not self.up_next.isVisible():
                self.up_next.show_for(self.next_item, int(left + 0.99))
                self._place_floating()
            else:
                self.up_next.set_countdown(int(left + 0.99))
            if left <= 0:
                self._advance(user=False)
                return
        else:
            if (self.up_next.isVisible() or self.up_next_deadline is not None) and \
                    not (start_at is not None and self.cur >= start_at):
                self.up_next.hide()
                self.up_next_deadline = None
                self.up_next_cancelled = False   # they rewound out of the credits

        show_skip = (m is not None and id(m) not in self.skipped_markers and not self.up_next.isVisible()
                     and self.mode == "full")
        if show_skip:
            self.skip_btn.setText("Skip Intro" if m["type"] == "intro" else "Skip Credits")
            self.skip_btn.setProperty("marker", id(m))
            if not self.skip_btn.isVisible():
                self.skip_btn.show()
                self.skip_btn.raise_()
                self._place_floating()
        else:
            self.skip_btn.hide()

    def _skip_marker(self):
        m = self._current_marker()
        if not m:
            return
        self.skipped_markers.add(id(m))
        self.skip_btn.hide()
        if m["type"] == "credits" and m["end"] >= self.dur - 15:
            if self.next_item:
                self._advance(user=True)
            else:
                self.seek(max(self.dur - 2, 0))
        else:
            self.seek(m["end"])

    def _cancel_up_next(self):
        self.up_next_cancelled = True
        self.up_next_deadline = None
        self.up_next.hide()

    def _advance(self, user: bool):
        if not self.next_item or self.switching:
            return
        self.up_next.hide()
        self.up_next_deadline = None
        self._switch_to(self.next_item, mark_current_watched=True)

    # ------------------------------------------------------------------ audio delay (per device) & subtitle timing

    def _delays(self) -> dict:
        return dict(self.ctx.settings["audioDelays"] or {})

    def _device_label(self) -> str:
        if not self.audio_device or self.audio_device == "Default":
            return "your current speakers"
        return self.audio_device

    def _apply_audio_delay(self, force=False, name: Optional[str] = None):
        name = name or audiodev.default_output_name() or "Default"
        if name == self.audio_device and not force:
            return
        changed = self.audio_device is not None and name != self.audio_device
        self.audio_device = name
        ms = int(self._delays().get(name, 0))
        try:
            self.video.mpv["audio-delay"] = ms / 1000
        except Exception:
            pass
        self._apply_audio_buffer(name)
        if changed:
            log.info(f"Sound output changed to {name}")
        if changed and self.active:
            self._toast(f"Audio: {name}" + (f"  ·  delay {ms:+d} ms" if ms else ""))

    # Bluetooth headphones (AirPods etc.) sometimes stall for a moment. With only the default 0.2 s of sound
    # queued they run dry ("Audio device underrun" in the log) and the picture skips frames to catch up. Keeping
    # 0.6 s queued for Bluetooth covers those stalls. Lip sync is unaffected (the player accounts for the buffer);
    # pause and volume just respond a touch later.
    BT_WORDS = ("airpods", "bluetooth", "buds", "beats", "bose", "jabra", "hands-free", "wh-1000", "wf-1000")

    @classmethod
    def _is_bluetooth(cls, name: str) -> bool:
        n = (name or "").lower()
        return any(w in n for w in cls.BT_WORDS) or n.endswith(" stereo)")

    def _apply_audio_buffer(self, name: str, bt=None):
        bt = self.ctx.settings["btBuffer"] if bt is None else bt
        want = 0.6 if self._is_bluetooth(name) and bt else 0.2
        if abs(getattr(self, "_audio_buffer", 0.2) - want) < 0.01:
            return
        self._audio_buffer = want
        try:
            m = self.video.mpv
            m["audio-buffer"] = want
            if self.active:
                m.command("ao-reload")
            log.info(f"Sound buffer {want:.1f} s for {name} ({'Bluetooth' if want > 0.2 else 'not Bluetooth'})")
        except Exception as e:  # noqa: BLE001
            log.warn(f"couldn't set the sound buffer: {e}")

    def _check_audio_device(self):
        # TEST: the Windows sound-device lookup used to run here, on the thread that draws the video, every 3 s.
        # It now runs on its own thread and only its answer comes back; how long it took is logged.
        if not self.active or self._dev_busy:
            return
        self._dev_busy = True

        def job():
            t0 = time.perf_counter()
            name = audiodev.default_output_name() or "Default"
            self.device_found.emit(name, (time.perf_counter() - t0) * 1000)
        _DEVICE_POOL.submit(job)

    def _apply_switches(self, sw: dict, reload_audio: bool = True):
        """Puts the test switches into effect now (they also stay saved for the next video)."""
        m = self.video.mpv
        self.video.report_swap = bool(sw["reportSwap"])
        self._async = bool(sw["asyncProps"])
        self.video.block_target = bool(sw["blockForTarget"])
        sync = sw["videoSync"] or "audio"
        try:
            if sync == "display-resample":
                # mpv can't see the screen's refresh through this window, so tell it (otherwise display
                # sync never actually turns on: the log showed "display sync active False").
                scr = self.screen() or QApplication.primaryScreen()
                hz = scr.refreshRate() if scr else 60.0
                self._set_display_fps(hz)
            else:
                self._set_display_fps(0)   # 0 = unset (the last test left 60 set: ~19 dropped frames a second)
            m["video-sync"] = sync
        except Exception as e:  # noqa: BLE001
            log.warn(f"video-sync {sync} not accepted: {e}")
        if bool(sw["gcTuned"]) != getattr(self, "_gc_on", False):
            set_gc_tuned(bool(sw["gcTuned"]))
            self._gc_on = bool(sw["gcTuned"])
        if self.audio_device:
            self._apply_audio_buffer(self.audio_device, bt=bool(sw["btBuffer"]))
        log.info(f"TEST switches: video-sync {sync} · report swaps {'on' if sw['reportSwap'] else 'off'} · "
                 f"wait for frame time {'on' if sw['blockForTarget'] else 'off'} · Bluetooth buffer "
                 f"{'0.6 s' if sw['btBuffer'] else 'off'} · memory cleanup {'tuned' if sw['gcTuned'] else 'normal'} · "
                 f"status reads {'never wait' if sw['asyncProps'] else 'wait on player'} · "
                 f"sound {self.audio_device or '?'}")

    def _set_display_fps(self, hz):
        m = self.video.mpv
        for opt in ("display-fps-override", "override-display-fps"):
            try:
                m[opt] = hz
                return
            except Exception:  # noqa: BLE001
                continue

    # --- Automatic smoothness test --------------------------------------------------------------------------
    def start_smooth_test(self):
        if not self.active or not self.item:
            self._toast("Start a video first, then press Test")
            return
        if getattr(self, "_test", None):
            self._stop_smooth_test("Test stopped")
            return
        self._test = {"i": -1, "results": [], "saved": {k: self.ctx.settings[k] for k in SWITCH_KEYS}}
        log.info(f"=== SMOOTHNESS TEST start: {self.item.display_title} at {time_str(self.cur)} · "
                 f"sound {self.audio_device} · {self._frames_line()}")
        self._next_test_step()

    def _test_counts(self) -> dict:
        g = self._prop
        return {"dropped": int(g("frame-drop-count") or 0), "delayed": int(g("vo-delayed-frame-count") or 0),
                "underruns": MpvWidget.underruns, "stalls": self._t_stalls, "big": self._t_big}

    def _next_test_step(self):
        t = self._test
        t["i"] += 1
        if t["i"] >= len(TEST_STEPS):
            self._finish_smooth_test()
            return
        name, sw = TEST_STEPS[t["i"]]
        self._apply_switches(sw)
        t.update(settle=TEST_SETTLE, left=TEST_MEASURE, start=None)
        self._t_stalls = self._t_big = 0
        log.info(f"--- test step {t['i'] + 1}/{len(TEST_STEPS)}: {name}")
        self._test_label(f"Smoothness test {t['i'] + 1} of {len(TEST_STEPS)}: {name}  ·  keep watching")
        if not hasattr(self, "test_timer"):
            self.test_timer = QTimer(self)
            self.test_timer.setInterval(1000)
            self.test_timer.timeout.connect(self._test_tick)
        self.test_timer.start()

    def _test_tick(self):
        t = getattr(self, "_test", None)
        if not t:
            return
        if not self.active:
            self._stop_smooth_test(None)
            return
        if self._prop("pause") or self._prop("paused-for-cache") or self._prop("seeking"):
            return          # only time spent playing counts
        name = TEST_STEPS[t["i"]][0]
        if t["settle"] > 0:
            t["settle"] -= 1
            if t["settle"] == 0:
                t["start"] = self._test_counts()
            return
        t["left"] -= 1
        self._test_label(f"Smoothness test {t['i'] + 1} of {len(TEST_STEPS)}: {name}  ·  "
                         f"{t['left']} s  ·  keep watching (Shift+T stops)")
        if t["left"] <= 0:
            end = self._test_counts()
            d = {k: end[k] - t["start"][k] for k in end}
            score = d["dropped"] + d["delayed"] + 3 * d["underruns"] + 2 * d["big"]
            t["results"].append((name, TEST_STEPS[t["i"]][1], d, score))
            log.info(f"--- test step {t['i'] + 1} result ({name}): {d['dropped']} dropped · {d['delayed']} late · "
                     f"{d['underruns']} sound underruns · {d['stalls']} window stalls >30 ms ({d['big']} over 100 ms) "
                     f"in {TEST_MEASURE} s → score {score} (lower is smoother)")
            self.test_timer.stop()
            self._next_test_step()

    def _finish_smooth_test(self):
        t = self._test
        totals = {}
        for n, sw_, r, sc in t["results"]:
            tot = totals.setdefault(n, {"sw": sw_, "score": 0, "dropped": 0, "delayed": 0, "underruns": 0, "big": 0})
            tot["score"] += sc
            for k in ("dropped", "delayed", "underruns", "big"):
                tot[k] += r[k]
        name = min(totals, key=lambda n: (totals[n]["score"], list(totals).index(n)))   # tie: Build 52
        sw = totals[name]["sw"]
        for k, v in sw.items():
            self.ctx.settings[k] = v
        self._apply_switches(sw)
        lines = [f"{'→ ' if n == name else '   '}{n} (3 min total): {r['dropped']} dropped, {r['delayed']} late, "
                 f"{r['underruns']} sound gaps, {r['big']} freezes"
                 for n, r in totals.items()]
        log.info("=== SMOOTHNESS TEST done. Kept: " + name + "\n" + "\n".join(lines))
        self._test = None
        self._test_label("Smoothness test done — kept the smoothest:  " + name + "\n\n" + "\n".join(lines)
                         + "\n\nSaved for every video. Send me the log (it has all the numbers).", ms=25000)

    def _stop_smooth_test(self, msg):
        t = self._test
        self._test = None
        if hasattr(self, "test_timer"):
            self.test_timer.stop()
        self._apply_switches(t["saved"])
        log.info("=== SMOOTHNESS TEST stopped; settings put back")
        self._test_label(msg or "", ms=3000 if msg else 1)

    def _test_label(self, text: str, ms: int = 0):
        if not hasattr(self, "test_box"):
            self.test_box = QLabel(self.ui)
            self.test_box.setWordWrap(True)
            self.test_box.setStyleSheet("background: rgba(16,16,20,0.88); color: white; border-radius: 10px;"
                                        " padding: 10px 14px; font-size: 13px;")
            self.test_box_timer = QTimer(self)
            self.test_box_timer.setSingleShot(True)
            self.test_box_timer.timeout.connect(self.test_box.hide)
        self.test_box.setText(text)
        self.test_box.setMaximumWidth(min(640, self.width() - 40))
        self.test_box.adjustSize()
        self.test_box.move((self.width() - self.test_box.width()) // 2, 70)
        self.test_box.show()
        self.test_box.raise_()
        if ms:
            self.test_box_timer.start(ms)
        else:
            self.test_box_timer.stop()

    def _stall_check(self):
        now = time.perf_counter()
        global _SAMPLER
        if _SAMPLER is None:
            _SAMPLER = _StallSampler()
        _SAMPLER.beat = now
        _SAMPLER.active = self.active
        last, self._stall_last = self._stall_last, now
        if last is None or not self.active:
            return
        late = (now - last) * 1000 - 50
        if late > 30:
            self._t_stalls = getattr(self, "_t_stalls", 0) + 1
            if late >= 100:
                self._t_big = getattr(self, "_t_big", 0) + 1
            self._stalls += 1
            self._stall_ms_max = max(self._stall_ms_max, late)
            if late >= 100:
                log.warn(f"window thread stalled {late:.0f} ms at {time_str(self.cur)}")

    def _device_found(self, name: str, ms: float):
        self._dev_busy = False
        self._dev_ms_max = max(self._dev_ms_max, ms)
        self._dev_ms_n += 1
        if ms > 30:
            log.warn(f"sound device check took {ms:.0f} ms")
        if self.active:
            self._apply_audio_delay(name=name)

    def _show_audio_delay(self):
        self._apply_audio_delay()
        name = self._device_label()

        def changed(ms):
            d = self._delays()
            if ms:
                d[self.audio_device or "Default"] = ms
            else:
                d.pop(self.audio_device or "Default", None)
            self.ctx.settings["audioDelays"] = d
            try:
                self.video.mpv["audio-delay"] = ms / 1000
            except Exception:
                pass

        def describe(ms):
            if ms < 0:
                return "Sound plays earlier"
            if ms > 0:
                return "Sound plays later"
            return "No adjustment"

        pop = AdjustPopup(self, "Audio delay", f"For {name}. Saved for this device and used "
                          "automatically whenever it's connected.",
                          int(self._delays().get(self.audio_device or "Default", 0)),
                          "◀  Sound earlier", "Sound later  ▶", describe, changed)
        self._popup(pop, self.delay_btn)

    def _show_sub_timing(self):
        def changed(ms):
            self.sub_delay_ms = ms
            try:
                self.video.mpv["sub-delay"] = ms / 1000
            except Exception:
                pass

        def describe(ms):
            if ms < 0:
                return "Subtitles show earlier"
            if ms > 0:
                return "Subtitles show later"
            return "No adjustment"

        pop = AdjustPopup(self, "Subtitle timing", "For this video.", self.sub_delay_ms,
                          "◀  Earlier", "Later  ▶", describe, changed, step=100)
        self._popup(pop, self.tracks_btn)

    # ------------------------------------------------------------------ online subtitles

    def _show_sub_search(self):
        if not self.item:
            return
        lang = self.ctx.settings["subSearchLang"] or (locale.getdefaultlocale()[0] or "en")[:2].lower()

        def remember(code):
            if code:
                self.ctx.settings["subSearchLang"] = code

        pop = SubtitleSearchPopup(self, self.ctx.client, self.item.key, lang, self._download_sub, remember)
        self._popup(pop, self.tracks_btn)

    def _download_sub(self, r: dict):
        item = self.item
        if not item:
            return
        key = item.key
        self._toast("Downloading subtitles…", 20000)

        def known():
            full = self.ctx.client.details(key)
            return {s["key"] for s in full.external_subtitles()} if full else set()

        def fetch():
            before = known()
            self.ctx.client.download_subtitle(key, r["key"])
            # The server fetches it in the background; wait for it to show up with the video.
            for _ in range(20):
                time.sleep(1.5)
                full = self.ctx.client.details(key)
                if not full:
                    continue
                new = [s for s in full.external_subtitles() if s["key"] not in before]
                if new:
                    sub = new[-1]
                    return sub, self.ctx.client.fetch_subtitle(sub["key"])
            return None

        def done(got):
            if not self.item or self.item.key != key:
                return
            if not got:
                self._toast("The server didn't get those subtitles. Try another one.")
                return
            sub, path = got
            if not path:
                self._toast("The server has them but won't send them right now. Try again in a moment.")
                return
            self._user_picked_sub = True
            try:
                self.video.mpv.command_async("sub-add", path, "select", r.get("title") or sub["title"], sub["lang"])
                self.video.mpv["sub-visibility"] = True
                self._toast(f"Subtitles: {r.get('title') or sub['title']}")
            except Exception as e:  # noqa: BLE001
                self._toast(f"Couldn't load them: {e}")

        def failed(e):
            if self.item and self.item.key == key:
                self._toast(f"Couldn't download: {e}")

        run_bg(fetch, done, failed)

    # ------------------------------------------------------------------ zoom (+ / - keys)

    def _zoom_levels(self) -> list[float]:
        fill = 1.0
        try:
            vw, vh = self.video.mpv["dwidth"], self.video.mpv["dheight"]
            ww, wh = max(self.video.width(), 1), max(self.video.height(), 1)
            if vw and vh:
                va, wa = vw / vh, ww / wh
                fill = max(va / wa, wa / va)
        except Exception:
            pass
        steps = [1, 1 + (fill - 1) / 3, 1 + 2 * (fill - 1) / 3, fill] if fill > 1.02 else [1, 1.1, 1.2, 1.33]
        z = steps[-1]
        while z * 1.25 <= 4.001:
            z *= 1.25
            steps.append(z)
        if steps[-1] < 4:
            steps.append(4.0)
        return steps

    def zoom(self, direction: int):
        levels = self._zoom_levels()
        cur = self.zoom_scale
        if direction == 0:
            new = 1.0
        elif direction > 0:
            # Past the last step: back to the original size.
            new = next((z for z in levels if z > cur + 0.005), 1.0)
        else:
            new = next((z for z in reversed(levels) if z < cur - 0.005), 1.0)
        self.zoom_scale = new
        try:
            import math
            self.video.mpv["video-zoom"] = math.log2(new)
            self.video.mpv["video-pan-x"] = 0
            self.video.mpv["video-pan-y"] = 0
        except Exception:
            pass

    def _reset_zoom_silently(self):
        self.zoom_scale = 1.0
        try:
            self.video.mpv["video-zoom"] = 0
            self.video.mpv["video-pan-x"] = 0
            self.video.mpv["video-pan-y"] = 0
        except Exception:
            pass

    def _popup(self, pop: QWidget, anchor: QWidget):
        self.hide_timer.stop()
        pop.adjustSize()
        g = anchor.mapToGlobal(anchor.rect().topLeft())
        x = min(g.x() + anchor.width() - pop.width(), g.x())
        pop.move(max(x, 8), g.y() - pop.height() - 10)
        pop.destroyed.connect(lambda *_: self.show_controls())
        pop.setAttribute(Qt.WA_DeleteOnClose)
        pop.show()

    def _toast(self, text: str, ms: int = 3500):
        if self.mode == "mini":
            return
        self.toast.setText(text)
        self.toast.show()
        self.toast.raise_()
        self._place_floating()
        self.toast_timer.start(ms)

    # ------------------------------------------------------------------ mpv events / polling

    def _mpv_event(self, eid: int, reason: int):
        if not self.active:
            return
        if eid == mpv.MpvEventID.END_FILE and reason == END_ERROR:
            # Couldn't open/read (no signal, server hiccup). Try again shortly.
            self._schedule_retry()
        elif eid == mpv.MpvEventID.FILE_LOADED:
            self.file_loaded = True
            self._add_external_subs()
            if self.sub_delay_ms:
                try:
                    self.video.mpv["sub-delay"] = self.sub_delay_ms / 1000
                except Exception:
                    pass
        elif eid == mpv.MpvEventID.PLAYBACK_RESTART:
            self.reloading = False

    # ------------------------------------------------------------------ reconnecting
    # When the video can't be read (connection dropped, server hiccup, network outage) or playback freezes,
    # Ice reopens the stream itself at the spot where it stopped, directly from the Plex server, and keeps
    # trying (3 s, 5 s, 10 s, 20 s, then every 30 s) until it plays again. Same as closing the player and
    # pressing Resume, only automatic. Every step goes in the log, with the player's state, so we can see why.

    RETRY_WAITS = [3, 5, 10, 20, 30]
    FROZEN_WITH_DATA = 8.0     # not paused, video downloaded ahead, yet the picture doesn't move
    NO_DATA = 45.0             # waiting for video and nothing has arrived for this long (the relay retries meanwhile)
    SLOW_LIMIT = 90.0          # waiting for video this long even though bits trickle in
    START_LIMIT = 30.0         # a video that hasn't started this long after opening is reopened (4 tries, then error)

    def _rebase_url(self, old: str) -> Optional[str]:
        """The relay lost the server: the same video on whichever server address answers now."""
        c = self.ctx.client
        s = c.server
        if not s:
            return None
        cur = next((u for u in (s.get("allURIs") or []) + [s["baseURL"]] if old.startswith(u)), None)
        base = c.reachable_base()
        if not cur or not base or base == cur:
            return None
        return base + old[len(cur):]

    def _schedule_retry(self, why: str = "couldn't read the video"):
        """Reopen at the current spot after a short wait (longer each time it fails)."""
        if self.retry_timer.isActive():
            return
        if not self.has_played:
            self.failures += 1
            if self.failures >= 4:
                if getattr(self, "live", False):
                    self._fatal("This channel couldn't be played.\nIt may be off the air, or the provider is busy.")
                else:
                    self._explain_failure()
                return
        wait = self.RETRY_WAITS[min(self._reconnects, len(self.RETRY_WAITS) - 1)]
        self._reconnects += 1
        self._stuck_since = self._stuck_since or time.monotonic()
        log.warn(f"RECONNECT #{self._reconnects} in {wait} s: {why} at {time_str(self.cur)}. {self._state_line()}")
        self.reloading = True
        self.retry_timer.start(wait * 1000)

    def _retry(self):
        if self.active and self.item and getattr(self, "live", False):
            self._last_reopen = time.monotonic()
            self._open(0, direct=True)
            return
        if self.active and self.item:
            log.info(f"Reopening the stream at {time_str(self.cur)} (straight from the server, {self.ctx.client.address_line()})")
            self._last_reopen = time.monotonic()
            self._open(self.cur, direct=True)

    def _stall_reset(self):
        self._stall_pos = None
        self._stall_since = time.monotonic()
        self._reconnects = 0
        self._stuck_since = None
        self._last_reopen = 0.0

    def _watch_stall(self, t, paused, seeking, now):
        if t is not None and (not self.reloading or self.retry_timer.isActive()) and (self._stall_pos is None or abs(float(t) - self._stall_pos) > 0.05):
            if self._stall_pos is not None and self._stuck_since:
                log.info(f"Playing again at {time_str(float(t))} after {now - self._stuck_since:.0f} s"
                         + (f" and {self._reconnects} reconnect(s)" if self._reconnects else ""))
            if self.retry_timer.isActive():
                self.retry_timer.stop()      # it came back by itself: no need to reopen
                self.reloading = False
            self._stall_pos = float(t)
            self._stall_since = now
            self._reconnects = 0
            self._stuck_since = None
            return
        if (not self.has_played and not paused and self.item is not None and not self.retry_timer.isActive()
                and now - getattr(self, "_opened_at", now) > self.START_LIMIT):
            # Never started: the relay would keep retrying forever and the spinner would never end. Reopen,
            # and after a few tries show the error (your resume spot is kept: nothing was watched).
            self._opened_at = now
            self._schedule_retry(f"hasn't started after {self.START_LIMIT:.0f} s")
            return
        should_play = (self.has_played and not paused and not self.switching and not self.finishing
                       and not self.dragging and self.item is not None)
        if not should_play:
            self._stall_since = now
            return
        if self.retry_timer.isActive():
            return      # a reconnect is already on its way
        stuck = now - self._stall_since
        since_reopen = now - self._last_reopen
        no_data = now - self.last_data
        if self.reloading and since_reopen < 25:
            return      # give the reopen time to connect
        if self.reloading:
            self._schedule_retry("reopening hasn't started playing")
        elif self.buffered >= 3 and stuck > self.FROZEN_WITH_DATA:
            self._schedule_retry(f"FROZEN {stuck:.0f} s with {self.buffered:.0f} s of video downloaded")
        elif self.buffered < 3 and stuck > self.NO_DATA and no_data > self.NO_DATA:
            self._schedule_retry(f"no video data for {no_data:.0f} s (connection lost?)")
        elif self.buffered < 3 and stuck > self.SLOW_LIMIT:
            self._schedule_retry(f"waiting {stuck:.0f} s for video on a slow connection")

    # ------------------------------------------------------------------ log helpers

    def _state_line(self) -> str:
        g = self._prop
        cache = g("demuxer-cache-state", {}) or {}
        return (f"[pos {time_str(self.cur)} · loaded {self.buffered:.0f}s · "
                f"dl {(g('cache-speed') or 0) * 8 / 1e6:.1f} Mbps · paused {g('pause')} · waiting-for-data {g('paused-for-cache')} · "
                f"idle {g('core-idle')} · seeking {g('seeking')} · eof {g('eof-reached')} · cache-eof {cache.get('eof')} · "
                f"underrun {cache.get('underrun')} · audio {g('audio-codec-name')}/{self.audio_device} · "
                f"offline {self.offline}]")

    def _frames_line(self) -> str:
        g = self._prop
        scr = self.screen() or QApplication.primaryScreen()
        win = self.window()
        return (f"[video {g('container-fps') or 0:.3f} fps · screen {scr.refreshRate() if scr else 0:.2f} Hz "
                f"({scr.name() if scr else '?'}) · mpv display {g('display-fps') or 0:.2f} Hz · "
                f"dropped {g('frame-drop-count') or 0} · decoder dropped {g('decoder-frame-drop-count') or 0} · "
                f"delayed {g('vo-delayed-frame-count') or 0} · mistimed {g('mistimed-frame-count') or 0} · "
                f"av {(g('avsync') or 0) * 1000:+.0f} ms · decoder {g('hwdec-current') or 'software'} · "
                f"sync {g('video-sync')} · {'full screen' if win and win.isFullScreen() else 'window'} "
                f"{self.video.width()}x{self.video.height()} · gpu {getattr(self.video, 'renderer', '') or '?'}]")

    def _log_tick(self, paused, pfc, buffering, now):
        st = (bool(paused), bool(pfc), bool(buffering), bool(self.offline), self.mode)
        if st != self._log_state:
            if self._log_state is not None or st[2]:
                what = []
                if st[0]:
                    what.append("paused")
                if st[1]:
                    what.append("waiting for data")
                elif st[2]:
                    what.append("loading")
                if st[3]:
                    what.append("NO SIGNAL")
                log.info(f"state: {', '.join(what) or 'playing'} ({self.mode}) {self._state_line()}")
            self._log_state = st
        if self.has_played and now >= self._beat_at:
            beat = float(os.environ.get("ICE_BEAT_SECS", 60))  # set ICE_BEAT_SECS=5 for the detailed test log
            self._beat_at = now + beat
            g = self._prop
            cnt = {k: int(g(k) or 0) for k in ("frame-drop-count", "decoder-frame-drop-count",
                                                 "vo-delayed-frame-count", "mistimed-frame-count")}
            cnt["underruns"] = MpvWidget.underruns
            prev = getattr(self, "_beat_prev", None) or cnt
            d = {k: cnt[k] - prev[k] for k in cnt}
            self._beat_prev = cnt
            scr = self.screen() or QApplication.primaryScreen()
            v = self.video
            stalls, stall_max = self._stalls, self._stall_ms_max
            log.info(
                f"frames +{d['frame-drop-count']} dropped (total {cnt['frame-drop-count']}) · "
                f"+{d['decoder-frame-drop-count']} decoder dropped ({cnt['decoder-frame-drop-count']}) · "
                f"+{d['vo-delayed-frame-count']} delayed ({cnt['vo-delayed-frame-count']}) · "
                f"+{d['mistimed-frame-count']} mistimed ({cnt['mistimed-frame-count']}) · "
                f"av {(g('avsync') or 0) * 1000:+.0f} ms · video {g('container-fps') or 0:.3f} fps · "
                f"screen {scr.refreshRate() if scr else 0:.2f} Hz · mpv display {g('display-fps') or 0:.2f} Hz · "
                f"display sync active {g('display-sync-active')} · sync {g('video-sync')} · "
                f"sound underruns +{d['underruns']} ({cnt['underruns']}) · sound {self.audio_device or '?'} "
                f"buffer {getattr(self, '_audio_buffer', 0.2):.1f}s · device check slowest {self._dev_ms_max:.0f} ms "
                f"({self._dev_ms_n}) · loaded ahead {self.buffered:.0f}s · report swaps "
                f"{'on' if v.report_swap else 'off'} ({v.swaps}) · wait for frame time {'on' if v.block_target else 'off'} · "
                f"slowest render {v.render_ms_max:.0f} ms · window stalls >30ms {stalls} (worst {stall_max:.0f} ms) · "
                f"memory cleanups {GC_STATS['n']} ({GC_STATS['full']} full), slowest {GC_STATS['max']:.0f} ms "
                f"({'tuned' if self.ctx.settings['gcTuned'] else 'normal'}) · "
                f"{'paused' if g('pause') else 'playing'}"
                + ("  ←" if d['frame-drop-count'] or d['vo-delayed-frame-count'] or d['underruns'] else ""))
            v.render_ms_max = 0.0
            GC_STATS.update(max=0.0, n=0, full=0)
            self._stalls, self._stall_ms_max = 0, 0.0
            self._dev_ms_max = 0.0
            self._dev_ms_n = 0

    def _prop(self, name, default=None, fresh=False):
        """Player status. Asking mpv directly makes the window wait until mpv's core is free — the log showed
        that wait reaching 120-250 ms (frozen picture, dropped frames). With asyncProps on, mpv sends each
        value as it changes (on its own thread) and this just reads the latest one."""
        if fresh or not getattr(self, "_async", self.ctx.settings["asyncProps"]):
            # fresh: a menu you just opened needs the value now (a one-off read on a click, not every tick)
            try:
                v = self.video.mpv._get_property(name)
                return default if v is None else v
            except Exception:
                return default
        cache = self.__dict__.setdefault("_pcache", {})
        if name not in cache:
            cache[name] = None      # mpv sends the current value right after this (no waiting on it here)
            try:
                self.video.mpv.observe_property(name, self._prop_changed)
            except Exception as e:  # noqa: BLE001
                log.warn(f"can't watch {name}: {e}")
        v = cache.get(name)
        return default if v is None else v

    def _prop_changed(self, name, value):
        self._pcache[name] = value      # called on mpv's event thread; a dict write is safe

    def _tick(self):
        if not self.active or not self.item:
            return
        t = self._prop("time-pos")
        if t is not None and not self.reloading:
            self.cur = float(t)
        d = self._prop("duration")
        if d:
            self.dur = float(d)
        paused = bool(self._prop("pause", False))
        pfc = bool(self._prop("paused-for-cache", False))
        seeking = bool(self._prop("seeking", False))
        idle = bool(self._prop("core-idle", False))
        eof = bool(self._prop("eof-reached", False))
        state = self._prop("demuxer-cache-state", {}) or {}

        cache_end = state.get("cache-end")
        self.buffered = max(0.0, float(cache_end) - self.cur) if cache_end is not None else 0.0
        # "eof" is also set when the connection dies, so only trust it if we really reached the end.
        stream_done = bool(state.get("eof")) and cache_end is not None and self.dur > 0 \
            and float(cache_end) >= self.dur - 3

        # Is data still arriving? (mpv's speed reading freezes when data stops, so watch the
        # downloaded range grow instead.) If not, and the cache isn't simply full, we've lost signal.
        now = time.monotonic()
        full = self.buffered >= self.readahead - 15 or (
            self.live and (state.get("fw-bytes") or 0) >= getattr(self, "live_max", 1 << 60) * 0.97)
        progress = (state.get("fw-bytes"), cache_end)
        if progress != getattr(self, "_last_progress", None) or stream_done or full or paused:
            self.last_data = now
        self._last_progress = progress
        self.offline = (now - self.last_data) > 6

        self._watch_stall(t, paused, seeking, now)
        playing_now = t is not None and not paused and not idle and not pfc
        # Keep the screen on (no screen saver / display sleep) while a video plays; let it sleep when paused.
        # A paused live channel is still being saved, so then only the display may sleep, not the PC.
        self._keep_awake(not paused, system=self.live)
        if self.stats.isVisible():
            self._update_stats()
        if playing_now and not seeking:
            if not self.has_played:
                self.has_played = True
                log.info(f"Started playing at {time_str(self.cur)} {self._frames_line()}")
                self._add_external_subs()
            self.failures = 0

        buffering = (pfc or seeking or (not paused and idle and not eof) or self.reloading or t is None
                     or self.switching)
        # A jump that lands at once shouldn't flash the spinner; one that has to load still shows it.
        self.spinner.setVisible(buffering and now >= self._quiet_until)
        if buffering:
            self.spinner.raise_()
        self.buffering = buffering
        self._log_tick(paused, pfc, buffering, now)

        if (self.offline or self._reconnects) and buffering and getattr(self, "live", False):
            self.status.setText("No signal" if not self._reconnects else f"Reconnecting to the channel… (try {self._reconnects})")
            self.status.show()
            self.signal_pill.hide()
        elif (self.offline or self._reconnects) and buffering:
            self.status.setText("No signal — will pick up where it left off" if not self._reconnects else
                                f"Reconnecting… (try {self._reconnects}) — will pick up where it left off")
            self.status.show()
            self.signal_pill.hide()
        elif self.offline:
            self.status.hide()
            self.signal_pill.setText(f"No signal · playing from {time_str(self.buffered)} saved")
            self.signal_pill.show()
        else:
            self.status.hide()
            self.signal_pill.hide()
        if self.mode == "mini":
            self.status.hide()
            self.signal_pill.hide()

        if getattr(self, "live", False):
            if eof and not self.reloading:
                self._schedule_retry("the channel's stream ended")
            self._keep_subs_off()
            self._prefer_english_audio()
            self._sync_ui()
            self._set_play_icon(not paused, buffering)
            if now - getattr(self, "_live_info_at", 0) > 15:
                self._live_info_at = now
                self._set_info(self.item.title, self._live_line())
            self._live_tick(state, paused, full, buffering)
            self._place_floating()
            return

        # Reached the end of what was downloaded before the real end (connection gave out).
        if eof and not self.finishing:
            if self.dur and self.cur < self.dur - 20:
                if not self.reloading:
                    self._schedule_retry()
            else:
                self._finished()
                return

        self._keep_subs_off()
        self._prefer_english_audio()
        self._sync_ui()
        self._preload_next(stream_done)
        self._update_markers()
        self._set_play_icon(not paused, buffering)
        if not self.dragging:
            self.scrub.set_state(self.cur, self.buffered, self.dur)
        loaded = f"   ·   {time_str(self.buffered)} loaded" if self.buffered > 1 else ""
        self.time_lbl.setText(f"{time_str(self.cur)} / {time_str(self.dur)}{loaded}")
        self._place_floating()

    def _report(self):
        if not self.active or not self.item or self.offline or getattr(self, "live", False):
            return
        item, t, d = self.item, self.cur, self.dur
        st = "paused" if self._prop("pause", False) else "playing"
        run_bg(lambda: self.ctx.client.report_timeline(item, st, int(t * 1000), int(d * 1000)))

    def _finished(self):
        """Reached the real end of the file."""
        self.finishing = True
        item, d = self.item, self.dur
        client = self.ctx.client
        go_next = self.next_item if not self.up_next_cancelled else None
        self.up_next.hide()

        def wrap_up():
            client.report_timeline(item, "stopped", int(d * 1000), int(d * 1000))
            client.mark_watched(item.key); vstore.drop(item.key)
            if go_next is None and not self.up_next_cancelled:
                return client.episode_after(item)
            return go_next

        def next_up(nxt):
            if not self.active:
                return
            self.ctx.data_changed.emit()
            if nxt:
                self.spinner.show()
                self._load(nxt, from_start=True)
            else:
                self.item = None  # already reported
                self.stop()

        run_bg(wrap_up, next_up, lambda e: self.stop())

    # ------------------------------------------------------------------ controls

    def toggle_pause(self):
        if not self.active:
            return
        m = self.video.mpv
        m.pause = not m.pause
        self.user_paused = bool(m.pause)
        log.info(f"You {'paused' if m.pause else 'pressed play'} at {time_str(self.cur)}"
                 + (f" ({time_str(self._live_behind())} behind live)" if self.live else ""))
        self._set_play_icon(not m.pause)
        self._report()
        self.show_controls()

    # -- Live TV: pausing, going back, catching up ---------------------------------
    # The player keeps what the channel sent in memory. "Behind live" is how much of that lies ahead of the
    # spot on screen, less the few seconds every channel is ahead by itself (_live_base).

    def _live_margin(self) -> float:
        b = getattr(self, "_live_base", None)
        return b if b is not None else max(3.0, min(self.buffered, 20.0))

    def _live_behind(self) -> float:
        return max(0.0, self.buffered - self._live_margin())

    def _live_tick(self, state: dict, paused: bool, full: bool, buffering: bool):
        if self._live_base is None and self.has_played and not self.reloading and (
                paused or time.monotonic() - self._live_opened > 10):
            self._live_base = self._live_margin()
        behind = self._live_behind()
        late = behind > 4
        if paused:
            fw = state.get("fw-bytes") or 0
            room = ""
            if full:
                room = "   ·   memory full, no longer saving"
                if not self._live_full:
                    self._live_full = True
                    log.info(f"Live pause: memory full at {time_str(behind)} behind live")
                    self._toast("The pause limit is reached. What comes now isn't saved.", 8000)
            elif self.buffered > 20 and fw:
                left = (self.live_max - fw) / (fw / self.buffered)
                room = f"   ·   room for {int(left // 60)} min more" if left >= 60 else "   ·   almost full"
            self.time_lbl.setText(f"Paused   ·   {time_str(behind)} behind live{room}")
        else:
            self._live_full = False
            self.time_lbl.setText(f"{time_str(behind)} behind live" if late else "● LIVE")
        show = late and self.controls_shown and self.mode != "mini"
        if show != self.live_btn.isVisibleTo(self.live_btn.parentWidget()):
            self.live_btn.setVisible(show)
            if show:
                self.live_btn.raise_()

    def _live_seek(self, t: float, why: str):
        """To `t`, kept inside what is saved; never closer to live than the channel normally runs."""
        state = self._prop("demuxer-cache-state", {}, fresh=True) or {}
        end = state.get("cache-end")
        ranges = state.get("seekable-ranges") or []
        if end is None or not ranges:
            return
        here = next((r for r in ranges if r["start"] - 1 <= self.cur <= r["end"] + 1), ranges[-1])
        last = max(float(end) - self._live_margin(), here["start"])
        if t >= last and self.cur >= last - 1:
            self._toast("You're at live", 1500)
            return
        if t < here["start"] and self.cur <= here["start"] + 2:
            self._toast("That's as far back as it goes", 1500)
            return
        t = min(max(t, here["start"] + 0.2), last)
        log.info(f"Live: {why} {time_str(self.cur)} → {time_str(t)} ({time_str(max(0, end - t - self._live_margin()))} behind live)")
        self.cur = t
        self.buffered = max(0.0, float(end) - t)
        try:
            self.video.mpv.command("seek", f"{t:.3f}", "absolute+exact")
        except Exception as e:  # noqa: BLE001
            log.info(f"Live: seek failed ({e})")
        self._jumped()

    def go_live(self):
        if not self.active or not self.live:
            return
        if self._live_behind() > 1:
            self._live_seek(float("inf"), "go to live")
        if self._prop("pause", False, fresh=True):
            self.toggle_pause()

    def skip(self, secs: float):
        if self.live:
            if self.active:
                self._live_seek(self.cur + secs, f"skip {secs:+.0f} s")
            return
        self.seek(self.cur + secs)

    def seek(self, t: float):
        if not self.active or not self.item or self.live:
            return
        t = max(0.0, min(t, self.dur - 2 if self.dur else t))
        log.info(f"Seek {time_str(self.cur)} → {time_str(t)}")
        self.cur = t
        try:
            self.video.mpv.command("seek", f"{t:.3f}", "absolute+exact")
        except Exception:
            pass
        self.scrub.set_state(self.cur, self.buffered, self.dur)
        self._jumped()

    def _dragging(self, on):
        self.dragging = on
        if on:
            self.hide_timer.stop()
        else:
            self.show_controls()

    def _volume_changed(self, v):
        m = self.video.mpv
        m.volume = v
        if v > 0 and m.mute:
            m.mute = False
        self.ctx.settings["volume"] = v
        self._update_mute_icon()

    def change_volume(self, delta):
        self.vol.setValue(max(0, min(100, self.vol.value() + delta)))
        self._show_volume()

    def _show_volume(self):
        """Volume changed with a key or the wheel: the small bar at the side, unless the big one is up anyway."""
        if self.mode == "mini" or (self.controls_shown and self.vol.isVisible()):
            self.show_controls()
            return
        self.vol_bar.flash(self.vol.value(), bool(self.video.mpv.mute))
        self._place_floating()
        self._sync_ui()

    def _jumped(self):
        """A jump: nothing appears on the picture, but controls that are already up stay a bit longer."""
        self._quiet_until = time.monotonic() + 1.0
        if self.controls_shown:
            self.show_controls()

    def _mouse_moved(self) -> bool:
        """Really moved since the controls went away? Windows also reports a move when something appears under it."""
        if self.controls_shown or self._mouse_at is None:
            return True
        return (QCursor.pos() - self._mouse_at).manhattanLength() >= 3

    def toggle_mute(self):
        m = self.video.mpv
        m.mute = not m.mute
        self.ctx.settings["muted"] = bool(m.mute)
        self._update_mute_icon()
        self._show_volume()

    def _update_mute_icon(self):
        muted = bool(self.video.mpv.mute) or self.vol.value() == 0
        self.mute_btn.setIcon(theme.icon("mute" if muted else "volume", "white", 22))

    def _set_play_icon(self, playing: bool, buffering: bool = False):
        name = "pause" if playing else "play"
        if getattr(self, "_icon_state", None) != name:
            self._icon_state = name
            self.play_btn.setIcon(theme.icon(name, "white", 30))

    def set_fullscreen_icon(self, fs: bool):
        self.fs_btn.setIcon(theme.icon("unfullscreen" if fs else "fullscreen", "white", 22))

    def _show_tracks(self):
        tracks = self._prop("track-list", [], fresh=True) or []
        menu = QMenu(self)
        audio = [t for t in tracks if t.get("type") == "audio"]
        subs = [t for t in tracks if t.get("type") == "sub"]

        def name(t):
            bits = [t.get("title"), (t.get("lang") or "").upper() or None, (t.get("codec") or "").upper() or None]
            ch = t.get("demux-channel-count")
            if ch:
                bits.append({1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}.get(ch, f"{ch} ch"))
            if t.get("forced"):
                bits.append("Forced")
            if t.get("external"):
                bits.append("File")
            seen, out = set(), []
            for b in bits:
                if b and b.lower() not in seen:
                    seen.add(b.lower())
                    out.append(b)
            return "  ·  ".join(out) or f"Track {t.get('id')}"

        def add_section(title, items, prop, allow_off):
            hdr = menu.addAction(title)
            hdr.setEnabled(False)
            group = QActionGroup(menu)
            if allow_off:
                a = menu.addAction("Off")
                a.setCheckable(True)
                a.setChecked(not any(t.get("selected") for t in items))
                a.triggered.connect(lambda: self._set_track(prop, "no"))
                group.addAction(a)
            for t in items:
                a = menu.addAction(name(t))
                a.setCheckable(True)
                a.setChecked(bool(t.get("selected")))
                a.triggered.connect(lambda _=False, i=t.get("id"): self._set_track(prop, i))
                group.addAction(a)

        if audio:
            add_section("Audio", audio, "aid", False)
            menu.addSeparator()
        add_section("Subtitles", subs, "sid", True)
        menu.addSeparator()
        find = menu.addAction("Search for subtitles…")
        find.triggered.connect(lambda: QTimer.singleShot(0, self._show_sub_search))
        timing = menu.addAction("Subtitle timing…" + (f"  ({self.sub_delay_ms:+d} ms)" if self.sub_delay_ms else ""))
        timing.triggered.connect(lambda: QTimer.singleShot(0, self._show_sub_timing))
        self.hide_timer.stop()
        menu.adjustSize()
        g = self.tracks_btn.mapToGlobal(self.tracks_btn.rect().topLeft())
        menu.exec(g - QPoint(menu.sizeHint().width() - self.tracks_btn.width(), menu.sizeHint().height() + 10))
        self.show_controls()

    _awake = False
    _awake_state = (False, False)

    def _keep_awake(self, on: bool, system: bool = False):
        """Windows: stop the display from sleeping / the screen saver while a video is playing.
        system: when not `on`, still keep the PC itself from going to sleep."""
        if sys.platform != "win32" or (on, system) == PlayerPage._awake_state:
            return
        PlayerPage._awake = on
        PlayerPage._awake_state = (on, system)
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x1, 0x2
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ((ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED) if on else
                                 ES_SYSTEM_REQUIRED if system else 0))
        except Exception:
            pass

    @staticmethod
    def video_playing_now() -> bool:
        return PlayerPage._awake

    def _update_stats(self):
        """Playback info (press I): what the player is doing, for tracking down stutters."""
        g = lambda k, d=None: self._prop(k, d)  # noqa: E731
        vp = g("video-params", {}) or {}
        out = g("video-out-params", {}) or {}
        fps = g("container-fps") or 0
        scr = self.screen() or QApplication.primaryScreen()
        disp = scr.refreshRate() if scr else 0
        cache = g("demuxer-cache-state", {}) or {}
        speed = (g("cache-speed") or 0) * 8 / 1e6
        lines = [
            f"Video  {vp.get('w', '?')}×{vp.get('h', '?')}  {g('video-codec') or g('video-format') or '?'}  {fps:.3f} fps",
            f"Audio  {g('audio-codec-name') or '?'}  {g('audio-params/channel-count') or '?'} ch",
            f"Decoder  {'hardware (' + str(g('hwdec-current')) + ')' if g('hwdec-current') not in (None, '', 'no') else 'software'}",
            f"Display  {disp:.2f} Hz  ·  output {out.get('w', '?')}×{out.get('h', '?')}",
            f"Dropped frames  {g('frame-drop-count') or 0} (player)  ·  {g('decoder-frame-drop-count') or 0} (decoder)",
            f"Delayed frames  {g('vo-delayed-frame-count') or 0}",
            f"Loaded ahead  {time_str(self.buffered)}  ·  {speed:.1f} Mbps download",
            f"Video bitrate  {(g('video-bitrate') or 0) / 1e6:.1f} Mbps",
            f"Graphics  {getattr(self.video, 'renderer', '') or '?'}"
            + (f"  ·  {g('current-vo') or '?'} / {g('current-gpu-context') or '?'}" if self.native else "  ·  OpenGL"),
            "Press I to hide",
        ]
        self.stats.setText("\n".join(lines))
        self.stats.adjustSize()
        self.stats.move(24, 24)

    def _keep_subs_off(self):
        """Subtitles stay off unless you turn one on in Ice. (Files can mark a track as default, and the
        player would show it; Plex doesn't.) Checked on every tick, so nothing can switch one on behind us."""
        if self._user_picked_sub or not self.file_loaded:
            return
        try:
            if self._prop("sid", "no") not in (False, None, "no"):     # not a direct read: those freeze the window
                self.video.mpv["sid"] = "no"
        except Exception:
            pass

    def _reopen_sid(self) -> str:
        if not self.file_loaded and not self.has_played:
            return "no"
        try:
            cur = self.video.mpv["sid"]
        except Exception:
            cur = None
        if isinstance(cur, int) and not isinstance(cur, bool) and cur <= getattr(self, "_embedded_subs", 0):
            return str(cur)
        return "no"

    def _prefer_english_audio(self):
        """Backup for alang: for the first seconds of a video, switch to an English audio track if the file
        started on another language and has one (unless you picked a track yourself)."""
        if self._user_picked_audio or not self.file_loaded or self._audio_checked_until < time.monotonic():
            return
        try:
            tracks = [t for t in (self._prop("track-list", []) or []) if t.get("type") == "audio"]
        except Exception:
            return
        def english(t):
            lang = (t.get("lang") or "").lower()
            title = (t.get("title") or "").lower()
            return lang in ("en", "eng", "english") or (not lang and "english" in title)
        cur = next((t for t in tracks if t.get("selected")), None)
        if cur is None or english(cur):
            return
        en = next((t for t in tracks if english(t) and "commentary" not in (t.get("title") or "").lower()), None)
        if en:
            try:
                self.video.mpv["aid"] = en["id"]
            except Exception:
                pass

    def _set_track(self, prop, value):
        if prop == "aid":
            self._user_picked_audio = True
        if prop == "sid":
            self._user_picked_sub = True
        try:
            self.video.mpv[prop] = value
        except Exception:
            pass

    # ------------------------------------------------------------------ show / hide controls

    def show_controls(self):
        if not self.controls_shown:
            self.controls_shown = True
            for w in self.controls:
                if w is self.close_btn and self.mode == "mini":
                    continue
                if w is self.scrub and self.live:
                    continue
                w.show()
                w.raise_()
            for w in (self.skip_btn, self.live_btn, self.up_next, self.spinner, self.status, self.signal_pill, self.toast,
                      self.error_box):
                w.raise_()
            self._place_floating()
        if self.mode == "mini":
            # The picture sits on top of the bar in the mini player (so it's clickable and not dimmed).
            self.video.raise_()
            self.spinner.raise_()
        self.unsetCursor()
        self._vt.unsetCursor()
        self._set_mpv_cursor(True)
        self._sync_ui()
        self.hide_timer.start(self.HIDE_AFTER_MS)

    def hide_controls(self):
        if self.error_box.isVisible() or self.mode == "mini":
            return
        self.hide_timer.stop()
        self.controls_shown = False
        self._mouse_at = QCursor.pos()
        for w in self.controls:
            w.hide()
        self._hide_hint()
        self.scrub.tip.hide()
        self.setCursor(Qt.BlankCursor)
        self._vt.setCursor(Qt.BlankCursor)
        self._set_mpv_cursor(False)
        self._place_floating()
        self._sync_ui()

    def _auto_hide(self):
        if not self.active or self.dragging or self.error_box.isVisible() or self.mode == "mini":
            return
        if self._prop("pause", False):
            return
        over = QApplication.widgetAt(QCursor.pos())
        if over is not None and over is not self.video and any(
                over is c or c.isAncestorOf(over) for c in (self.bar, self.scrub, self.close_btn)):
            self.hide_timer.start(self.HIDE_AFTER_MS)
            return
        self.hide_controls()

    # ------------------------------------------------------------------ input

    def _single_click(self):
        """One click on the picture: pause/play if that's turned on in Settings, else show/hide the bar."""
        if self.ctx.settings["tapToPause"]:
            self.toggle_pause()
        elif self.controls_shown:
            self.hide_controls()
        else:
            self.show_controls()

    def _show_hint(self, w: QWidget):
        text = w.toolTip()
        if not text or not w.isVisible():
            return
        self._hint_for = w
        self.hint.setText(text)
        self.hint.adjustSize()
        top_left = w.mapTo(self, QPoint(0, 0))
        x = top_left.x() + (w.width() - self.hint.width()) // 2
        x = max(8, min(x, self.width() - self.hint.width() - 8))
        y = top_left.y() - self.hint.height() - 8
        if y < 8:
            y = top_left.y() + w.height() + 8
        self.hint.move(x, y)
        self.hint.show()
        self.hint.raise_()

    def _hide_hint(self, w=None):
        if w is None or w is self._hint_for:
            self.hint.hide()
            self._hint_for = None

    def eventFilter(self, obj, e):
        t0 = e.type()
        if t0 == QEvent.ToolTip and obj is not self.video:
            # Never let a native tooltip window appear over the video.
            if isinstance(obj, QWidget):
                self._show_hint(obj)
            return True
        if t0 in (QEvent.Leave, QEvent.Hide, QEvent.MouseButtonPress) and obj is self._hint_for:
            self._hide_hint(obj)
        if self.ui is not self and obj is self.window():
            if t0 in (QEvent.Move, QEvent.Resize, QEvent.WindowStateChange, QEvent.Show, QEvent.Hide,
                      QEvent.ActivationChange):
                QTimer.singleShot(0, self._sync_ui)
            return False
        if obj not in (self._vt, self.info):
            return False
        if self.mode == "mini" and obj in (self._vt, self.info):
            # Mini player: click the picture or the title to open the full player.
            if e.type() == QEvent.MouseButtonPress and e.button() == Qt.LeftButton:
                self.expand()
                return True
            if e.type() == QEvent.MouseButtonDblClick:
                return True
            if obj is self._vt and e.type() == QEvent.Wheel:
                self.change_volume(5 if e.angleDelta().y() > 0 else -5)
                return True
            return False
        if obj is self._vt:
            t = e.type()
            if t == QEvent.MouseMove:
                if self._mouse_moved():
                    self.show_controls()
            elif t == QEvent.MouseButtonPress and e.button() == Qt.LeftButton:
                self.click_timer.start()
            elif t == QEvent.MouseButtonDblClick and e.button() == Qt.LeftButton:
                self.click_timer.stop()
                self.toggle_fullscreen.emit()
                return True
            elif t == QEvent.Wheel:
                self.change_volume(5 if e.angleDelta().y() > 0 else -5)
                return True
        return super().eventFilter(obj, e)

    def mouseMoveEvent(self, e):
        if self._mouse_moved():
            self.show_controls()

    def keyPressEvent(self, e):
        k = e.key()
        shift = bool(e.modifiers() & Qt.ShiftModifier)
        if k in (Qt.Key_Space, Qt.Key_K, Qt.Key_MediaPlay, Qt.Key_MediaTogglePlayPause, Qt.Key_MediaPause):
            self.toggle_pause()
        elif k in (Qt.Key_Left, Qt.Key_J):
            self.skip(-10)
        elif k in (Qt.Key_Right, Qt.Key_L):
            self.skip(10)
        elif k in (Qt.Key_PageUp, Qt.Key_PageDown) and getattr(self, "live", False):
            self.channel_step(-1 if k == Qt.Key_PageUp else 1)
        elif k == Qt.Key_End and self.live:
            self.go_live()
        elif k == Qt.Key_Up:
            self.change_volume(5)
        elif k == Qt.Key_Down:
            self.change_volume(-5)
        elif k == Qt.Key_M:
            self.toggle_mute()
        elif (k == Qt.Key_N and shift) or k == Qt.Key_MediaNext:
            self.next_episode()
        elif (k == Qt.Key_P and shift) or k == Qt.Key_MediaPrevious:
            self.previous()
        elif k == Qt.Key_S and self.skip_btn.isVisible():
            self._skip_marker()
        elif k in (Qt.Key_F, Qt.Key_F11):
            self.toggle_fullscreen.emit()
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            self.zoom(1)
        elif k in (Qt.Key_Minus, Qt.Key_Underscore):
            self.zoom(-1)
        elif k == Qt.Key_0:
            self.zoom(0)
        elif k == Qt.Key_T:
            if shift:
                if getattr(self, "_test", None):
                    self._stop_smooth_test("Test stopped — settings put back")
            else:
                self.start_smooth_test()
        elif k == Qt.Key_I:
            self.stats.setVisible(not self.stats.isVisible())
            if self.stats.isVisible():
                self._update_stats()
                self.stats.raise_()
        elif k in (Qt.Key_Escape, Qt.Key_Back):
            # Pause and drop to the mini player (it leaves full screen too).
            if self.mode == "full":
                self.minimize()
        elif k == Qt.Key_MediaStop:
            self.stop()
        else:
            super().keyPressEvent(e)
