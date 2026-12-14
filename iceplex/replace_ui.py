"""'Replace this copy…': the window that deletes a bad copy, blocklists it in Radarr/Sonarr and gets another.

Nothing happens until you confirm. It first shows exactly which file goes and which download gets
blocklisted (or that the download can't be traced, so nothing will be blocklisted), then asks again.
"""
from __future__ import annotations

import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QMessageBox, QPushButton,
                               QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from . import arr, log, theme
from .util import run_bg
from .widgets import Spinner, label

# Rejections that only say "you already have a copy": they stop applying once the file is deleted.
_SKIP_REJECT = ("upgrade", "existing file", "cutoff", "already meets", "already exists", "not wanted in profile")


def _age(r: dict) -> str:
    d = r.get("ageHours")
    if d is None:
        d = (r.get("age") or 0) * 24
    d = float(d or 0)
    if d < 48:
        return f"{d:.0f} h"
    days = d / 24
    return f"{days:.0f} d" if days < 365 else f"{days / 365:.1f} y"


class ReplaceDialog(QDialog):
    def __init__(self, ctx, item, parent=None):
        super().__init__(parent)
        self.ctx, self.item = ctx, item
        self.t: arr.Target | None = None
        self.rows: list[dict] = []
        self.started = 0.0
        self.setWindowTitle("Replace this copy")
        self.setMinimumWidth(720)
        self.setStyleSheet(f"QDialog {{ background: {theme.PANEL}; }}")
        v = QVBoxLayout(self)
        v.setContentsMargins(24, 22, 24, 22)
        v.setSpacing(12)
        self.head = label("Replace this copy", "H2")
        v.addWidget(self.head)
        self.stack = QStackedWidget()
        self.stack.setStyleSheet(f"QStackedWidget, QStackedWidget > QWidget {{ background: {theme.PANEL}; }}")
        v.addWidget(self.stack, 1)

        # 0: working (spinner + text)
        w0 = QWidget()
        l0 = QVBoxLayout(w0)
        self.spin = Spinner(36)
        l0.addWidget(self.spin, 0, Qt.AlignHCenter)
        self.wait_lbl = label("", "Muted", wrap=True)
        self.wait_lbl.setAlignment(Qt.AlignCenter)
        l0.addWidget(self.wait_lbl)
        self.stack.addWidget(w0)

        # 1: what will happen
        w1 = QWidget()
        l1 = QVBoxLayout(w1)
        l1.setContentsMargins(0, 0, 0, 0)
        self.info = label("", wrap=True)
        self.info.setTextFormat(Qt.RichText)
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        l1.addWidget(self.info)
        l1.addStretch()
        self.stack.addWidget(w1)

        # 2: pick a copy
        w2 = QWidget()
        l2 = QVBoxLayout(w2)
        l2.setContentsMargins(0, 0, 0, 0)
        l2.addWidget(label("Copies the indexers have. Greyed out: blocklisted, or the copy you have now.",
                           "Muted", wrap=True))
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Release", "Quality", "Size", "Indexer", "Age", "Note"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().hide()
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for c in range(1, 6):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.table.setMinimumHeight(360)
        self.table.setStyleSheet(
            f"QTableWidget {{ background: {theme.CARD}; color: {theme.TEXT}; gridline-color: {theme.LINE}; "
            f"border: 1px solid {theme.LINE}; border-radius: 8px; }}"
            f"QHeaderView::section {{ background: {theme.PANEL}; color: {theme.MUTED}; border: none; "
            f"border-bottom: 1px solid {theme.LINE}; padding: 6px; }}"
            f"QTableWidget::item {{ padding: 4px; }}"
            f"QTableWidget::item:disabled {{ color: #5a5a64; }}"
            f"QTableWidget::item:selected {{ background: {theme.ORANGE}; color: #000; }}")
        self.table.itemSelectionChanged.connect(self._sel_changed)
        self.table.itemDoubleClicked.connect(lambda *_: self._use_pick())
        l2.addWidget(self.table)
        self.stack.addWidget(w2)

        # 3: progress / result
        w3 = QWidget()
        l3 = QVBoxLayout(w3)
        l3.setContentsMargins(0, 0, 0, 0)
        self.result = label("", wrap=True)
        self.result.setTextFormat(Qt.RichText)
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        l3.addWidget(self.result)
        self.spin3 = Spinner(28)
        l3.addWidget(self.spin3, 0, Qt.AlignLeft)
        l3.addStretch()
        self.stack.addWidget(w3)

        row = QHBoxLayout()
        self.back_btn = QPushButton("Back")
        self.back_btn.clicked.connect(lambda: self._show_plan())
        row.addWidget(self.back_btn)
        row.addStretch()
        self.pick_btn = QPushButton("Pick a copy…")
        self.pick_btn.clicked.connect(self._search)
        self.go_btn = QPushButton("Replace (search automatically)")
        self.go_btn.setObjectName("Primary")
        self.go_btn.clicked.connect(lambda: self._confirm(None))
        self.use_btn = QPushButton("Use this copy")
        self.use_btn.setObjectName("Primary")
        self.use_btn.clicked.connect(self._use_pick)
        self.play_btn = QPushButton("Play")
        self.play_btn.setObjectName("Primary")
        self.play_btn.clicked.connect(self._play)
        self.close_btn = QPushButton("Cancel")
        self.close_btn.clicked.connect(self.reject)
        for b in (self.pick_btn, self.go_btn, self.use_btn, self.play_btn, self.close_btn):
            row.addWidget(b)
        v.addLayout(row)

        self.watch = QTimer(self)
        self.watch.setInterval(10_000)
        self.watch.timeout.connect(self._poll)

        self._buttons()
        self._working("Looking it up in Radarr / Sonarr…")
        sr = ctx.seerr()
        settings, client = ctx.settings, ctx.client
        run_bg(lambda: arr.find(item, client, settings, sr), self._found, self._failed)

    # ---------------------------------------------------------------- states

    def _buttons(self, *show):
        for b in (self.back_btn, self.pick_btn, self.go_btn, self.use_btn, self.play_btn):
            b.setVisible(b in show)

    def _working(self, text):
        self.wait_lbl.setText(text)
        self.stack.setCurrentIndex(0)
        self._buttons()

    def _failed(self, e):
        log.info(f"Replace: {e}")
        self.info.setText(f"<p>{_esc(str(e))}</p>")
        self.stack.setCurrentIndex(1)
        self._buttons()
        self.close_btn.setText("Close")

    def _found(self, t: arr.Target):
        self.t = t
        log.info(f"Replace: {t.arr.name} · {t.title} · file {t.file_name} · from "
                 f"{t.release or '(not found: ' + t.note + ')'} · {t.grab_count} episode(s) in that download")
        self._show_plan()

    def _show_plan(self):
        t = self.t
        if not t:
            return
        self.head.setText(f"Replace this copy · {t.title}")
        parts = [f"<p><b>{t.arr.name}</b> has this file:<br>{_esc(t.file_name)}</p>"]
        if t.grab:
            parts.append(f"<p>It came from this download, which will be <b>blocklisted</b> so it's never "
                         f"grabbed again:<br>{_esc(t.release)}</p>")
            if t.grab_count > 1:
                parts.append(f"<p>That download was a pack of {t.grab_count} episodes. Only this episode's file "
                             f"is deleted; the others stay. The pack won't be used again.</p>")
        else:
            parts.append(f"<p style='color:{theme.ORANGE}'><b>Can't blocklist it:</b> {_esc(t.note)}<br>"
                         f"Ice can still delete it and get another copy, but the same one could come back.</p>")
        parts.append("<p>Then Ice gets another copy: <b>search automatically</b> (best copy that isn't "
                     "blocklisted), or <b>pick one</b> from what the indexers have.</p>")
        self.info.setText("".join(parts))
        self.stack.setCurrentIndex(1)
        self._buttons(self.pick_btn, self.go_btn)
        self.close_btn.setText("Cancel")

    # ---------------------------------------------------------------- picking

    def _search(self):
        self._working("Searching the indexers… (this can take a couple of minutes)")
        t = self.t
        run_bg(lambda: arr.releases(t), self._got_releases, self._search_failed)

    def _search_failed(self, e):
        self._show_plan()
        QMessageBox.warning(self, "Search failed", str(e))

    def _got_releases(self, rows):
        self.rows = rows
        self.table.setRowCount(0)
        if not rows:
            self._show_plan()
            QMessageBox.information(self, "Nothing found", "The indexers had no copies of this.")
            return
        for r in rows:
            i = self.table.rowCount()
            self.table.insertRow(i)
            notes = []
            if r.get("_same"):
                notes.append("the copy you have now")
            elif r.get("_blocked"):
                notes.append("blocklisted")
            for x in r.get("rejections") or []:
                txt = str(x.get("reason") if isinstance(x, dict) else x)
                if "blocklist" in txt.lower() or any(k in txt.lower() for k in _SKIP_REJECT):
                    continue
                notes.append(txt)
            q = ((r.get("quality") or {}).get("quality") or {}).get("name") or ""
            vals = [r.get("title") or "", q, arr.size_text(r.get("size")), r.get("indexer") or "", _age(r),
                    "; ".join(notes)]
            bad = r.get("_same") or r.get("_blocked")
            for c, val in enumerate(vals):
                it = QTableWidgetItem(val)
                it.setToolTip(val)
                if bad:
                    it.setFlags(it.flags() & ~Qt.ItemIsSelectable & ~Qt.ItemIsEnabled)
                self.table.setItem(i, c, it)
        self.stack.setCurrentIndex(2)
        self._buttons(self.back_btn, self.use_btn)
        self.use_btn.setEnabled(False)

    def _sel_changed(self):
        self.use_btn.setEnabled(bool(self.table.selectedItems()))

    def _use_pick(self):
        rows = {i.row() for i in self.table.selectedItems()}
        if not rows:
            return
        r = self.rows[rows.pop()]
        if r.get("_same") or r.get("_blocked"):
            return
        self._confirm(r)

    # ---------------------------------------------------------------- doing it

    def _confirm(self, pick):
        t = self.t
        lines = [f"Delete:  {t.file_name}"]
        lines.append(f"Blocklist:  {t.release}" if t.grab else "Blocklist:  nothing (its download can't be traced)")
        lines.append(f"Then grab:  {pick.get('title')}" if pick else "Then:  search for another copy")
        ans = QMessageBox.question(
            self, "Are you sure?",
            "Replace this copy?\n\n" + "\n".join(lines) + "\n\nThe file is deleted right away. This can't be undone.",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if ans != QMessageBox.Yes:
            return
        self.started = time.time()
        self._working("Starting…")

        def say(text):
            pass   # (steps are short; the summary comes at the end)
        run_bg(lambda: arr.replace(t, pick, say), self._replaced, self._replace_failed)

    def _replace_failed(self, e):
        log.info(f"Replace failed: {e}")
        self.result.setText(f"<p style='color:{theme.ORANGE}'><b>Stopped:</b> {_esc(str(e))}</p>")
        self.spin3.hide()
        self.stack.setCurrentIndex(3)
        self._buttons()
        self.close_btn.setText("Close")

    def _replaced(self, done):
        self.done_lines = done
        self.state = "Waiting for a copy to be grabbed…"
        self._render()
        self.stack.setCurrentIndex(3)
        self._buttons()
        self.close_btn.setText("Close")
        self.spin3.show()
        self.watch.start()
        self._poll()

    def _render(self):
        ok = "".join(f"<li>{_esc(x)}</li>" for x in self.done_lines)
        self.result.setText(f"<p><b>Done:</b></p><ul>{ok}</ul><p>{_esc(self.state)}</p>"
                            "<p style='color:gray'>You can close this; Radarr/Sonarr carry on without it.</p>")

    def _poll(self):
        t, since = self.t, self.started
        if time.time() - since > 20 * 60:
            self.watch.stop()
            self.spin3.hide()
            self.state = "No new copy after 20 minutes. Check Radarr/Sonarr (it may have found nothing)."
            self._render()
            return
        run_bg(lambda: arr.status(t, since), self._polled)

    def _polled(self, st):
        if not st:
            return
        self.state = st if not st.startswith("Grabbed") else st + "\nWaiting for it to be imported…"
        if st.startswith("Ready"):
            self.watch.stop()
            self.state = st + "\nTidying up Plex…"
            self._render()
            client, key, gone = self.ctx.client, self.item.key, self.t.file_name
            run_bg(lambda: _tidy_plex(client, key, gone), self._tidied, self._tidied)
            return
        self._render()

    def _tidied(self, note):
        self.spin3.hide()
        self.state = self.state.replace("\nTidying up Plex…", "") + "\n" + str(note)
        self._render()
        self._buttons(self.play_btn)

    def _play(self):
        self.accept()
        self.ctx.play(self.item)


def _tidy_plex(client, key, gone_name) -> str:
    """Once the new copy is in: wait for Plex to list it, then remove the deleted copy's version from Plex
    (only that exact file name, only if its file is confirmed gone and another version is there), so Plex
    doesn't keep preferring the dead one."""
    try:
        client.refresh_item(key)
    except Exception:  # noqa: BLE001
        pass
    for _ in range(18):        # up to 3 minutes
        time.sleep(10)
        try:
            it = client.metadata(key, check_files=True)
        except Exception:  # noqa: BLE001
            continue
        media = (it.d.get("Media") if it else None) or []

        def fname(m):
            return str((m.get("Part") or [{}])[0].get("file") or "").replace("\\", "/").rsplit("/", 1)[-1]
        alive = [m for m in media if (m.get("Part") or [{}])[0].get("exists") is not False and fname(m) != gone_name]
        dead = [m for m in media if fname(m) == gone_name and (m.get("Part") or [{}])[0].get("exists") is False]
        if not alive:
            continue
        for m in dead:
            try:
                client.delete_version(key, m.get("id"))
                log.info(f"Replace: removed the deleted copy {gone_name} (media {m.get('id')}) from Plex")
            except Exception as e:  # noqa: BLE001
                return f"Plex has the new copy, but removing the old one failed ({e}). It goes at 1 AM."
        return "Plex has the new copy. Ready to play."
    return "Plex hasn't listed the new copy yet. It should show up within a few minutes."


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
