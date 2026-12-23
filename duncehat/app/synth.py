"""
synth.py - the SYNTH tab: knobs + keyboard for the Mono Synth add-on (MONOSYN.WAV) that runs on the MPC itself.

The MPC makes the sound. This page only changes numbers in the add-on's own memory, so it works whatever screen the MPC
shows. Two classes:

    SynthLink   finds the add-on, reads its settings, writes changes        (no window, easy to test)
    SynthPage   the panel: knobs, wave buttons, channel, keyboard           (only talks to SynthLink)

How the add-on is found: Open500's HUB keeps a table of the loaded add-ons (name + where its memory is). We read where the
table is (B), look for the name "monosynd" and get the address S. Then, from S + PARAMS (add-on: sdk/addons/wav_monosyn.py):

    8 x u32   WAVE VOLUME CUTOFF RESO ATTACK RELEASE OCTAVE CHANNEL
    u32       'SYN1' (checked at every read: another value = the add-on is gone, search again)
    u32       status bits, load %, how many notes are held and which one sounds
    8 x u32   commands: note on, note off, panic, switch on. The MPC empties a slot when it took the command.
"""
import time

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

import protocol as P
from theme import C, panel_font, qc, ui_font

MGR_LIMIT = 0x8848ED34            # the OS's "end of sample memory" = B, the start of the add-on area
HUB = 0x100                       # B + 0x100: the HUB's tables (sdk/hub.py, class Lay)
HUB_INST, HUB_NAME, HUB_SCR = HUB + 0x44, HUB + 0x1C4, HUB + 0x384
NAME, NAME_ORIG = b"monosynd", b"monosyn1"
PARAMS, SIG_AT, QUEUE_AT = 0x44, 0x64, 0x6C       # offsets from S; wav_monosyn.py checks the same three numbers
SIG = b"SYN1"
CMD_PANIC, CMD_ON = 0x8001, 0x8002
ST_HOOKED, ST_OVERLOAD, ST_ARMED, ST_PAGE, ST_ON = 1, 2, 4, 8, 16

# name, highest value, start value
PARAM = [("WAVE", 2, 0), ("VOLUME", 99, 80), ("CUTOFF", 99, 50), ("RESO", 99, 20), ("ATTACK", 99, 5), ("RELEASE", 99, 40),
         ("OCTAVE", 5, 1), ("CHANNEL", 17, 2)]
WAVE, VOLUME, CUTOFF, RESO, ATTACK, RELEASE, OCTAVE, CHANNEL = range(8)
NOTE_LO, NOTE_HI = 12, 83         # the synth folds other notes back by octaves
NAMES = "C C# D D# E F F# G G# A A# B".split()


def note_name(n):
    return f"{NAMES[n % 12]}{n // 12 - 1}"


class SynthLink(QObject):
    changed = Signal()            # state / values / status: redraw
    status_msg = Signal(str)

    TAG = "seqsyn:"               # link.py sends every reply with a "seq..." tag to peek_reply

    def __init__(self, link):
        super().__init__()
        self.link = link
        self.state = "search"     # search / missing / original / ready
        self.base = None          # B
        self.addr = None          # S (uncached address)
        self.values = [d for _, _, d in PARAM]
        self.bits, self.load = 0, 0
        self.count, self.top = 0, 0      # notes the MPC holds, the one that sounds (bit 7 = from keys / pads, else MIDI track)
        self.active = False       # True while the tab is open: only then we read
        self._slot = None
        self._names = {}
        self._qi = 0              # next command slot
        self._dirty = {}          # parameter -> value still to send (only the newest of a fast knob turn)
        self._hold = {}           # parameter -> polls to ignore after our own change (a read from before it may arrive late)
        self._busy = 0            # polls to skip while a search / read is on its way
        self.held = []            # notes we switched on
        link.peek_reply.connect(self._on_reply)
        self._poll = QTimer(self, interval=500, timeout=self.poll)
        self._send = QTimer(self, interval=40, timeout=self._flush)

    # ---- may we?
    @property
    def ready(self):
        return self.state == "ready"

    def blocked(self):
        """Why we can't change anything now, or None. (While recording, the MPC would store our SysEx in the take.)"""
        if self.link.recording:
            return "the MPC is recording: play the synth from the MPC"
        if not self.ready:
            return "the synth is not loaded on the MPC"
        if not self.link.allow_writes:
            return "LIVE EDIT is off (switch it on in SEQ + TRACK)"
        return None

    # ---- reading
    def set_active(self, on):
        self.active = on
        if on:
            self._busy = 0
            self._poll.start()
            self.poll()
        else:
            self.release_all()
            self._flush()
            self._poll.stop()

    def poll(self):
        if not self.active or self.link.recording:
            return
        if self._busy:
            self._busy -= 1
            return
        self._busy = 4            # a reply sets it back to 0; without one we try again after 4 polls
        if self.ready:
            self.link.peek(self.addr + SIG_AT, 8, self.TAG + "sig")
            self.link.peek(self.addr + PARAMS, 32, self.TAG + "par")
        else:
            self.link.peek(MGR_LIMIT, 4, self.TAG + "base")

    def _set_state(self, s):
        if s != self.state:
            self.state = s
            self.changed.emit()

    def _on_reply(self, tag, d):
        if not tag.startswith(self.TAG):
            return
        what = tag[len(self.TAG):]
        b = bytes(d.get("bytes") or b"")
        if what == "w":
            if d.get("timeout"):
                self.status_msg.emit("SYNTH: the MPC didn't answer a change")
            return
        if d.get("timeout") or not b:
            return
        if what == "base" and len(b) >= 4:
            self.base = P.u32(b, 0)
            if not 0x88800000 <= self.base < 0x90000000 or self.base & 0xFFF:
                self._busy = 0
                self._set_state("missing")
                return
            self._names = {}
            for i in range(4):    # 16 names of 8 bytes, 32 bytes per read
                self.link.peek(self.base + HUB_NAME + 32 * i, 32, f"{self.TAG}n{i}")
        elif what in ("n0", "n1", "n2", "n3") and len(b) >= 32:
            for k in range(4):
                self._names[int(what[1]) * 4 + k] = b[8 * k:8 * k + 8]
            if len(self._names) == 16:
                self._pick()
        elif what == "inst" and len(b) >= 4:
            if P.u32(b, 0) == 1:
                self.link.peek(self.base + HUB_SCR + 4 * self._slot, 4, self.TAG + "scr")
            else:                 # an old entry of a removed add-on
                self._busy = 0
                self._set_state("missing")
        elif what == "scr" and len(b) >= 4:
            self.addr = P.u32(b, 0) | 0x20000000
            self._qi, self._dirty, self._hold = 0, {}, {}
            self.link.peek(self.addr + SIG_AT, 8, self.TAG + "sig")
            self.link.peek(self.addr + PARAMS, 32, self.TAG + "par")
        elif what == "sig" and len(b) >= 8:
            if b[:4] != SIG:
                self._busy, self.held = 0, []
                self._set_state("search" if self.ready else "missing")
                return
            v = P.u32(b, 4)
            new = (v & 0xFF, v >> 8 & 0xFF, v >> 16 & 0xFF, v >> 24)      # one u32, four bytes
            fresh = self.state != "ready"
            if fresh or new != (self.bits, self.load, self.count, self.top):
                self.bits, self.load, self.count, self.top = new
                self.state = "ready"
                self.changed.emit()
        elif what == "par" and len(b) >= 32 and self.ready:
            self._busy = 0
            before = list(self.values)
            for i, (_, hi, _) in enumerate(PARAM):
                if i in self._dirty:
                    continue
                if self._hold.get(i):
                    self._hold[i] -= 1
                    continue
                v = P.u32(b, 4 * i)
                v = v & 0xFF if i in (WAVE, CHANNEL) else v
                self.values[i] = min(v, hi)
            if before != self.values:
                self.changed.emit()

    def _pick(self):
        for want, st in ((NAME, None), (NAME_ORIG, "original")):
            ks = [k for k, n in self._names.items() if n == want]
            if ks and st is None:
                self._slot = ks[0]
                self.link.peek(self.base + HUB_INST + 4 * ks[0], 4, self.TAG + "inst")
                return
            if ks:
                self._busy = 0
                self._set_state(st)
                return
        self._busy = 0
        self._set_state("missing")

    # ---- writing: only inside the add-on's own block, never anywhere else
    def _refuse(self):
        why = self.blocked()
        if why:
            self.status_msg.emit("SYNTH · " + why)
        return why is not None

    def set(self, i, v):
        v = max(0, min(PARAM[i][1], int(v)))
        if v == self.values[i]:
            return
        if self._refuse():
            self.changed.emit()   # the knob jumps back
            return
        if i in (OCTAVE, CHANNEL):
            self.release_all()
        self.values[i] = v
        self._dirty[i] = v
        if not self._send.isActive():
            self._flush()
            self._send.start()
        self.changed.emit()

    def _flush(self):
        if not self._dirty:
            self._send.stop()
            return
        if self.blocked():
            self._dirty = {}
            return
        for i, v in self._dirty.items():
            self._hold[i] = 1
            self.link.poke(self.addr + PARAMS + 4 * i, v.to_bytes(4, "little"), self.TAG + "w")
        self._dirty = {}

    def command(self, word, tries=2):
        # tries=1 for note-ons: link.poke resends after 0.6 s without a reply, and if the first one did arrive the
        # resend plays the note again after its note-off was handled -> a note that starts by itself and hangs.
        self.link.poke(self.addr + QUEUE_AT + 4 * self._qi, word.to_bytes(4, "little"), self.TAG + "w", tries=tries)
        self._qi = (self._qi + 1) % 8

    def turn_on(self):
        if not self._refuse():
            self.command(CMD_ON)
            self._busy = 0

    def panic(self):
        self.held = []
        if not self._refuse():
            self.command(CMD_PANIC)

    def note_on(self, n, vel=100):
        if n in self.held or not NOTE_LO <= n <= NOTE_HI or self._refuse():
            return False
        if not self.bits & ST_HOOKED:
            self.status_msg.emit("SYNTH · turn the synth on first")
            return False
        self.held.append(n)
        self.command((max(1, min(127, vel)) << 16) | 0x100 | n, tries=1)
        return True

    def note_off(self, n):
        if n in self.held:
            self.held.remove(n)
            if self.ready:
                self.command(n)   # also while recording just started: better one stray SysEx than a note that hangs

    def release_all(self):
        for n in list(self.held):
            self.note_off(n)

    def headline(self):
        """(led, text) for the status line."""
        if not self.link.connected:
            return "off", "waiting for the MPC"
        if self.state == "search":
            return "wait", "looking for the synth…"
        if self.state == "missing":
            return "off", "not loaded · on the MPC: LOAD HUB.WAV, then MONOSYN.WAV"
        if self.state == "original":
            return "error", "this is the original MONOSYN.WAV · load the one from duncehat/build"
        if self.bits & ST_OVERLOAD:
            return "error", f"stopped itself: too much work for the MPC ({self.load} %) · press TURN ON to try again"
        if self.bits & ST_HOOKED:
            now = f" · playing {note_name(self.top & 0x7F)} from {'the keys' if self.top & 0x80 else 'a MIDI track'}" if self.count else ""
            return "ok", f"on · uses {self.load} % of the MPC" + now
        if self.values[CHANNEL] == 0:
            return "off", "MIDI channel is OFF · pick a channel, then TURN ON"
        if self.bits & ST_ON:
            return "wait", "the audio is in use by another add-on (Master FX?)"
        return "off", "loaded, but off"


# ------------------------------------------------------------------ the panel
class Knob(QWidget):
    """Drag up/down or scroll. Double-click = start value. Shift = fine."""
    turned = Signal(int)

    def __init__(self, label, hi, start, tip=""):
        super().__init__()
        self.label, self.hi, self.start, self.value = label, hi, start, start
        self._drag = None
        self.setFixedSize(92, 122)
        self.setCursor(Qt.SizeVerCursor)
        self.setToolTip((tip + "\n" if tip else "") + "Drag up/down or scroll. Shift = fine. Double-click = start value.")

    def set_value(self, v):
        if v != self.value:
            self.value = v
            self.update()

    def _go(self, v):
        self.turned.emit(max(0, min(self.hi, int(round(v)))))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = [e.position().y(), float(self.value)]

    def mouseMoveEvent(self, e):
        if self._drag:
            y = e.position().y()
            self._drag[1] += (self._drag[0] - y) * self.hi / (900 if e.modifiers() & Qt.ShiftModifier else 180)
            self._drag[1] = max(0.0, min(float(self.hi), self._drag[1]))
            self._drag[0] = y
            self._go(self._drag[1])

    def mouseReleaseEvent(self, _):
        self._drag = None

    def mouseDoubleClickEvent(self, _):
        self._drag = None
        self._go(self.start)

    def wheelEvent(self, e):
        d = e.angleDelta().y() or e.angleDelta().x()
        if d:
            self._go(self.value + (1 if d > 0 else -1) * (1 if e.modifiers() & Qt.ShiftModifier else 3))

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, on = self.width(), self.isEnabled()
        p.setPen(qc("label" if on else "text_dim"))
        p.setFont(panel_font(13))
        p.drawText(QRectF(0, 0, w, 18), Qt.AlignCenter, self.label)
        cx, cy, r = w / 2, 61.0, 27.0
        arc = QRectF(cx - r - 7, cy - r - 7, 2 * r + 14, 2 * r + 14)
        part = self.value / self.hi
        p.setPen(QPen(qc("line"), 4, Qt.SolidLine, Qt.FlatCap))
        p.drawArc(arc, 225 * 16, -270 * 16)
        if on:
            p.setPen(QPen(qc("accent"), 4, Qt.SolidLine, Qt.FlatCap))
            p.drawArc(arc, 225 * 16, int(-270 * 16 * part))
        g = QRadialGradient(QPointF(cx - r * 0.3, cy - r * 0.4), r * 1.4)
        g.setColorAt(0, qc("knob").lighter(115) if on else qc("knob_lo").darker(115))     # off: a dark, flat cap
        g.setColorAt(1, qc("knob_lo") if on else qc("knob_lo").darker(190))
        p.setPen(QPen(QColor(0, 0, 0, 150), 1))
        p.setBrush(QBrush(g))
        p.drawEllipse(QPointF(cx, cy), r, r)
        p.save()
        p.translate(cx, cy)
        p.rotate(-135 + 270 * part)
        p.setPen(QPen(qc("body"), 3, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(0, -r * 0.4), QPointF(0, -r * 0.85))
        p.restore()
        p.setPen(qc("accent" if on else "text_dim"))
        p.setFont(ui_font(14, True))
        p.drawText(QRectF(0, 101, w, 20), Qt.AlignCenter, str(self.value))


class WaveButton(QPushButton):
    def __init__(self, kind, name):
        super().__init__()
        self.kind = kind
        self.setCheckable(True)
        self.setFixedSize(74, 48)
        self.setToolTip(name)

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(14, 13, -14, -13)
        pts = {0: [(0, 1), (.5, 0), (.5, 1), (1, 0), (1, 1)],
               1: [(0, 1), (0, 0), (.25, 0), (.25, 1), (.5, 1), (.5, 0), (.75, 0), (.75, 1), (1, 1)],
               2: [(0, 1), (.25, 0), (.5, 1), (.75, 0), (1, 1)]}[self.kind]
        path = QPainterPath()
        for k, (x, y) in enumerate(pts):
            q = QPointF(r.left() + x * r.width(), r.top() + y * r.height())
            path.lineTo(q) if k else path.moveTo(q)
        p.setPen(QPen(qc("text_dim" if not self.isEnabled() else "accent" if self.isChecked() else "label"), 2))
        p.drawPath(path)


class Keyboard(QWidget):
    """Three octaves from the synth's octave. Click / glide; lower on a key = harder, like on a real one."""
    pressed = Signal(int, int)
    released = Signal(int)
    OCTAVES = 3
    BLACK = {1: 0, 3: 1, 6: 3, 8: 4, 10: 5}       # semitone -> white key on its left

    def __init__(self, synth):
        super().__init__()
        self.synth = synth
        self.mouse_note = None
        self.setMinimumHeight(150)
        self.setMaximumHeight(230)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def first(self):
        return 12 + 12 * self.synth.values[OCTAVE]

    def keys(self):
        """[(note, rect, black)]: white ones first, black ones on top of them."""
        ww = (self.width() - 2) / (7 * self.OCTAVES)
        h = self.height() - 2
        white, black = [], []
        for o in range(self.OCTAVES):
            for k, s in enumerate((0, 2, 4, 5, 7, 9, 11)):
                white.append((self.first() + 12 * o + s, QRectF(1 + (7 * o + k) * ww, 1, ww, h), False))
            for s, k in self.BLACK.items():
                black.append((self.first() + 12 * o + s, QRectF(1 + (7 * o + k + 0.68) * ww, 1, ww * 0.64, h * 0.6), True))
        return white + black

    def at(self, pos):
        for n, r, _ in reversed(self.keys()):
            if r.contains(pos):
                return (n, int(50 + 77 * max(0.0, min(1.0, (pos.y() - r.top()) / r.height())))) if n <= NOTE_HI else None
        return None

    def mousePressEvent(self, e):
        self.setFocus()
        hit = self.at(e.position()) if e.button() == Qt.LeftButton else None
        if hit:
            self.mouse_note = hit[0]
            self.pressed.emit(*hit)

    def mouseMoveEvent(self, e):
        if self.mouse_note is None:
            return
        hit = self.at(e.position())
        if hit and hit[0] != self.mouse_note:
            old, self.mouse_note = self.mouse_note, hit[0]
            self.pressed.emit(*hit)       # new key first, then let go of the old one: the synth glides over (legato)
            self.released.emit(old)

    def mouseReleaseEvent(self, _):
        if self.mouse_note is not None:
            self.released.emit(self.mouse_note)
            self.mouse_note = None

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        on = self.isEnabled()
        for n, r, black in self.keys():
            col = qc("accent") if n in self.synth.held else qc("body_side" if black else "cream")
            if n > NOTE_HI or not on:
                col = qc("body" if black else "knob_lo")
            p.setPen(QPen(QColor(0, 0, 0), 1))
            p.setBrush(col)
            p.drawRoundedRect(r.adjusted(0.5, 0, -0.5, 0), 3, 3)
            if n % 12 == 0 and not black and n <= NOTE_HI:
                p.setPen(qc("body"))
                p.setFont(ui_font(11, True))
                p.drawText(r.adjusted(0, 0, 0, -6), Qt.AlignHCenter | Qt.AlignBottom, note_name(n))


class SynthPage(QWidget):
    status_msg = Signal(str)
    # typing keyboard: bottom row = first octave, top row = second (same layout as FL Studio)
    TYPE = {getattr(Qt, "Key_" + k): i for i, k in enumerate("Z S X D C V G B H N J M".split())}
    TYPE.update({getattr(Qt, "Key_" + k): 12 + i for i, k in enumerate("Q 2 W 3 E R 5 T 6 Y 7 U".split())})
    ON_TIP = "Starts the synth on the MPC. Needed once after each power-on."

    def __init__(self, link):
        super().__init__()
        self.synth = s = SynthLink(link)
        self.link = link
        self._typed = {}
        self.setFocusPolicy(Qt.StrongFocus)
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(14)

        head = QHBoxLayout()
        t = QLabel("MONO SYNTH")
        t.setStyleSheet(f"font-size: 20px; font-weight: 900; letter-spacing: 2px; color: {C['label']};")
        head.addWidget(t)
        head.addSpacing(16)
        self.dot = QLabel("●")
        head.addWidget(self.dot)
        self.line = QLabel("")
        head.addWidget(self.line, 1)
        self.on_btn = QPushButton("TURN ON")
        self.on_btn.setToolTip(self.ON_TIP)
        self.on_btn.clicked.connect(s.turn_on)
        self.panic_btn = QPushButton("PANIC")
        self.panic_btn.setToolTip("Stops every note of the synth (Esc)")
        self.panic_btn.clicked.connect(s.panic)
        for b in (self.on_btn, self.panic_btn):
            b.setMinimumWidth(100)
            b.setFocusPolicy(Qt.NoFocus)
            head.addWidget(b)
        root.addLayout(head)

        row = QHBoxLayout()
        row.setSpacing(12)
        waves = QHBoxLayout()
        self.wave_btns = []
        grp = QButtonGroup(self)
        for i, n in enumerate(("Saw", "Square", "Triangle")):
            b = WaveButton(i, n)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False, k=i: s.set(WAVE, k))
            grp.addButton(b)
            waves.addWidget(b)
            self.wave_btns.append(b)
        self.knobs = {
            CUTOFF: Knob("CUTOFF", 99, 50, "Low-pass filter, 24 dB: lower = darker"),
            RESO: Knob("RESO", 99, 20, "Resonance: a peak at the cutoff"),
            ATTACK: Knob("ATTACK", 99, 5, "How slowly a note comes in"),
            RELEASE: Knob("RELEASE", 99, 40, "How long a note rings on after you let go"),
            VOLUME: Knob("VOLUME", 99, 80)}
        for i, k in self.knobs.items():
            k.turned.connect(lambda v, j=i: s.set(j, v))
        self.oct_l = QLabel("C1")
        self.oct_l.setAlignment(Qt.AlignCenter)
        self.oct_l.setMinimumWidth(36)
        self.oct_l.setStyleSheet(f"color: {C['accent']}; font-weight: bold; font-size: 14px;")
        self.oct_btns = [QPushButton("−"), QPushButton("+")]
        for b, d in zip(self.oct_btns, (-1, 1)):
            b.setFixedWidth(34)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False, k=d: s.set(OCTAVE, s.values[OCTAVE] + k))
        self.chan = QComboBox()
        self.chan.addItems(["OFF", "ALL"] + [str(c) for c in range(1, 17)])
        self.chan.setToolTip("The synth plays MPC tracks of type MIDI that send on this channel.")
        self.chan.setFocusPolicy(Qt.NoFocus)         # else the typing keys go to this list instead of the keyboard
        self.chan.activated.connect(lambda i: s.set(CHANNEL, i))
        octave = QHBoxLayout()
        for w in (self.oct_btns[0], self.oct_l, self.oct_btns[1]):
            octave.addWidget(w)
        row.addWidget(self._box("OSCILLATOR", waves))
        row.addWidget(self._box("FILTER", self._knob_row(CUTOFF, RESO)))
        row.addWidget(self._box("AMP", self._knob_row(ATTACK, RELEASE, VOLUME)))
        keys = QVBoxLayout()
        keys.addWidget(self._small("OCTAVE (also the MPC's pads)"))
        keys.addLayout(octave)
        keys.addSpacing(6)
        keys.addWidget(self._small("MIDI CHANNEL"))
        keys.addWidget(self.chan)
        row.addWidget(self._box("KEYS", keys))
        row.addStretch(1)
        root.addLayout(row)

        self.keys = Keyboard(s)
        self.keys.pressed.connect(self._down)
        self.keys.released.connect(self._up)
        root.addWidget(self.keys, 1)
        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet(f"color: {C['text_dim']};")
        root.addWidget(self.hint)
        root.addStretch(1)

        s.changed.connect(self.refresh)
        s.status_msg.connect(self.status_msg)
        link.state_changed.connect(self.refresh)
        link.status.connect(lambda *_: self.refresh())
        self.refresh()

    @staticmethod
    def _small(text):
        lab = QLabel(text)
        lab.setObjectName("h")
        return lab

    def _box(self, title, inner):
        f = QFrame()
        f.setObjectName("synbox")
        f.setStyleSheet(f"QFrame#synbox {{ background: {C['body']}; border: 1px solid {C['body_edge']}; border-radius: 6px; }}"
                        f" QFrame#synbox QLabel, QFrame#synbox Knob {{ background: transparent; }}")
        lay = QVBoxLayout(f)
        lay.setContentsMargins(14, 10, 14, 12)
        lab = QLabel(title)
        lab.setStyleSheet(f"color: {C['label_fn']}; font-weight: bold; letter-spacing: 1px;")
        lay.addWidget(lab)
        lay.addStretch(1)
        lay.addLayout(inner)
        lay.addStretch(1)
        return f

    def _knob_row(self, *which):
        lay = QHBoxLayout()
        for i in which:
            lay.addWidget(self.knobs[i])
        return lay

    # ---- state -> screen
    def refresh(self):
        s = self.synth
        led, text = s.headline()
        self.dot.setStyleSheet("font-size: 16px; color: %s;" % {
            "ok": C["led_green"], "error": C["led_red"], "wait": C["accent"]}.get(led, C["text_dim"]))
        why = s.blocked()
        free = why is None
        if self.link.recording:
            text += " · MPC is recording: paused"
        elif why and s.ready:                    # (not loaded: the headline says that already)
            text += " · " + why                  # e.g. LIVE EDIT is off: say why everything is grey
        self.line.setText(text)
        hooked = bool(s.bits & ST_HOOKED)
        self.on_btn.setEnabled(free and not hooked and s.values[CHANNEL] != 0)
        off = why or ("the synth is on already" if hooked else "pick a MIDI channel first" if s.values[CHANNEL] == 0
                      else None)
        self.on_btn.setToolTip(self.ON_TIP + (f"\nGrey now: {off}" if off and not self.on_btn.isEnabled() else ""))
        self.panic_btn.setEnabled(free)
        if s.held and not (free and hooked):     # a switched-off key never gets its "mouse up": let go ourselves
            self._let_go()
        for w in (*self.wave_btns, *self.knobs.values(), *self.oct_btns, self.chan):
            w.setEnabled(free)
        self.keys.setEnabled(free and hooked)
        for i, b in enumerate(self.wave_btns):
            b.setChecked(i == s.values[WAVE])
        for i, k in self.knobs.items():
            k.set_value(s.values[i])
        self.oct_l.setText(f"C{s.values[OCTAVE]}")
        self.oct_l.setStyleSheet(f"color: {C['accent'] if free else C['text_dim']}; font-weight: bold; font-size: 14px;")
        if self.chan.currentIndex() != s.values[CHANNEL]:
            self.chan.setCurrentIndex(s.values[CHANNEL])
        ch = self.chan.itemText(s.values[CHANNEL])
        seq = (f"To sequence it: on the MPC, set a track to type MIDI, channel {'1–16 (any)' if ch == 'ALL' else ch}."
               if ch != "OFF" else "Channel OFF: no MPC track plays the synth.")
        self.hint.setText("Keyboard: Z S X D C … = first octave, Q 2 W 3 E … = second, Esc = panic. One note at a time.  " + seq
                          + ("" if self.link.allow_writes else "  View only: switch LIVE EDIT on in SEQ + TRACK."))
        self.keys.update()

    # ---- playing
    def _down(self, n, vel):
        if self.synth.note_on(n, vel):
            self.keys.update()

    def _up(self, n):
        self.synth.note_off(n)
        self.keys.update()

    def keyPressEvent(self, e):
        k = e.key()
        if k == Qt.Key_Escape:
            self.synth.panic()
            self.keys.update()
        elif k in self.TYPE and not e.modifiers() & (Qt.ControlModifier | Qt.AltModifier):
            if not e.isAutoRepeat() and k not in self._typed:
                self._typed[k] = self.keys.first() + self.TYPE[k]     # remembered: the octave may change meanwhile
                self._down(self._typed[k], 100)
        else:
            super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.isAutoRepeat():
            return
        n = self._typed.pop(e.key(), None)
        if n is not None:
            self._up(n)
        else:
            super().keyReleaseEvent(e)

    def _let_go(self):
        self._typed.clear()
        self.keys.mouse_note = None
        self.synth.release_all()

    def showEvent(self, e):
        super().showEvent(e)
        self.synth.set_active(True)
        self.refresh()                           # LIVE EDIT may have been switched meanwhile

    def hideEvent(self, e):
        self._let_go()
        self.synth.set_active(False)
        super().hideEvent(e)

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == e.Type.ActivationChange and not self.isActiveWindow():
            self._let_go()                       # Alt+Tab with a key down: no hanging note

    def shutdown(self):
        """App closes: a held key still has to be let go on the MPC, so wait a moment until that is sent."""
        if not self.synth.held:
            return
        self._let_go()
        w, end = self.link.worker, time.time() + 0.5
        while w and (w.reqs or w.pending) and time.time() < end:
            time.sleep(0.01)
