"""The Live TV tab: channel groups on the left, channel cards (what's on now, time left, what's next) or the
TV guide grid on the right, and the playlist window (several Xtream logins, one active)."""
from __future__ import annotations

import time
from typing import Optional

from PySide6.QtCore import (QAbstractListModel, QModelIndex, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractScrollArea, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QListView, QListWidget, QListWidgetItem, QMenu, QPushButton, QStackedWidget,
                               QStyle, QStyledItemDelegate, QToolButton, QToolTip, QVBoxLayout, QWidget)

from . import iptv, theme
from .iptv import ALL, FAV, RECENT, Channel, manager
from .util import image_loader, run_bg
from .widgets import label

CARD_H = 112
NEXT_ROW_H = 24
LOGO_W = 92


def _tint(alpha: float) -> QColor:
    c = QColor(theme.ORANGE)
    c.setAlphaF(alpha)
    return c


def _tool(icon_name: str, tip: str, size: int = 22) -> QToolButton:
    b = QToolButton()
    b.setIcon(theme.icon(icon_name, theme.TEXT, size))
    b.setIconSize(QSize(size, size))
    b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    b.setFixedSize(40, 40)
    b.setStyleSheet(f"QToolButton {{ background: {theme.CARD}; border-radius: 20px; }}"
                    "QToolButton:hover { background: #2a2a33; }"
                    f"QToolButton:checked {{ background: {theme.accent_rgba(0.25)}; }}")
    return b


class Logos:
    """Channel logos, scaled once and kept in memory."""

    def __init__(self, on_ready):
        self.on_ready = on_ready
        self.scaled: dict[tuple, QPixmap] = {}
        self.asked: set[str] = set()

    def get(self, url: Optional[str], w: int, h: int, dpr: float) -> Optional[QPixmap]:
        if not url:
            return None
        k = (url, w, h)
        pm = self.scaled.get(k)
        if pm is not None:
            return pm
        loader = image_loader()
        raw = loader.mem.get(url)
        if raw is None:
            if url not in self.asked:
                self.asked.add(url)
                loader.load(url, lambda _pm, u=url: self.on_ready(u))
            return None
        pm = raw.scaled(int(w * dpr), int(h * dpr), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        pm.setDevicePixelRatio(dpr)
        self.scaled[k] = pm
        if len(self.scaled) > 3000:
            self.scaled.pop(next(iter(self.scaled)))
        return pm


# ---------------------------------------------------------------------------- channel cards

class ChannelModel(QAbstractListModel):
    def __init__(self):
        super().__init__()
        self.items: list[Channel] = []
        self.expanded: set[str] = set()

    def set(self, items):
        self.beginResetModel()
        self.items = items
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or index.row() >= len(self.items):
            return None
        if role == Qt.UserRole:
            return self.items[index.row()]
        if role == Qt.DisplayRole:
            return self.items[index.row()].name
        return None

    def poke(self):
        if self.items:
            self.dataChanged.emit(self.index(0), self.index(len(self.items) - 1))


class CardDelegate(QStyledItemDelegate):
    def __init__(self, view: "ChannelList"):
        super().__init__(view)
        self.view = view
        self.logos = Logos(lambda _u: view.viewport().update())

    def sizeHint(self, option, index):
        ch: Channel = index.data(Qt.UserRole)
        h = CARD_H
        if ch and ch.id in self.view.model().expanded:
            later = manager.guide(ch.id)[1:6]
            h += 14 + max(1, len(later)) * NEXT_ROW_H
        return QSize(option.rect.width(), h + 10)

    def star_rect(self, r: QRect) -> QRect:
        return QRect(r.right() - 92, r.top() + 14, 36, 36)

    def chevron_rect(self, r: QRect) -> QRect:
        return QRect(r.right() - 50, r.top() + 14, 36, 36)

    def paint(self, p: QPainter, option, index):
        ch: Channel = index.data(Qt.UserRole)
        if ch is None:
            return
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        r = option.rect.adjusted(14, 5, -14, -5)
        hover = bool(option.state & QStyle.State_MouseOver)
        playing = self.view.playing_id == ch.id
        p.setPen(QPen(QColor(theme.ORANGE), 1.5) if playing else QPen(QColor(theme.LINE), 1))
        p.setBrush(QColor("#22222a" if hover else theme.CARD))
        p.drawRoundedRect(QRectF(r), 14, 14)

        # logo + number
        lr = QRect(r.left() + 14, r.top() + 12, LOGO_W, 58)
        pm = self.logos.get(ch.logo, lr.width(), lr.height(), self.view.devicePixelRatioF())
        if pm is not None:
            pw, ph = pm.width() / pm.devicePixelRatio(), pm.height() / pm.devicePixelRatio()
            p.drawPixmap(QRectF(lr.center().x() - pw / 2, lr.center().y() - ph / 2, pw, ph), pm, QRectF(pm.rect()))
        else:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#2a2a33"))
            p.drawRoundedRect(QRectF(lr.adjusted(14, 4, -14, -4)), 8, 8)
            p.setPen(QColor(theme.MUTED))
            p.setFont(theme.font(13, QFont.Bold))
            p.drawText(lr, Qt.AlignCenter, (ch.name[:2] or "TV").upper())
        if ch.num:
            p.setPen(QColor(theme.MUTED))
            p.setFont(theme.font(10.5, QFont.Bold))
            p.drawText(QRect(lr.left(), lr.bottom() + 6, lr.width(), 22), Qt.AlignCenter, str(ch.num))

        # text column
        x = lr.right() + 22
        right = r.right() - 104
        w = max(60, right - x)
        p.setPen(QColor(theme.TEXT))
        f = theme.font(12.5, QFont.Bold)
        p.setFont(f)
        p.drawText(QRect(x, r.top() + 10, w, 26), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetrics(f).elidedText(ch.name, Qt.ElideRight, w))
        cur, nxt = manager.now_next(ch.id)
        now = time.time()
        line2 = r.top() + 38
        f2 = theme.font(10.5, QFont.DemiBold)
        p.setFont(f2)
        if cur:
            left = iptv.time_left(cur.left_secs(now))
            lw_ = QFontMetrics(f2).horizontalAdvance(left) + 10
            p.setPen(QColor(theme.ORANGE))
            p.drawText(QRect(x, line2, w - lw_, 22), Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(f2).elidedText(cur.title, Qt.ElideRight, w - lw_))
            p.setPen(QColor(theme.MUTED))
            p.drawText(QRect(x, line2, w, 22), Qt.AlignRight | Qt.AlignVCenter, left)
            desc = cur.desc or (f"Next {iptv.clock(nxt.start)}: {nxt.title}" if nxt else "")
            if desc:
                f3 = theme.font(9.5)
                p.setFont(f3)
                p.setPen(QColor(theme.MUTED))
                p.drawText(QRect(x, line2 + 22, w, 20), Qt.AlignLeft | Qt.AlignVCenter,
                           QFontMetrics(f3).elidedText(desc, Qt.ElideRight, w))
            # progress
            by = r.top() + CARD_H - 22
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#2d2d36"))
            p.drawRoundedRect(QRectF(x, by, w, 4), 2, 2)
            p.setBrush(QColor(theme.ORANGE))
            p.drawRoundedRect(QRectF(x, by, max(4.0, w * cur.progress(now)), 4), 2, 2)
        else:
            p.setPen(QColor(theme.MUTED))
            known = manager.has_guide(ch.id)
            p.drawText(QRect(x, line2, w, 22), Qt.AlignLeft | Qt.AlignVCenter,
                       "No guide for this channel" if known else "Loading guide…")

        # favorite star + expand chevron
        fav = manager.is_favorite(ch.id)
        sr = self.star_rect(r)
        if fav or hover:
            theme.icon("star_on" if fav else "star", theme.ORANGE if fav else theme.MUTED, 22).paint(p, sr.adjusted(7, 7, -7, -7))
        cr = self.chevron_rect(r)
        exp = ch.id in self.view.model().expanded
        theme.icon("up" if exp else "down", theme.MUTED, 22).paint(p, cr.adjusted(7, 7, -7, -7))

        # what's on later (expanded)
        if exp:
            y = r.top() + CARD_H + 4
            later = manager.guide(ch.id)[1:6] if cur else manager.guide(ch.id)[:5]
            f4 = theme.font(10)
            p.setFont(f4)
            if not later:
                p.setPen(QColor(theme.MUTED))
                p.drawText(QRect(x, y, w, NEXT_ROW_H), Qt.AlignLeft | Qt.AlignVCenter, "Nothing more in the guide")
            for prog in later:
                p.setPen(QColor(theme.MUTED))
                p.drawText(QRect(x, y, 90, NEXT_ROW_H), Qt.AlignLeft | Qt.AlignVCenter, iptv.clock(prog.start))
                p.setPen(QColor(theme.TEXT))
                p.drawText(QRect(x + 92, y, w - 92, NEXT_ROW_H), Qt.AlignLeft | Qt.AlignVCenter,
                           QFontMetrics(f4).elidedText(prog.title, Qt.ElideRight, w - 92))
                y += NEXT_ROW_H
        p.restore()


class ChannelList(QListView):
    play = Signal(object)          # Channel

    def __init__(self):
        super().__init__()
        self.setModel(ChannelModel())
        self.setItemDelegate(CardDelegate(self))
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(36)
        self.setUniformItemSizes(False)
        self.setSelectionMode(QListView.NoSelection)
        self.setFrameShape(QListView.NoFrame)
        self.setStyleSheet(f"QListView {{ background: {theme.BG}; border: none; }}")
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.playing_id: Optional[str] = None
        self._ask = QTimer(self)
        self._ask.setSingleShot(True)
        self._ask.setInterval(250)
        self._ask.timeout.connect(self._want_visible)
        self.verticalScrollBar().valueChanged.connect(lambda _: self._ask.start())

    def model(self) -> ChannelModel:
        return super().model()

    def set_channels(self, items):
        self.model().set(items)
        self.scrollToTop()
        self._ask.start()

    def visible_ids(self) -> list[str]:
        m = self.model()
        if not m.items:
            return []
        top = self.indexAt(QPoint(20, 4)).row()
        bottom = self.indexAt(QPoint(20, self.viewport().height() - 4)).row()
        if top < 0:
            top = 0
        if bottom < 0:
            bottom = min(len(m.items) - 1, top + 12)
        return [c.id for c in m.items[top:bottom + 3]]

    def _want_visible(self):
        manager.want_guide(self.visible_ids())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._ask.start()

    def mouseReleaseEvent(self, e):
        idx = self.indexAt(e.position().toPoint())
        if e.button() != Qt.LeftButton or not idx.isValid():
            return super().mouseReleaseEvent(e)
        ch: Channel = idx.data(Qt.UserRole)
        r = self.visualRect(idx).adjusted(14, 5, -14, -5)
        d: CardDelegate = self.itemDelegate()
        pos = e.position().toPoint()
        if d.chevron_rect(r).contains(pos):
            m = self.model()
            m.expanded.symmetric_difference_update({ch.id})
            manager.want_guide([ch.id])
            m.layoutChanged.emit()
        elif d.star_rect(r).contains(pos):
            manager.toggle_favorite(ch.id)
            self.viewport().update()
        else:
            self.play.emit(ch)

    def _menu(self, pos):
        idx = self.indexAt(pos)
        if not idx.isValid():
            return
        ch: Channel = idx.data(Qt.UserRole)
        m = QMenu(self)
        m.addAction("Play", lambda: self.play.emit(ch))
        fav = manager.is_favorite(ch.id)
        m.addAction("Remove from Favorites" if fav else "Add to Favorites",
                    lambda: (manager.toggle_favorite(ch.id), self.viewport().update()))
        m.exec(self.viewport().mapToGlobal(pos))


# ---------------------------------------------------------------------------- guide grid

class GuideGrid(QAbstractScrollArea):
    """Channels down the side, time across the top, shows as blocks. Click a show or a channel to watch."""

    play = Signal(object)
    ROW_H = 64
    SIDE_W = 230
    HEAD_H = 40
    PX_PER_MIN = 6.0
    HOURS = 12

    def __init__(self):
        super().__init__()
        self.items: list[Channel] = []
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setFrameShape(QAbstractScrollArea.NoFrame)
        self.setStyleSheet(f"QAbstractScrollArea {{ background: {theme.BG}; border: none; }}")
        self.logos = Logos(lambda _u: self.viewport().update())
        self.playing_id: Optional[str] = None
        self.verticalScrollBar().setSingleStep(32)
        self.horizontalScrollBar().setSingleStep(60)
        self.verticalScrollBar().valueChanged.connect(lambda _: (self._ask.start(), self.viewport().update()))
        self.horizontalScrollBar().valueChanged.connect(lambda _: self.viewport().update())
        self._ask = QTimer(self)
        self._ask.setSingleShot(True)
        self._ask.setInterval(250)
        self._ask.timeout.connect(self._want_visible)
        self._start()

    def _start(self):
        t = time.time()
        self.t0 = t - (t % 1800) - 1800          # half an hour before the current half hour

    def set_channels(self, items):
        self.items = items
        self._start()
        self._ranges()
        self.verticalScrollBar().setValue(0)
        self.horizontalScrollBar().setValue(int(30 * self.PX_PER_MIN))
        self._ask.start()
        self.viewport().update()

    def _ranges(self):
        vh = self.viewport().height() - self.HEAD_H
        self.verticalScrollBar().setRange(0, max(0, len(self.items) * self.ROW_H - vh))
        self.verticalScrollBar().setPageStep(max(1, vh))
        total = int(self.HOURS * 60 * self.PX_PER_MIN)
        vw = self.viewport().width() - self.SIDE_W
        self.horizontalScrollBar().setRange(0, max(0, total - vw))
        self.horizontalScrollBar().setPageStep(max(1, vw))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._ranges()
        self._ask.start()

    def _rows(self):
        first = self.verticalScrollBar().value() // self.ROW_H
        n = (self.viewport().height() - self.HEAD_H) // self.ROW_H + 2
        return range(first, min(len(self.items), first + n))

    def _want_visible(self):
        manager.want_guide([self.items[i].id for i in self._rows()], limit=30)

    def _x(self, ts: float) -> float:
        return self.SIDE_W + (ts - self.t0) / 60 * self.PX_PER_MIN - self.horizontalScrollBar().value()

    def paintEvent(self, _e):
        p = QPainter(self.viewport())
        p.setRenderHint(QPainter.Antialiasing)
        W, H = self.viewport().width(), self.viewport().height()
        p.fillRect(0, 0, W, H, QColor(theme.BG))
        now = time.time()
        voff = self.verticalScrollBar().value()
        f_title = theme.font(10, QFont.DemiBold)
        f_small = theme.font(8.5)
        fm = QFontMetrics(f_title)
        for i in self._rows():
            ch = self.items[i]
            y = self.HEAD_H + i * self.ROW_H - voff
            p.setClipRect(QRect(self.SIDE_W, self.HEAD_H, W - self.SIDE_W, H - self.HEAD_H))
            progs = manager.guide(ch.id)
            if not progs:
                p.setPen(QColor(theme.MUTED))
                p.setFont(f_small)
                p.drawText(QRectF(self.SIDE_W + 12, y, 400, self.ROW_H), Qt.AlignVCenter,
                           "No guide" if manager.has_guide(ch.id) else "Loading…")
            for prog in progs:
                x1, x2 = self._x(max(prog.start, self.t0)), self._x(prog.end)
                if x2 < self.SIDE_W or x1 > W:
                    continue
                on_now = prog.start <= now < prog.end
                br = QRectF(x1 + 2, y + 4, max(4.0, x2 - x1 - 4), self.ROW_H - 8)
                p.setPen(Qt.NoPen)
                p.setBrush(_tint(0.24) if on_now else QColor(theme.CARD))
                p.drawRoundedRect(br, 8, 8)
                tx = max(br.left() + 10, self.SIDE_W + 10) if on_now else br.left() + 10
                tw = br.right() - tx - 8
                if tw > 20:
                    p.setPen(QColor(theme.TEXT))
                    p.setFont(f_title)
                    p.drawText(QRectF(tx, br.top() + 6, tw, 22), Qt.AlignLeft | Qt.AlignVCenter,
                               fm.elidedText(prog.title, Qt.ElideRight, int(tw)))
                    p.setPen(QColor(theme.MUTED))
                    p.setFont(f_small)
                    p.drawText(QRectF(tx, br.top() + 28, tw, 20), Qt.AlignLeft | Qt.AlignVCenter,
                               f"{iptv.clock(prog.start)} – {iptv.clock(prog.end)}")
            p.setClipping(False)
            # channel column
            side = QRect(0, y, self.SIDE_W, self.ROW_H)
            p.fillRect(side, QColor(theme.PANEL))
            if ch.id == self.playing_id:
                p.fillRect(QRect(0, y, 4, self.ROW_H), QColor(theme.ORANGE))
            pm = self.logos.get(ch.logo, 64, 40, self.devicePixelRatioF())
            if pm is not None:
                pw, ph = pm.width() / pm.devicePixelRatio(), pm.height() / pm.devicePixelRatio()
                p.drawPixmap(QRectF(14 + (64 - pw) / 2, y + (self.ROW_H - ph) / 2, pw, ph), pm, QRectF(pm.rect()))
            else:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor("#2a2a33"))
                p.drawRoundedRect(QRectF(26, y + 14, 40, self.ROW_H - 28), 6, 6)
                p.setPen(QColor(theme.MUTED))
                p.setFont(f_small)
                p.drawText(QRect(26, y + 14, 40, self.ROW_H - 28), Qt.AlignCenter, (ch.name[:2] or "TV").upper())
            p.setPen(QColor(theme.TEXT))
            p.setFont(f_title)
            p.drawText(QRect(88, y + 8, self.SIDE_W - 96, 26), Qt.AlignLeft | Qt.AlignVCenter,
                       fm.elidedText(ch.name, Qt.ElideRight, self.SIDE_W - 96))
            if ch.num:
                p.setPen(QColor(theme.MUTED))
                p.setFont(f_small)
                p.drawText(QRect(88, y + 32, 100, 20), Qt.AlignLeft | Qt.AlignVCenter, str(ch.num))
            p.setPen(QPen(QColor(theme.LINE), 1))
            p.drawLine(0, y + self.ROW_H - 1, W, y + self.ROW_H - 1)
        # time header
        p.fillRect(0, 0, W, self.HEAD_H, QColor(theme.BG))
        p.setFont(theme.font(9.5, QFont.DemiBold))
        for k in range(self.HOURS * 2 + 1):
            ts = self.t0 + k * 1800
            x = self._x(ts)
            if self.SIDE_W - 60 < x < W:
                p.setPen(QColor(theme.MUTED))
                if x >= self.SIDE_W:
                    p.drawText(QRectF(x + 6, 0, 120, self.HEAD_H), Qt.AlignVCenter, iptv.clock(ts))
                p.setPen(QPen(QColor(theme.LINE), 1))
                p.drawLine(int(x), self.HEAD_H - 8, int(x), self.HEAD_H)
        p.fillRect(0, 0, self.SIDE_W, self.HEAD_H, QColor(theme.BG))
        # the "now" line
        xn = self._x(now)
        if xn >= self.SIDE_W:
            p.setPen(QPen(QColor(theme.ORANGE), 2))
            p.drawLine(int(xn), self.HEAD_H - 4, int(xn), H)
        p.end()

    def _hit(self, pos):
        y = pos.y() - self.HEAD_H + self.verticalScrollBar().value()
        if pos.y() < self.HEAD_H or y < 0:
            return None, None
        i = y // self.ROW_H
        if i >= len(self.items):
            return None, None
        ch = self.items[i]
        if pos.x() < self.SIDE_W:
            return ch, None
        ts = self.t0 + (pos.x() - self.SIDE_W + self.horizontalScrollBar().value()) / self.PX_PER_MIN * 60
        prog = next((pr for pr in manager.guide(ch.id) if pr.start <= ts < pr.end), None)
        return ch, prog

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            ch, _ = self._hit(e.position().toPoint())
            if ch:
                self.play.emit(ch)

    def mouseMoveEvent(self, e):
        ch, prog = self._hit(e.position().toPoint())
        self.viewport().setCursor(Qt.PointingHandCursor if ch else Qt.ArrowCursor)
        if prog:
            tip = f"<b>{prog.title}</b><br>{iptv.clock(prog.start)} – {iptv.clock(prog.end)}"
            if prog.desc:
                tip += f"<br><br>{prog.desc[:400]}"
            QToolTip.showText(e.globalPosition().toPoint(), f"<div style='max-width:380px'>{tip}</div>", self)
        else:
            QToolTip.hideText()

    def wheelEvent(self, e):
        if e.modifiers() & Qt.ShiftModifier:
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - e.angleDelta().y())
        else:
            super().wheelEvent(e)


# ---------------------------------------------------------------------------- playlists window

class PlaylistDialog(QDialog):
    """Add, edit, pick or remove IPTV playlists (Xtream Codes logins)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Live TV playlists")
        self.setMinimumWidth(560)
        self.setStyleSheet(f"QDialog {{ background: {theme.PANEL}; }}")
        v = QVBoxLayout(self)
        v.setContentsMargins(24, 22, 24, 22)
        v.setSpacing(12)
        v.addWidget(label("Playlists", "H2"))
        v.addWidget(label("Click a playlist to make it the active one. Ice shows one playlist at a time.",
                          "Muted", wrap=True))
        self.list = QListWidget()
        self.list.setStyleSheet(f"QListWidget {{ background: {theme.CARD}; border: 1px solid {theme.LINE}; "
                                "border-radius: 10px; padding: 4px; } QListWidget::item { padding: 10px; }")
        self.list.itemClicked.connect(self._pick)
        v.addWidget(self.list)
        row = QHBoxLayout()
        self.edit_btn = QPushButton("Edit")
        self.edit_btn.clicked.connect(self._edit)
        self.del_btn = QPushButton("Remove")
        self.del_btn.clicked.connect(self._remove)
        row.addWidget(self.edit_btn)
        row.addWidget(self.del_btn)
        row.addStretch()
        v.addLayout(row)

        v.addSpacing(6)
        self.form_title = label("Add a playlist (Xtream Codes)", "H3")
        v.addWidget(self.form_title)
        form = QFormLayout()
        form.setSpacing(10)
        self.name = QLineEdit()
        self.name.setPlaceholderText("e.g. arc")
        self.server = QLineEdit()
        self.server.setPlaceholderText("http://provider.example:8080")
        self.user = QLineEdit()
        self.pw = QLineEdit()
        self.pw.setEchoMode(QLineEdit.Password)
        self.server.textChanged.connect(self._pasted_link)
        form.addRow("Name", self.name)
        form.addRow("Server", self.server)
        form.addRow("Username", self.user)
        form.addRow("Password", self.pw)
        v.addLayout(form)
        from PySide6.QtWidgets import QCheckBox
        self.fix = QCheckBox("Correct the server address automatically")
        self.fix.setToolTip("If signing in fails, try the address without extra parts after the port, "
                            "and with https:// instead of http:// (or the other way round).")
        self.fix.setChecked(True)
        v.addWidget(self.fix)
        self.msg = label("", "Muted", wrap=True)
        v.addWidget(self.msg)
        bottom = QHBoxLayout()
        bottom.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        self.save_btn = QPushButton("Sign in and add")
        self.save_btn.setObjectName("Primary")
        self.save_btn.clicked.connect(self._save)
        bottom.addWidget(close)
        bottom.addWidget(self.save_btn)
        v.addLayout(bottom)
        self.editing: Optional[str] = None
        self._fill()

    def _fill(self):
        self.list.clear()
        act = manager.active()
        for pl in manager.playlists():
            n = manager.channel_count(pl["id"])
            on = act and pl["id"] == act["id"]
            it = QListWidgetItem(("●  " if on else "○  ") + pl["name"] + "   ·   Xtream Codes"
                                 + (f" · {n:,} channels" if n else ""))
            it.setData(Qt.UserRole, pl["id"])
            if on:
                it.setForeground(QColor(theme.ORANGE))
            self.list.addItem(it)
        has = self.list.count() > 0
        self.edit_btn.setEnabled(has)
        self.del_btn.setEnabled(has)

    def _pasted_link(self, text: str):
        """A whole playlist link pasted into Server: fill in the username and password from it."""
        srv, user, pw = iptv.split_link(text)
        if user and pw:
            self.server.blockSignals(True)
            self.server.setText(srv)
            self.server.blockSignals(False)
            self.user.setText(user)
            self.pw.setText(pw)
            self.msg.setText("Took the username and password from the link.")

    def _sel(self) -> Optional[str]:
        it = self.list.currentItem()
        return it.data(Qt.UserRole) if it else None

    def _pick(self, it):
        pid = it.data(Qt.UserRole)
        act = manager.active()
        if not act or act["id"] != pid:
            manager.use(pid)
            self._fill()

    def _edit(self):
        pid = self._sel()
        pl = next((x for x in manager.playlists() if x["id"] == pid), None)
        if not pl:
            return
        self.editing = pid
        self.form_title.setText(f"Edit “{pl['name']}”")
        self.name.setText(pl["name"])
        self.server.setText(pl["server"])
        self.user.setText(pl["user"])
        self.pw.setText(pl["pass"])
        self.save_btn.setText("Sign in and save")

    def _remove(self):
        pid = self._sel()
        if pid:
            manager.remove(pid)
            self._fill()

    def _save(self):
        if not (self.server.text().strip() and self.user.text().strip() and self.pw.text()):
            self.msg.setText("Fill in the server, username and password.")
            return
        self.save_btn.setEnabled(False)
        self.msg.setText("Signing in…")
        args = (self.name.text(), self.server.text(), self.user.text(), self.pw.text(), self.editing, self.fix.isChecked())

        def done(info):
            self.save_btn.setEnabled(True)
            ui = (info or {}).get("user_info") or {}
            exp = ui.get("exp_date")
            when = ""
            try:
                if exp:
                    when = " · account good until " + time.strftime("%b %d, %Y", time.localtime(int(exp)))
            except (TypeError, ValueError):
                pass
            note = (info or {}).get("note") or ""
            self.msg.setText((note + ". " if note else "") + f"Signed in. {len(manager.channels):,} channels loaded{when}.")
            self.editing = None
            self.form_title.setText("Add a playlist (Xtream Codes)")
            self.save_btn.setText("Sign in and add")
            for w in (self.name, self.server, self.user, self.pw):
                w.clear()
            self._fill()

        def failed(e):
            self.save_btn.setEnabled(True)
            self.msg.setText(str(e) or "Couldn't sign in.")
        run_bg(lambda: manager.save_playlist(*args), done, failed)


# ---------------------------------------------------------------------------- the page

class LiveTVPage(QWidget):
    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.setObjectName("Page")
        self.group = manager.get("iptvGroup") or ALL
        self.sort = ctx.settings["iptvSort"] or "number"
        self.current: list[Channel] = []

        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)

        # left: channel groups
        side = QWidget()
        side.setFixedWidth(290)
        side.setStyleSheet(f"background: {theme.PANEL};")
        sv = QVBoxLayout(side)
        sv.setContentsMargins(14, 24, 10, 14)
        sv.setSpacing(10)
        self.pl_name = label("", "H2")          # the playlist's name, as you named it
        self.pl_name.setWordWrap(True)
        sv.addWidget(self.pl_name)
        cap = label("CHANNEL GROUPS", "Muted")
        cap.setFont(theme.font(9, QFont.Bold))
        sv.addWidget(cap)
        self.group_filter = QLineEdit()
        self.group_filter.setPlaceholderText("Find a group")
        self.group_filter.setClearButtonEnabled(True)
        self.group_filter.textChanged.connect(lambda _: self._fill_groups())
        sv.addWidget(self.group_filter)
        self.groups = QListWidget()
        self.groups.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { padding: 9px 8px; border-radius: 8px; }"
            "QListWidget::item:hover { background: #1e1e25; }"
            f"QListWidget::item:selected {{ background: {theme.accent_rgba(0.18)}; color: {theme.ORANGE}; }}")
        self.groups.setContextMenuPolicy(Qt.CustomContextMenu)
        self.groups.customContextMenuRequested.connect(self._group_menu)
        self.groups.itemClicked.connect(self._group_clicked)
        sv.addWidget(self.groups, 1)
        self.pl_btn = QPushButton("Playlists")
        self.pl_btn.setCursor(Qt.PointingHandCursor)
        self.pl_btn.clicked.connect(self.open_playlists)
        sv.addWidget(self.pl_btn)
        h.addWidget(side)

        # right: header + list / guide
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 22, 0, 0)
        rv.setSpacing(12)
        head = QHBoxLayout()
        head.setContentsMargins(28, 0, 28, 0)
        head.setSpacing(10)
        self.title = label("Live TV", "H1")
        head.addWidget(self.title)
        self.count = label("", "Muted")
        head.addWidget(self.count, 0, Qt.AlignBottom)
        head.addStretch()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search channels")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedWidth(260)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(220)
        self._search_timer.timeout.connect(self._reload)
        self.search.textChanged.connect(lambda _: self._search_timer.start())
        head.addWidget(self.search)
        self.sort_btn = _tool("sort", "")
        self.sort_btn.clicked.connect(self._toggle_sort)
        head.addWidget(self.sort_btn)
        self.guide_btn = _tool("guide", "TV guide")
        self.guide_btn.setCheckable(True)
        self.guide_btn.toggled.connect(self._show_guide)
        head.addWidget(self.guide_btn)
        self.refresh_btn = _tool("refresh", "Reload channels from the provider")
        self.refresh_btn.clicked.connect(lambda: manager.refresh(force=True))
        head.addWidget(self.refresh_btn)
        rv.addLayout(head)
        self.note = label("", "Muted", wrap=True)
        self.note.setContentsMargins(28, 0, 28, 0)
        rv.addWidget(self.note)

        self.stack = QStackedWidget()
        self.list = ChannelList()
        self.list.play.connect(self.play)
        self.grid = GuideGrid()
        self.grid.play.connect(self.play)
        self.empty = QWidget()
        ev = QVBoxLayout(self.empty)
        ev.addStretch()
        ev.addWidget(label("Add your IPTV playlist", "H2"), 0, Qt.AlignHCenter)
        ev.addWidget(label("Sign in with the Xtream Codes details from your provider: server, username and password.",
                           "Muted"), 0, Qt.AlignHCenter)
        add = QPushButton("Add playlist")
        add.setObjectName("Primary")
        add.setCursor(Qt.PointingHandCursor)
        add.clicked.connect(self.open_playlists)
        ev.addSpacing(10)
        ev.addWidget(add, 0, Qt.AlignHCenter)
        ev.addStretch()
        for w in (self.list, self.grid, self.empty):
            self.stack.addWidget(w)
        rv.addWidget(self.stack, 1)
        h.addWidget(right, 1)

        manager.channels_changed.connect(self._channels_changed)
        manager.status_changed.connect(self._status)
        manager.guide_changed.connect(self._guide_arrived)
        self._repaint = QTimer(self)
        self._repaint.setSingleShot(True)
        self._repaint.setInterval(200)
        self._repaint.timeout.connect(self._poke)
        self._tick = QTimer(self)
        self._tick.setInterval(30_000)       # progress bars and time left move along
        self._tick.timeout.connect(self._poke)
        self._tick.start()
        self._sort_tip()
        self._channels_changed()
        manager.refresh()

    # -- data ---------------------------------------------------------------------

    def refresh(self):
        manager.refresh()
        self._poke()

    def _channels_changed(self):
        act = manager.active()
        self.pl_name.setText(act["name"] if act else "")
        self.pl_name.setVisible(bool(act))
        self.counts = manager.group_counts()
        if self.group not in (FAV, ALL, RECENT) and self.group not in self.counts:
            self.group = ALL
        self._fill_groups()
        self._reload()

    def _status(self, text: str):
        self.note.setText(text if (text and (manager.loading or manager.error)) else "")
        self.note.setVisible(bool(self.note.text()))

    def _fill_groups(self):
        self.groups.clear()
        f = self.group_filter.text().strip().lower()
        pins = set(manager.pinned())
        for gid in manager.ordered_groups():
            name = manager.group_name(gid)
            if f and f not in name.lower():
                continue
            n = (len(manager.favorites()) if gid == FAV else len(manager.recent()) if gid == RECENT
                 else len(manager.channels) if gid == ALL else self.counts.get(gid, 0))
            it = QListWidgetItem(("★  " if gid == FAV else "") + name + (f"   {n:,}" if n else ""))
            it.setData(Qt.UserRole, gid)
            if gid in pins:
                it.setIcon(theme.icon("pin_on", theme.ORANGE, 16))
            self.groups.addItem(it)
            if gid == self.group:
                it.setSelected(True)
                self.groups.setCurrentItem(it)

    def _group_clicked(self, it):
        self.group = it.data(Qt.UserRole)
        manager.put("iptvGroup", self.group)
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self._reload()

    def _group_menu(self, pos):
        it = self.groups.itemAt(pos)
        if not it:
            return
        gid = it.data(Qt.UserRole)
        m = QMenu(self)
        pinned = gid in manager.pinned()
        m.addAction("Unpin from the top" if pinned else "Pin to the top",
                    lambda: (manager.toggle_pin(gid), self._fill_groups()))
        m.exec(self.groups.viewport().mapToGlobal(pos))

    def _reload(self):
        if not manager.configured:
            self.stack.setCurrentWidget(self.empty)
            self.title.setText("Live TV")
            self.count.setText("")
            self.guide_btn.setEnabled(False)
            return
        self.guide_btn.setEnabled(True)
        text = self.search.text().strip()
        self.current = manager.channels_in(self.group, self.sort, text)
        self.title.setText(f"Search: {text}" if text else manager.group_name(self.group))
        self.count.setText(f"{len(self.current):,} channels" if self.current else
                           ("Loading channels…" if manager.loading else "No channels here"))
        playing = self._playing_id()
        self.list.playing_id = self.grid.playing_id = playing
        self.list.set_channels(self.current)
        if self.guide_btn.isChecked():
            self.grid.set_channels(self.current)
            self.stack.setCurrentWidget(self.grid)
        else:
            self.stack.setCurrentWidget(self.list)

    def _playing_id(self) -> Optional[str]:
        it = getattr(self.ctx.window.player, "item", None)
        return it.channel.id if getattr(it, "live", False) else None

    def _show_guide(self, on: bool):
        if on:
            self.grid.set_channels(self.current)
            self.stack.setCurrentWidget(self.grid)
        else:
            self.stack.setCurrentWidget(self.list if manager.configured else self.empty)

    def _toggle_sort(self):
        self.sort = "name" if self.sort == "number" else "number"
        self.ctx.settings["iptvSort"] = self.sort
        self._sort_tip()
        self._reload()

    def _sort_tip(self):
        self.sort_btn.setToolTip("Sorted by channel number (click for A–Z)" if self.sort == "number"
                                 else "Sorted A–Z (click for channel number)")

    def _guide_arrived(self, _cid):
        if not self._repaint.isActive():
            self._repaint.start()

    def _poke(self):
        playing = self._playing_id()
        self.list.playing_id = self.grid.playing_id = playing
        self.list.model().layoutChanged.emit() if self.list.model().expanded else self.list.viewport().update()
        self.grid.viewport().update()

    def open_playlists(self):
        PlaylistDialog(self).exec()
        self._channels_changed()

    def focus(self):
        self.search.setFocus()

    # -- play ----------------------------------------------------------------------

    def play(self, ch: Channel):
        it = manager.item_for(ch)
        if not it:
            return
        w = self.ctx.window
        w.player.live_list = list(self.current) or [ch]
        w.play(it)
        self.list.playing_id = self.grid.playing_id = ch.id
        self._poke()
