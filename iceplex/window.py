"""Main window: sidebar, page navigation, and the player."""
from __future__ import annotations

import os
import sys
from typing import Optional

from PySide6.QtCore import QByteArray, QEvent, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (QButtonGroup, QHBoxLayout, QLabel, QMainWindow, QPushButton, QStackedWidget,
                               QToolButton, QVBoxLayout, QWidget, QApplication, QLineEdit)

from . import theme
from .config import Settings
from .pages import (HomePage, LibrariesPage, SearchPage, ServerPage, SettingsPage, SignInPage, detail_page,
                    resource_path)
from .player import MINI_H, PlayerPage
from .plex import Item, PlexClient
from .widgets import label


class Context(QObject):
    """Shared by every page: the Plex client, settings, and navigation."""
    data_changed = Signal()

    def __init__(self, window: "MainWindow"):
        super().__init__()
        self.window = window
        self.settings = Settings()
        from . import ratings
        ratings.setup(self)
        from . import vstore
        vstore.set_limit(self.settings["videoStoreGB"] or 0)
        self.client = PlexClient(self.settings["clientIdentifier"])
        self.client.token = self.settings["token"]
        self.client.server = self.settings["server"]
        self.client.on_server_changed = lambda s: self.settings.__setitem__("server", s)
        from . import downloads
        downloads.setup(self.client)
        from . import iptv
        iptv.setup(self.settings)
        from . import vstore
        from .util import run_bg as _run_bg
        vstore.server_id = lambda: (self.client.server or {}).get("clientIdentifier", "")
        _run_bg(vstore.drop_old_format, lambda _: None, lambda e: None)
        from .player import clear_old_stream_cache
        _run_bg(clear_old_stream_cache, lambda _: None, lambda e: None)
        self.sections: list[dict] = []
        # Spots that couldn't be sent when you stopped (no server address answered): try again every minute.
        self._pending_timer = QTimer(self)
        self._pending_timer.timeout.connect(self._send_pending)
        self._pending_timer.start(60_000)
        QTimer.singleShot(5000, self._send_pending)

    def _send_pending(self):
        if self.client._pending and self.client.server:
            from .util import run_bg
            run_bg(self.client.flush_pending, lambda left: None if left else self.data_changed.emit(),
                   lambda e: None)

    # -- account / server -------------------------------------------------
    def set_token(self, token):
        self.settings["token"] = token
        self.client.token = token

    def set_server(self, server):
        self.settings["server"] = server
        self.client.server = server
        self.sections = []

    def server_name(self) -> str:
        return (self.settings["server"] or {}).get("name", "Home")

    def forget_server(self):
        self.settings["server"] = None
        self.client.server = None
        self.sections = []
        self.window.route()

    def sign_out(self):
        self.settings["token"] = None
        self.settings["server"] = None
        self.client.token = None
        self.client.server = None
        self.sections = []
        self.window.route()

    # -- Seerr (requests) -----------------------------------------------------
    _seerr = None

    def seerr(self):
        """Seerr connection for the current address and Plex account, or None if no address is set."""
        from .seerr import Seerr
        if (self.settings["seerrUrl"] or "").strip().rstrip("/") == "http://10.66.66.1:5055":
            self.settings["seerrUrl"] = "http://10.66.66.1:5056"   # the first default had the wrong port
        url, token = (self.settings["seerrUrl"] or "").strip(), self.settings["token"]
        if not url or not token:
            return None
        if self._seerr is None or self._seerr.base != Seerr(url, token).base or self._seerr.token != token:
            self._seerr = Seerr(url, token)
        return self._seerr

    # -- libraries ------------------------------------------------------------
    def is_excluded(self, item: Item) -> bool:
        sec = item.section_id
        return bool(sec) and sec in set(self.settings["excludedSections"] or [])

    def libraries_changed(self):
        self.window.libraries_changed()

    # -- navigation -------------------------------------------------------------
    def open(self, item: Item):
        self.window.push(detail_page(self, item))

    def push(self, page: QWidget):
        self.window.push(page)

    def play(self, item: Item, from_start: bool = False):
        self.window.play(item, from_start)

    def warm(self, item: Item):
        """Info page open: get the start of the video ready so Play starts at once."""
        from .downloads import manager
        if manager.local_file(item.key):
            return          # plays from the PC's copy anyway
        try:
            self.window.player.warm(item)
        except Exception as e:  # noqa: BLE001
            print("warm:", e)

    def set_accent(self, color: str):
        self.settings["accent"] = color
        self.window.apply_accent()


class NavButton(QPushButton):
    def __init__(self, text, icon_name):
        super().__init__("   " + text)
        self.setObjectName("Nav")
        self.setCheckable(True)
        self.icon_name = icon_name
        self.setIconSize(QSize(22, 22))
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.toggled.connect(self._recolor)
        self._recolor(False)

    def _recolor(self, on):
        self.setIcon(theme.icon(self.icon_name, theme.ORANGE if on else theme.MUTED, 22))


class MainWindow(QMainWindow):
    TABS = [("Home", "home"), ("Live TV", "livetv"), ("Discover", "compass"), ("Requests", "requests"),
            ("Libraries", "grid"), ("Downloads", "download"), ("Search", "search"), ("Settings", "gear")]
    LIVETV, DISCOVER, REQUESTS, LIBRARIES, DOWNLOADS, SEARCH, SETTINGS = 1, 2, 3, 4, 5, 6, 7

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Ice")
        self.setWindowIcon(QIcon(resource_path("icon.ico")))
        self.setMinimumSize(980, 640)
        self.ctx = Context(self)
        # Windows, older OpenGL drawing only: keep a 1-pixel border in full screen. Without it the desktop
        # compositor switches a full-screen OpenGL window into an exclusive mode and the screen blacks out for a
        # moment on entering/leaving full screen and whenever a menu opens over the video. This is Qt's own
        # switch, so Qt still knows the window is full screen (changing the border behind Qt's back makes it
        # lose track: stuck in full screen, Esc does nothing). With mpv's own Direct3D window (the default)
        # the main window isn't an OpenGL window, so no border: it showed as a gray line around the picture.
        if sys.platform == "win32":
            from .player import native_video_wanted
            self.setAttribute(Qt.WA_NativeWindow)
            wh = self.windowHandle()
            if wh is not None:
                wh.setProperty("_q_has_border_in_fullscreen", not native_video_wanted(self.ctx.settings))
        self.ctx.data_changed.connect(self._data_changed)
        from . import imdb
        imdb.on_ready(self.ctx.data_changed.emit)   # fresh IMDb ratings: redraw the page with them
        imdb.start()
        theme.set_accent(self.ctx.settings["accent"])
        QApplication.instance().setStyleSheet(theme.full_stylesheet(os.path.dirname(resource_path("check.png"))))

        # The player sits on top of everything: full window when watching, or a strip along the bottom
        # (the mini player) after pressing back / Esc.
        self.root_box = QWidget()
        self.setCentralWidget(self.root_box)
        self.outer = QStackedWidget(self.root_box)   # [setup pages | main ui]

        # Main UI: sidebar + content stack
        self.main = QWidget()
        self.main.setObjectName("Root")
        h = QHBoxLayout(self.main)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        self.sidebar = QWidget()
        self.sidebar.setObjectName("Sidebar")
        self.sidebar.setFixedWidth(220)
        sv = QVBoxLayout(self.sidebar)
        sv.setContentsMargins(14, 22, 14, 18)
        sv.setSpacing(4)
        brand = QHBoxLayout()
        logo = QLabel()
        pix = QPixmap(resource_path("logo.png"))
        if not pix.isNull():
            logo.setPixmap(pix.scaled(34, 34, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        brand.addWidget(logo)
        name = label("Ice", "H2")
        brand.addWidget(name)
        brand.addStretch()
        sv.addLayout(brand)
        sv.addSpacing(22)
        self.nav = QButtonGroup(self)
        self.nav.setExclusive(True)
        self.nav_buttons = []
        for i, (text, ic) in enumerate(self.TABS):
            b = NavButton(text, ic)
            self.nav.addButton(b, i)
            self.nav_buttons.append(b)
            sv.addWidget(b)
        self.nav.idClicked.connect(self.switch_tab)
        sv.addStretch()
        self.server_lbl = label("", "Muted")
        sv.addWidget(self.server_lbl)
        h.addWidget(self.sidebar)

        content = QWidget()
        cv = QVBoxLayout(content)
        cv.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget()
        cv.addWidget(self.stack)
        self.back_btn = QToolButton(content)
        self.back_btn.setIcon(theme.icon("back", "white", 26))
        self.back_btn.setIconSize(QSize(26, 26))
        self.back_btn.setToolTip("Back (Alt+←)")
        self.back_btn.setCursor(Qt.PointingHandCursor)
        self.back_btn.setFixedSize(44, 44)
        self.back_btn.setStyleSheet("QToolButton { background: rgba(20,20,26,0.75); border-radius: 22px; }"
                                    "QToolButton:hover { background: rgba(60,60,70,0.9); }")
        self.back_btn.clicked.connect(self.back)
        self.back_btn.move(16, 16)
        self.back_btn.hide()
        h.addWidget(content, 1)

        self.main_layout = h
        self.player = PlayerPage(self.ctx, self.root_box)
        self.player.closed.connect(self._player_closed)
        self.player.stopped_at.connect(self._progress_moved)
        self.player.toggle_fullscreen.connect(self.toggle_fullscreen)
        self.player.mode_changed.connect(self._player_mode)
        self.player.hide()

        self.setup_holder = QWidget()
        QVBoxLayout(self.setup_holder).setContentsMargins(0, 0, 0, 0)

        self.outer.addWidget(self.setup_holder)
        self.outer.addWidget(self.main)
        self.root_box.installEventFilter(self)

        self.history: list[QWidget] = []
        self.tab_roots: dict[int, QWidget] = {}
        self.current_tab = 0
        self._was_maximized = False
        self._fs_by_player = False

        QShortcut(QKeySequence("Alt+Left"), self, activated=self.back)
        QShortcut(QKeySequence("Ctrl+F"), self, activated=lambda: self.switch_tab(self.SEARCH))
        QApplication.instance().installEventFilter(self)

        self._restore_geometry()
        self.route()

    # ------------------------------------------------------------------ routing

    def route(self):
        """Sign-in -> server picker -> main UI, depending on what we have."""
        self._reset_main()
        lay = self.setup_holder.layout()
        while lay.count():
            w = lay.takeAt(0).widget()
            if w:
                w.deleteLater()
        if not self.ctx.client.token:
            lay.addWidget(SignInPage(self.ctx, self.route))
            self.outer.setCurrentWidget(self.setup_holder)
        elif not self.ctx.client.server:
            lay.addWidget(ServerPage(self.ctx, self.route))
            self.outer.setCurrentWidget(self.setup_holder)
        else:
            self.server_lbl.setText(f"Server: {self.ctx.server_name()}")
            self.outer.setCurrentWidget(self.main)
            self.switch_tab(self._start_tab())

    def _start_tab(self) -> int:
        """The tab picked in Settings (Live TV only when a playlist is set up)."""
        from . import iptv
        tab = {"livetv": self.LIVETV, "discover": self.DISCOVER, "requests": self.REQUESTS,
               "libraries": self.LIBRARIES, "downloads": self.DOWNLOADS, "search": self.SEARCH,
               "settings": self.SETTINGS}.get(self.ctx.settings["startTab"], 0)
        return 0 if tab == self.LIVETV and not iptv.manager.configured else tab

    def _reset_main(self):
        for w in self.history:
            self.stack.removeWidget(w)
            w.deleteLater()
        self.history = []
        for w in self.tab_roots.values():
            self.stack.removeWidget(w)
            w.deleteLater()
        self.tab_roots = {}

    # ------------------------------------------------------------------ tabs & history

    def switch_tab(self, i: int):
        # Leaving detail pages behind when switching tabs, like a phone app.
        for w in self.history:
            self.stack.removeWidget(w)
            w.deleteLater()
        self.history = []
        self.current_tab = i
        self.nav_buttons[i].setChecked(True)
        if i not in self.tab_roots:
            from .discover import DiscoverPage, RequestsPage
            from .downloads_ui import DownloadsPage
            from .livetv_ui import LiveTVPage
            page = [HomePage, LiveTVPage, DiscoverPage, RequestsPage, LibrariesPage, DownloadsPage, SearchPage,
                    SettingsPage][i](self.ctx)
            self.tab_roots[i] = page
            self.stack.addWidget(page)
        elif i == 0:
            self.tab_roots[0].refresh_if_stale()
        elif hasattr(self.tab_roots[i], "refresh") and i in (self.LIVETV, self.DISCOVER, self.REQUESTS, self.LIBRARIES, self.SETTINGS):
            self.tab_roots[i].refresh()
        page = self.tab_roots[i]
        self.stack.setCurrentWidget(page)
        if hasattr(page, "focus"):
            page.focus()
        self._update_back()

    def push(self, page: QWidget):
        self.history.append(page)
        self.stack.addWidget(page)
        self.stack.setCurrentWidget(page)
        self._update_back()

    def back(self):
        if self.outer.currentWidget() is not self.main or not self.history or self.player_covering():
            return
        page = self.history.pop()
        self.stack.removeWidget(page)
        page.deleteLater()
        self.stack.setCurrentWidget(self.history[-1] if self.history else self.tab_roots[self.current_tab])
        self._update_back()
        if not self.history and self.current_tab == 0:
            self.tab_roots[0].refresh_if_stale()

    def changeEvent(self, e):
        super().changeEvent(e)
        # Ice brought back to the front: bring Home up to date (Recently Added keeps up with new arrivals).
        if e.type() == QEvent.ActivationChange and self.isActiveWindow() and 0 in self.tab_roots:
            self.tab_roots[0].refresh_if_stale()

    def _update_back(self):
        self.back_btn.setVisible(bool(self.history))
        self.back_btn.raise_()

    def current_page(self) -> Optional[QWidget]:
        return self.stack.currentWidget()

    # ------------------------------------------------------------------ data refresh

    def _data_changed(self):
        page = self.current_page()
        if page is not None and hasattr(page, "refresh"):
            page.refresh()
        home = self.tab_roots.get(0)
        if home is not None and home is not page:
            home.refresh()

    def libraries_changed(self):
        for i in (0, self.LIBRARIES):
            p = self.tab_roots.get(i)
            if p is not None:
                p.refresh()

    # ------------------------------------------------------------------ player

    def player_covering(self) -> bool:
        """The full-window player is showing."""
        return self.player.isVisible() and self.player.mode == "full"

    def play(self, item: Item, from_start: bool = False):
        self.player.show()
        self.player.raise_()
        if self.player.mode != "full":
            self.player.set_mode("full")
        self._place_player()
        self.player.start(item, from_start)

    def _place_player(self):
        r = self.root_box.rect()
        self.outer.setGeometry(r)
        mini = self.player.isVisible() and self.player.mode == "mini"
        total = MINI_H + 11
        self.main_layout.setContentsMargins(0, 0, 0, MINI_H if mini else 0)
        if not self.player.isVisible():
            return
        if mini:
            self.player.setGeometry(0, r.height() - total, r.width(), total)
        else:
            self.player.setGeometry(r)
        self.player.raise_()

    def _player_mode(self, mode):
        if mode == "mini":
            if self._fs_by_player and self.isFullScreen():
                self.toggle_fullscreen()
            page = self.current_page()
            if page is not None:
                page.setFocus()
        self._place_player()

    def _progress_moved(self, key: str, frac: float):
        """Move that title's progress bar on every page now, then ask Plex again a few seconds later (Plex can
        take a moment before Continue Watching has the new spot)."""
        from .widgets import PosterCard
        for card in self.findChildren(PosterCard):
            if getattr(card, "item", None) is not None and card.item.key == key:
                card.img.progress = None if frac < 0.01 or frac > 0.9 else frac
                card.img.update()
        QTimer.singleShot(4000, self._data_changed)

    def _player_closed(self):
        if self._fs_by_player and self.isFullScreen():
            self.toggle_fullscreen()
        self.player.hide()
        self._place_player()
        self.player.set_fullscreen_icon(self.isFullScreen())

    def apply_accent(self):
        """Accent color changed in Settings: restyle everything."""
        theme.set_accent(self.ctx.settings["accent"])
        QApplication.instance().setStyleSheet(theme.full_stylesheet(os.path.dirname(resource_path("check.png"))))
        for b in self.nav_buttons:
            b._recolor(b.isChecked())
        self.player.restyle()
        # Rebuild the other tabs next time they're opened so everything picks up the new color.
        for i in [i for i in self.tab_roots if i != self.current_tab]:
            w = self.tab_roots.pop(i)
            self.stack.removeWidget(w)
            w.deleteLater()
        self.update()

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self._fs_by_player = False
            if self._was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
        else:
            self._was_maximized = self.isMaximized()
            self._fs_by_player = self.player_covering()
            self.showFullScreen()
        self.player.set_fullscreen_icon(self.isFullScreen())
        QTimer.singleShot(500, self._border_check)

    def _border_check(self):
        """Windows: log the frame styles and sizes of Ice's windows after going in or out of full screen."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            import ctypes.wintypes as wt
            u = ctypes.windll.user32
            u.GetWindowLongW.restype = ctypes.c_long
            u.GetWindow.restype = ctypes.c_void_p

            def rect(h):
                r = wt.RECT()
                u.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(r))
                return r.left, r.top, r.right - r.left, r.bottom - r.top

            def info(name, h):
                st = u.GetWindowLongW(ctypes.c_void_p(h), -16) & 0xFFFFFFFF
                ex = u.GetWindowLongW(ctypes.c_void_p(h), -20) & 0xFFFFFFFF
                edges = [n for bit, n in ((0x00800000, "BORDER"), (0x00400000, "DLGFRAME"), (0x00040000, "THICKFRAME"))
                         if st & bit] + [n for bit, n in ((0x200, "CLIENTEDGE"), (0x100, "WINDOWEDGE"),
                                                          (0x1, "DLGMODALFRAME"), (0x20000, "STATICEDGE")) if ex & bit]
                x, y, w, hh = rect(h)
                print(f"window check {name}: style {st:#010x} ex {ex:#010x} edges {edges or 'none'} "
                      f"at {x},{y} size {w}x{hh}")
                return st

            scr = self.screen()
            dpr = scr.devicePixelRatio()
            g = scr.geometry()
            sx, sy = round(g.x() * dpr), round(g.y() * dpr)
            sw, sh = round(g.width() * dpr), round(g.height() * dpr)
            print(f"window check: full screen {self.isFullScreen()} · screen {sw}x{sh} at {sx},{sy} (scale {dpr:g})")
            main = int(self.winId())
            info("Ice window", main)
            p = self.player
            if getattr(p, "native", False):
                if p.ui is not p and p.ui.isVisible():
                    info("controls layer", int(p.ui.winId()))
                vh = int(p.video.winId())
                info("video", vh)
                child = u.GetWindow(ctypes.c_void_p(vh), 5)    # GW_CHILD: mpv's own window
                if child:
                    info("mpv", int(child))
        except Exception as e:  # noqa: BLE001
            print("window check failed:", e)

    # ------------------------------------------------------------------ events

    def nativeEvent(self, event_type, message):
        """Windows: block the screen saver and monitor power-off while a video is playing."""
        if sys.platform == "win32" and event_type == b"windows_generic_MSG":
            try:
                import ctypes.wintypes
                msg = ctypes.wintypes.MSG.from_address(int(message))
                SC_SCREENSAVE, SC_MONITORPOWER = 0xF140, 0xF170
                if msg.message == 0x0112 and (msg.wParam & 0xFFF0) in (SC_SCREENSAVE, SC_MONITORPOWER) \
                        and self.player.video_playing_now():
                    return True, 0
            except Exception:
                pass
        return super().nativeEvent(event_type, message)

    def eventFilter(self, obj, e):
        t = e.type()
        if obj is self.root_box and t == QEvent.Resize:
            self._place_player()
            return False
        if t == QEvent.MouseButtonRelease and e.button() == Qt.BackButton:
            if self.player_covering():
                self.player.minimize()
            else:
                self.back()
            return True
        if t == QEvent.KeyPress and e.key() == Qt.Key_Backspace and self.outer.currentWidget() is self.main \
                and not self.player_covering():
            if not isinstance(QApplication.focusWidget(), QLineEdit):
                self.back()
                return True
        return super().eventFilter(obj, e)

    def _restore_geometry(self):
        g = self.ctx.settings["geometry"]
        if g:
            try:
                self.restoreGeometry(QByteArray.fromBase64(g.encode()))
            except Exception:
                pass
        else:
            self.resize(1360, 860)

    def show_initial(self):
        if self.ctx.settings["maximized"]:
            self.showMaximized()
        else:
            self.show()

    def closeEvent(self, e):
        if getattr(self, "_close_done", False):
            super().closeEvent(e)
            return
        e.ignore()                       # finish closing below, without ever blocking the window thread
        if getattr(self, "_closing", False):
            return
        self._closing = True
        if not self.isFullScreen():
            self.ctx.settings["maximized"] = self.isMaximized()
            if not self.isMaximized():
                self.ctx.settings["geometry"] = bytes(self.saveGeometry().toBase64()).decode()
        th = self.player.begin_shutdown()
        self.hide()
        import time
        deadline = time.monotonic() + 3.0

        def check():
            if th is not None and th.is_alive() and time.monotonic() < deadline:
                return
            self._close_timer.stop()
            self.player.finish_shutdown()
            self._close_done = True
            from PySide6.QtWidgets import QApplication
            QApplication.quit()
        self._close_timer = QTimer(self)
        self._close_timer.timeout.connect(check)
        self._close_timer.start(100)
