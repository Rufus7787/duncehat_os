"""
seqtrack.py - SEQUENCE & TRACK mode: the MPC's own sequence, LIVE.

The MPC is the boss here. Nothing is copied or saved in the app: what you see is what is in the MPC's memory, and
(later) every change goes straight into the MPC. Read-only parts work now; writing (mute/unmute) is built but
switched off until we have tested it together on the hardware (start the app with --live-writes).

Two parts:
    LiveSeq        the engine: reads the sequence (seqread.SeqReader), watches it for changes, follows the
                   MPC's playhead, and does the (guarded) mute write. No widgets.
    SeqTrackPage   the page: track list on the left, the grid (read-only) in the middle.

How "live" works, all with small PEEKs that go out only when the link is idle:
    every 1 s      pointer + 32-byte header: another sequence selected, notes added/removed (size changes),
                   bars/tempo/name changed  ->  read everything again
    every 4 s      the mute byte of each track with notes (track mutes on the MPC itself)
    while playing  the MPC's play pointer, ~7x a second -> the playhead in the grid
Nothing at all while the MPC records: everything we send would end up in the sequence (see link.recording).
Not seen by the watch: an in-place change on the MPC that keeps the size (e.g. step-edit a velocity): press ↻.
"""
import struct
import time

from PySide6.QtCore import Qt, QObject, QTimer, Signal
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QCheckBox, QListWidget,
                               QListWidgetItem, QSplitter, QScrollBar)

import seqread as S
from grid import GridView, pad_label, HEADER_W
from model import Note, Pattern, Project, PPQ
from theme import C

PLAYPTR = 0x8847CBD0          # address of the next event the MPC's sequencer will play
MUTE_OFF = 0x29               # in a track record: bit 7 = muted (confirmed on HW 2026-12-12)
WATCH_MS, MUTE_EVERY, PLAY_MS = 1000, 4, 150


class LiveSeq(QObject):
    changed = Signal()            # a new full read is in (self.seq)
    mutes_changed = Signal()
    status = Signal(str)          # one line for the page's top bar
    message = Signal(str)         # for the app's status line
    logged = Signal(str)          # something that happened on the MPC because of us (history)

    def __init__(self, link):
        super().__init__()
        self.link = link
        self.reader = S.SeqReader(link)
        self.reader.done.connect(self._read_done)
        self.reader.failed.connect(self._read_failed)
        self.reader.progress.connect(lambda g, t: self.status.emit(f"reading {min(100, 100 * g // max(1, t))}%"))
        link.peek_reply.connect(self._on_reply)
        self.seq = None               # last full read (dict from SeqReader)
        self.active = False           # page visible: only then do we watch
        self.follow = True
        self._step = None             # watch step waiting for its reply
        self._n = 0
        self._mute_q = []
        self._mw = None               # mute write in progress
        self._pp = None               # last play pointer
        self.anchor = None            # (tick, time) of the last event the MPC played
        self.t_watch = QTimer(self)
        self.t_watch.timeout.connect(self._watch)
        self.t_watch.start(WATCH_MS)
        self.t_play = QTimer(self)
        self.t_play.timeout.connect(self._poll_play)
        self.t_play.start(PLAY_MS)

    # ---- state helpers
    def _idle(self):
        """OK to send a small request now? Not while recording, and not when requests are piling up (your button
        presses go first). A request that is in flight (e.g. the LED poll) is fine: ours just waits behind it.
        (First version demanded a completely idle line: with the 250 ms LED poll in phase, the watch could skip
        every single round. That's why switching sequences wasn't picked up on the hardware.)"""
        w = self.link.worker
        return bool(w and self.link.connected and len(w.reqs) <= 1 and not self.link.recording)

    def _dbg(self, text):
        if getattr(self.link, "seq_debug", False):
            print(f"[seq {time.strftime('%H:%M:%S')}] {text}", flush=True)

    @property
    def length(self):
        return (self.seq["bars"] if self.seq else 1) * 4 * PPQ

    @property
    def tempo(self):
        return (self.seq or {}).get("tempo") or 100.0

    # ---- full read
    def read(self):
        if self.reader.busy:
            return
        if self.link.recording:
            self.status.emit("MPC is recording: reading waits until it stops")
            return
        self._step = None
        self.status.emit("reading…")
        self.reader.start()

    def _read_done(self, seq):
        self.seq = seq
        self.anchor = None
        self._pp = None
        types = ", ".join(f"{n}× type 0x{t:02X}" for t, n in sorted(seq["types"].items())) or "none"
        self._dbg(f"read '{seq['name']}' at 0x{seq['addr']:08X}: {len(seq['notes'])} notes, "
                  f"other events: {types}, tempo {seq['tempo']}")
        self.status.emit(self.live_text())
        self.changed.emit()

    def live_text(self):
        seq = self.seq
        t = f"live · {len(seq['notes'])} notes · {len(seq['tracks'])} tracks"
        sysex = seq["types"].get(0xF0, 0)
        other = seq["skipped"] - sysex
        if sysex:              # SysEx in the sequence = something got recorded that shouldn't have (see link)
            t += f" · ⚠ {sysex} SysEx events in this sequence"
        if other:              # not notes, not SysEx: pitch bend / Q-link / ...? (types in --seq-debug)
            t += f" · {other} other events (not shown yet)"
        return t

    def _read_failed(self, text):
        if "No sequence" in text:
            self.seq = None
            self.changed.emit()
        self.status.emit(text)

    # ---- watching
    def _watch(self):
        if not (self.active and self.follow) or self.reader.busy or self._step or self._mw:
            return
        if self.link.recording:
            self.status.emit("MPC recording · live view paused (our messages would be recorded)")
            return
        if not self._idle():
            self._dbg("watch skipped: link busy")
            return
        if self.seq is None and not getattr(self, "_tried", False):
            self._tried = True            # first visit: read straight away
            self.read()
            return
        self._n += 1
        self._step = "ptr"
        self.link.peek(S.CURSEQ, 4, "seqw:ptr")

    def _poll_play(self):
        if not (self.active and self.seq and self.link.playing) or self._step or self._mw or not self._idle():
            if not self.link.playing:
                self.anchor = None
            return
        self._step = "pp"
        self.link.peek(PLAYPTR, 4, "seqw:pp")

    def _on_reply(self, tag, d):
        if not tag.startswith("seqw:"):
            return
        what = tag[5:]
        if what.startswith("mw_"):
            self._mute_step(what, d)
            return
        self._step = None
        if d.get("timeout"):
            return
        b = bytes(d.get("bytes") or [])
        if what == "ptr":
            addr = struct.unpack("<I", b[:4])[0] if len(b) >= 4 else 0
            if not S.ARENA_LO <= addr < S.ARENA_HI:   # no sequence selected on the MPC
                if self.seq:
                    self.seq = None
                    self.changed.emit()
                self.status.emit("no sequence selected on the MPC")
            elif not self.seq or addr != self.seq["addr"]:
                self._dbg(f"pointer 0x{addr:08X} (was 0x{(self.seq or {}).get('addr', 0):08X}) -> read")
                self.read()                       # another sequence selected (or none before)
            else:
                self._step = "head"
                self.link.peek(addr, 32, "seqw:head")
        elif what == "head":                      # first 32 header bytes; the tempo sits just after them
            self._head = b
            self._step = "head2"
            self.link.peek(self.seq["addr"] + 32, S.HEAD_LEN - 32, "seqw:head2")
        elif what == "head2":
            b = self._head + b
            new, old = S.parse_header(b), S.parse_header(self.seq["head_raw"])
            if b != self.seq["head_raw"] and all(new[k] == old[k] for k in ("size", "name", "bars", "tempo")):
                # Another header byte changed, nothing that changes what we show. Seen on HW: +0x1F flips when
                # something else changes on the MPC (selected track?). Don't spend 13 s re-reading for that.
                self._dbg("header byte changed, no re-read: " + " ".join(
                    f"+{i:02X}:{o:02X}>{n:02X}" for i, (o, n) in enumerate(zip(self.seq["head_raw"], b)) if o != n))
                self.seq["head_raw"] = b
            elif b != self.seq["head_raw"]:
                self._dbg("header changed -> read: " + " ".join(f"+{i:02X}:{o:02X}>{n:02X}" for i, (o, n)
                                                               in enumerate(zip(self.seq["head_raw"], b)) if o != n))
                self.read()                       # notes added/removed, bars, tempo or name changed
            elif self._n % MUTE_EVERY == 0:
                self._mute_q = sorted(self.seq["tracks"])
                self._mute_changed = False
                self._next_mute()
        elif what.startswith("mute"):
            t = int(what[4:])
            tr = self.seq["tracks"].get(t) if self.seq else None
            if tr is not None and b:
                muted = bool(b[0] & S.MUTE_BIT)
                if muted != tr["muted"]:
                    tr["muted"] = muted
                    self._mute_changed = True
                    self._dbg(f"track {t} {'muted' if muted else 'unmuted'} on the MPC")
            self._next_mute()
        elif what == "pp":
            ptr = struct.unpack("<I", b[:4])[0] if len(b) >= 4 else 0
            ticks = self.seq["ticks"]
            idx = (ptr - (self.seq["addr"] + S.EV_OFF)) // S.EV_SIZE
            if ptr != self._pp and 0 < idx <= len(ticks):
                self.anchor = (ticks[idx - 1], time.perf_counter())
            self._pp = ptr

    def _next_mute(self):
        if self._mute_q and self.seq and not self.link.recording:
            t = self._mute_q.pop(0)
            self._step = f"mute{t}"
            self.link.peek(self.seq["addr"] + S.TRACK_OFF + S.TRACK_SIZE * t + MUTE_OFF, 1, f"seqw:mute{t}")
        elif getattr(self, "_mute_changed", False):
            self._mute_changed = False
            self.mutes_changed.emit()

    def playhead(self):
        """Estimated tick the MPC is playing now: last event it played + time since then (or None)."""
        if not (self.anchor and self.link.playing):
            return None
        t, at = self.anchor
        pos = t + (time.perf_counter() - at) * self.tempo / 60.0 * PPQ
        return pos % self.length

    # ---- writing: mute / unmute (guarded)
    def set_mute(self, t, on):
        """Read-modify-write of ONE byte in the track record, with checks before and after:
        same sequence still selected -> read the byte -> change only bit 7 -> POKE -> read back."""
        L = self.link
        if not L.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to mute/unmute on the MPC")
            return False
        if L.recording:
            self.message.emit("The MPC is recording: no changes now")
            return False
        if not self.seq or self._mw:
            return False
        a = self.seq["addr"] + S.TRACK_OFF + S.TRACK_SIZE * t + MUTE_OFF
        self._mw = {"track": t, "on": on, "addr": a}
        L.peek(S.CURSEQ, 4, "seqw:mw_ptr")
        return True

    def _mute_step(self, what, d):
        mw = self._mw
        if not mw:
            return
        L = self.link
        if d.get("timeout"):
            self._mw = None
            self.message.emit("The MPC didn't answer: mute not changed (check on the MPC)")
            return
        b = bytes(d.get("bytes") or [])
        if what == "mw_ptr":
            if len(b) < 4 or struct.unpack("<I", b[:4])[0] != self.seq["addr"]:
                self._mw = None
                self.message.emit("Another sequence is selected on the MPC: reading it again, nothing changed")
                self.read()
                return
            L.peek(mw["addr"], 1, "seqw:mw_get")
        elif what == "mw_get":
            old = b[0]
            new = (old | S.MUTE_BIT) if mw["on"] else (old & ~S.MUTE_BIT & 0xFF)
            mw["new"] = new
            if new == old:
                self._mw = None
                self.seq["tracks"][mw["track"]]["muted"] = mw["on"]
                self.mutes_changed.emit()
                return
            L.poke(mw["addr"], [new], "seqw:mw_set")
        elif what == "mw_set":
            L.peek(mw["addr"], 1, "seqw:mw_chk")
        elif what == "mw_chk":
            self._mw = None
            t, on = mw["track"], mw["on"]
            if b and b[0] == mw["new"]:
                self.seq["tracks"][t]["muted"] = on
                self.mutes_changed.emit()
                self.logged.emit(f"Track {t:02d} {'muted' if on else 'unmuted'} on the MPC")
            else:
                self.message.emit(f"Track {t:02d}: the MPC did not keep the change (read back {b.hex()})")


def build_pattern(seq, link):
    """MPC sequence -> Pattern for the grid (rows = pads of the current program). Returns (pattern, lost notes)."""
    p = Pattern(seq["name"], seq["bars"], seq["tempo"] or 100.0)
    p.tracks = seq["tracks"]                  # the same dicts: mute updates show up without rebuilding
    lost = 0
    for e in seq["notes"]:
        pad = link.pad_for_note(e["note"])
        if pad is None:
            lost += 1
            continue
        p.set_note(Note(pad, e["tick"], max(1, e["len"]), e["vel"], track=e["track"], level=e["level"]))
    return p, lost


# ------------------------------------------------------------------ the grid, read-only
class LiveGrid(GridView):
    """The DAW grid's drawing, without its editing: click a note to see what it is; zoom/scroll as usual;
    click a pad name to hear it (not while the MPC records)."""
    picked = Signal(object)          # Note or None

    def mousePressEvent(self, e):
        pos = e.position()
        g = self.grid_rect()
        if pos.x() < HEADER_W and g.top() < pos.y() < g.bottom():
            if not self.link.recording:
                super().mousePressEvent(e)       # audition the pad
            return
        n = self.note_at(pos) if g.contains(pos) else None
        self.sel = {n.id} if n else set()
        self.picked.emit(n)
        self.update()

    def mouseReleaseEvent(self, e):
        if self.drag and self.drag.get("mode") == "audition":
            super().mouseReleaseEvent(e)
        self.drag = None

    def mouseMoveEvent(self, e):
        if not self.drag:
            super().mouseMoveEvent(e)                # hover highlight
            self.setCursor(Qt.PointingHandCursor if self.hover_note else Qt.ArrowCursor)

    def mouseDoubleClickEvent(self, e):
        pass

    def keyPressEvent(self, e):
        e.ignore()


# ------------------------------------------------------------------ track list
class TrackRow(QWidget):
    def __init__(self, num, track, count, on_mute):
        super().__init__()
        self.num = num
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 2, 6, 2)
        lay.setSpacing(6)
        n = QLabel(f"{num:02d}")
        n.setStyleSheet(f"color: {C['accent']}; font-weight: bold;")
        n.setFixedWidth(22)
        self.name = QLabel()
        self.name.setStyleSheet("font-weight: bold;")
        self.prog = QLabel()
        self.prog.setStyleSheet(f"color: {C['text_dim']};")
        self.cnt = QLabel(str(count))
        self.cnt.setStyleSheet(f"color: {C['text_dim']};")
        self.cnt.setToolTip("notes on this track")
        self.mute = QPushButton("M")
        self.mute.setCheckable(True)
        self.mute.setFixedSize(26, 22)
        self.mute.setToolTip("Mute / unmute this track on the MPC")
        self.mute.clicked.connect(lambda on: on_mute(num, on))
        col = QVBoxLayout()
        col.setSpacing(0)
        col.addWidget(self.name)
        col.addWidget(self.prog)
        lay.addWidget(n)
        lay.addLayout(col, 1)
        lay.addWidget(self.cnt)
        lay.addWidget(self.mute)
        self.update_from(track)

    def update_from(self, track):
        self.name.setText(track["name"] or f"Track{self.num:02d}")
        self.prog.setText(track["program"])
        self.mute.blockSignals(True)
        self.mute.setChecked(track["muted"])
        self.mute.blockSignals(False)
        self.mute.setStyleSheet("QPushButton { padding: 0; font-weight: bold; }"
                                "QPushButton:checked { background: #3a1612; color: %s; border-color: %s; }"
                                % (C["danger"], C["danger"]))
        self.name.setStyleSheet("font-weight: bold;" + (f" color: {C['text_dim']};" if track["muted"] else ""))


# ------------------------------------------------------------------ the page
class SeqTrackPage(QWidget):
    message = Signal(str)
    logged = Signal(str)

    def __init__(self, link, parent=None):
        super().__init__(parent)
        self.link = link
        self.live = LiveSeq(link)
        self.holder = Project()                  # the grid wants a project; this one is never saved
        self.grid = LiveGrid(self.holder, link)
        self.grid.show_names = True
        self.grid.vel_hint = "as recorded\n(read-only)"
        self.rows = {}

        # top bar
        bar = QHBoxLayout()
        bar.setContentsMargins(8, 6, 8, 6)
        bar.setSpacing(8)
        h = QLabel("SEQUENCE")
        h.setObjectName("h")
        self.title = QLabel("—")
        self.title.setStyleSheet("font-size: 15px; font-weight: 900;")
        self.state = QLabel("not read yet")
        self.state.setStyleSheet(f"color: {C['text_dim']};")
        self.follow = QCheckBox("follow MPC")
        self.follow.setChecked(True)
        self.follow.setToolTip("Keep watching the MPC: another sequence, new notes, mutes, the playhead.")
        self.follow.toggled.connect(lambda on: setattr(self.live, "follow", on))
        again = QPushButton("↻  Read again")
        again.setToolTip("Read the whole sequence again (needed after in-place step edits on the MPC).")
        again.clicked.connect(self.live.read)
        self.writes = QPushButton()               # LIVE EDIT on/off: may the app change the MPC's memory?
        self.writes.setCheckable(True)
        self.writes.setMinimumWidth(130)
        self.writes.toggled.connect(self._set_live)
        fit = QPushButton("Fit")
        fit.clicked.connect(self.grid.fit)
        for w in (h, self.title, self.state):
            bar.addWidget(w)
        bar.addStretch(1)
        for w in (self.writes, self.follow, again, fit):
            bar.addWidget(w)
        top = QWidget()
        top.setLayout(bar)
        top.setStyleSheet(f"background: {C['chrome']};")

        # track list
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(8, 8, 4, 8)
        th = QHBoxLayout()
        t = QLabel("TRACKS")
        t.setObjectName("h")
        self.all_btn = QPushButton("All")
        self.all_btn.setToolTip("Show all tracks the same (no highlight)")
        self.all_btn.clicked.connect(lambda: self._focus(None))
        th.addWidget(t)
        th.addStretch(1)
        th.addWidget(self.all_btn)
        ll.addLayout(th)
        self.tracks = QListWidget()
        self.tracks.currentItemChanged.connect(self._row_picked)
        ll.addWidget(self.tracks, 1)
        hint = QLabel("Click a track to highlight it.\nDashed notes = muted track.\nL1…L12 = 12 LEVELS note.")
        hint.setStyleSheet(f"color: {C['text_dim']};")
        ll.addWidget(hint)
        left.setMinimumWidth(230)
        left.setMaximumWidth(340)

        # grid + scrollbars + note info
        self.hbar = QScrollBar(Qt.Horizontal)
        self.vbar = QScrollBar(Qt.Vertical)
        self.grid.hbar, self.grid.vbar = self.hbar, self.vbar
        self.hbar.valueChanged.connect(self.grid.set_hscroll)
        self.vbar.valueChanged.connect(self.grid.set_vscroll)
        mid = QWidget()
        ml = QVBoxLayout(mid)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(0)
        gl = QHBoxLayout()
        gl.setSpacing(0)
        gl.addWidget(self.grid, 1)
        gl.addWidget(self.vbar)
        ml.addLayout(gl, 1)
        ml.addWidget(self.hbar)
        self.info = QLabel("Click a note to see what it is.")
        self.info.setStyleSheet(f"background: {C['chrome']}; color: {C['text_dim']}; padding: 4px 10px;")
        ml.addWidget(self.info)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(left)
        split.addWidget(mid)
        split.setStretchFactor(1, 1)
        split.setSizes([260, 1100])
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(top)
        lay.addWidget(split, 1)

        L = self.live
        L.changed.connect(self._rebuild)
        L.mutes_changed.connect(self._mutes)
        L.status.connect(self.state.setText)
        L.message.connect(self.message)
        L.logged.connect(self.logged)
        self.grid.picked.connect(self._pick_note)
        link.state_changed.connect(self._note_map_check)
        self._map_seen = None
        self.anim = QTimer(self)
        self.anim.timeout.connect(self._tick)
        self.anim.start(33)
        self._writes_label()
        self._rebuild()

    # ---- visibility: only watch the MPC while this page is shown
    def showEvent(self, e):
        self.live.active = True
        super().showEvent(e)

    def hideEvent(self, e):
        self.live.active = False
        super().hideEvent(e)

    def _set_live(self, on):
        if on == self.link.allow_writes:
            self._writes_label()
            return
        self.link.allow_writes = on
        self._writes_label()
        self.logged.emit("LIVE EDIT on: changes go straight into the MPC" if on else "LIVE EDIT off (view only)")
        self.message.emit("LIVE EDIT on: M buttons change the MPC right away (its memory, not the card: save on the "
                          "MPC to keep them)" if on else "LIVE EDIT off: the app only watches the MPC")

    def _writes_label(self):
        on = self.link.allow_writes
        self.writes.blockSignals(True)
        self.writes.setChecked(on)
        self.writes.blockSignals(False)
        self.writes.setText("●  LIVE EDIT: ON" if on else "○  LIVE EDIT: OFF")
        self.writes.setStyleSheet(
            f"QPushButton {{ font-weight: bold; color: {C['text_dim']}; }}"
            f"QPushButton:checked {{ color: {C['danger']}; border-color: {C['danger']}; background: #3a1612; }}")
        self.writes.setToolTip("ON: mute buttons (and later edits) change the MPC's memory right away. Nothing is "
                               "written to the card or flash: save on the MPC to keep changes.\n"
                               "OFF: the app only watches. Start with --live-writes to have it ON from the start.")

    # ---- building the view
    def _rebuild(self):
        seq = self.live.seq
        if seq:
            p, lost = build_pattern(seq, self.link)
            tempo = f"{seq['tempo']:.1f} bpm" if seq["tempo"] else "tempo ?"
            self.title.setText(f"{seq['name']}  ·  {seq['bars']} bars  ·  {tempo}")
            extra = []
            if lost:
                extra.append(f"{lost} notes have no pad in the current program")
            if seq["skipped"]:
                extra.append(f"{seq['skipped']} non-note events not shown")
            if extra:
                self.message.emit(f"{seq['name']}: " + " · ".join(extra))
        else:
            p = Pattern("no sequence", 2, 100.0)
            self.title.setText("—")
        self.holder.patterns = [p]
        self.holder.current = 0
        self._map_seen = list(self.link.note_map)
        self._fill_tracks()
        self.grid.sel = set()
        self.grid._clamp()
        self.grid.fit()
        self.grid.update()

    def _note_map_check(self):
        """The program changed on the MPC (other pad->note table): put the notes on the right rows again."""
        if self.live.seq and self._map_seen is not None and self.link.note_map != self._map_seen:
            focus = self.grid.focus_track
            self._rebuild()
            self._focus(focus)

    def _fill_tracks(self):
        self.tracks.blockSignals(True)
        self.tracks.clear()
        self.rows = {}
        p = self.holder.pattern
        count = {}
        for n in p.notes.values():
            count[n.track] = count.get(n.track, 0) + 1
        for num in sorted(p.tracks):
            row = TrackRow(num, p.tracks[num], count.get(num, 0), self._mute_clicked)
            it = QListWidgetItem()
            it.setData(Qt.UserRole, num)
            it.setSizeHint(row.sizeHint())
            self.tracks.addItem(it)
            self.tracks.setItemWidget(it, row)
            self.rows[num] = row
        self.tracks.blockSignals(False)
        self.grid.focus_track = None

    def _mutes(self):
        p = self.holder.pattern
        for num, row in self.rows.items():
            row.update_from(p.tracks[num])
        self.grid.update()

    def _mute_clicked(self, num, on):
        if not self.live.set_mute(num, on):
            self._mutes()                         # put the button back the way the MPC has it
        else:
            self.message.emit(f"Track {num:02d}: {'muting' if on else 'unmuting'} on the MPC…")

    def _row_picked(self, cur, _prev):
        self._focus(cur.data(Qt.UserRole) if cur else None, from_list=True)

    def _focus(self, num, from_list=False):
        self.grid.focus_track = num
        if not from_list:
            self.tracks.blockSignals(True)
            self.tracks.setCurrentRow(-1)
            for i in range(self.tracks.count()):
                if self.tracks.item(i).data(Qt.UserRole) == num:
                    self.tracks.setCurrentRow(i)
            self.tracks.blockSignals(False)
        self.grid.update()

    def _pick_note(self, n):
        if not n:
            self.info.setText("Click a note to see what it is.")
            return
        p = self.holder.pattern
        tr = p.tracks.get(n.track, {})
        lv = S.level_index(n.level)
        name = self.link.pad_names[n.pad] if n.pad < len(self.link.pad_names) else ""
        bits = [f"Track {n.track:02d} {tr.get('name', '')}" + (" (muted)" if tr.get("muted") else ""),
                f"pad {pad_label(n.pad)} {name}".rstrip(), f"at {self.grid.fmt(n.tick)}", f"length {n.length}",
                f"velocity {n.vel}"]
        if lv:
            bits.append(f"12 LEVELS: level {lv}")
        self.info.setText("  ·  ".join(bits))
        self.info.setStyleSheet(f"background: {C['chrome']}; color: {C['text']}; padding: 4px 10px;")

    def _tick(self):
        pos = self.live.playhead()
        g = self.grid
        if pos is None:
            if g.playing:
                g.playing = False
                g.update()
            return
        g.playing = True
        g.playhead = pos
        g.update()
