"""
history_panel.py - the visible history: every edit (undoable, click to jump there) and every MPC action (log).
"""
import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QListWidget, QListWidgetItem, QPushButton,
                               QCheckBox, QLabel)

from theme import C

ICON = {"edit": "✎", "mpc": "▸", "edit-info": "•", "info": "·"}
COLOUR = {"edit": C["accent"], "mpc": C["accent2"], "edit-info": C["text"], "info": C["text_dim"]}


class HistoryPanel(QWidget):
    message = Signal(str)

    def __init__(self, history, parent=None):
        super().__init__(parent)
        self.h = history
        head = QHBoxLayout()
        t = QLabel("HISTORY")
        t.setObjectName("h")
        head.addWidget(t)
        head.addStretch(1)
        self.show_mpc = QCheckBox("MPC actions")
        self.show_mpc.setChecked(True)
        self.show_mpc.toggled.connect(self.rebuild)
        head.addWidget(self.show_mpc)
        self.list = QListWidget()
        self.list.setUniformItemSizes(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.ElideRight)
        self.list.itemClicked.connect(self._clicked)
        self.list.setStyleSheet("QListWidget::item { padding: 3px 4px; } "
                                f"QListWidget::item:selected {{ background: #2b2717; }}")
        btns = QHBoxLayout()
        self.undo_b = QPushButton("↶ Undo")
        self.undo_b.clicked.connect(self._undo)
        self.redo_b = QPushButton("↷ Redo")
        self.redo_b.clicked.connect(self._redo)
        clr = QPushButton("Clear log")
        clr.setToolTip("Remove the MPC actions from the list (your edits stay)")
        clr.clicked.connect(self.h.clear_log)
        for b in (self.undo_b, self.redo_b):
            btns.addWidget(b)
        btns.addStretch(1)
        btns.addWidget(clr)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(head)
        lay.addWidget(self.list, 1)
        lay.addLayout(btns)
        hint = QLabel("Click an edit (✎) to jump back to that moment; click a later one to go forward again.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {C['text_dim']}; font-size: 11px;")
        lay.addWidget(hint)
        self.h.changed.connect(self.rebuild)
        self.rebuild()

    def _undo(self):
        lbl = self.h.undo()
        self.message.emit(f"Undo: {lbl}" if lbl else "Nothing to undo")

    def _redo(self):
        lbl = self.h.redo()
        self.message.emit(f"Redo: {lbl}" if lbl else "Nothing to redo")

    def rebuild(self):
        self.list.setUpdatesEnabled(False)
        self.list.clear()
        show_mpc = self.show_mpc.isChecked()
        last_applied = max((i for i, e in enumerate(self.h.entries) if e.kind == "edit" and e.applied), default=-1)
        rows = [(i, e) for i, e in enumerate(self.h.entries) if show_mpc or e.kind != "mpc"][-800:]
        for i, e in rows:
            stamp = time.strftime("%H:%M:%S", time.localtime(e.time))
            mark = "   ◀ now" if i == last_applied else ""
            it = QListWidgetItem(f"{stamp}  {ICON.get(e.kind, '·')}  {e.label}{mark}")
            it.setData(Qt.UserRole, i)
            col = QColor(COLOUR.get(e.kind, C["text"]))
            if e.kind == "edit" and not e.applied:
                col = QColor("#5b5a56")
                f = it.font()
                f.setStrikeOut(True)
                it.setFont(f)
            if i == last_applied:
                f = it.font()
                f.setBold(True)
                it.setFont(f)
            it.setForeground(col)
            if e.kind == "edit":
                it.setToolTip("Click to go back (or forward) to right after this edit")
            self.list.addItem(it)
        self.list.setUpdatesEnabled(True)
        self.list.scrollToBottom()
        self.undo_b.setEnabled(self.h.can_undo())
        self.redo_b.setEnabled(self.h.can_redo())

    def _clicked(self, it):
        i = it.data(Qt.UserRole)
        e = self.h.entries[i]
        if e.kind == "edit":
            self.h.jump(i)
            self.message.emit(f"Jumped to: {e.label}")
