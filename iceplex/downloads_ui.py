"""Download buttons and the Downloads page."""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QButtonGroup, QHBoxLayout, QMenu, QMessageBox, QProgressBar, QPushButton, QToolButton,
                               QVBoxLayout, QWidget)

from . import theme
from .downloads import manager
from .plex import Item
from .util import run_bg, runtime_str, size_str
from .widgets import ClickRow, ImageBox, ScrollPage, label


def _name(item: Item) -> str:
    if item.type == "episode":
        return f"{item.get('grandparentTitle') or ''} · {item.episode_code} {item.title}"
    return item.title or "this video"


def _ask(parent, title: str, text: str, yes: str) -> bool:
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    ok = box.addButton(yes, QMessageBox.AcceptRole)
    box.addButton("Cancel", QMessageBox.RejectRole)
    box.exec()
    return box.clickedButton() is ok


def _failed_menu(parent, e: dict):
    box = QMessageBox(parent)
    box.setWindowTitle("Download failed")
    box.setText(f"{manager.describe(e)}\n\n{e.get('note') or 'The download failed.'}")
    again = box.addButton("Try again", QMessageBox.AcceptRole)
    rm = box.addButton("Remove", QMessageBox.DestructiveRole)
    box.addButton("Cancel", QMessageBox.RejectRole)
    box.exec()
    if box.clickedButton() is again:
        manager.retry(e["key"])
    elif box.clickedButton() is rm:
        manager.remove(e["key"])


class DownloadButton(QPushButton):
    """The download arrow for one video: asks first, then shows waiting / progress / done.
    wide=True: a labelled button for info pages; otherwise a small icon for episode rows."""

    def __init__(self, item: Item, wide: bool = True):
        super().__init__()
        self.item, self.wide = item, wide
        self.setCursor(Qt.PointingHandCursor)
        if not wide:
            self.setFixedSize(44, 38)
        self.clicked.connect(self._clicked)
        manager.changed.connect(self._update)
        manager.progress.connect(self._progress)
        self._update()

    def _update(self):
        try:
            e = manager.entry(self.item.key)
            st = e.get("state") if e else None
            size = self.item.part.get("size")
            if st == "done":
                text, icon = "✓  Downloaded", "✓"
            elif st == "downloading":
                pct = int(100 * (e.get("received") or 0) / max(e.get("size") or 1, 1))
                text, icon = f"Downloading {pct}%", f"{pct}%"
            elif st == "queued":
                text, icon = (e.get("note") or "Waiting to download"), "⏱"
            elif st == "failed":
                text, icon = "Download failed", "!"
            else:
                text, icon = f"⬇  Download{f' ({size_str(int(size))})' if size else ''}", "⬇"
            self.setText(text if self.wide else icon)
            self.setToolTip(text)
            if not self.wide:
                self.setStyleSheet(
                    f"QPushButton {{ background: transparent; border: none; color: {theme.ORANGE if st else '#ddd'};"
                    f" font-size: {11 if st == 'downloading' else 18}px; }}"
                    "QPushButton:hover { background: rgba(255,255,255,0.08); border-radius: 19px; }")
        except RuntimeError:
            pass   # the page was closed

    def _progress(self, key, got, total):
        if key != self.item.key:
            return
        try:
            pct = int(100 * got / max(total, 1))
            self.setText(f"Downloading {pct}%" if self.wide else f"{pct}%")
        except RuntimeError:
            pass

    def _clicked(self):
        e = manager.entry(self.item.key)
        st = e.get("state") if e else None
        name = _name(self.item)
        if st is None:
            size = self.item.part.get("size")
            if _ask(self, "Download", f"Download {name}?\n\nKeeps it on this PC"
                    f"{f' ({size_str(int(size))})' if size else ''} so it plays with no connection.", "Download"):
                manager.add(self.item)
        elif st == "done":
            if _ask(self, "Downloaded", f"{name} is downloaded to this PC.", "Delete download"):
                manager.remove(self.item.key)
        elif st == "failed":
            _failed_menu(self, e)
        else:
            if _ask(self, "Download", f"{name}\n\n{'Downloading now.' if st == 'downloading' else 'Waiting its turn.'}",
                    "Cancel download"):
                manager.remove(self.item.key)


class DownloadAllButton(QPushButton):
    """'Download season' / 'Download all episodes': asks first, then adds them in episode order."""

    def __init__(self, text: str, load: Callable[[], list], show: Optional[Item] = None):
        super().__init__("⬇  " + text)
        self.text0, self.load, self.show = text, load, show
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(self._clicked)

    def _clicked(self):
        self.setEnabled(False)
        self.setText("Getting the episodes…")

        def got(items):
            try:
                self.setEnabled(True)
                self.setText("⬇  " + self.text0)
            except RuntimeError:
                return
            eps = sorted([i for i in items if i.type == "episode"],
                         key=lambda i: (i.get("parentIndex") or 0, i.get("index") or 0))
            new = [i for i in eps if not manager.entry(i.key)]
            if not new:
                QMessageBox.information(self, "Download", "Every episode is already downloaded or in line.")
                return
            total = sum(int(i.part.get("size") or 0) for i in new)
            if _ask(self, "Download", f"{self.text0}?\n\n{len(new)} episode{'s' if len(new) != 1 else ''} "
                    f"({size_str(total)}), downloaded one at a time in episode order.", f"Download {len(new)}"):
                manager.add_all(new, self.show)

        run_bg(self.load, got, lambda e: got([]))


class DownloadsPage(ScrollPage):
    """Everything downloaded or waiting: Movies, Shows (by show, in episode order), and the line."""

    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.tab = 0
        self.bars: dict[str, tuple] = {}
        manager.changed.connect(self._changed)
        manager.progress.connect(self._progress)
        self._pending = False
        self.refresh()

    def _changed(self):
        if not self._pending:
            self._pending = True
            QTimer.singleShot(150, self.refresh)

    def refresh(self):
        self._pending = False
        try:
            sb = self.verticalScrollBar().value()
        except RuntimeError:
            return
        self.clear()
        self.bars = {}
        head = QWidget()
        h = QHBoxLayout(head)
        h.setContentsMargins(32, 28, 32, 0)
        t = label("Downloads", "H1")
        h.addWidget(t)
        h.addStretch()
        h.addWidget(label(f"{size_str(manager.used())} on this PC", "Muted"))
        self.body.addWidget(head)

        waiting = manager.waiting()
        with manager._lock:
            done = [e for e in manager.entries if e.get("state") == "done"]
        movies = sorted([e for e in done if e.get("type") != "episode"], key=lambda e: e.get("title") or "")
        eps = [e for e in done if e.get("type") == "episode"]

        tabs = QWidget()
        th = QHBoxLayout(tabs)
        th.setContentsMargins(32, 0, 32, 0)
        th.setSpacing(8)
        group = QButtonGroup(tabs)
        for i, name in enumerate([f"Movies ({len(movies)})", f"Shows ({len(eps)})", f"In line ({len(waiting)})"]):
            b = QPushButton(name)
            b.setCheckable(True)
            b.setChecked(i == self.tab)
            b.setCursor(Qt.PointingHandCursor)
            b.setObjectName("Primary" if i == self.tab else "")
            group.addButton(b, i)
            th.addWidget(b)
        group.idClicked.connect(self._set_tab)
        th.addStretch()
        if manager.entries:
            clear = QPushButton("Delete all downloads")
            clear.setCursor(Qt.PointingHandCursor)
            clear.clicked.connect(self._clear)
            th.addWidget(clear)
        self.body.addWidget(tabs)

        lst = QWidget()
        v = QVBoxLayout(lst)
        v.setContentsMargins(32, 0, 32, 0)
        v.setSpacing(10)
        if self.tab == 0:
            for e in movies:
                v.addWidget(self._row(e))
            if not movies:
                v.addWidget(label("No movies downloaded yet. Use the Download button on a movie's page.", "Muted"))
        elif self.tab == 1:
            shows = {}
            for e in eps:
                shows.setdefault(e.get("show") or "Shows", []).append(e)
            for name in sorted(shows):
                v.addSpacing(6)
                v.addWidget(label(name, "H2"))
                for e in sorted(shows[name], key=lambda e: (e.get("season") or 0, e.get("episode") or 0)):
                    v.addWidget(self._row(e))
            if not eps:
                v.addWidget(label("No episodes downloaded yet. Use the ⬇ next to an episode, or Download season.", "Muted"))
        else:
            for n, e in enumerate(waiting):
                v.addWidget(self._row(e, first=n == 0, last=n == len(waiting) - 1))
            if not waiting:
                v.addWidget(label("Nothing waiting. Downloads go one at a time in the order you add them.", "Muted"))
        self.body.addWidget(lst)
        self.body.addStretch()
        QTimer.singleShot(0, lambda: self.verticalScrollBar().setValue(sb))

    def _set_tab(self, i):
        self.tab = i
        self.refresh()

    def _clear(self):
        if _ask(self, "Downloads", "Delete all downloads?\n\nRemoves every downloaded video from this PC.", "Delete all"):
            manager.remove_all()

    def _row(self, e: dict, first: bool = False, last: bool = False) -> QWidget:
        row = ClickRow()
        row.setMaximumWidth(1100)
        h = QHBoxLayout(row)
        h.setContentsMargins(12, 10, 14, 10)
        h.setSpacing(16)
        item = manager.item_of(e)
        img = ImageBox(160, 90, 8)
        img.set_url(self.ctx.client.image_url(item.get("thumb") or item.get("grandparentThumb"), 320, 180))
        h.addWidget(img)
        col = QVBoxLayout()
        col.setSpacing(3)
        if e.get("type") == "episode":
            col.addWidget(label(f"{e.get('show') or ''} · S{e.get('season') or 0} E{e.get('episode') or 0}", "Accent"))
        col.addWidget(label(e.get("title") or "", "H3"))
        st = e.get("state")
        if st == "done":
            left = ""
            if e.get("offset") and item.duration_ms:
                left = f"  ·  {runtime_str(max(item.duration_ms - e['offset'], 0), True)} left"
            info = label(size_str(e.get("size") or 0) + left, "Muted")
        elif st == "downloading":
            info = label(f"{size_str(e.get('received') or 0)} of {size_str(e.get('size') or 0)}", "Muted")
        else:
            info = label(e.get("note") or f"Waiting  ·  {size_str(e.get('size') or 0)}", "Muted")
        col.addWidget(info)
        if st == "downloading":
            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setValue(int(1000 * (e.get("received") or 0) / max(e.get("size") or 1, 1)))
            bar.setTextVisible(False)
            bar.setFixedHeight(5)
            bar.setStyleSheet(f"QProgressBar {{ background: #333; border: none; border-radius: 2px; }}"
                              f"QProgressBar::chunk {{ background: {theme.ORANGE}; border-radius: 2px; }}")
            col.addWidget(bar)
            self.bars[e["key"]] = (bar, info)
        col.addStretch()
        h.addLayout(col, 1)
        key = e["key"]
        if st == "failed":
            again = QToolButton()
            again.setText("Try again")
            again.setCursor(Qt.PointingHandCursor)
            again.clicked.connect(lambda: manager.retry(key))
            h.addWidget(again)
        if st != "done":
            for txt, step, off in (("▲", -1, first), ("▼", 1, last)):
                b = QToolButton()
                b.setText(txt)
                b.setToolTip("Move up in the line" if step < 0 else "Move down in the line")
                b.setEnabled(not off)
                b.setCursor(Qt.PointingHandCursor)
                b.clicked.connect(lambda _=False, s=step: manager.move(key, s))
                h.addWidget(b)
        x = QToolButton()
        x.setText("✕")
        x.setToolTip("Delete download" if st == "done" else "Cancel download")
        x.setCursor(Qt.PointingHandCursor)
        x.clicked.connect(lambda: _ask(self, "Downloads", f"{'Delete' if st == 'done' else 'Cancel'} "
                                       f"{manager.describe(e)}?", "Delete" if st == "done" else "Cancel download")
                          and manager.remove(key))
        h.addWidget(x)
        if st == "done":
            row.clicked.connect(lambda: self.ctx.play(manager.item_of(manager.entry(key) or e)))
            row.setToolTip("Play from this PC")
        return row

    def _progress(self, key, got, total):
        b = self.bars.get(key)
        if not b:
            return
        try:
            b[0].setValue(int(1000 * got / max(total, 1)))
            b[1].setText(f"{size_str(got)} of {size_str(total)}")
        except RuntimeError:
            self.bars.pop(key, None)
