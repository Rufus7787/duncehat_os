"""
duncehat.py - duncehatOS: the MPC500 on your desktop.

    pip install PySide6 mido python-rtmidi
    python duncehat.py            real MPC over the U2MIDI cable (Open500 + MIDISCR.WAV loaded on the MPC)
    python duncehat.py --demo     virtual MPC, no hardware needed
    python duncehat.py --led-debug  also print which MPC LEDs are lit (to map them to the panel)
    python duncehat.py --live-writes   SEQ + TRACK may write into the MPC's memory (mute/unmute); off by default
    python duncehat.py --daw      also show DAW mode (the old ADVANCED grid; parked, see below)
    python duncehat.py --seq-debug   print what the SEQ + TRACK watch sees (pointer, header changes, mutes)
    python duncehat.py --debug-port 8765   remote control for tests / Claude (debugserver.py, 127.0.0.1 only)

Modes (Ctrl+1 … Ctrl+4, or the switch at the top):
  MPC MODE     the front panel, every control clickable; it drives the real MPC (press H for keyboard stickers)
  SEQ + TRACK  the MPC's own sequence, LIVE: tracks, mutes, notes, playhead (seqtrack.py). The MPC is the boss.
               The LCD mirror and the most-used MPC keys sit in a strip at the top (like FL Studio 11's toolbar),
               so the sequence gets the whole width.
  SYNTH        knobs + keyboard for the Mono Synth add-on that runs on the MPC (synth.py; needs MONOSYN.WAV loaded)
  HISTORY      every MPC action and every edit, full size (click an edit to jump back to it)
  DAW          (--daw only, Ctrl+5) app-only patterns: grid editor, MIDI import/export, project files.
               Parked on 2026-12-12 so it doesn't get in the way; comes back later as "DAW mode"
               (build in the app, bounce to the MPC over USB).
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from debugserver import DebugServer, debug_port_from_argv

from PySide6.QtCore import Qt, QTimer, QStandardPaths, QRectF, QPointF
from PySide6.QtGui import QKeySequence, QShortcut, QPainter, QColor, QPen, QAction, QActionGroup, QIcon, QPixmap
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                               QStackedWidget, QSplitter, QToolButton, QMenu, QFileDialog, QMessageBox, QGridLayout,
                               QFrame, QSizePolicy)

from theme import C, qc, STYLESHEET, ui_font
from link import Link, list_ports, nice
from mpc_panel import MpcPanel
from lcd import LcdWidget
from model import Project
from grid import GridPage
from history_panel import HistoryPanel
from seqtrack import SeqTrackPage
from synth import SynthPage
from usb import UsbController, UsbButton

APP = "duncehatOS"


class Led(QWidget):
    def __init__(self):
        super().__init__()
        self.state = "off"
        self.setFixedSize(14, 14)

    def set(self, state):
        self.state = state
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        col = {"ok": C["led_green"], "error": C["led_red"], "wait": C["accent"]}.get(self.state, C["led_off"])
        if self.state != "off":
            g = QColor(col)
            g.setAlpha(70)
            p.setBrush(g)
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(7, 7), 7, 7)
        p.setBrush(QColor(col))
        p.setPen(QPen(QColor("#000"), 1))
        p.drawEllipse(QPointF(7, 7), 4, 4)


class ModeSwitch(QWidget):
    """MPC MODE | SEQ + TRACK (| DAW) segmented switch."""

    def __init__(self, on_change, names=("MPC MODE", "SEQ + TRACK")):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.btns = []
        last = len(names) - 1
        for i, name in enumerate(names):
            b = QPushButton(name)
            b.setCheckable(True)
            b.setMinimumWidth(110)
            b.setStyleSheet(
                f"QPushButton {{ border-radius: 0; font-weight: bold; letter-spacing: 1px; padding: 5px 14px;"
                f" {'border-top-left-radius: 5px; border-bottom-left-radius: 5px;' if i == 0 else 'border-top-right-radius: 5px; border-bottom-right-radius: 5px;' if i == last else ''} }}")
            b.clicked.connect(lambda _=False, k=i: on_change(k))
            lay.addWidget(b)
            self.btns.append(b)

    def set(self, i):
        for k, b in enumerate(self.btns):
            b.setChecked(k == i)


class SampleView(QWidget):
    """Waveform of the current sample (TRIM page on the MPC): 256 columns + start/end."""

    def __init__(self):
        super().__init__()
        self.sig, self.peaks, self.have, self.trim = None, [0] * 256, [False] * 8, None
        self.setMinimumHeight(90)

    def on_message(self, d):
        t = d["type"]
        if t in ("wave", "trim") and d["sig"] != self.sig:
            self.sig, self.peaks, self.have, self.trim = d["sig"], [0] * 256, [False] * 8, None
        if t == "wave" and 0 <= d["chunk"] < 8:
            self.peaks[d["chunk"] * 32:(d["chunk"] + 1) * 32] = d["peaks"]
            self.have[d["chunk"]] = True
            self.update()
        elif t == "trim":
            self.trim = d
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.fillRect(r, QColor("#0b1a2a"))
        p.setPen(QPen(qc("line"), 1))
        p.drawRect(r)
        if not any(self.have):
            p.setPen(QColor(C["text_dim"]))
            p.setFont(ui_font(11))
            p.drawText(r, Qt.AlignCenter, "open TRIM on the MPC (MODE + PAD 5)\nto see the sample here")
            return
        mid = r.center().y()
        cw = r.width() / 256
        x0 = x1 = None
        if self.trim and self.trim["length"]:
            L = self.trim["length"]
            x0 = r.left() + r.width() * self.trim["start"] / L
            x1 = r.left() + r.width() * self.trim["end"] / L
        for c in range(256):
            if not self.have[c // 32]:
                continue
            x = r.left() + c * cw
            h = self.peaks[c] / 127 * (r.height() / 2 - 4)
            inside = x0 is None or x0 <= x <= x1
            p.fillRect(QRectF(x, mid - h, max(1.0, cw * 0.8), 2 * h), QColor(C["accent2"] if inside else "#2e5d80"))
        if x0 is not None:
            p.setPen(QPen(qc("accent"), 1.4))
            p.drawLine(QPointF(x0, r.top()), QPointF(x0, r.bottom()))
            p.drawLine(QPointF(x1, r.top()), QPointF(x1, r.bottom()))
            p.setFont(ui_font(10, True))
            p.drawText(QPointF(r.left() + 4, r.bottom() - 4),
                       f"start {self.trim['start']}   end {self.trim['end']}   len {self.trim['length']}")


class TopRemote(QWidget):
    """The MPC keys you need most, in one strip across the top of the window (like FL Studio 11's toolbar):
    LCD mirror | menus | cursor | DATA wheel, CANCEL, DO IT | transport. Thin lines separate the groups."""

    GROUPS = [
        ("MPC menus", [("MODE", "MODE"), ("MAIN", "SEQUENCE"), ("TRACK", "TRACK"), ("PARAMS", "PARAMS")]),
        ("Cursor", [("◀", "CURSOR_LEFT"), ("▲", "CURSOR_UP"), ("▼", "CURSOR_DOWN"), ("▶", "CURSOR_RIGHT")]),
        ("DATA wheel (or scroll on the LCD)", [("−", -1), ("+", +1)]),
        ("", [("CANCEL", "FULL_LEVEL"), ("DO IT", "LEVELS_12")]),
        ("Transport", [("■ STOP", "STOP"), ("▶ PLAY", "PLAY"), ("● REC+PLAY", "REC_PLAY"), ("|◀ START", "PLAY_START")]),
    ]

    def __init__(self, link, lcd):
        super().__init__()
        self.link = link
        self.setObjectName("remote")
        self.setAttribute(Qt.WA_StyledBackground, True)      # without this a plain QWidget ignores its background
        self.setStyleSheet(f"#remote {{ background: {C['chrome']}; border-bottom: 1px solid {C['line']}; }}"
                           f" QPushButton {{ padding: 4px 9px; }}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 12, 4)
        lay.setSpacing(4)
        lay.addWidget(lcd)
        for tip, keys in self.GROUPS:
            if tip:                      # a group with a name starts with a separator line
                lay.addSpacing(8)
                lay.addWidget(self._sep())
                lay.addSpacing(8)
            else:
                lay.addSpacing(6)
            for label, key in keys:
                lay.addWidget(self._button(label, key, tip))
        lay.addStretch(1)

    def _sep(self):
        f = QFrame()
        f.setFixedSize(1, 34)
        f.setStyleSheet(f"background: {C['line']};")
        return f

    def _button(self, label, key, tip):
        b = QPushButton(label)                           # MODE gets Qt's own menu arrow
        b.setFocusPolicy(Qt.NoFocus)                     # keys stay with the grid
        b.setFixedHeight(32)
        if len(label) == 1:
            b.setFixedWidth(34)                          # arrows and -/+ : small square keys
        if tip:
            b.setToolTip(tip)
        if key == "MODE":                                # MODE is "hold + pad": pick the mode from a list instead
            menu = QMenu(b)
            for k, name in enumerate(("SLIDER", "LOAD", "SAVE", "RECORD", "TRIM", "PROGRAM", "MIDI/SYNC",
                                      "OTHER", "EFFECT", "SEQ EDIT", "STEP EDIT", "SONG")):
                menu.addAction(f"{k + 1:>2}  {name}",
                               lambda k=k, n=name: (self.link.select_mode(k), self.link.sent.emit(f"MODE + PAD {k + 1} ({n})")))
            b.setMenu(menu)
        elif isinstance(key, int):                       # DATA -1 / +1, repeats while held
            b.clicked.connect(lambda _=False, d=key: (self.link.wheel(d), self.link.sent.emit(f"DATA {d:+d}")))
            b.setAutoRepeat(True)
        else:
            b.clicked.connect(lambda _=False, k=key: self.link.tap(k))
        if key == "REC_PLAY":
            b.setStyleSheet(f"color: {C['danger']};")
        return b


class MainWindow(QMainWindow):
    def __init__(self, demo=False, led_debug=False, daw=False, live_writes=False):
        super().__init__()
        self.setWindowTitle(APP + (" — demo (virtual MPC)" if demo else ""))
        self.resize(1600, 980)
        self.daw = daw
        self.project = Project()          # DAW patterns + the history log (the log is used in every mode)
        self.link = Link(demo=demo, led_debug=led_debug)
        self.link.allow_writes = live_writes
        self.link.seq_debug = "--seq-debug" in sys.argv

        # --- top bar
        top = QWidget()
        top.setStyleSheet(f"background: {C['chrome']}; border-bottom: 1px solid {C['line']};")
        tl = QHBoxLayout(top)
        tl.setContentsMargins(12, 6, 12, 6)
        brand = QLabel("duncehat<span style='color:%s'>OS</span>" % C["accent"])
        brand.setStyleSheet("font-size: 17px; font-weight: 900; font-style: italic; letter-spacing: 1px;")
        tl.addWidget(brand)
        tl.addSpacing(18)
        self.switch = ModeSwitch(self.set_mode, ("MPC MODE", "SEQ + TRACK", "SYNTH", "HISTORY") + (("DAW",) if daw else ()))
        tl.addWidget(self.switch)
        tl.addSpacing(18)
        self.led = Led()
        tl.addWidget(self.led)
        self.status = QLabel("starting…")
        self.status.setStyleSheet(f"color: {C['text_dim']};")
        tl.addWidget(self.status, 1)
        self.file_btn = self._menu_button("File", [
            ("New project", self.new_project, "Ctrl+N"), ("Open project…", self.open_project, "Ctrl+O"),
            ("Save project", self.save_project, "Ctrl+S"), ("Save project as…", self.save_as, "Ctrl+Shift+S")])
        tl.addWidget(self.file_btn)
        self.file_btn.setVisible(daw)              # project files only hold DAW patterns
        self.usb = UsbController(self.link, self)  # card over USB without a cable pull (usb.py, MIDI Screen v16)
        self.usb_btn = UsbButton(self.usb)
        tl.addWidget(self.usb_btn)
        self.port_btn = QToolButton()
        self.port_btn.setText("MIDI")
        self.port_btn.setPopupMode(QToolButton.InstantPopup)
        self.port_menu = QMenu(self.port_btn)
        self.port_menu.aboutToShow.connect(self._fill_ports)
        self.port_btn.setMenu(self.port_menu)
        tl.addWidget(self.port_btn)
        self.set_btn = QToolButton()
        self.set_btn.setText("Settings")
        self.set_btn.setPopupMode(QToolButton.InstantPopup)
        self.set_btn.setMenu(self._settings_menu())
        tl.addWidget(self.set_btn)
        help_b = QPushButton("?")
        help_b.setFixedWidth(30)
        help_b.clicked.connect(self.show_help)
        tl.addWidget(help_b)

        # --- MPC mode page
        self.panel = MpcPanel(self.link)
        mpc_page = QWidget()
        ml = QVBoxLayout(mpc_page)
        ml.setContentsMargins(10, 8, 10, 4)
        ml.addWidget(self.panel, 1)

        # --- the strip under the top bar: LCD mirror + the most-used MPC keys (every tab but MPC MODE)
        self.mirror = LcdWidget()
        self.mirror.setFixedSize(242, 55)                # the LCD keeps a 4.4 : 1 shape
        self.mirror.wheel_turned.connect(lambda d: (self.link.wheel(d), self.link.sent.emit(f"DATA {d:+d}")))
        self.mirror.setToolTip("Live copy of the MPC's LCD. Scroll on it = DATA wheel.")
        self.remote = TopRemote(self.link, self.mirror)

        # --- SEQ + TRACK page: the live sequence gets the whole width now
        self.seqpage = SeqTrackPage(self.link)

        # --- SYNTH page: the Mono Synth add-on on the MPC
        self.synthpage = SynthPage(self.link)

        # --- HISTORY page: its own tab, full size
        self.history = HistoryPanel(self.project.history)
        hist_page = QWidget()
        hl = QVBoxLayout(hist_page)
        hl.setContentsMargins(16, 10, 16, 10)
        hl.addWidget(self.history)

        self.stack = QStackedWidget()
        self.stack.addWidget(mpc_page)
        self.stack.addWidget(self.seqpage)
        self.stack.addWidget(self.synthpage)
        self.stack.addWidget(hist_page)

        # --- DAW page (parked: only with --daw)
        self.gridpage = None
        self.sample = SampleView()
        if daw:
            self.gridpage = GridPage(self.project, self.link)
            dside = QWidget()
            dside.setMaximumWidth(400)
            dl = QVBoxLayout(dside)
            dl.setContentsMargins(10, 8, 10, 8)
            dl.addWidget(self.sample)
            dl.addWidget(HistoryPanel(self.project.history), 1)
            dsplit = QSplitter(Qt.Horizontal)
            dsplit.addWidget(self.gridpage)
            dsplit.addWidget(dside)
            dsplit.setStretchFactor(0, 1)
            dsplit.setSizes([1250, 330])
            self.stack.addWidget(dsplit)

        # --- bottom bar
        bottom = QWidget()
        bottom.setStyleSheet(f"background: {C['chrome']}; border-top: 1px solid {C['line']};")
        bl = QHBoxLayout(bottom)
        bl.setContentsMargins(12, 3, 12, 3)
        self.last = QLabel("")
        self.last.setStyleSheet(f"color: {C['accent']}; font-weight: bold;")
        self.info = QLabel("")
        self.info.setStyleSheet(f"color: {C['text_dim']};")
        self.stats_l = QLabel("")
        self.stats_l.setStyleSheet(f"color: {C['text_dim']};")
        bl.addWidget(self.last)
        bl.addSpacing(16)
        bl.addWidget(self.info, 1)
        self.midi_in_l = QLabel("● MIDI IN")
        self.midi_in_l.setToolTip("Lights up when MIDI notes come in from the MPC (pads, sequencer).\n"
                                  "Stays dark when you hit pads? Check the track's MIDI out channel: TRACK → PARAMS.")
        self._midi_in_off()
        self._midi_in_timer = QTimer(self)
        self._midi_in_timer.setSingleShot(True)
        self._midi_in_timer.timeout.connect(self._midi_in_off)
        bl.addWidget(self.midi_in_l)
        bl.addSpacing(16)
        bl.addWidget(self.stats_l)

        root = QWidget()
        rl = QVBoxLayout(root)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        rl.addWidget(top)
        rl.addWidget(self.remote)
        rl.addWidget(self.stack, 1)
        rl.addWidget(bottom)
        self.setCentralWidget(root)

        # --- wiring
        L = self.link
        L.status.connect(self.on_status)
        L.note_in.connect(self._midi_in_on)
        L.stats.connect(self.on_stats)
        L.display.connect(self.mirror.set_display)
        L.message.connect(self.sample.on_message)
        L.sent.connect(self.on_sent)
        L.lcd_unknown.connect(lambda c: self.say(
            f"MPC screen: character code 0x{c:02X} is not known yet (shown as ?)"))
        L.state_changed.connect(self._bank_follow)
        for w in (self.panel, self.seqpage, self.synthpage, self.gridpage, self.history):
            sig = getattr(w, "status_msg", None) or getattr(w, "message", None)
            if sig:
                sig.connect(self.say)
        self.seqpage.logged.connect(lambda text: self.project.history.log(text, "mpc"))
        self.usb.say.connect(self.say)
        self.usb.logged.connect(lambda text: self.project.history.log(text, "mpc"))

        keys = [("Ctrl+1", lambda: self.set_mode(0)), ("Ctrl+2", lambda: self.set_mode(1)),
                ("Ctrl+3", lambda: self.set_mode(2)), ("Ctrl+4", lambda: self.set_mode(3)), ("F11", self._fullscreen)]
        if daw:
            keys += [("Ctrl+5", lambda: self.set_mode(4)), ("Ctrl+Z", self._undo), ("Ctrl+Y", self._redo),
                     ("Ctrl+Shift+Z", self._redo)]
            QShortcut(QKeySequence("Space"), self.gridpage, activated=self.gridpage.toggle_play,
                      context=Qt.WidgetWithChildrenShortcut)
        for seq, fn in keys:
            QShortcut(QKeySequence(seq), self, activated=fn)
            if seq[-1].isdigit():              # the same with the number pad (Ctrl + numpad 2 is another key)
                QShortcut(QKeySequence(Qt.ControlModifier | Qt.KeypadModifier | getattr(Qt, "Key_" + seq[-1])),
                          self, activated=fn)

        self.autosave = QTimer(self)
        self.autosave.timeout.connect(self._autosave)
        if daw:
            self.autosave.start(60_000)
        self.set_mode(0)
        L.start()
        self.project.history.log("Session started" + (" (demo)" if demo else ""), "info")

    # ---- helpers
    def _menu_button(self, text, items):
        b = QToolButton()
        b.setText(text)
        b.setPopupMode(QToolButton.InstantPopup)
        m = QMenu(b)
        for label, fn, key in items:
            a = m.addAction(label, fn)
            if key:
                a.setShortcut(QKeySequence(key))
                self.addAction(a)
        b.setMenu(m)
        return b

    STICKERS = "Keyboard stickers on the panel (H)"

    def _settings_menu(self):
        m = QMenu(self)
        sub = m.addMenu("Pads send")
        grp = QActionGroup(self)
        for route, label in (("event+note", "Pad event + MIDI note (default)"),
                             ("event", "Pad event only (like the panel; menus, MODE + PAD)"),
                             ("note", "MIDI note only (sound/recording, no menus)")):
            a = QAction(label, self, checkable=True)
            a.setChecked(route == self.link.pad_route)
            a.triggered.connect(lambda _=False, r=route: self._set_route(r))
            grp.addAction(a)
            sub.addAction(a)
        ch = m.addMenu("MIDI channel for notes")
        grp2 = QActionGroup(self)
        for c in range(16):
            a = QAction(f"Channel {c + 1}", self, checkable=True)
            a.setChecked(c == self.link.channel)
            a.triggered.connect(lambda _=False, k=c: setattr(self.link, "channel", k))
            grp2.addAction(a)
            ch.addAction(a)
        m.addSeparator()
        self.stickers_act = a = m.addAction(self.STICKERS)  # the stickers are on MPC MODE's panel: set_mode greys it
        a.triggered.connect(lambda: (setattr(self.panel, "hints", not self.panel.hints), self.panel.update()))
        a = m.addAction("Re-read pad notes from the MPC")
        a.triggered.connect(self.link._read_note_map)
        return m

    def _set_route(self, r):
        self.link.pad_route = r
        self.say(f"Pads now send: {r}")

    def _fill_ports(self):
        m = self.port_menu
        m.clear()
        ins, outs = list_ports()
        m.addSection("Connect to")
        a = m.addAction("Virtual MPC (demo)")
        a.triggered.connect(lambda: self._connect(None, None, True))
        auto = m.addAction("Auto-detect (U2MIDI / MPC500)")
        auto.triggered.connect(lambda: self._connect(None, None, False))
        m.addSection("Input → Output")
        for i in ins:
            for o in outs:
                if i.split()[0] == o.split()[0]:
                    a = m.addAction(f"{i}  →  {o}")
                    a.triggered.connect(lambda _=False, a_=i, b_=o: self._connect(a_, b_, False))
        if not ins:
            m.addAction("(no MIDI inputs found)").setEnabled(False)

    def _connect(self, i, o, demo):
        self.link.set_ports(i, o, demo)
        self.setWindowTitle(APP + (" — demo (virtual MPC)" if demo else ""))
        self.project.history.log("Connected to " + ("virtual MPC" if demo else (i or "auto-detected port")), "info")

    def set_mode(self, i):
        if i >= self.stack.count():
            return
        self.stack.setCurrentIndex(i)
        self.switch.set(i)
        self.remote.setVisible(i in (1, 2, 3))        # MPC MODE has the whole panel already
        self.stickers_act.setEnabled(i == 0)          # the stickers belong to MPC MODE's panel
        self.stickers_act.setText(self.STICKERS + ("" if i == 0 else "  ·  only in MPC MODE"))
        (self.panel, self.seqpage.grid, self.synthpage, self.history.list, self.gridpage.grid if self.gridpage else None)[i].setFocus()
        self.say(("MPC MODE · click anything · press H for keyboard stickers",
                  "SEQ + TRACK · the MPC's sequence, live · click a track to highlight it, a note to see what it is"
                  + ("" if self.link.allow_writes else " · read-only"),
                  "SYNTH · the Mono Synth on the MPC · turn the knobs, play the keys (Z S X … / Q 2 W …)",
                  "HISTORY · everything you did on the MPC and in the app · click an edit (✎) to jump back to it",
                  "DAW (parked) · grid: click to add, drag to move, right-click to delete, Ctrl+wheel to zoom")[i])

    def _bank_follow(self):
        pass

    def say(self, text):
        self.info.setText(text)

    def _midi_in_on(self, note, vel, ch):
        if vel:
            self.midi_in_l.setStyleSheet(f"color: {C['accent']}; font-weight: bold;")
            self._midi_in_timer.start(150)

    def _midi_in_off(self):
        self.midi_in_l.setStyleSheet(f"color: {C['text_dim']};")

    def on_status(self, text, state):
        self.status.setText(text)
        self.led.set(state)

    def on_stats(self, st):
        rtt = f" · {st['rtt_ms']:.0f} ms" if st.get("rtt_ms") else ""
        bad = f" · {st['timeouts']} no-reply" if st.get("timeouts") else ""
        self.stats_l.setText(f"in {st['in']} B · out {st['out']} B · {st['ok']} replies{rtt}{bad}")

    def on_sent(self, label):
        self.last.setText(label)
        self.project.history.log(label, "mpc")

    def _undo(self):
        lbl = self.project.history.undo()
        self.say(f"Undo: {lbl}" if lbl else "Nothing to undo")

    def _redo(self):
        lbl = self.project.history.redo()
        self.say(f"Redo: {lbl}" if lbl else "Nothing to redo")

    def _fullscreen(self):
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    # ---- project files
    def _project_dir(self):
        d = os.path.join(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation), "duncehatOS")
        os.makedirs(d, exist_ok=True)
        return d

    def new_project(self):
        if QMessageBox.question(self, APP, "Start a new project? Unsaved changes are lost "
                                           "(the autosave in Documents/duncehatOS keeps the last minute).") \
                != QMessageBox.Yes:
            return
        if not self.gridpage:
            return
        self.gridpage.set_playing(False)
        from model import Pattern
        pr = self.project
        pr.patterns, pr.current, pr.path, pr.old_log = [Pattern()], 0, None, []
        pr.history.entries = []
        pr.changed.emit()
        pr.history.changed.emit()
        self.gridpage.grid.fit()

    def open_project(self):
        if not self.gridpage:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Open project", self._project_dir(),
                                              "duncehatOS projects (*.dhat.json *.json)")
        if path:
            self.gridpage.set_playing(False)
            self.project.load(path)
            self.gridpage.refresh()
            self.gridpage.grid.fit()
            self.project.history.log(f"Opened {os.path.basename(path)}", "info")

    def save_project(self):
        if not self.gridpage:
            return
        if not self.project.path:
            return self.save_as()
        self.project.save(self.project.path)
        self.say(f"Saved {self.project.path}")

    def save_as(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save project", os.path.join(self._project_dir(), "session.dhat.json"),
                                              "duncehatOS projects (*.dhat.json)")
        if path:
            self.project.save(path)
            self.say(f"Saved {path}")

    def _autosave(self):
        if not self.gridpage:
            return                         # only DAW patterns are saved; SEQ + TRACK lives in the MPC
        try:
            p = self.project.path
            self.project.save(os.path.join(self._project_dir(), "autosave.dhat.json"))
            self.project.path = p
        except Exception as e:
            self.say(f"autosave failed: {e}")

    def show_help(self):
        box = QMessageBox(QMessageBox.Information, APP, self.help_text(), QMessageBox.Ok, self)
        box.setStyleSheet("#qt_msgbox_label { min-width: 720px; }")   # the narrow default: taller than a laptop screen
        box.exec()

    def help_text(self):
        # One bullet = one line here: the message box wraps them itself (hard breaks inside a bullet gave broken lines)
        return "\n".join((
            "MPC MODE",
            "• Click any button, pad or cursor key: it goes to the MPC as if you pressed it.",
            "• Pads: higher on the pad = harder hit (FULL LEVEL on = 127).",
            "• MODE, SHIFT, REC, OVERDUB, ERASE, NOTE REPEAT, NUMERIC, TAP TEMPO: click = held until the next control "
            "(MODE then a pad = that mode, REC then PLAY = record).",
            "• DATA wheel: drag around it, or scroll on the wheel or the LCD.",
            "• Keyboard: H shows the stickers. Pads Z X C / A S D / Q W E / 1 2 3, arrows, PgUp/PgDn, Space, "
            "Enter = DO IT, Esc = CANCEL, F1–F4 = banks.",
            "• The volume/gain knobs and the Q-link slider are analog: only on the MPC itself.",
            "• LEDs follow what you do in the app (the MPC doesn't report them).",
            "",
            "SEQ + TRACK (the MPC's own sequence, live)",
            "• Follows the sequence selected on the MPC: another sequence, new notes, mutes, the playhead. "
            "↻ Read again after step edits on the MPC (the app doesn't see those).",
            "• LIVE EDIT off = the app only watches. On = changes go straight into the MPC's memory (not the card: "
            "SAVE on the MPC to keep them). No Ctrl+Z for these. While the MPC records the app sends nothing.",
            "• Top bar: click the name = rename; bars / BPM = length and tempo; Grid + swing follow the MPC's Timing "
            "Correct (LIVE EDIT: set it); Quantize (Q); Fold = only pads with notes; ⇔ ⇕ or Ctrl / Alt + wheel = "
            "zoom; SEQS / PADS show or hide those panels.",
            "• SEQUENCES: click one = the MPC switches to it (while playing: queued next). Right-click: new / copy / "
            "delete, Fix tempo (all sequences one BPM). LIVE EDIT, MIDI Screen v14.",
            "• TRACKS: click = highlight (and select it on the MPC), All = overview. M = mute, S = solo "
            "(Ctrl+click: more tracks). Right-click: rename, program, show a track without notes.",
            "• Notes: click = what it is (audition: hear it), Tab / Shift+Tab = next / previous, drag on an empty "
            "spot = select (Shift: add), Ctrl+A = all. Right-click a note: go to track, piano roll, select, "
            "quantize, delete, move / copy to a track. Dashed = muted track.",
            "• LIVE EDIT: drag a note = time / pad, its right edge = length, the velocity lane = velocity. MPC "
            "stopped: double-click = add a note (highlighted track) / remove it, Del = remove, Ctrl+C or Ctrl+X, "
            "click a spot, Ctrl+V = paste.",
            "• 12 LEVELS: +3 / −5 on a note = its tune; ▸ next to a pad name = one row per semitone. Double-click a "
            "pad name = its piano roll (the keys play the pad at that pitch; Esc = back).",
            "• PADS (under the grid): sound settings of the MPC's current program, per pad and layer L1–L4 "
            "(changes need LIVE EDIT).",
            "• Card → PC / Card → MPC (top right): the MPC's card as a drive in Windows and back, without pulling "
            "the cable (MIDI Screen v16).",
            "",
            "SYNTH",
            "• The Mono Synth runs on the MPC: LOAD HUB.WAV, then MONOSYN.WAV, then press TURN ON here.",
            "• Knobs: drag up/down or scroll. Double-click = start value. Keys: Z S X … / Q 2 W …, Esc = panic.",
            "• Sequence it with an MPC track of type MIDI on the synth's channel. Not together with Master FX.",
            "",
            "HISTORY",
            "• Every MPC action and every edit, in its own tab. Untick 'MPC actions' to see only your edits.",
            "",
            "DAW: parked (start with --daw to see it).",
            "",
            "Ctrl+1 … Ctrl+4 switch modes (Ctrl+5 = DAW with --daw) · F11 full screen"))

    def closeEvent(self, e):
        if self.gridpage:
            self.gridpage.set_playing(False)
        self._autosave()
        self.synthpage.shutdown()
        self.seqpage.shutdown()                    # piano roll: put a retuned pad back before the link stops
        self.link.all_notes_off()
        self.link.stop()
        super().closeEvent(e)


def remember_view(page):
    """View choices that survive a restart, in Documents/duncehatOS/settings.json (now: the 48 button in SEQ +
    TRACK). Only the real app calls this (main()): tests build pages without it, so they start from the defaults."""
    d = os.path.join(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation), "duncehatOS")
    path = os.path.join(d, "settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}                                # no file yet (or a broken one): the defaults
    if not isinstance(saved, dict):
        saved = {}
    page.all48_btn.setChecked(bool(saved.get("all48_tracks", False)))

    def save(on):
        saved["all48_tracks"] = bool(on)
        try:
            os.makedirs(d, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(saved, f, indent=1)
        except OSError:
            pass                                  # not worth a message: it's only a view choice
    page.all48_btn.toggled.connect(save)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP)
    app.setStyleSheet(STYLESHEET)
    win = MainWindow(demo="--demo" in sys.argv, led_debug="--led-debug" in sys.argv, daw="--daw" in sys.argv,
                     live_writes="--live-writes" in sys.argv)
    remember_view(win.seqpage)
    win.show()
    port = debug_port_from_argv(sys.argv)
    if port:                                      # off unless asked: lets duncehat_mcp.py drive the app
        win.debug_server = DebugServer(win, port)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
