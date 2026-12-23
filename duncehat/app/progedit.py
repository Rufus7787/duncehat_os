"""
progedit.py - the PAD panel: a pad's sound settings, LIVE from the MPC's program memory.

Map found with tools/prog_probe.py on Rufus' MPC500 (2026-12-12, see the probe and the project doc):
    *(u16*)0x8847C0E2         index of the current program
    0x8837B5AC + index*0x1F98 the program: 0x18 header, then 48 pads x 0xA4 bytes (MPC1000 .PGM layout)
    program      +0x04 program name (16 B)
    pad record:  4 sample layers x 0x18 (name 16 B, +0x11 level, +0x14 tune s16 in cents, +0x16 play mode),
                 then +0x62 poly/mono, +0x63 mute group, +0x66 attack, +0x67 decay, +0x68 decay mode,
                 +0x6B velocity -> level depth, +0x71 filter type, +0x72 filter freq, +0x73 resonance,
                 +0x90 pan (0 left, 50 centre; one per pad, not per layer)
    +0x1ED8      pad -> note (48 B)       (all confirmed with the probe, 2026-12-12, two sessions)

Two parts, like seqtrack.py:
    ProgLive   reads the selected pad (0xA4 bytes = 6 PEEKs), follows edits made on the MPC (every 2 s), and
               writes one setting: same program still selected? -> POKE -> read back. Only with LIVE EDIT on.
    PadPanel   48 pad buttons + the settings of the chosen pad / layer.
Writes go to the MPC's RAM, like every edit on the MPC itself: SAVE on the MPC to keep them.
"""
import struct
import time

from PySide6.QtCore import Qt, QObject, QTimer, Signal
from PySide6.QtWidgets import (QWidget, QGridLayout, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QSlider,
                               QDoubleSpinBox, QButtonGroup, QComboBox)

from theme import C

PROG_BASE, PROG_IDX, PROG_SIZE = 0x8837B5AC, 0x8847C0E2, 0x1F98
HEAD, PADS, PAD_SIZE, LAYER_SIZE = 0x18, 48, 0xA4, 0x18
PAD_TO_NOTE = 0x1ED8
BANK_COLS = ["#e8c94a", "#45c8f5", "#9dff3a", "#ff7a5c"]
WATCH_MS = 3000                      # re-read the selected pad (follows edits made on the MPC) ...
WATCH_MS_PLAYING = 8000              # ... but less often while the MPC plays (traffic budget, see seqtrack.py)

# name: (where, offset, kind, lo, hi, label)   where = "layer" (+ layer * 0x18) or "pad"
FIELDS = {
    "level":  ("layer", 0x11, "u8",  0, 100, "Sample level"),
    "tune":   ("layer", 0x14, "s16", -3600, 3600, "Tune"),
    "attack": ("pad", 0x66, "u8", 0, 100, "Attack"),
    "decay":  ("pad", 0x67, "u8", 0, 100, "Decay"),
    "velo":   ("pad", 0x6B, "u8", 0, 100, "Velocity → level"),
    "freq":   ("pad", 0x72, "u8", 0, 100, "Filter freq"),
    "res":    ("pad", 0x73, "u8", 0, 100, "Resonance"),
    "pan":    ("pad", 0x90, "u8", 0, 100, "Pan"),         # 0 = left, 50 = centre (probe 2026-12-12), 100 = right?
    # choices: (where, offset, "enum", {value: text}, None, label). "?" = value not seen on the MPC yet
    "play":   ("layer", 0x16, "enum", {0: "One shot", 1: "Note on"}, None, "Play mode"),
    "voice":  ("pad", 0x62, "enum", {0: "Poly", 1: "Mono"}, None, "Voice"),
    "mgroup": ("pad", 0x63, "enum", {0: "Off", **{k: str(k) for k in range(1, 33)}}, None, "Mute group"),
    "dmode":  ("pad", 0x68, "enum", {0: "End", 1: "Start"}, None, "Decay mode"),
    "ftype":  ("pad", 0x71, "enum", {0: "Off?", 1: "Lowpass", 2: "Bandpass?", 3: "Highpass"}, None, "Filter type"),
}
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def note_name(n):
    return f"{NOTE_NAMES[n % 12]}{n // 12 - 2}"        # MPC style: note 36 = C1


def pad_label(i):
    return f"{'ABCD'[i // 12]}{i % 12 + 1:02d}"


def field_offset(name, layer):
    where, off = FIELDS[name][:2]
    return off + (layer * LAYER_SIZE if where == "layer" else 0)


def parse_pad(b):
    """0xA4 bytes -> {"names": [4], "layers": [{level, tune} x4], attack, decay, velo, freq, res}."""
    out = {"names": [], "layers": []}
    for k in range(4):
        o = k * LAYER_SIZE
        out["names"].append(bytes(b[o:o + 16]).split(b"\0")[0].decode("latin-1").strip())
        out["layers"].append({})
    for name, (where, off, kind, *_r) in FIELDS.items():
        if where == "pad":
            out[name] = b[off]
        else:
            for k in range(4):
                o = k * LAYER_SIZE + off
                out["layers"][k][name] = struct.unpack_from("<h", b, o)[0] if kind == "s16" else b[o]
    return out


def encode(name, value):
    kind = FIELDS[name][2]
    return list(struct.pack("<h", int(value))) if kind == "s16" else [int(value) & 0xFF]


class ProgLive(QObject):
    loaded = Signal(int, dict)        # pad, parsed record
    names = Signal(list)              # layer-1 sample name of all 48 pads (after a program change)
    status = Signal(str)
    message = Signal(str)
    logged = Signal(str)

    def __init__(self, link):
        super().__init__()
        self.link = link
        link.peek_reply.connect(self._on_reply)
        self.active = False
        self.pad = 0
        self.prog = None              # current program index
        self.rec = None               # parsed record of self.pad
        self.prog_name = ""
        self.note = None              # MIDI note of self.pad
        self.raw = None
        self._step = None
        self._again = False
        self._buf = b""
        self._names_q = []
        self._names = [""] * PADS
        self._w = None                # write in progress
        self._queue = {}              # (setting, layer, pad) -> latest job asked while a write was busy (drags)
        self.t = QTimer(self)
        self.t.timeout.connect(self._watch)
        self.t.start(WATCH_MS)

    # ---- helpers
    def _dbg(self, text):
        if getattr(self.link, "seq_debug", False):
            print(f"[pad {time.strftime('%H:%M:%S')}] {text}", flush=True)

    def _ok(self):
        w = self.link.worker
        return bool(w and self.link.connected and not self.link.recording and len(w.reqs) <= 1)

    @property
    def base(self):
        return PROG_BASE + (self.prog or 0) * PROG_SIZE

    def pad_addr(self, pad):
        return self.base + HEAD + pad * PAD_SIZE

    # ---- reading
    def select(self, pad):
        """Another pad: forget the old values first (never show pad A's values under pad B's name)."""
        if pad != self.pad:
            self.rec = self.raw = None
            self.loaded.emit(pad, {})
        self.pad = pad
        if self._step:
            self._again = True               # busy reading: read this pad as soon as that's done
        else:
            self.refresh()

    def refresh(self):
        if self._step or self._w or not self.link.connected or self.link.recording:
            return
        self._step = "idx"
        self.link.peek(PROG_IDX, 2, "seqp:idx")

    def _watch(self):
        if not self.active:
            return
        now = time.time()
        if self.link.playing and now - getattr(self, "_last_watch", 0) < WATCH_MS_PLAYING / 1000:
            return
        self._last_watch = now
        if self._ok():
            self.refresh()
        else:
            self._dbg(f"watch skipped (connected {self.link.connected}, recording {self.link.recording}, "
                      f"step {self._step}, writing {bool(self._w)})")

    def _read_record(self):
        self._step, self._buf = "rec", b""
        self._peek_more()

    def _peek_more(self):
        a = self.pad_addr(self.pad) + len(self._buf)
        self.link.peek(a, min(32, PAD_SIZE - len(self._buf)), "seqp:rec")

    def _on_reply(self, tag, d):
        if not tag.startswith("seqp:"):
            return
        what = tag[5:]
        if what.startswith("w_"):
            self._write_step(what, d)
            return
        if d.get("timeout"):
            self._step = None
            self._dbg(f"no answer to {what}")
            self.status.emit("the MPC didn't answer")
            return
        b = bytes(d.get("bytes") or [])
        if what == "idx":
            self._dbg(f"program index {b.hex()} (had {self.prog})")
            idx = struct.unpack("<H", b[:2])[0] if len(b) >= 2 else 0
            if idx != self.prog:              # another program: its name, then all 48 sample names (48 PEEKs)
                self.prog = idx
                self._names_q = list(range(PADS))
                self._names = [""] * PADS
                self._step = "pname"
                self.link.peek(self.base + 4, 16, "seqp:pname")
            else:
                self._read_record()
        elif what == "pname":
            self.prog_name = b.split(b"\0")[0].decode("latin-1").strip()
            self._dbg(f"program #{self.prog} name '{self.prog_name}'")
            self._next_name()
        elif what == "rec":
            self._buf += b
            if len(self._buf) < PAD_SIZE:
                self._peek_more()
                return
            if self._again:                       # the pad changed while we were reading: read again
                self._again = False
                self._read_record()
                return
            self.link.peek(self.base + PAD_TO_NOTE + self.pad, 1, "seqp:note")
        elif what == "note":
            self._step = None
            note = b[0] if b else None
            if self._buf != self.raw or note != self.note:
                self.raw, self.note = self._buf, note
                self.rec = parse_pad(self._buf)
                self.rec["note"] = note
                self._dbg(f"pad {pad_label(self.pad)} read: " + ", ".join(
                    f"{k} {fmt_value(k, self.rec[k])}" for k in FIELDS if FIELDS[k][0] == "pad")
                    + f" | layer 1: {self.rec['names'][0]} level {self.rec['layers'][0]['level']} "
                      f"tune {self.rec['layers'][0]['tune']}")
                self.loaded.emit(self.pad, self.rec)
            self.status.emit(f"program #{self.prog} {self.prog_name}")
        elif what.startswith("name"):
            p = int(what[4:])
            self._names[p] = b.split(b"\0")[0].decode("latin-1").strip()
            self._next_name()

    def _next_name(self):
        if self._names_q:
            p = self._names_q.pop(0)
            self._step = "names"
            self.link.peek(self.pad_addr(p), 16, f"seqp:name{p}")
        else:
            self.names.emit(list(self._names))
            self.raw = None                   # force a fresh 'loaded' for the selected pad
            self._read_record()

    # ---- writing one setting (guarded)
    def write(self, name, layer, value):
        L = self.link
        self._dbg(f"write asked: {name} layer {layer + 1} = {value} (LIVE EDIT {L.allow_writes}, "
                  f"program {self.prog}, pad record {'yes' if self.rec else 'NOT READ'})")
        if not L.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to change the MPC")
            return False
        if L.recording:
            self.message.emit("The MPC is recording: no changes now")
            return False
        if self.prog is None or self.rec is None:
            return False
        job = {"name": name, "layer": layer, "value": value, "pad": self.pad, "prog": self.prog,
               "addr": self.pad_addr(self.pad) + field_offset(name, layer), "data": encode(name, value)}
        if self._w:                           # a slider is being dragged: only its last value matters
            self._queue[(name, layer, self.pad)] = job
            return True
        self._w = job
        L.peek(PROG_IDX, 2, "seqp:w_idx")
        return True

    def _write_step(self, what, d):
        w = self._w
        if not w:
            return
        L = self.link
        if d.get("timeout"):
            self._w = None
            self.message.emit("The MPC didn't answer: setting not changed (check on the MPC)")
            return
        b = bytes(d.get("bytes") or [])
        if what == "w_idx":
            if len(b) < 2 or struct.unpack("<H", b[:2])[0] != w["prog"]:
                self._w = None
                self._queue.clear()
                self.message.emit("Another program is selected on the MPC now: nothing changed, reading it again")
                self.prog = None
                self.refresh()
                return
            self._dbg(f"POKE 0x{w['addr']:08X} <- {bytes(w['data']).hex()}")
            L.poke(w["addr"], w["data"], "seqp:w_set")
        elif what == "w_set":
            L.peek(w["addr"], len(w["data"]), "seqp:w_chk")
        elif what == "w_chk":
            self._w = None
            ok = list(b) == w["data"]
            self._dbg(f"read back {b.hex()} -> {'OK' if ok else 'DIFFERENT'}")
            if ok:
                rec = self.rec if w["pad"] == self.pad else None
                if rec is not None:              # keep our copy in step without a full re-read
                    if FIELDS[w["name"]][0] == "layer":
                        rec["layers"][w["layer"]][w["name"]] = w["value"]
                    else:
                        rec[w["name"]] = w["value"]
                    self.raw = None
                label = FIELDS[w["name"]][5] + (f" (layer {w['layer'] + 1})" if FIELDS[w["name"]][0] == "layer" else "")
                self.logged.emit(f"{pad_label(w['pad'])} {label} → {fmt_value(w['name'], w['value'])}")
            else:
                self.message.emit(f"The MPC did not keep the change (read back {b.hex()})")
            if self._queue:
                key = next(iter(self._queue))
                self._w = self._queue.pop(key)
                L.peek(PROG_IDX, 2, "seqp:w_idx")


def pan_text(v):
    return "C" if v == 50 else (f"L{50 - v}" if v < 50 else f"R{v - 50}")


def fmt_value(name, v):
    if name == "pan":
        return pan_text(v)
    if name == "tune":
        return f"{v / 100:+.2f} semitones"
    if FIELDS[name][2] == "enum":
        return FIELDS[name][3].get(v, f"value {v}")
    return str(v)


# ------------------------------------------------------------------ the panel
SLIDER_MAX_W = 380            # a maximised window: sliders stop here (they used to stretch to ~700 px next to small pads)
TUNE_MAX_W = 130              # the Tune box: room for "-36.00 st", not the whole column


class PadPanel(QWidget):
    pad_chosen = Signal(int)

    def __init__(self, link, parent=None):
        super().__init__(parent)
        self.link = link
        self.live = ProgLive(link)
        self.layer = 0
        self._loading = False
        self.pending = {}             # name -> value waiting for the debounce
        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(120)
        self.debounce.timeout.connect(self._flush)

        root = QHBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(10)

        # left: pad picker (4 banks x 12)
        left = QVBoxLayout()
        top = QHBoxLayout()
        h = QLabel("PADS")
        h.setObjectName("h")
        self.title = QLabel("—")
        self.title.setStyleSheet("font-weight: bold;")
        self.state = QLabel("")
        self.state.setStyleSheet(f"color: {C['text_dim']};")
        self._state = ""                          # ProgLive's last status line (see _status)
        top.addWidget(h)
        top.addWidget(self.title)
        top.addStretch(1)
        top.addWidget(self.state)
        left.addLayout(top)
        self.context = QLabel("")                 # whose program this is (set by the SEQ + TRACK page)
        self.context.setWordWrap(True)
        left.addWidget(self.context)
        grid = QGridLayout()
        grid.setSpacing(3)
        self.pad_btns = []
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        for p in range(PADS):
            b = QPushButton(pad_label(p))
            b.setCheckable(True)
            b.setFixedSize(48, 32)
            b.setStyleSheet(f"QPushButton {{ font-size: 9px; padding: 1px; border-left: 3px solid "
                            f"{BANK_COLS[p // 12]}; text-align: left; }}"
                            f"QPushButton:checked {{ background: #2e2a18; border-color: {C['accent']}; }}")
            b.clicked.connect(lambda _=False, p=p: self.select_pad(p))
            self.group.addButton(b)
            grid.addWidget(b, p // 12, p % 12)
            self.pad_btns.append(b)
        left.addLayout(grid)
        root.addLayout(left)

        # right: layer buttons + settings
        right = QVBoxLayout()
        lay_row = QHBoxLayout()
        self.layer_btns = []
        lg = QButtonGroup(self)
        for k in range(4):
            b = QPushButton(f"L{k + 1}")
            b.setFixedWidth(46)
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, k=k: self.set_layer(k))
            lg.addButton(b)
            lay_row.addWidget(b)
            self.layer_btns.append(b)
        self.layer_btns[0].setChecked(True)
        lay_row.insertWidget(0, QLabel("Layer"))
        lay_row.addStretch(1)
        right.addLayout(lay_row)
        form = QGridLayout()
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(2)
        self.ctrl = {}
        self.vals = {}
        rows = {"num": 0, "enum": 0}
        for name, (where, _off, kind, lo, hi, label) in FIELDS.items():
            lab = QLabel(label + (" ·L" if where == "layer" else ""))
            lab.setToolTip("per sample layer" if where == "layer" else "for the whole pad")
            if kind == "enum":                    # a choice: dropdown in the second column
                w = QComboBox()
                for v, text in lo.items():
                    w.addItem(text, v)
                w.setMinimumWidth(92)
                w.currentIndexChanged.connect(lambda i, n=name, cb=w: self._changed(n, cb.itemData(i)))
                r = rows["enum"]
                rows["enum"] += 1
                form.addWidget(lab, r, 4)
                form.addWidget(w, r, 5)
                self.ctrl[name] = w
                continue
            row = rows["num"]
            rows["num"] += 1
            if name == "tune":
                w = QDoubleSpinBox()
                w.setRange(lo / 100, hi / 100)
                w.setDecimals(2)
                w.setSingleStep(1.0)
                w.setSuffix(" st")
                w.setMaximumWidth(TUNE_MAX_W)
                w.valueChanged.connect(lambda v, n=name: self._changed(n, round(v * 100)))
                val = None
            else:
                w = QSlider(Qt.Horizontal)
                w.setRange(lo, hi)
                w.setMinimumWidth(90)
                w.setMaximumWidth(SLIDER_MAX_W)
                val = QLabel("—")
                val.setFixedWidth(26)
                show = pan_text if name == "pan" else str
                w.valueChanged.connect(lambda v, n=name, vl=val, f=show: (vl.setText(f(v)), self._changed(n, v)))
            form.addWidget(lab, row, 0)
            form.addWidget(w, row, 1)
            if val:
                form.addWidget(val, row, 2)
                self.vals[name] = val
            self.ctrl[name] = w
        form.setColumnMinimumWidth(3, 18)
        form.setColumnStretch(1, 100)            # the sliders grow up to SLIDER_MAX_W, then the gap before the
        form.setColumnStretch(3, 1)              # dropdowns takes the rest (they stay on the right)
        right.addLayout(form)
        root.addLayout(right, 1)

        L = self.live
        L.loaded.connect(self._loaded)
        L.names.connect(self._names)
        L.status.connect(self._status)
        link.state_changed.connect(self._enable)
        self._enable()
        self.pad_btns[0].setChecked(True)

    def set_context(self, text, warn=False):
        """One line about whose program the panel shows; warn = orange (it's not the one you might expect)."""
        self.context.setText(text)
        self.context.setStyleSheet(f"color: {C['danger'] if warn else C['text_dim']};")
        self._status(self._state)

    def _status(self, text):
        """ProgLive's line, top right. 'program #N name' only while no context line names the program already
        (it was shown twice: 'Program Demo_Kit · track 01' and 'program #0 Demo_Kit'); the number stays in
        the tooltip."""
        self._state = text
        dup = text.startswith("program #") and self.context.text()
        self.state.setText("" if dup else text)
        self.context.setToolTip(text if dup else "")

    def set_active(self, on):
        self.live.active = on
        if on:
            self.live.refresh()

    def select_pad(self, p):
        self.pad_btns[p].setChecked(True)
        self.live.select(p)
        self.pad_chosen.emit(p)

    def set_layer(self, k):
        self.layer = k
        if self.live.rec:
            self._loaded(self.live.pad, self.live.rec)

    def _enable(self):
        on = self.link.allow_writes and self.live.rec is not None
        for w in self.ctrl.values():
            w.setEnabled(on)
            w.setToolTip("" if on else "Switch LIVE EDIT on (top right) to change the MPC from here")

    def _names(self, names):
        for p, b in enumerate(self.pad_btns):
            n = names[p]
            b.setText(f"{pad_label(p)}\n{n[:7]}" if n else pad_label(p))
            b.setToolTip(n)

    def _loaded(self, pad, rec):
        """Show what the MPC has: without sending it back (that would be an echo write)."""
        if not rec:                               # new pad chosen, its values are on the way
            self.title.setText(f"{pad_label(pad)} · reading…")
            for w in self.ctrl.values():
                w.setEnabled(False)
            return
        self._enable()
        self._loading = True
        nm = rec["names"][self.layer] or "(no sample)"
        note = rec.get("note")
        nt = f" · note {note} {note_name(note)}" if note is not None else ""
        self.title.setText(f"{pad_label(pad)}{nt} · layer {self.layer + 1}: {nm}")
        for k, b in enumerate(self.layer_btns):
            b.setToolTip(rec["names"][k] or "(no sample)")
        for name, (where, *_r) in FIELDS.items():
            v = rec["layers"][self.layer][name] if where == "layer" else rec[name]
            w = self.ctrl[name]
            if name in self.pending:              # don't yank a control the user is moving
                continue
            if isinstance(w, QComboBox):
                i = w.findData(v)
                if i < 0:                         # a value we haven't seen yet: show it as it is
                    w.addItem(f"value {v}", v)
                    i = w.findData(v)
                w.setCurrentIndex(i)
            else:
                w.setValue(v / 100 if name == "tune" else v)
                if name in self.vals:
                    self.vals[name].setText(pan_text(v) if name == "pan" else str(v))   # (slider at v doesn't report it)
        self._loading = False

    def _changed(self, name, value):
        if self._loading:
            return
        self.pending[name] = value
        self.debounce.start()

    def _flush(self):
        todo, self.pending = self.pending, {}
        for name, value in todo.items():
            if not self.live.write(name, self.layer, value) and self.live.rec:
                self._loaded(self.live.pad, self.live.rec)   # refused: show the MPC's value again
