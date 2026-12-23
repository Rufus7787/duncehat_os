"""
seqlist.py - the SEQUENCES panel: every sequence on the MPC. The list itself only READS (PEEKs). Its right-click
menu (new / copy / delete) only ASKS: the page does those with MIDI Screen v14 (seqtrack.py SeqTrackPage._seq_op).

How the MPC keeps its sequences (firmware 884B05CC, the OS's own "find sequence n", read 2026-12-16):
    The sequence arena (seqread.ARENA_LO, 0x881DB59C) is a chain of blocks:
        [u32 size][rest of the block] [u32 size][...] ... [u32 0]  <- size 0 = end of the chain
    There is NO table "sequence 5 lives here". Every block carries its own number in header byte +0x15
    (seqread.NUM_OFF). The OS walks the chain and stops at the block whose +0x15 equals n.
    No block with that number = the sequence is "(unused)" (the OS then hands out an empty template).
    So one walk over the chain gives the whole list. The blocks are in the order they were made, not by number.

    Current sequence number: u16 at protocol.CUR_SEQ (0x881D3B86), right before the current track. The Link reads
    both in one PEEK with the LEDs (link.mpc_seq / link.mpc_track).

Per block we read 34 bytes in 2 PEEKs (32 max per PEEK): size, name, number, bars, tempo. The number of events
comes from the size, like seqread.parse_header does it.

The two halves of this file, like seqread.py:
    parse_entry(), walk_check()   pure functions: bytes in, Python data out (easy to test)
    SeqList                       asks the MPC for those bytes through Link, block after block
    SeqPanel                      the widget: list + memory meter
"""
import struct

from PySide6.QtCore import QObject, Signal, Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QCheckBox, QTreeWidget,
                               QTreeWidgetItem, QHeaderView, QProgressBar, QMenu, QWidgetAction)

import seqread as S
from theme import C

SEQ_MAX = 99                          # the MPC has sequences 1..99
ARENA_SIZE = S.ARENA_HI - S.ARENA_LO
MAX_BLOCKS = 400                      # safety cap for the walk (the OS can't have more; protects against garbage)
READ1 = S.PEEK_MAX                    # first PEEK: bytes 0x00..0x1F (size, name, number, bars)
READ2 = S.TEMPO_OFF + 2 - READ1       # second PEEK: the tempo (0x20, 0x21)
RETRIES = 2                           # a walk that hits a block mid-change (size grew/shrank while we walked) is
RETRY_MS = 500                        # walked again, after a short wait, before the panel says "not complete"


def grey_out(menu, why, acts=None):
    """Right-click menus: an edit that can't happen now is shown greyed out, with the reason as the menu's next
    line (the same for the sequences list and the track list). acts = the items to grey out (default: every item
    in the menu so far, the ones in its submenus too)."""
    def off(a):
        a.setEnabled(False)
        if a.menu():
            for b in a.menu().actions():
                off(b)
    for a in (menu.actions() if acts is None else acts):
        off(a)
    menu.addSeparator()
    lab = QLabel(why)                                    # a label, not an item: yellow print, so it reads as the
    lab.setStyleSheet(f"color: {C['accent']}; background: transparent; padding: 4px 14px 5px;")   # reason
    act = QWidgetAction(menu)
    act.setText(why)                                     # (tests and the MCP's dialog tool read the text)
    act.setDefaultWidget(lab)
    act.setEnabled(False)
    menu.addAction(act)
    return act


def popup(owner, menu, at):
    """Open a right-click menu WITHOUT waiting for it (menu.popup, not menu.exec): exec runs its own event loop
    until the menu closes, which stalls the app's debug server / the duncehat MCP. The picked item does its work
    through its triggered signal. owner keeps the menu (else Python may delete it while it's open); the previous
    one is thrown away."""
    old = getattr(owner, "_open_menu", None)
    if old is not None and old is not menu:
        old.deleteLater()
    owner._open_menu = menu
    menu.popup(at)


def parse_entry(addr, b):
    """34 header bytes of the block at addr -> dict (num = its sequence number, see the notes at the top)."""
    h = S.parse_header(bytes(b[:S.HEAD_LEN]).ljust(S.HEAD_LEN, b"\0"))
    h["num"] = b[S.NUM_OFF]
    h["addr"] = addr
    h["tempo_raw"] = bytes(b[S.TEMPO_OFF:S.TEMPO_OFF + 2])          # as stored: Fix Tempo checks it is still there
    return h


def walk_check(addr, size):
    """Is this a believable block size at addr? None = yes, else why not (the walk stops there)."""
    if size == 0:
        return None                                       # the normal end of the chain
    if size < S.EV_OFF + S.EV_SIZE:
        return f"block at 0x{addr:08X} is too small ({size} bytes)"
    if size % 4:
        return f"block at 0x{addr:08X} has an odd size ({size} bytes)"
    if addr + size > S.ARENA_HI:
        return f"block at 0x{addr:08X} runs past the end of sequence memory"
    return None


class SeqList(QObject):
    """Walks the arena and collects one entry per block.

        lst.refresh()       -> ready signal when done (lst.entries / lst.used / lst.error)
    entries = {number: entry dict}; other = blocks whose number isn't 1..99 (the OS has none we know of; shown in
    the panel's tooltip if they ever turn up); used = bytes of the arena in use (up to and including the end word)."""

    ready = Signal()

    def __init__(self, link):
        super().__init__()
        self.link = link
        self.entries, self.other = {}, []
        self.used = None
        self.error = None
        self.busy = False
        self._again = False
        link.peek_reply.connect(self._on_reply)

    def refresh(self):
        if self.busy:
            self._again = True               # asked again mid-walk: walk once more when this one ends
            return
        self.busy, self._again = True, False
        self._tries = 0
        self._walk()

    def _walk(self):
        self._new, self._other, self._n = {}, [], 0
        self.addr = S.ARENA_LO
        self._ask()

    def _retry(self):
        if self.link.recording:              # started recording meanwhile: no background SysEx now
            self._tries = RETRIES
            self._finish("MPC is recording: list not read")
            return
        self._walk()

    def _ask(self):
        # MIDI Screen v18 (63-byte reads): size ... tempo in ONE read instead of two
        both = READ1 + READ2 if getattr(self.link, "peek_max", READ1) >= READ1 + READ2 else READ1
        self.link.peek(self.addr, both, "seql:h")

    def _finish(self, error=None):
        # Most failures mean the chain changed while we walked it (a note added / removed, a take recorded, a
        # sequence copied): that is over in a moment. Walk again (busy stays True) before giving up. Seen in the
        # chaos test 2026-12-22: the walk read a block's END marker 0x7FFFFFFF as the next block's size.
        if error is not None and self._tries < RETRIES:
            self._tries += 1
            QTimer.singleShot(RETRY_MS, self._retry)
            return
        self.busy = False
        if error is None:
            self.entries, self.other = self._new, self._other
            self.used = self.addr + 4 - S.ARENA_LO
        self.error = error
        if self._again:
            self.refresh()
            return
        self.ready.emit()

    def _on_reply(self, tag, d):
        if not tag.startswith("seql:") or not self.busy:
            return
        if d.get("timeout"):
            self._finish("MPC didn't answer")
            return
        b = bytes(d.get("bytes") or [])
        if tag == "seql:h":
            if len(b) < 4:
                self._finish("short reply")
                return
            size = struct.unpack_from("<I", b, 0)[0]
            bad = walk_check(self.addr, size)
            if bad:                        # (e.g. the MPC moved memory around while we walked: try again later)
                self._finish(bad)
                return
            if size == 0:
                self._finish()
                return
            self._head = b[:READ1]
            if len(b) >= READ1 + READ2:            # v18: the tempo came along
                self._entry(b[READ1:READ1 + READ2])
                return
            self.link.peek(self.addr + READ1, READ2, "seql:t")
        elif tag == "seql:t":
            self._entry(b)

    def _entry(self, b):
        """b = the tempo bytes of the block at self.addr (its first READ1 bytes are in self._head): note it, go on."""
        e = parse_entry(self.addr, self._head + b)
        if 1 <= e["num"] <= SEQ_MAX and e["num"] not in self._new:
            self._new[e["num"]] = e
        else:
            self._other.append(e)
        self._n += 1
        self.addr += e["size"]
        if self._n >= MAX_BLOCKS:
            self._finish(f"more than {MAX_BLOCKS} blocks: stopped")
            return
        self._ask()


class SeqPanel(QWidget):
    """List of all sequences (number, name, bars, BPM, events) + how full the sequence memory is.
    The MPC's current sequence is marked. Clicking a row emits `picked`: the page then switches the MPC
    (seqtrack.SeqSelect). The list itself only reads."""

    picked = Signal(int)                      # a row was clicked: sequence number
    play_next = Signal()                      # "▶ now": play the queued sequence right away ([STEP>])
    cancel_next = Signal()                    # "✕": cancel the queue ([<STEP])
    op_requested = Signal(str, int, int)      # right-click menu: ("new" | "copy" | "delete" | "fixtempo", a, b)

    COLS = ("#", "Name", "Bars", "BPM", "Events")

    def __init__(self, link, parent=None):
        super().__init__(parent)
        self.link = link
        self.lst = SeqList(link)
        self.lst.ready.connect(self._fill)
        self.current = None                   # MPC's current sequence number (as last shown)
        self.next = 0                         # queued next sequence (0 = none)
        self.can_op = lambda: None            # the page sets it: None = new / copy / delete possible, else why not
        self.can_fix = lambda: None           # the same for Fix tempo (allowed while playing)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 4, 4)
        top = QHBoxLayout()
        h = QLabel("SEQUENCES")
        h.setObjectName("h")
        self.unused_cb = QCheckBox("unused")
        self.unused_cb.setToolTip("Also show the empty numbers after the last sequence (up to 99).\n"
                                  "Empty numbers BETWEEN sequences are always shown (deleting leaves a gap, "
                                  "like on the MPC).")
        self.unused_cb.toggled.connect(lambda _on: self._fill())
        again = QPushButton("↻")
        again.setToolTip("Read the list again (after making / copying / deleting sequences on the MPC)")
        again.setFixedWidth(32)
        again.clicked.connect(self.refresh)
        top.addWidget(h)
        top.addStretch(1)
        top.addWidget(self.unused_cb)
        top.addWidget(again)
        lay.addLayout(top)

        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(self.COLS)
        self.tree.setUniformRowHeights(True)
        self.tree.setAllColumnsShowFocus(True)
        hd = self.tree.header()
        hd.setStretchLastSection(False)
        hd.setSectionResizeMode(QHeaderView.ResizeToContents)
        hd.setSectionResizeMode(1, QHeaderView.Stretch)
        self.tree.itemClicked.connect(lambda it, _c: self.picked.emit(it.data(0, Qt.UserRole)))
        self.tree.setToolTip("Click a sequence: the MPC switches to it. While it plays: queued as the next sequence\n"
                             "(click the playing one = cancel the queue). Never while recording.\n"
                             "Right-click: new / copy / delete (MPC stopped, LIVE EDIT on, MIDI Screen v14).")
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        lay.addWidget(self.tree, 1)

        nx = QHBoxLayout()                    # the queued "next sequence" (only while one is queued)
        self.next_lbl = QLabel("")
        self.next_lbl.setStyleSheet(f"color: {C['accent']}; font-weight: bold;")
        self.next_now = QPushButton("▶ now")
        self.next_now.setToolTip("Play the queued sequence right away ([STEP>] on the MPC)")
        self.next_now.clicked.connect(self.play_next)
        self.next_x = QPushButton("✕")
        self.next_x.setFixedWidth(28)
        self.next_x.setToolTip("Cancel the queued sequence ([<STEP] on the MPC)")
        self.next_x.clicked.connect(self.cancel_next)
        nx.addWidget(self.next_lbl, 1)
        nx.addWidget(self.next_now)
        nx.addWidget(self.next_x)
        self.next_row = QWidget()
        self.next_row.setLayout(nx)
        nx.setContentsMargins(0, 0, 0, 0)
        self.next_row.setVisible(False)
        lay.addWidget(self.next_row)

        self.mem = QProgressBar()
        self.mem.setRange(0, 1000)
        self.mem.setTextVisible(True)
        self.mem.setFixedHeight(16)
        self.mem.setFormat("memory: not read yet")
        lay.addWidget(self.mem)
        self.state = QLabel("")
        self.state.setStyleSheet(f"color: {C['text_dim']};")
        self.state.setWordWrap(True)
        lay.addWidget(self.state)

    # ---- reading
    def refresh(self):
        if self.link.recording:               # no background SysEx while the MPC records (see link.recording)
            self.state.setText("MPC is recording: list not read")
            return
        self.state.setText("reading…")
        self.lst.refresh()

    def update_current(self, seq):
        """The live reader has fresher data for the sequence that's open (after our edits / MPC changes):
        use it for that row without walking the whole chain again."""
        if not seq or not seq.get("head_raw"):
            return
        raw = seq["head_raw"]
        num = raw[S.NUM_OFF] if len(raw) > S.NUM_OFF else 0
        old = self.lst.entries.get(num)
        if not old or old["addr"] != seq["addr"]:
            return                             # not in the list (yet): the next walk picks it up
        e = parse_entry(seq["addr"], raw)
        if e != old:
            if self.lst.used is not None:
                self.lst.used += e["size"] - old["size"]      # notes added / removed: the chain grew / shrank
            self.lst.entries[num] = e
            self._fill()

    def set_current(self, num):
        if num != self.current:
            self.current = num
            self._fill()

    def set_next(self, num):
        num = num or 0
        if num != self.next:
            self.next = num
            self._fill()

    # ---- showing
    def _fill(self):
        lst = self.lst
        if lst.error:
            self.state.setText(f"list not complete: {lst.error}")
        elif lst.used is not None:
            n = len(lst.entries)
            extra = f" · {len(lst.other)} other blocks" if lst.other else ""
            self.state.setText(f"{n} sequence{'s' if n != 1 else ''} in use{extra}")
        if lst.used is not None:
            self.mem.setValue(round(1000 * lst.used / ARENA_SIZE))
            self.mem.setFormat(f"memory {100 * lst.used / ARENA_SIZE:.1f}%")
            self.mem.setToolTip(f"Sequence memory in use: {lst.used // 1024} of {ARENA_SIZE // 1024} KB "
                                "(all sequences' notes and events share it)")
        if lst.other:
            self.state.setToolTip("Blocks without a sequence number 1-99:\n" + "\n".join(
                f"0x{e['addr']:08X}  #{e['num']}  {e['name']}  {e['size']} B" for e in lst.other))
        keep = self.tree.currentItem().data(0, Qt.UserRole) if self.tree.currentItem() else None
        scroll = self.tree.verticalScrollBar().value()
        self.tree.clear()
        # 1 .. the last used number (or the MPC's current / queued one, even if it's empty): gaps stay visible,
        # because deleting doesn't renumber. 'unused' ticked = all 99.
        top = max([0] + list(lst.entries) + [n for n in (self.current, self.next) if n and n <= SEQ_MAX])
        nums = range(1, (SEQ_MAX if self.unused_cb.isChecked() else top) + 1)
        dim, acc = QColor(C["text_dim"]), QColor(C["accent"])
        bold = QFont(self.tree.font())
        bold.setBold(True)
        for num in nums:
            e = lst.entries.get(num)
            if e:
                cols = [f"{num:02d}", e["name"], str(e["bars"]),
                        f"{e['tempo']:.1f}" if e["tempo"] else "?", str(e["events"])]
            else:
                cols = [f"{num:02d}", "(unused)", "", "", ""]
            it = QTreeWidgetItem(cols)
            it.setData(0, Qt.UserRole, num)
            for c in (0, 2, 3, 4):
                it.setTextAlignment(c, Qt.AlignRight | Qt.AlignVCenter)
            if not e:
                for c in range(len(cols)):
                    it.setForeground(c, dim)
            if num == self.current:
                it.setText(0, "▶ " + cols[0])
                for c in range(len(cols)):
                    it.setFont(c, bold)
                    it.setForeground(c, acc)
                it.setToolTip(1, "The MPC is on this sequence")
            elif num == self.next:
                it.setText(0, "⏭ " + cols[0])
                for c in range(len(cols)):
                    it.setForeground(c, acc)
                it.setToolTip(1, "Queued: the MPC plays this one when the current sequence ends")
            self.tree.addTopLevelItem(it)
            if num == keep:
                self.tree.setCurrentItem(it)
        self.tree.verticalScrollBar().setValue(scroll)
        if self.next:
            e = lst.entries.get(self.next)
            self.next_lbl.setText(f"Next: {self.next:02d}" + (f" {e['name']}" if e else ""))
        self.next_row.setVisible(bool(self.next))

    # ---- right-click menu: new / copy / delete (the page does the work, see op_requested)
    def first_free(self):
        return next((n for n in range(1, SEQ_MAX + 1) if n not in self.lst.entries), None)

    def build_menu(self, num):
        """The menu for a row (num = its sequence number, None = clicked below the rows). Its own method so tests can
        look at it. Everything greyed out, plus the reason, when the page says it can't be done now."""
        E = self.lst.entries
        menu = QMenu(self)
        e = E.get(num) if num else None
        new_at = num if num and not e else self.first_free()
        if new_at:
            a = menu.addAction(f"New sequence {new_at:02d}")
            a.setToolTip("An empty sequence like the MPC makes (its user default: length, tempo, …)")
            a.triggered.connect(lambda _c=False, n=new_at: self.op_requested.emit("new", n, 0))
        if e:
            sub = menu.addMenu(f"Copy {num:02d} {e['name']} to")
            for lo in range(1, SEQ_MAX + 1, 10):              # 01-10, 11-20, ... (99 entries in one list is too long)
                hi = min(lo + 9, SEQ_MAX)
                grp = sub.addMenu(f"{lo:02d} – {hi:02d}")
                for t in range(lo, hi + 1):
                    if t == num:
                        continue
                    te = E.get(t)
                    act = grp.addAction(f"{t:02d}  " + (f"{te['name']}  (replace)" if te else "(unused)"))
                    act.triggered.connect(lambda _c=False, t=t: self.op_requested.emit("copy", num, t))
            d = menu.addAction(f"Delete {num:02d} {e['name']}…")
            d.triggered.connect(lambda _c=False: self.op_requested.emit("delete", num, 0))
        why = self.can_op()
        if why:
            grey_out(menu, why)                               # the copy targets inside the submenus too
        if E:                                                 # plain header writes: also fine while playing
            menu.addSeparator()
            f = menu.addAction(f"Fix tempo: all {len(E)} sequences to one BPM…")
            f.setToolTip("Like SEQ EDIT → Fix tempo on the MPC: every sequence in memory gets the same tempo")
            f.triggered.connect(lambda _c=False: self.op_requested.emit("fixtempo", 0, 0))
            f.setEnabled(self.can_fix() is None)
        return menu

    def _menu(self, pos):
        it = self.tree.itemAt(pos)
        menu = self.build_menu(it.data(0, Qt.UserRole) if it else None)
        if menu.actions():
            self._popup(menu, self.tree.viewport().mapToGlobal(pos))

    def _popup(self, menu, at):
        """Open a menu (tests replace this to pick an action)."""
        popup(self, menu, at)

    def row_text(self, num):
        """Tests: the shown texts of a sequence's row, or None when it isn't shown."""
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            if it.data(0, Qt.UserRole) == num:
                return [it.text(c) for c in range(len(self.COLS))]
        return None
