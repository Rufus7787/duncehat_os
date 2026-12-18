"""
chroma.py - CHROMATIC mode: play one pad of the MPC on a 6-octave keyboard.

PARKED (2026-12-18): built and tested (HW + test_chroma.py), then taken out of the app: Rufus wants an FL Studio
style vertical piano roll inside SEQ + TRACK instead. The Audition engine below (retune the pad, then hit it; restore +
crash-safety file) now plays the piano roll's keyboard (seqtrack.py); ChromaPage / Keyboard are not used. To bring the tab back: in duncehat.py add
ChromaPage(self.link) to the stack + mode switch as a 4th mode (Ctrl+4), and call chroma.shutdown() in closeEvent.

How it plays a pitch (tested on the MPC500 2026-12-18 with tools/chroma_probe.py, see the project doc
chromatic-findings-2026-12-18.md): a pad hit over MIDI has no pitch, but every sample layer of a pad has its own tune
(layer +0x14, signed 16-bit, in cents). So for each key:
    1. POKE the tune of every layer that has a sample = original + n * 100 cents   (~8 ms round trip)
    2. send the pad's MIDI note                                                     (the MPC plays it at that pitch)
A note that is already ringing keeps its pitch (the pitch is fixed when a voice starts), so chords work.
Range: ±36 semitones (±3600 cents, the MPC1000 .PGM limit; +36 tested on HW).

The pad's own tune is always put back: when you pick another pad, leave this page or close the app, and right
after each note while the MPC's sequence plays (otherwise the sequencer would play that pad at our pitch).
Before the first change a small file remembers the original tune; if the app dies, the next start puts it back.

Two parts, like progedit.py:
    Audition    the engine (no widgets): reads the program's pad names + the chosen pad, retunes, plays, restores.
                PEEK/POKE replies arrive tagged "seqc:" (link.py routes every "seq…" tag to peek_reply).
    ChromaPage  pad picker + keyboard (mouse, or the typing keyboard Z S X D C … / Q 2 W 3 E …).
"""
import json
import os
import struct
import time

from PySide6.QtCore import Qt, QObject, QTimer, Signal, QRectF, QStandardPaths
from PySide6.QtGui import QPainter, QColor, QPen
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton, QSpinBox,
                               QCheckBox, QApplication)

from theme import C
from progedit import PROG_BASE, PROG_IDX, PROG_SIZE, HEAD, PADS, PAD_SIZE, LAYER_SIZE, PAD_TO_NOTE, BANK_COLS, pad_label

TUNE = 0x14                         # in a sample layer: s16, cents
LIMIT = 3600                        # the pad tune field: ±3600 cents = ±36 semitones in TOTAL (pad tune + our offset)
RANGE = 36                          # keyboard before a pad is read
NOTE_REC = 12                       # what a recorded note can hold itself (+0x0B, twelve-levels findings): later, roll
LOWER = "zsxdcvgbhnjm,"             # typing keyboard: 13 keys = semitones 0..12 (like FL Studio's typing keyboard)
UPPER = "q2w3er5t6y7ui"             # 13 keys = semitones 12..24
WHITE = {0, 2, 4, 5, 7, 9, 11}      # semitone (mod 12) -> white key; we treat the pad's own pitch as "C"


def safety_path():
    """Where the original tune is remembered while a pad is retuned (deleted again after the restore)."""
    d = QStandardPaths.writableLocation(QStandardPaths.AppDataLocation) or os.path.expanduser("~")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "chroma_restore.json")


class Audition(QObject):
    names = Signal(list)              # layer-1 sample name of all 48 pads
    loaded = Signal(int)              # pad: its layers + note are read, ready to play
    sounding = Signal(int, bool)      # semitone offset, on/off (for the keyboard highlight)
    message = Signal(str)
    status = Signal(str)

    def __init__(self, link):
        super().__init__()
        self.link = link
        link.peek_reply.connect(self._on_reply)
        self.prog = None              # program index on the MPC
        self.prog_name = ""
        self.pad = None
        self.layers = []              # [(layer 0..3, sample name, original tune in cents)] - only layers with a sample
        self.note = None              # MIDI note that plays self.pad
        self.cur = 0                  # semitone offset that is POKEd into the pad right now (0 = original)
        self.lo, self.hi = -RANGE, RANGE   # offsets this pad can reach: its own tune counts (−12.00 -> −24 … +48)
        self.ready = False
        self._names = [""] * PADS
        self._jobs = []               # waiting work, in order: ("play", semis, vel) / ("off",) / ("restore",) /
                                      # ("read", pad)
        self.down = {}                # semitone -> how many keys/mouse hold it right now
        self._busy = None             # what the running job waits for
        self._pokes = []              # (addr, bytes) still to send for the running job
        self._buf = b""

    # ---- public
    def select(self, pad):
        """Play this pad from now on. The pad we had is put back first (jobs run in order)."""
        if pad == self.pad and self.ready:
            return
        self._jobs = [j for j in self._jobs if j[0] != "play"]   # old notes don't matter any more
        self._jobs.append(("restore",))
        self._jobs.append(("read", pad))
        self._run()

    def reload(self):
        """Read the program again (another program on the MPC, or sample names changed)."""
        self.prog = None
        if self.pad is not None:
            self._jobs.append(("restore",))
            self._jobs.append(("read", self.pad))
            self.ready = False
            self._run()

    def press(self, semis, vel):
        if not self.ready:
            self.message.emit("Pick a pad first (it is read from the MPC)")
            return
        if self.link.recording:
            self.message.emit("The MPC is recording: the keyboard is off (it would end up in your sequence)")
            return
        if not self.lo <= semis <= self.hi:
            self.message.emit(f"{semis:+d} is out of reach for this pad (its own tune + {semis:+d} would pass ±36)")
            return
        self.down[semis] = self.down.get(semis, 0) + 1
        self._jobs.append(("play", semis, vel))
        self._run()

    def release(self, semis, others_held):
        """Key up. One MIDI note-off stops every voice of the pad (in "note on" play mode), so only when no other
        key is still held. The note-off waits in the queue like everything else: sent straight away it could
        overtake its own note-on (fast mouse drags) and leave the note hanging."""
        if self.down.get(semis, 0) > 1:
            self.down[semis] -= 1
        else:
            self.down.pop(semis, None)
        if not others_held and self.note is not None:
            self._jobs.append(("off",))
            self._run()

    def restore(self):
        self.down.clear()
        self._jobs = [j for j in self._jobs if j[0] != "play"]
        self._jobs.append(("restore",))
        self._run()

    def idle(self):
        return not self._busy and not self._jobs

    def restore_now(self, timeout=1.5):
        """Closing the app: put the tune back and wait for it (the link thread stops right after)."""
        if self.cur == 0 and self.idle():
            return
        self.restore()
        t_end = time.time() + timeout
        while not self.idle() and time.time() < t_end:
            QApplication.processEvents()
            time.sleep(0.005)

    def fix_leftover(self):
        """A retuned pad from a session that ended badly (crash, cable pulled)? Put it back. Called when the page
        opens: then the link is up."""
        path = safety_path()
        if not os.path.exists(path) or self._busy or not self.link.connected:
            return
        try:
            with open(path) as f:
                left = json.load(f)
            self._jobs.insert(0, ("leftover", left))
            self._run()
        except (OSError, ValueError):
            os.remove(path)

    # ---- the job runner: one job at a time, each a few PEEK/POKEs, the next starts when the last reply is in
    def _run(self):
        if self._busy or not self._jobs:
            return
        if not self.link.connected:
            self._jobs.clear()
            self.message.emit("The MPC is not connected")
            return
        job = self._jobs.pop(0)
        kind = job[0]
        if kind == "off":
            if self.note is not None:
                self.link.note(self.note, 0, on=False)
            self._run()
            return
        if kind == "play":
            _, semis, vel = job
            if semis not in self.down and any(j[0] == "play" for j in self._jobs):
                self._run()                             # fast drag: key already let go and a newer note waits:
                return                                  # skip it, so we play where the mouse IS, not where it was
            if semis == self.cur:                       # already tuned there: just play
                self._play(semis, vel)
                self._run()
                return
            self._remember()
            self._start("play", [(self._addr(k), self._cents(orig, semis)) for k, _n, orig in self.layers],
                        after=(semis, vel))
        elif kind == "restore":
            if self.cur == 0 or not self.layers:
                self._run()
                return
            self._start("restore", [(self._addr(k), struct.pack("<h", orig)) for k, _n, orig in self.layers])
        elif kind == "read":
            self.ready = False
            self.pad = job[1]
            self.layers, self.note, self.cur = [], None, 0
            self._busy = "idx"
            self.link.peek(PROG_IDX, 2, "seqc:idx")
        elif kind == "leftover":
            left = job[1]
            self._left = left
            self._busy = "left_idx"
            self.link.peek(PROG_IDX, 2, "seqc:left_idx")

    def _start(self, what, pokes, after=None):
        self._busy, self._pokes, self._after = what, list(pokes), after
        self._next_poke()

    def _next_poke(self):
        addr, data = self._pokes.pop(0)
        self.link.poke(addr, data, f"seqc:poke_{self._busy}")

    def _finish(self):
        what, self._busy = self._busy, None
        if what == "play":
            semis, vel = self._after
            self.cur = semis
            self._play(semis, vel)
        elif what == "restore":
            self.cur = 0
            self._forget()
        elif what == "leftover":
            self._forget()
        self._run()

    def _play(self, semis, vel):
        self.link.note(self.note, vel)
        self.sounding.emit(semis, True)
        if self.link.playing and semis != 0:            # the sequence is running: don't leave the pad retuned
            self._jobs.insert(0, ("restore",))

    # ---- helpers
    def _addr(self, layer, prog=None, pad=None):
        prog = self.prog if prog is None else prog
        pad = self.pad if pad is None else pad
        return PROG_BASE + prog * PROG_SIZE + HEAD + pad * PAD_SIZE + layer * LAYER_SIZE + TUNE

    @staticmethod
    def _cents(orig, semis):
        return struct.pack("<h", max(-LIMIT, min(LIMIT, orig + semis * 100)))

    def _remember(self):
        """Write the original tune to disk BEFORE the first change (crash safety)."""
        if self.cur != 0:
            return                                       # already written for this pad
        try:
            with open(safety_path(), "w") as f:
                json.dump({"prog": self.prog, "pad": self.pad, "layers": [[k, o] for k, _n, o in self.layers]}, f)
        except OSError:
            pass

    @staticmethod
    def _forget():
        try:
            os.remove(safety_path())
        except OSError:
            pass

    # ---- replies
    def _on_reply(self, tag, d):
        if not tag.startswith("seqc:"):
            return
        what = tag[5:]
        if d.get("timeout"):
            self._busy, self._pokes = None, []
            self._jobs.clear()
            self.message.emit("The MPC didn't answer (CHROMATIC): try the pad again; the tune is put back on the "
                              "next start if it stayed changed")
            return
        b = bytes(d.get("bytes") or [])
        if what.startswith("poke_"):
            if self._pokes:
                self._next_poke()
            else:
                self._finish()
        elif what == "idx":
            idx = struct.unpack("<H", b[:2])[0] if len(b) >= 2 else 0
            if idx != self.prog:                         # another program: its name + all 48 sample names
                self.prog = idx
                self._names = [""] * PADS
                self._q = list(range(PADS))
                self._busy = "pname"
                self.link.peek(PROG_BASE + idx * PROG_SIZE + 4, 16, "seqc:pname")
            else:
                self._read_layers()
        elif what == "pname":
            self.prog_name = b.split(b"\0")[0].decode("latin-1").strip()
            self._next_name()
        elif what.startswith("name"):
            self._names[int(what[4:])] = b.split(b"\0")[0].decode("latin-1").strip()
            self._next_name()
        elif what == "layers":
            self._buf += b
            if len(self._buf) < 4 * LAYER_SIZE:
                self._peek_layers()
                return
            self.layers = []
            for k in range(4):
                rec = self._buf[k * LAYER_SIZE:(k + 1) * LAYER_SIZE]
                name = rec[:16].split(b"\0")[0].decode("latin-1").strip()
                if name:
                    self.layers.append((k, name, struct.unpack_from("<h", rec, TUNE)[0]))
            self.link.peek(PROG_BASE + self.prog * PROG_SIZE + PAD_TO_NOTE + self.pad, 1, "seqc:note")
        elif what == "note":
            self._busy = None
            self.note = b[0] if b else None
            self.ready = bool(self.layers) and self.note is not None
            if self.layers:                              # every layer must stay inside ±3600 cents
                self.lo = max(-((LIMIT + o) // 100) for _k, _n, o in self.layers)
                self.hi = min((LIMIT - o) // 100 for _k, _n, o in self.layers)
            if not self.layers:
                self.message.emit(f"Pad {pad_label(self.pad)} has no sample in this program")
            self.status.emit(f"program #{self.prog} {self.prog_name}")
            self.loaded.emit(self.pad)
            self._run()
        elif what == "left_idx":
            left, self._left = self._left, None
            idx = struct.unpack("<H", b[:2])[0] if len(b) >= 2 else None
            if idx != left.get("prog"):                  # another program now: the old one isn't in RAM like that
                self.message.emit(f"A pad tune from last time couldn't be checked (program #{left.get('prog')} is "
                                  f"not selected): check pad {pad_label(left.get('pad', 0))}'s tune on the MPC")
                self._forget()
                self._busy = None
                self._run()
                return
            self._busy = "leftover"
            self._pokes = [(self._addr(k, left["prog"], left["pad"]), struct.pack("<h", o)) for k, o in left["layers"]]
            self.message.emit(f"Put pad {pad_label(left['pad'])}'s tune back (left changed by the last session)")
            self._next_poke()

    def _next_name(self):
        if self._q:
            p = self._q.pop(0)
            self._busy = "names"
            self.link.peek(PROG_BASE + self.prog * PROG_SIZE + HEAD + p * PAD_SIZE, 16, f"seqc:name{p}")
        else:
            self.names.emit(list(self._names))
            self._read_layers()

    def _read_layers(self):
        self._busy, self._buf = "layers", b""
        self._peek_layers()

    def _peek_layers(self):
        a = PROG_BASE + self.prog * PROG_SIZE + HEAD + self.pad * PAD_SIZE + len(self._buf)
        self.link.peek(a, min(32, 4 * LAYER_SIZE - len(self._buf)), "seqc:layers")


# ------------------------------------------------------------------ the page
class Keyboard(QWidget):
    """A piano from -RANGE to +RANGE semitones. 0 = the pad's own pitch (drawn as a C, marked). Mouse press = play,
    release = stop. Shows which keys sound and which part the typing keyboard covers."""
    pressed = Signal(int)
    released = Signal(int)

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(150)
        self.setMouseTracking(True)
        self.on = set()               # semitones sounding
        self.lo, self.hi = -RANGE, RANGE
        self.typing_lo = 0            # lowest semitone on the typing keyboard (Z)
        self._mouse = None

    def set_range(self, lo, hi):
        """Show only what the pad can reach. Start and end on a white key (a black key needs one on its left)."""
        while lo % 12 not in WHITE:
            lo += 1
        while hi % 12 not in WHITE:
            hi -= 1
        self.lo, self.hi = lo, hi
        self.update()

    def blacks(self):
        return [s for s in range(self.lo + 1, self.hi) if s % 12 not in WHITE]

    def whites(self):
        return [s for s in range(self.lo, self.hi + 1) if s % 12 in WHITE]

    def _ww(self):
        return self.width() / len(self.whites())

    def white_rect(self, s):
        i = self.whites().index(s)
        return QRectF(i * self._ww(), 0, self._ww(), self.height())

    def black_rect(self, s):
        left = self.white_rect(s - 1)                    # the white key on its left
        w = self._ww() * 0.62
        return QRectF(left.right() - w / 2, 0, w, self.height() * 0.6)

    def key_at(self, pos):
        for s in self.blacks():                         # black keys lie on top: test them first
            if self.black_rect(s).contains(pos):
                return s
        for s in self.whites():
            if self.white_rect(s).contains(pos):
                return s
        return None

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)
        lo, hi = self.typing_lo, self.typing_lo + 24
        for s in self.whites():
            r = self.white_rect(s)
            col = QColor(C["accent"]) if s in self.on else QColor("#e9e6dd")
            if s not in self.on and abs(s) > NOTE_REC:
                col = QColor("#c9c5ba")                  # outside what a recorded note can hold (roll, later)
            p.fillRect(r, col)
            p.setPen(QPen(QColor("#555"), 1))
            p.drawRect(r)
            if lo <= s <= hi:                             # the typing keyboard's part: a cyan line at the bottom
                p.fillRect(QRectF(r.left() + 1, r.bottom() - 5, r.width() - 2, 4), QColor(C["accent2"]))
            if s % 12 == 0:
                p.setPen(QColor("#222"))
                p.drawText(r.adjusted(0, 0, 0, -8), Qt.AlignHCenter | Qt.AlignBottom,
                           "0" if s == 0 else f"{s:+d}")
        for s in self.blacks():
            r = self.black_rect(s)
            p.fillRect(r, QColor(C["accent"]) if s in self.on else QColor("#1b1b1e"))
            if lo <= s <= hi:
                p.fillRect(QRectF(r.left() + 1, r.bottom() - 4, r.width() - 2, 3), QColor(C["accent2"]))
        if self.lo <= 0 <= self.hi:                      # mark the pad's own pitch
            r0 = self.white_rect(0)
            p.setPen(QPen(QColor(C["danger"]), 2))
            p.drawLine(int(r0.left()) + 2, 2, int(r0.right()) - 2, 2)

    def set_on(self, s, on):
        (self.on.add if on else self.on.discard)(s)
        self.update()

    def mousePressEvent(self, e):
        s = self.key_at(e.position())
        if s is not None and e.button() == Qt.LeftButton:
            self._mouse = s
            self.pressed.emit(s)

    def mouseMoveEvent(self, e):                         # glide over the keys with the button held
        if self._mouse is None:
            return
        s = self.key_at(e.position())
        if s is not None and s != self._mouse:
            self.released.emit(self._mouse)
            self._mouse = s
            self.pressed.emit(s)

    def mouseReleaseEvent(self, e):
        if self._mouse is not None:
            self.released.emit(self._mouse)
            self._mouse = None


class ChromaPage(QWidget):
    message = Signal(str)

    def __init__(self, link, parent=None):
        super().__init__(parent)
        self.link = link
        self.aud = Audition(link)
        self.octave = 0               # typing keyboard shift in semitones (multiples of 12)
        self.held = {}                # typed key -> semitone (to release the right one)
        self.mouse_held = set()
        self.setFocusPolicy(Qt.StrongFocus)

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 10, 16, 10)
        v.setSpacing(8)

        # pad picker: 4 banks x 12, sample names
        self.pad_btns = []
        grid = QGridLayout()
        grid.setSpacing(3)
        for p in range(PADS):
            b = QPushButton(pad_label(p))
            b.setCheckable(True)
            b.setFocusPolicy(Qt.NoFocus)
            b.setMinimumHeight(30)
            b.setStyleSheet(f"QPushButton {{ border-left: 3px solid {BANK_COLS[p // 12]}; text-align: left; "
                            f"padding-left: 5px; }}")
            b.clicked.connect(lambda _=False, k=p: self.pick(k))
            grid.addWidget(b, p // 12, p % 12)
            self.pad_btns.append(b)
        v.addLayout(grid)

        row = QHBoxLayout()
        self.info = QLabel("Pick a pad: it is read from the MPC's current program")
        self.info.setStyleSheet(f"color: {C['text']}; font-size: 14px; font-weight: bold;")
        row.addWidget(self.info, 1)
        row.addWidget(QLabel("Velocity"))
        self.vel = QSpinBox()
        self.vel.setRange(1, 127)
        self.vel.setValue(110)
        self.vel.setFocusPolicy(Qt.ClickFocus)
        row.addWidget(self.vel)
        row.addSpacing(12)
        row.addWidget(QLabel("Typing keyboard"))
        down, up = QPushButton("− oct"), QPushButton("+ oct")
        for b, d in ((down, -12), (up, 12)):
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False, k=d: self.shift(k))
            row.addWidget(b)
        self.oct_l = QLabel()
        self.oct_l.setMinimumWidth(90)
        row.addWidget(self.oct_l)
        self.reread = QPushButton("↻ program")
        self.reread.setFocusPolicy(Qt.NoFocus)
        self.reread.setToolTip("Read the MPC's current program again (after you picked another one on the MPC)")
        self.reread.clicked.connect(self.aud.reload)
        row.addWidget(self.reread)
        v.addLayout(row)

        self.kb = Keyboard()
        self.kb.setMaximumHeight(240)                 # the roll for the pad's notes comes under it (next step)
        v.addWidget(self.kb)
        help_l = QLabel("Click the keys, or type: Z S X D C V G B H N J M ,  and  Q 2 W 3 E R 5 T 6 Y 7 U I "
                        "(cyan line) · - / = octave · 0 (red line) = the pad's own pitch · lighter keys: beyond "
                        "±12, the MPC can play them but a recorded note can't hold them (matters for the roll, "
                        "coming next) · the pad's tune is put back when you leave this page")
        help_l.setWordWrap(True)
        help_l.setStyleSheet(f"color: {C['text_dim']};")
        v.addWidget(help_l)
        v.addStretch(1)

        self.kb.pressed.connect(self._mouse_down)
        self.kb.released.connect(self._mouse_up)
        a = self.aud
        a.names.connect(self._names)
        a.loaded.connect(self._loaded)
        a.message.connect(self.message)
        a.status.connect(lambda t: None)
        self.shift(0)

    # ---- pads
    def pick(self, pad):
        for k, b in enumerate(self.pad_btns):
            b.setChecked(k == pad)
        self.info.setText(f"{pad_label(pad)} · reading…")
        self.aud.select(pad)
        self.setFocus()

    def _names(self, names):
        for p, b in enumerate(self.pad_btns):
            b.setText(f"{pad_label(p)}  {names[p][:10]}" if names[p] else pad_label(p))

    def _loaded(self, pad):
        a = self.aud
        if not a.layers:
            self.info.setText(f"{pad_label(pad)} · no sample on this pad (program #{a.prog} {a.prog_name})")
            return
        layers = "  ".join(f"L{k + 1} {n} ({o / 100:+.2f})" for k, n, o in a.layers)
        self.kb.set_range(a.lo, a.hi)
        self.shift(0)                                   # keep the typing keyboard inside the new range
        self.info.setText(f"{pad_label(pad)} · note {a.note} · {layers} · reach {a.lo:+d} … {a.hi:+d} · "
                          f"program #{a.prog} {a.prog_name}")

    # ---- playing
    def shift(self, d):
        lo, hi = self.kb.lo, self.kb.hi
        first_c = lo + (-lo) % 12                       # lowest C the pad can reach
        self.octave = max(first_c, min(hi - 24, self.octave + d))   # Z on a C, Q 2 W … I still fits if possible
        self.kb.typing_lo = self.octave
        self.kb.update()
        self.oct_l.setText(f"Z = {self.octave:+d}")

    def _others(self):
        return bool(self.held) or bool(self.mouse_held)

    def _lit(self):
        """The keys light up from what you hold right now (instant, never stuck), not from the MPC's answers."""
        self.kb.on = set(self.held.values()) | self.mouse_held
        self.kb.update()

    def _mouse_down(self, s):
        self.mouse_held.add(s)
        self._lit()
        self.aud.press(s, self.vel.value())

    def _mouse_up(self, s):
        self.mouse_held.discard(s)
        self._lit()
        self.aud.release(s, self._others())

    def keyPressEvent(self, e):
        if e.isAutoRepeat():
            return
        t = e.text().lower()
        if t in ("-", "="):
            self.shift(-12 if t == "-" else 12)
            return
        if t and t in LOWER:
            s = self.octave + LOWER.index(t)
        elif t and t in UPPER:
            s = self.octave + 12 + UPPER.index(t)
        else:
            super().keyPressEvent(e)
            return
        if t in self.held:
            return
        self.held[t] = s
        self._lit()
        self.aud.press(s, self.vel.value())

    def keyReleaseEvent(self, e):
        if e.isAutoRepeat():
            return
        s = self.held.pop(e.text().lower(), None)
        if s is not None:
            self._lit()
            self.aud.release(s, self._others())

    def showEvent(self, e):
        super().showEvent(e)
        self.aud.fix_leftover()
        if self.aud.pad is not None:                  # re-check the program (may have changed on the MPC)
            self.aud.ready = False
            self.aud.select(self.aud.pad)
        self.setFocus()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.held.clear()
        self.mouse_held.clear()
        self.kb.on.clear()
        self.aud.restore()

    def shutdown(self):
        self.aud.restore_now()
