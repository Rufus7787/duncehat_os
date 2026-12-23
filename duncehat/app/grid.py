"""
grid.py - ADVANCED MODE grid editor.

48 rows (pads A01..D12, named after the samples on the MPC), time left to right, velocity lane at the bottom.
Playback goes out as MIDI notes to the MPC, so you hear the MPC's own sounds. Recording takes the notes the MPC
sends when you hit its real pads (or the pads in MPC mode).

Mouse
  click empty            add a note (drag right while holding = length)
  click note             select (Shift = add/remove from selection) · drag = move · drag right edge = length
  Alt + drag             copy the selection
  right-click note / double-click   delete
  Ctrl+drag or right-drag on empty  box select
  velocity lane          drag up/down (selected notes, or all notes under the mouse)
  ruler                  click/drag = playhead · drag in the top half with Shift = loop range
  wheel = scroll time · Shift+wheel = scroll pads · Ctrl+wheel = zoom at the mouse
Keys
  Del delete · Ctrl+A all · Ctrl+C/X/V copy/cut/paste at the playhead · Ctrl+D duplicate after the selection
  arrows move (time by snap / pad) · Shift+←/→ length · Q quantize to snap · Space play/stop · Ctrl+Z / Ctrl+Y
"""
import time

from PySide6.QtCore import Qt, QRectF, QPointF, QTimer, Signal, QThread
from PySide6.QtGui import QPainter, QColor, QPen, QBrush, QLinearGradient, QFont, QKeySequence
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QComboBox, QSpinBox, QDoubleSpinBox, QLabel,
                               QToolButton, QPushButton, QScrollBar, QFileDialog, QMenu, QInputDialog, QMessageBox,
                               QCheckBox, QApplication)

from model import Note, NotesEdit, SetAttr, Pattern, PPQ
import bisect

from seqread import SeqReader, tune_of, tune_label, tune_min, tune_max
from theme import C, qc, ui_font

SNAPS = [("1/4", 96), ("1/8", 48), ("1/8T", 32), ("1/16", 24), ("1/16T", 16), ("1/32", 12), ("1/32T", 8), ("off", 1)]
SWING_SNAPS = (48, 24, 12)  # swing works on straight 1/8, 1/16, 1/32 (like the MPC's Timing Correct)
HEADER_W = 168
RULER_H = 30
ROW_MIN, ROW_MAX = 14, 44   # pad row height range (vertical zoom)
ROLL_ROW_MIN, ROLL_ROW = 6, 12   # piano roll: its own row height (73 rows have to fit), smallest and starting value
KEY_W = 96                  # piano roll: width of the keyboard's white keys (the rest of the column = octave labels)
ARROW_W = 24                # the ▸ / ▾ button at the right end of a pad name (unfold the 12 LEVELS tune rows)
VEL_H = 84
BANK_COLS = ["#e8c94a", "#45c8f5", "#9dff3a", "#ff7a5c"]
ROLL_RANGE = 36             # piano roll: semitone rows +36 .. -36 (a note holds ±12, ±36 with the OCTNOTES add-on)
BLACK = {1, 3, 6, 8, 10}    # semitone (mod 12) of a black key; the pad's own pitch (0) is drawn as a C


def pad_label(i):
    return f"{'ABCD'[i // 12]}{i % 12 + 1:02d}"


# ------------------------------------------------------------------ playback engine
class Player(QThread):
    """Plays the pattern as MIDI notes to the MPC (looping), with optional MIDI clock out. Own thread for timing."""
    position = Signal(float)      # tick

    def __init__(self, link):
        super().__init__()
        self.link = link
        self.notes = []           # (tick, pad, length, vel) snapshot
        self.length = 8 * PPQ
        self.tempo = 92.0
        self.loop = (0, None)
        self.start_tick = 0.0
        self.clock_out = False
        self._cur = 0.0

    def set_pattern(self, pattern, loop=None):
        self.notes = sorted((n.tick, n.pad, n.length, n.vel) for n in pattern.notes.values()
                            if not pattern.is_muted(n))      # muted MPC tracks stay silent, like on the MPC
        self.length = pattern.length
        self.tempo = pattern.tempo
        if loop:
            self.loop = loop

    def run(self):
        L = self.link
        lo, hi = self.loop[0], self.loop[1] or self.length
        if not (lo < hi):
            lo, hi = 0, self.length
        pos = min(max(self.start_tick, lo), hi - 1)      # position inside the loop
        abs_now = 0.0                                     # ticks played since start (no wrap): for note-offs/clock
        offs = []                                         # (abs end tick, pad)
        clock_next = 0.0 if self.clock_out else None
        if self.clock_out:
            L.raw([0xFA])
        t0 = time.perf_counter()
        pos_emit = 0.0
        while not self.isInterruptionRequested():
            now = time.perf_counter()
            dt = (now - t0) * self.tempo / 60.0 * PPQ
            t0 = now
            lo, hi = self.loop[0], self.loop[1] or self.length
            if not (lo < hi):
                lo, hi = 0, self.length
            if not (lo <= pos < hi):
                pos = lo
            # note-ons in [pos, pos + dt), wrapping at the loop end
            a, left, abs_a = pos, dt, abs_now
            while left > 1e-9:
                seg = min(left, hi - a)
                b = a + seg
                for (t, pad, length, vel) in self.notes:
                    if a <= t < b:
                        L.play_pad_note(pad, vel, True)
                        offs.append((abs_a + (t - a) + length, pad))
                abs_a += seg
                left -= seg
                a = b
                if a >= hi:
                    a = lo
            pos, abs_now = a, abs_now + dt
            # note-offs that are due
            if offs:
                due = [o for o in offs if o[0] <= abs_now]
                if due:
                    offs = [o for o in offs if o[0] > abs_now]
                    for _, pad in due:
                        L.play_pad_note(pad, 0, False)
            # MIDI clock: 24 per quarter
            while clock_next is not None and clock_next <= abs_now:
                L.raw([0xF8])
                clock_next += PPQ / 24
            if now - pos_emit > 1 / 60:
                pos_emit = now
                self.position.emit(pos)
            time.sleep(0.0007)
        for _, pad in offs:
            L.play_pad_note(pad, 0, False)
        if self.clock_out:
            L.raw([0xFC])


# ------------------------------------------------------------------ the grid
class GridView(QWidget):
    message = Signal(str)
    seek = Signal(float)

    def __init__(self, project, link, parent=None):
        super().__init__(parent)
        self.project, self.link = project, link
        self.ppt = 0.42                # pixels per tick
        self.row_h = 22
        self.scroll_x = 0.0            # in ticks
        self.scroll_y = 0              # in pixels
        self.snap = 24
        self.swing = 50                # 50 = straight; 54..75 = every 2nd grid line later (MPC swing, SEQ + TRACK)
        self.sel = set()
        self.drag = None
        self.hover_note = None
        self.playhead = 0.0
        self.playing = False
        self.loop = None               # (lo, hi) ticks or None = whole pattern
        self.clip = []
        self.flash = {}                # pad -> time (incoming hits)
        self.last_len = 24
        self.default_vel = 100
        self.show_names = True
        self.focus_track = None        # MPC track to highlight (None = all tracks look the same)
        self.unfolded = set()          # pads shown with one row per semitone of tune (12 LEVELS Tune)
        self.roll = None               # piano roll: this pad's notes on one row per semitone, nothing else shown
        self.roll_down = set()         # piano roll: keys held on the keyboard (drawn pressed)
        self._roll_saved = None        # (unfolded, scroll_y, row_h) from before the roll, put back when it closes
        self.roll_row_h = ROLL_ROW     # the roll's own zoom, kept between rolls
        self.hover_arrow = None        # pad whose ▸ / ▾ button the mouse is on
        self._lay = None               # cached row layout (see _layout)
        self.hide_muted = False        # SEQ + TRACK "hide muted": notes of muted MPC tracks not drawn
        self.fold = False              # Fold (Ableton style): pads without notes get no row (see fold_hidden)
        self._last_h = None            # content height at the last paint (fold / focus changes: scrollbar follows)
        self.vel_hint = "drag bars up/down\n(selected notes first)"
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumSize(500, 300)
        project.history.changed.connect(self.update)
        self.hbar = None
        self.vbar = None
        t = QTimer(self)
        t.timeout.connect(self._decay)
        t.start(50)

    @property
    def pat(self):
        return self.project.pattern

    # ---- geometry
    def grid_rect(self):
        return QRectF(HEADER_W, RULER_H, self.width() - HEADER_W, self.height() - RULER_H - VEL_H)

    def vel_rect(self):
        return QRectF(HEADER_W, self.height() - VEL_H, self.width() - HEADER_W, VEL_H)

    def x_of(self, tick):
        return HEADER_W + (tick - self.scroll_x) * self.ppt

    def tick_of(self, x):
        return (x - HEADER_W) / self.ppt + self.scroll_x

    # Rows: 48 pads of row_h each. An UNFOLDED pad (12 LEVELS Tune) gets its own row (name, ▾) plus one thin row
    # (sub_h) per semitone under it, highest on top like a piano roll; its notes sit in the row of their tune.
    # Nothing unfolded = exactly the old even rows.
    @property
    def sub_h(self):
        """Height of one tune row: about 2/3 of a pad row, so it grows and shrinks with the vertical zoom.
        In the piano roll the semitone rows ARE the rows: full height."""
        if self.roll is not None:
            return self.row_h
        return max(11, int(round(self.row_h * 0.68)))

    def tune_rows(self, pad):
        """Semitone rows of an unfolded pad, top to bottom: the tunes its notes use (and 0), one spare row above and
        below so a note can be dragged further, kept inside tune_min()..tune_max()."""
        tunes = {int(round(tune_of(n.level))) for n in self.pat.notes.values() if n.pad == pad} | {0}
        hi, lo = min(tune_max(), max(tunes) + 1), max(tune_min(), min(tunes) - 1)
        return list(range(hi, lo - 1, -1))

    def _layout(self):
        """{"top": [content y of each pad's own row, 49 entries (the last = total height)], "rows": {pad: [tunes]}}.
        Cached; thrown away on every paint (except during a drag, so rows don't jump under the mouse)."""
        if self.roll is not None:
            # Piano roll: the same layout shape with only the roll pad, so all the tune-row code (y_of_tune, tune_at,
            # note_rect, dragging) works unchanged. Its own row sits just above the top (out of sight), its 73
            # semitone rows start at content y 0.
            key = ("roll", self.roll, self.row_h)
            if self._lay is None or self._lay["key"] != key:
                h, rows = self.row_h, list(range(ROLL_RANGE, -ROLL_RANGE - 1, -1))
                top = [-h] * (self.roll + 1) + [len(rows) * h] * (48 - self.roll)     # 49 entries
                self._lay = {"key": key, "top": top, "rows": {self.roll: rows}}
            return self._lay
        key = (id(self.pat), len(self.pat.notes), tuple(sorted(self.unfolded)), self.row_h,
               self.fold, self.focus_track, self.hide_muted)
        if self._lay is None or self._lay["key"] != key:
            top, y, rows = [], 0, {}
            hidden = self.fold_hidden()
            for pad in range(48):
                top.append(y)
                if pad in hidden:                  # folded away: no height (its top = the next row's top)
                    continue
                y += self.row_h
                if pad in self.unfolded:
                    rows[pad] = self.tune_rows(pad)
                    y += self.sub_h * len(rows[pad])
            top.append(y)
            self._lay = {"key": key, "top": top, "rows": rows, "hidden": hidden}
        return self._lay

    # ---- Fold: hide the pad rows that have no notes (Rufus 2026-12-19: B06..B10 '—' rows = most of the scrolling)
    def fold_counts(self, n):
        """Does note n keep its pad's row when folded? Here: every note you can see. (SEQ + TRACK: the highlighted
        track's notes only.)"""
        return True

    def fold_hidden(self):
        """Pads that get no row: Fold on, not in the piano roll, no counted note, not unfolded. No notes at all =
        nothing hidden (an empty track still shows its 48 rows to draw in)."""
        if not self.fold or self.roll is not None:
            return frozenset()
        used = {n.pad for n in self._shown_notes() if self.fold_counts(n)}
        if not used:
            return frozenset()
        return frozenset(range(48)) - used - set(self.unfolded)

    def _varrows(self):
        """Rows not all the same height (unfolded tune rows or folded pads): go through the layout."""
        return bool(self.unfolded) or (self.fold and self.roll is None)

    def is_hidden(self, pad):
        return pad in self._layout().get("hidden", ()) if self._varrows() else False

    def content_h(self):
        return self._layout()["top"][48] if self._varrows() else 48 * self.row_h

    def block_h(self, pad):
        """Height of a pad's whole block (its row + its tune rows)."""
        lay = self._layout()
        return lay["top"][pad + 1] - lay["top"][pad]

    def y_of(self, pad):
        if not self._varrows():
            return RULER_H + pad * self.row_h - self.scroll_y
        return RULER_H + self._layout()["top"][max(0, min(48, pad))] - self.scroll_y

    def pad_of(self, y):
        if self.roll is not None:                       # piano roll: there is only one pad
            return self.roll
        if not self._varrows():
            return int((y - RULER_H + self.scroll_y) // self.row_h)
        c = y - RULER_H + self.scroll_y
        top = self._layout()["top"]
        if c < 0:
            return int(c // self.row_h)
        if c >= top[48]:
            return 48 + int((c - top[48]) // self.row_h)
        return bisect.bisect_right(top, c) - 1

    def tune_at(self, y):
        """(pad, tune) of the row at y: tune = None on a pad's own row, else that tune row's semitone."""
        pad = self.pad_of(y)
        rows = self._layout()["rows"].get(pad) if self.unfolded else None
        if not rows:
            return pad, None
        k = int((y - self.y_of(pad) - self.row_h) // self.sub_h)
        return pad, (rows[k] if 0 <= k < len(rows) else None)

    def y_of_tune(self, pad, tune):
        """Top of the tune row for `tune` (rounded, kept inside the pad's rows) of an unfolded pad."""
        rows = self._layout()["rows"][pad]
        t = max(rows[-1], min(rows[0], int(round(tune))))
        return self.y_of(pad) + self.row_h + self.sub_h * rows.index(t)

    def line_step(self):
        """Ticks between the grid's vertical lines: the snap, else a beat, else (zoomed far out) a bar."""
        if self.grid_lines_shown():
            return self.snap
        return PPQ if PPQ * self.ppt >= 6 else PPQ * self.pat.beats

    def grid_lines_shown(self):
        """Are the snap's own lines drawn? Not when the grid is off, or when they'd be under 3 px apart."""
        return self.snap > 1 and self.snap * self.ppt >= 3

    def swung(self):
        return self.swing != 50 and self.snap in SWING_SNAPS

    def snap_tick(self, t, mode="round"):
        s = self.snap
        if s <= 1:
            return int(round(t))
        if self.swung():                 # MPC swing: lines at k * 2s and k * 2s + 2s * swing%
            pair = 2 * s
            off = int(round(pair * self.swing / 100))
            k = int(t // pair)
            cands = [(k - 1) * pair + off, k * pair, k * pair + off, (k + 1) * pair]
            if mode == "round":
                return int(min(cands, key=lambda c: (abs(c - t), c)))
            return int(max(c for c in cands if c <= t))
        return int((round(t / s) if mode == "round" else int(t // s)) * s)

    def line_ticks(self, t0, t1):
        """Ticks of the grid's vertical lines from t0 to t1 (swung when swing is on)."""
        step = self.line_step()
        if step == self.snap and self.swung():
            pair = 2 * step
            off = int(round(pair * self.swing / 100))
            k = max(0, int(t0) // pair)
            while k * pair <= t1:
                yield k * pair
                if k * pair + off <= t1:
                    yield k * pair + off
                k += 1
            return
        t = (int(t0) // step) * step
        while t <= t1:
            yield t
            t += step

    def note_rect(self, n):
        if n.pad in self.unfolded:
            return QRectF(self.x_of(n.tick), self.y_of_tune(n.pad, tune_of(n.level)) + 1,
                          max(3.0, n.length * self.ppt), self.sub_h - 2)
        return QRectF(self.x_of(n.tick), self.y_of(n.pad) + 1.5, max(3.0, n.length * self.ppt), self.row_h - 3)

    def zoom_x(self, f, x=None):
        """Horizontal zoom by factor f around screen x (default: the middle of the grid)."""
        x = self.grid_rect().center().x() if x is None else x
        t = self.tick_of(x)
        self.ppt = max(0.04, min(8.0, self.ppt * f))
        self.auto_fit = False
        self.scroll_x = max(0.0, t - (x - HEADER_W) / self.ppt)
        self._clamp()
        self._sync_bars()
        self.update()

    def zoom_y(self, f, y=None):
        """Vertical zoom (row height) by factor f; the pad at screen y (default: the middle) stays where it is."""
        y = self.grid_rect().center().y() if y is None else y
        pad = max(0, min(47, self.pad_of(y)))
        frac = (y - self.y_of(pad)) / max(1, self.block_h(pad) if self._varrows() else self.row_h)
        lo = ROLL_ROW_MIN if self.roll is not None else ROW_MIN
        new = max(lo, min(ROW_MAX, int(round(self.row_h * f))))
        if new == self.row_h:
            new = max(lo, min(ROW_MAX, self.row_h + (1 if f > 1 else -1)))
        self.row_h = new
        self._lay = None
        h = self.block_h(pad) if self._varrows() else self.row_h
        self.scroll_y += self.y_of(pad) + frac * h - y
        self._clamp()
        self._sync_bars()
        self.update()

    def arrow_rect(self, pad):
        """The ▸ / ▾ button of a pad (in its own row, at the right end of the name column)."""
        return QRectF(HEADER_W - ARROW_W - 4, self.y_of(pad) + 3, ARROW_W, self.row_h - 6)

    # ---- piano roll (FL Studio style): one pad, its notes on semitone rows, a keyboard on the left
    def enter_roll(self, pad):
        if self.roll is None:
            self._roll_saved = (set(self.unfolded), self.scroll_y, self.row_h)
            self.row_h = self.roll_row_h
        self.roll = pad
        self.unfolded = {pad}
        self.roll_down = set()
        self._lay = None
        self.sel = set()
        self.scroll_y = ROLL_RANGE * self.row_h - (self.grid_rect().height() - self.row_h) / 2   # the 0 row in the middle
        self._clamp()
        self._sync_bars()
        self.update()

    def leave_roll(self):
        if self.roll is None:
            return
        unf, sy, rh = self._roll_saved or (set(), 0, self.row_h)
        self.roll_row_h, self.row_h = self.row_h, rh          # remember the roll's zoom, back to the pads' zoom
        self.roll, self._roll_saved = None, None
        self.unfolded, self.roll_down = unf, set()
        self._lay = None
        self.sel = set()
        self.scroll_y = sy
        self._clamp()
        self._sync_bars()
        self.update()

    def toggle_unfold(self, pad):
        """Show / hide a pad's tune rows; the pad's own row stays where it is on screen."""
        y0 = self.y_of(pad)
        self.unfolded.symmetric_difference_update({pad})
        self._lay = None
        self.scroll_y += self.y_of(pad) - y0
        self._clamp()
        self._sync_bars()
        self.update()

    def visible_notes(self):
        notes = self._shown_notes()
        if not self.fold or self.roll is not None:      # Fold off, or the piano roll (never folded)
            return notes
        hidden = self._layout().get("hidden", ())      # folded pads: their notes have no row, so no note either
        return [n for n in notes if n.pad not in hidden] if hidden else notes

    def _shown_notes(self):
        """The notes to draw before Fold: the piano roll's pad / track, minus muted tracks when hide muted is on."""
        notes = self.pat.sorted()
        if self.roll is not None:                       # piano roll: this pad, the highlighted track
            notes = [n for n in notes if n.pad == self.roll and (self.focus_track is None or n.track == self.focus_track)]
        return [n for n in notes if not self.pat.is_muted(n)] if self.hide_muted else notes

    def lane_scope(self, n):
        """Is note n one of the velocity lane's own bars? Here: all of them. (SEQ + TRACK narrows it down.)"""
        return True

    def note_at(self, pos):
        for n in reversed(self.visible_notes()):
            if self.note_rect(n).contains(pos):
                return n
        return None

    def fit(self):
        self.auto_fit = True
        g = self.grid_rect()
        self.ppt = max(0.05, (g.width() - 10) / max(1, self.pat.length))
        self.scroll_x = 0
        self._sync_bars()
        self.update()

    def _sync_bars(self):
        if self.hbar:
            total = self.pat.length * self.ppt
            vis = self.grid_rect().width()
            self.hbar.blockSignals(True)
            self.hbar.setRange(0, int(max(0, total - vis + 40)))
            self.hbar.setPageStep(int(vis))
            self.hbar.setValue(int(self.scroll_x * self.ppt))
            self.hbar.blockSignals(False)
        if self.vbar:
            total = self.content_h()
            vis = self.grid_rect().height()
            self.vbar.blockSignals(True)
            self.vbar.setRange(0, int(max(0, total - vis)))
            self.vbar.setPageStep(int(vis))
            self.vbar.setValue(int(self.scroll_y))
            self.vbar.blockSignals(False)

    def set_hscroll(self, v):
        self.scroll_x = v / self.ppt
        self.update()

    def set_vscroll(self, v):
        self.scroll_y = v
        self.update()

    def resizeEvent(self, e):
        if getattr(self, "auto_fit", True):
            self.fit()
        self._clamp()
        self._sync_bars()

    def _clamp(self):
        maxy = max(0, self.content_h() - self.grid_rect().height())
        self.scroll_y = max(0, min(maxy, self.scroll_y))
        self.scroll_x = max(0.0, min(self.scroll_x, max(0.0, self.pat.length - self.grid_rect().width() / self.ppt + 40 / self.ppt)))

    def ensure_bank_visible(self, bank):
        if self.roll is not None:
            return
        self.scroll_y = self.y_of(bank * 12) - RULER_H + self.scroll_y
        self._clamp()
        self._sync_bars()
        self.update()

    # ---- painting
    def _decay(self):
        if self.flash:
            now = time.perf_counter()
            for k in [k for k, t in self.flash.items() if now - t > 0.35]:
                del self.flash[k]
            self.update()

    def tuned_pads(self):
        """Pads with at least one 12 LEVELS-tuned note (they get a ▸ to unfold)."""
        return {n.pad for n in self.pat.notes.values() if n.level}

    def paintEvent(self, _):
        if not self.drag:
            self._lay = None                     # notes may have changed: lay the rows out again
            h = self.content_h()
            if h != self._last_h:                # fold / highlighted track / hide muted changed the rows
                self._last_h = h
                self._clamp()
                self._sync_bars()
        tuned = self.tuned_pads()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        g = self.grid_rect()
        p.fillRect(self.rect(), qc("bg"))
        length = self.pat.length
        beat = PPQ
        bar = PPQ * self.pat.beats
        # rows
        p.save()
        p.setClipRect(QRectF(0, RULER_H, self.width(), g.height()))
        first = max(0, self.pad_of(RULER_H))
        last = min(47, self.pad_of(g.bottom()))
        bank_now = self.link.bank
        prev_band = None
        for pad in range(first, last + 1):
            if self.is_hidden(pad):
                continue
            y = self.y_of(pad)
            band = pad // 12
            new_band = band != prev_band
            prev_band = band
            base = QColor("#141417") if (pad % 2) else QColor("#17171b")
            if band == bank_now:
                base = base.lighter(112)
            p.fillRect(QRectF(HEADER_W, y, g.width(), self.row_h), base)
            for k, t in enumerate(self._layout()["rows"].get(pad, ()) if self.unfolded else ()):
                yy = self.y_of(pad) + self.row_h + self.sub_h * k      # tune rows: darker, the 0 row a bit lighter
                if yy + self.sub_h < RULER_H or yy > g.bottom():
                    continue
                sub = QColor("#1d1d22") if t == 0 else QColor("#0f0f12") if k % 2 else QColor("#121215")
                if self.roll is not None:                 # piano roll: black-key rows darker, like FL Studio
                    sub = QColor("#22222a") if t == 0 else QColor("#121216") if t % 12 in BLACK else QColor("#1a1a20")
                    if not tune_min() <= t <= tune_max():  # a note can't hold this much tune: hear it, can't write it
                        sub = sub.darker(170)
                p.fillRect(QRectF(HEADER_W, yy, g.width(), self.sub_h), sub)
                if t % 12 == 0:
                    p.fillRect(QRectF(HEADER_W, yy, g.width(), 1), QColor(BANK_COLS[band]).darker(260))
            if pad % 12 == 0 or (new_band and self.fold and pad != first):   # bank line (folded: at its first row)
                p.fillRect(QRectF(0, y, self.width(), 1.5), QColor(BANK_COLS[band]).darker(170))
        # out-of-pattern area
        xe = self.x_of(length)
        if xe < self.width():
            p.fillRect(QRectF(xe, RULER_H, self.width() - xe, g.height()), QColor(0, 0, 0, 120))
        # loop range
        if self.loop:
            lx0, lx1 = self.x_of(self.loop[0]), self.x_of(self.loop[1])
            p.fillRect(QRectF(lx0, RULER_H, lx1 - lx0, g.height()), QColor(234, 208, 79, 14))
        # vertical lines
        # Grid lines = exactly the snap (Rufus 2026-12-19: 1/32 showed 1/16 lines, "off" still showed lines: the old
        # code doubled the step until lines were 6 px apart). Too close to draw, or Grid off: only beats (and bars).
        for t in self.line_ticks(self.scroll_x, min(length, self.tick_of(self.width()))):
            x = self.x_of(t)
            if x >= HEADER_W:
                if t % bar == 0:
                    p.setPen(QPen(QColor("#4a4a52"), 1.4))
                elif t % beat == 0:
                    p.setPen(QPen(QColor("#33333a"), 1.0))
                else:
                    p.setPen(QPen(QColor("#232328"), 1.0))
                p.drawLine(QPointF(x, RULER_H), QPointF(x, g.bottom()))
        # notes
        for n in self.visible_notes():
            r = self.note_rect(n)
            if r.right() < HEADER_W or r.left() > self.width() or r.bottom() < RULER_H or r.top() > g.bottom():
                continue
            sel = n.id in self.sel
            col = QColor(BANK_COLS[n.pad // 12])
            muted = self.pat.is_muted(n)
            faded = self.focus_track is not None and n.track != self.focus_track
            a = 0.35 + 0.65 * n.vel / 127
            if faded:
                a *= 0.18
            fill = QColor(col)
            fill.setAlphaF(a)
            if muted:                                     # muted MPC track: outline only
                p.setBrush(Qt.NoBrush)
                edge = QColor(col)
                focused = self.focus_track is not None and not faded
                edge.setAlphaF(0.25 if faded else 1.0 if focused else 0.75)
                p.setPen(QPen(QColor("#ffffff") if sel else edge, 1.6 if (sel or focused) else 1.0, Qt.DashLine))
            else:
                grad = QLinearGradient(r.topLeft(), r.bottomLeft())
                grad.setColorAt(0, fill.lighter(125))
                grad.setColorAt(1, fill)
                p.setBrush(QBrush(grad))
                edge = col.darker(160)
                if faded:
                    edge.setAlphaF(0.3)
                p.setPen(QPen(QColor("#ffffff") if sel else edge, 1.6 if sel else 1.0))
            p.drawRoundedRect(r, 3, 3)
            folded = n.pad not in self.unfolded
            tl = tune_label(n.level) if folded else ""
            if tl and not faded:                          # tuned note in a folded row: a bright tick on top
                p.fillRect(QRectF(r.left() + 1, r.top(), min(r.width() - 2, 10), 2), QColor("#ffffff"))
            if r.width() > 26 and self.row_h >= 16 and folded and not faded:
                p.setPen(QColor(col) if muted else QColor(0, 0, 0, 170))
                p.setFont(ui_font(9, True))
                p.drawText(r.adjusted(4, 0, -2, 0), Qt.AlignVCenter | Qt.AlignLeft, tl or str(n.vel))
            if n is self.hover_note and not sel:
                p.setPen(QPen(QColor(255, 255, 255, 120), 1))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(r.adjusted(-1, -1, 1, 1), 3, 3)
        # box select
        if self.drag and self.drag["mode"] == "box":
            r = QRectF(self.drag["p0"], self.drag["p1"]).normalized()
            p.setPen(QPen(qc("accent2"), 1, Qt.DashLine))
            p.setBrush(QColor(69, 200, 245, 30))
            p.drawRect(r)
        p.restore()

        # header (pad names)
        p.fillRect(QRectF(0, RULER_H, HEADER_W, g.height()), QColor("#101013"))
        p.save()
        p.setClipRect(QRectF(0, RULER_H, HEADER_W, g.height()))
        now = time.perf_counter()
        for pad in range(first, last + 1):
            if self.roll is not None:
                self._paint_keys(p, g)
                break
            if self.is_hidden(pad):
                continue
            y = self.y_of(pad)
            band = pad // 12
            r = QRectF(0, y, HEADER_W - 1, self.row_h)
            hot = pad in self.flash
            if hot:
                a = max(0, 1 - (now - self.flash[pad]) / 0.35)
                p.fillRect(r, QColor(234, 208, 79, int(120 * a)))
            p.fillRect(QRectF(0, y + 2, 3, (self.block_h(pad) if self._varrows() else self.row_h) - 4),
                       QColor(BANK_COLS[band]))
            p.setPen(QColor(BANK_COLS[band]) if band == bank_now else QColor(C["text_dim"]))
            p.setFont(ui_font(11, True))
            p.drawText(QRectF(9, y, 36, self.row_h), Qt.AlignVCenter | Qt.AlignLeft, pad_label(pad))
            name = self.link.pad_names[pad] if self.show_names else ""
            p.setPen(QColor(C["text"]) if name else QColor("#4a4a50"))
            p.setFont(ui_font(11))
            has_arrow = pad in self.unfolded or pad in tuned
            p.drawText(QRectF(44, y, HEADER_W - 50 - (ARROW_W + 6 if has_arrow else 0), self.row_h),
                       Qt.AlignVCenter | Qt.AlignLeft, name or "—")
            if has_arrow:                                 # ▸ / ▾ button: unfold the 12 LEVELS tune rows
                ar = self.arrow_rect(pad)
                bc = QColor(BANK_COLS[band])
                hot = pad == self.hover_arrow
                fill = QColor(bc)
                fill.setAlphaF(0.55 if hot else 0.30 if pad in self.unfolded else 0.16)
                p.setPen(QPen(bc if hot or pad in self.unfolded else bc.darker(150), 1))
                p.setBrush(fill)
                p.drawRoundedRect(ar, 4, 4)
                p.setPen(QColor("#ffffff") if hot else bc)
                p.setFont(ui_font(max(10, min(15, int(self.row_h * 0.6))), True))
                p.drawText(ar, Qt.AlignCenter, "\u25be" if pad in self.unfolded else "\u25b8")
            for k, t in enumerate(self._layout()["rows"].get(pad, ()) if self.unfolded else ()):
                yy = y + self.row_h + self.sub_h * k
                p.setPen(QColor(C["text"]) if t == 0 else QColor(C["text_dim"]))
                p.setFont(ui_font(9, t == 0))
                p.drawText(QRectF(44, yy, HEADER_W - 56, self.sub_h), Qt.AlignVCenter | Qt.AlignRight,
                           "0" if t == 0 else f"{'+' if t > 0 else chr(0x2212)}{abs(t)}")
        p.restore()
        p.setPen(QPen(qc("line"), 1))
        p.drawLine(QPointF(HEADER_W - 0.5, RULER_H), QPointF(HEADER_W - 0.5, self.height()))

        # ruler
        p.fillRect(QRectF(0, 0, self.width(), RULER_H), QColor("#111114"))
        p.setPen(QColor(C["text_dim"]))
        p.setFont(ui_font(10, True))
        if self.roll is not None:                 # piano roll: the way back + which pad / track
            p.setPen(QColor(C["accent"]))
            p.drawText(QRectF(8, 0, HEADER_W - 12, RULER_H), Qt.AlignVCenter | Qt.AlignLeft,
                       f"\u25c2 PADS   {pad_label(self.roll)}" + (f" · T{self.focus_track:02d}"
                                                                 if self.focus_track is not None else ""))
        else:
            p.drawText(QRectF(8, 0, HEADER_W - 12, RULER_H), Qt.AlignVCenter | Qt.AlignLeft,
                       f"{self.pat.name}  ·  {self.pat.bars} bars")
        p.save()
        p.setClipRect(QRectF(HEADER_W, 0, self.width() - HEADER_W, RULER_H))
        if self.loop:
            lx0, lx1 = self.x_of(self.loop[0]), self.x_of(self.loop[1])
            p.fillRect(QRectF(lx0, 2, lx1 - lx0, 9), QColor(234, 208, 79, 150))
        t = 0
        while t <= length:
            x = self.x_of(t)
            if t % bar == 0:
                p.setPen(QPen(QColor("#8b8a86"), 1.2))
                p.drawLine(QPointF(x, 12), QPointF(x, RULER_H))
                p.setPen(QColor(C["text"]))
                p.setFont(ui_font(11, True))
                p.drawText(QPointF(x + 4, 24), str(t // bar + 1))
            elif beat * self.ppt > 18:
                p.setPen(QPen(QColor("#4a4a50"), 1))
                p.drawLine(QPointF(x, 20), QPointF(x, RULER_H))
                if beat * self.ppt > 40:
                    p.setPen(QColor("#6a6a70"))
                    p.setFont(ui_font(9))
                    p.drawText(QPointF(x + 3, 27), f"{t // bar + 1}.{(t % bar) // beat + 1}")
            t += beat
        p.restore()
        p.setPen(QPen(qc("line"), 1))
        p.drawLine(QPointF(0, RULER_H - 0.5), QPointF(self.width(), RULER_H - 0.5))

        # velocity lane
        v = self.vel_rect()
        p.fillRect(QRectF(0, v.top(), self.width(), VEL_H), QColor("#0f0f12"))
        p.setPen(QPen(qc("line"), 1))
        p.drawLine(QPointF(0, v.top() + 0.5), QPointF(self.width(), v.top() + 0.5))
        p.setPen(QColor(C["text_dim"]))
        p.setFont(ui_font(10, True))
        p.drawText(QRectF(9, v.top(), HEADER_W, 22), Qt.AlignVCenter, "VELOCITY")
        p.setFont(ui_font(10))
        p.drawText(QRectF(9, v.top() + 20, HEADER_W - 12, 40), Qt.TextWordWrap, self.vel_hint)
        p.save()
        p.setClipRect(v)
        for t in range(0, length + 1, bar):
            x = self.x_of(t)
            p.setPen(QPen(QColor("#2a2a30"), 1))
            p.drawLine(QPointF(x, v.top()), QPointF(x, v.bottom()))
        notes = self.visible_notes()
        ghosts = [n for n in notes if not self.lane_scope(n)]
        for n in ghosts:                       # out of scope (SEQ + TRACK): a faint hairline, just for orientation
            x = self.x_of(n.tick)
            if HEADER_W - 4 <= x <= self.width():
                col = QColor(BANK_COLS[n.pad // 12])
                col.setAlpha(24)
                p.setPen(QPen(col, 1))
                p.drawLine(QPointF(x + 1.5, v.bottom() - 3), QPointF(x + 1.5, v.bottom() - 3 - (v.height() - 10) * n.vel / 127))
        for n in (n for n in notes if self.lane_scope(n)):
            x = self.x_of(n.tick)
            if x < HEADER_W - 4 or x > self.width():
                continue
            h = (v.height() - 10) * n.vel / 127
            sel = n.id in self.sel
            col = QColor(BANK_COLS[n.pad // 12])
            if (self.sel and not sel) or (self.focus_track is not None and n.track != self.focus_track):
                col.setAlpha(95)
            elif self.pat.is_muted(n):
                col.setAlpha(110)
            p.setPen(QPen(col, 2.4))
            p.drawLine(QPointF(x + 1.5, v.bottom() - 3), QPointF(x + 1.5, v.bottom() - 3 - h))
            p.setBrush(col)
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(x + 1.5, v.bottom() - 3 - h), 3, 3)
        p.restore()

        # playhead
        x = self.x_of(self.playhead)
        if HEADER_W <= x <= self.width():
            p.setPen(QPen(qc("danger") if self.playing else qc("accent"), 1.6))
            p.drawLine(QPointF(x, 0), QPointF(x, self.height()))
            p.setBrush(qc("danger") if self.playing else qc("accent"))
            p.setPen(Qt.NoPen)
            p.drawPolygon([QPointF(x - 6, 0), QPointF(x + 6, 0), QPointF(x, 9)])

    def _paint_keys(self, p, g):
        """Piano roll: a vertical keyboard in the name column, one key per semitone row. 0 = the pad's own pitch."""
        rows = self._layout()["rows"][self.roll]
        h = self.row_h
        x0 = HEADER_W - 1 - KEY_W                         # keys on the right, against the grid; labels on their left
        name = self.link.pad_names[self.roll] if self.show_names else ""
        for k, t in enumerate(rows):
            y = self.y_of_tune(self.roll, t)
            if y + h < RULER_H or y > g.bottom():
                continue
            far = not tune_min() <= t <= tune_max()
            down = t in self.roll_down
            white = QColor(C["accent"]) if down else QColor("#b9b6ad") if far else QColor("#e9e6dd")
            p.fillRect(QRectF(x0, y, KEY_W, h), white)
            if t % 12 in BLACK:                           # black key: dark bar over the left 62%
                dark = QColor(C["accent"]).darker(130) if down else QColor("#26262b") if far else QColor("#1b1b1e")
                p.fillRect(QRectF(x0, y + 0.5, KEY_W * 0.62, h - 1), dark)
            if t % 12 in (0, 5):                          # line between E-F and B-C, like a real keyboard
                p.fillRect(QRectF(x0, y + h - 1, KEY_W, 1), QColor("#8d8a82"))
            if t % 12 == 0:                               # octave labels left of the keys, the pad's name at 0
                p.setPen(QColor(C["text"]) if t == 0 else QColor(C["text_dim"]))
                p.setFont(ui_font(max(8, min(11, h - 1)), t == 0))
                label = (name[:9] if name else "pad") + "  0" if t == 0 else f"{t:+d}".replace("-", "\u2212")
                p.drawText(QRectF(4, y - 4, x0 - 8, h + 8), Qt.AlignVCenter | Qt.AlignRight, label)
        r0 = self.y_of_tune(self.roll, 0)                 # the pad's own pitch: red mark on the key's left edge
        p.fillRect(QRectF(x0, r0, 3, h), QColor(C["danger"]))

    # ---- mouse
    def mousePressEvent(self, e):
        self.setFocus()
        pos = e.position()
        mods = e.modifiers()
        g = self.grid_rect()
        if pos.y() < RULER_H and pos.x() > HEADER_W:
            t = max(0.0, self.tick_of(pos.x()))
            if mods & Qt.ShiftModifier or e.button() == Qt.RightButton:
                t0 = self.snap_tick(t)
                self.drag = {"mode": "loop", "t0": t0}
                self.loop = None
            else:
                self.drag = {"mode": "seek"}
                self._seek(t)
            self.update()
            return
        if pos.x() < HEADER_W and RULER_H < pos.y() < g.bottom():
            pad = self.pad_of(pos.y())
            if 0 <= pad < 48:
                self.link.play_pad_note(pad, self.default_vel, True)
                self.flash[pad] = time.perf_counter()
                self.drag = {"mode": "audition", "pad": pad}
                self.message.emit(f"{pad_label(pad)} {self.link.pad_names[pad]}  (note {self.link.note_map[pad]})")
            return
        if self.vel_rect().contains(pos):
            self.drag = {"mode": "vel", "before": {n.id: n.copy() for n in self.pat.notes.values()}}
            self._vel_paint(pos)
            return
        if not g.contains(pos):
            return
        n = self.note_at(pos)
        if e.button() == Qt.RightButton:
            if n:
                self._delete([n])
            else:
                self.drag = {"mode": "box", "p0": pos, "p1": pos, "base": set()}
            return
        if n:
            if mods & Qt.ShiftModifier:
                self.sel.symmetric_difference_update({n.id})
            elif n.id not in self.sel:
                self.sel = {n.id}
            r = self.note_rect(n)
            edge = pos.x() > r.right() - max(5, min(9, r.width() / 3))
            ids = list(self.sel) if n.id in self.sel else [n.id]
            before = [self.pat.notes[i].copy() for i in ids if i in self.pat.notes]
            if mods & Qt.AltModifier and not edge:          # copy-drag: new notes, originals stay
                copies = [b.moved() for b in before]
                for c in copies:
                    self.pat.set_note(c)
                self.sel = {c.id for c in copies}
                self.drag = {"mode": "move", "p0": pos, "orig": [c.copy() for c in copies], "anchor": n,
                             "copy": True}
            else:
                self.drag = {"mode": "resize" if edge else "move", "p0": pos, "orig": before, "anchor": n,
                             "copy": False}
            self.link.play_pad_note(n.pad, n.vel, True)
            QTimer.singleShot(120, lambda pad=n.pad: self.link.play_pad_note(pad, 0, False))
        else:
            if mods & Qt.ControlModifier:
                self.drag = {"mode": "box", "p0": pos, "p1": pos,
                             "base": set(self.sel) if mods & Qt.ShiftModifier else set()}
                return
            pad = self.pad_of(pos.y())
            if not (0 <= pad < 48):
                return
            t = self.snap_tick(self.tick_of(pos.x()), "floor")
            if t >= self.pat.length or t < 0:
                return
            new = Note(pad, t, min(self.last_len, self.pat.length - t), self.default_vel)
            self.pat.set_note(new)
            self.sel = {new.id}
            self.drag = {"mode": "draw", "note": new, "p0": pos}
            self.link.play_pad_note(pad, new.vel, True)
            QTimer.singleShot(120, lambda: self.link.play_pad_note(pad, 0, False))
        self.update()

    def mouseMoveEvent(self, e):
        pos = e.position()
        d = self.drag
        if not d:
            n = self.note_at(pos) if self.grid_rect().contains(pos) else None
            if n is not self.hover_note:
                self.hover_note = n
                self.update()
            if n:
                r = self.note_rect(n)
                self.setCursor(Qt.SizeHorCursor if pos.x() > r.right() - max(5, min(9, r.width() / 3))
                               else Qt.OpenHandCursor)
            elif self.vel_rect().contains(pos):
                self.setCursor(Qt.SizeVerCursor)
            else:
                self.setCursor(Qt.CrossCursor if self.grid_rect().contains(pos) else Qt.ArrowCursor)
            return
        m = d["mode"]
        if m == "seek":
            self._seek(max(0.0, self.tick_of(pos.x())))
        elif m == "loop":
            t1 = self.snap_tick(max(0.0, self.tick_of(pos.x())))
            lo, hi = sorted((d["t0"], t1))
            self.loop = (lo, min(hi, self.pat.length)) if hi > lo else None
        elif m == "box":
            d["p1"] = pos
            r = QRectF(d["p0"], pos).normalized()
            self.sel = set(d["base"]) | {n.id for n in self.pat.notes.values() if r.intersects(self.note_rect(n))}
        elif m == "draw":
            n = d["note"]
            end = self.snap_tick(self.tick_of(pos.x()))
            n.length = max(self.snap if self.snap > 1 else 6, min(end - n.tick, self.pat.length - n.tick))
        elif m in ("move", "resize"):
            dt_raw = (pos.x() - d["p0"].x()) / self.ppt
            if m == "move":
                a = d["orig"][0] if d["anchor"] is None else next((o for o in d["orig"] if o.id == d["anchor"].id),
                                                                  d["orig"][0])
                dt = self.snap_tick(a.tick + dt_raw) - a.tick if self.snap > 1 else int(round(dt_raw))
                dp = self.pad_of(pos.y()) - self.pad_of(d["p0"].y())
                lo_t = -min(o.tick for o in d["orig"])
                hi_t = self.pat.length - max(o.tick + 1 for o in d["orig"])
                dt = max(lo_t, min(hi_t, dt))
                lo_p = -min(o.pad for o in d["orig"])
                hi_p = 47 - max(o.pad for o in d["orig"])
                dp = max(lo_p, min(hi_p, dp))
                for o in d["orig"]:
                    if o.id in self.pat.notes:
                        nn = self.pat.notes[o.id]
                        nn.tick, nn.pad = o.tick + dt, o.pad + dp
                if dp != d.get("last_dp"):
                    d["last_dp"] = dp
                    if dp and d["anchor"]:
                        pad = next(o for o in d["orig"] if o.id == d["anchor"].id).pad + dp if any(
                            o.id == d["anchor"].id for o in d["orig"]) else None
                        if pad is not None:
                            self.link.play_pad_note(pad, 90, True)
                            QTimer.singleShot(90, lambda pd=pad: self.link.play_pad_note(pd, 0, False))
            else:
                step = self.snap if self.snap > 1 else 1
                dl = int(round(dt_raw / step)) * step
                for o in d["orig"]:
                    if o.id in self.pat.notes:
                        self.pat.notes[o.id].length = max(step, min(o.length + dl, self.pat.length - o.tick))
        elif m == "vel":
            self._vel_paint(pos)
        self.update()

    def mouseReleaseEvent(self, e):
        d = self.drag
        self.drag = None
        if not d:
            return
        m = d["mode"]
        H = self.project.history
        if m == "audition":
            self.link.play_pad_note(d["pad"], 0, False)
        elif m == "draw":
            n = d["note"]
            self.last_len = n.length
            self.pat.remove(n.id)
            H.push(NotesEdit(f"Add note {pad_label(n.pad)} at {self.fmt(n.tick)}", self.pat, [], [n]))
        elif m in ("move", "resize"):
            after = [self.pat.notes[o.id].copy() for o in d["orig"] if o.id in self.pat.notes]
            if d.get("copy"):
                for a in after:
                    self.pat.remove(a.id)
                H.push(NotesEdit(f"Copy {len(after)} note{'s' * (len(after) > 1)}", self.pat, [], after))
            else:
                changed = any((a.tick, a.pad, a.length) != (o.tick, o.pad, o.length) for a, o in zip(after, d["orig"]))
                if changed:
                    if m == "resize":
                        self.last_len = after[0].length
                    label = (f"Move {len(after)} note{'s' * (len(after) > 1)}" if m == "move"
                             else f"Length of {len(after)} note{'s' * (len(after) > 1)}")
                    H.push(NotesEdit(label, self.pat, d["orig"], after), already_done=True)
        elif m == "vel":
            before = d["before"]
            changed = [n for n in self.pat.notes.values() if n.id in before and before[n.id].vel != n.vel]
            if changed:
                H.push(NotesEdit(f"Velocity of {len(changed)} note{'s' * (len(changed) > 1)}", self.pat,
                                 [before[n.id] for n in changed], changed), already_done=True)
        elif m == "loop" and self.loop:
            self.message.emit(f"Loop {self.fmt(self.loop[0])} – {self.fmt(self.loop[1])} (Shift-click the ruler to clear)")
        elif m == "loop":
            self.message.emit("Loop cleared: the whole pattern plays")
        self.update()

    def mouseDoubleClickEvent(self, e):
        n = self.note_at(e.position())
        if n:
            self._delete([n])

    def _vel_paint(self, pos):
        v = self.vel_rect()
        vel = int(max(1, min(127, round((v.bottom() - 3 - pos.y()) / (v.height() - 10) * 127))))
        t = self.tick_of(pos.x())
        tol = max(4 / self.ppt, 3)
        targets = [n for n in self.pat.notes.values() if abs(n.tick - t) <= tol and (not self.sel or n.id in self.sel)]
        if not targets and self.sel:
            targets = [n for n in self.pat.notes.values() if abs(n.tick - t) <= tol]
        for n in targets:
            n.vel = vel
        if targets:
            self.default_vel = vel
            self.message.emit(f"velocity {vel}")

    def wheelEvent(self, e):
        d = e.angleDelta().y() or e.angleDelta().x()
        mods = e.modifiers()
        if mods & Qt.ControlModifier:
            t = self.tick_of(e.position().x())
            f = 1.18 if d > 0 else 1 / 1.18
            self.ppt = max(0.04, min(8.0, self.ppt * f))
            self.auto_fit = False
            self.scroll_x = max(0.0, t - (e.position().x() - HEADER_W) / self.ppt)
        elif mods & Qt.AltModifier:                       # Alt + wheel: taller / shorter rows
            self.zoom_y(1.12 if d > 0 else 1 / 1.12, e.position().y())
            return
        elif mods & Qt.ShiftModifier:
            self.scroll_y -= d / 120 * self.row_h * 2
        else:
            self.scroll_x -= d / 120 * 60 / self.ppt
        self._clamp()
        self._sync_bars()
        self.update()

    # ---- editing helpers
    def fmt(self, t):
        bar = PPQ * self.pat.beats
        t = int(t)
        return f"{t // bar + 1}.{(t % bar) // PPQ + 1}.{(t % PPQ):02d}"

    def selected(self):
        return [self.pat.notes[i] for i in self.sel if i in self.pat.notes]

    def _delete(self, notes):
        if not notes:
            return
        self.project.history.push(NotesEdit(f"Delete {len(notes)} note{'s' * (len(notes) > 1)}", self.pat,
                                            notes, []))
        self.sel -= {n.id for n in notes}
        self.update()

    def _seek(self, t):
        self.playhead = min(t, self.pat.length)
        self.seek.emit(self.playhead)
        self.update()

    def keyPressEvent(self, e):
        k, mods = e.key(), e.modifiers()
        ctrl = mods & Qt.ControlModifier
        H = self.project.history
        sel = self.selected()
        if k in (Qt.Key_Delete, Qt.Key_Backspace):
            self._delete(sel)
        elif ctrl and k == Qt.Key_A:
            self.sel = set(self.pat.notes)
        elif ctrl and k in (Qt.Key_C, Qt.Key_X):
            if sel:
                t0 = min(n.tick for n in sel)
                self.clip = [n.moved(tick=n.tick - t0) for n in sel]
                self.message.emit(f"{len(sel)} notes copied")
                if k == Qt.Key_X:
                    self._delete(sel)
        elif ctrl and k == Qt.Key_V:
            if self.clip:
                t0 = self.snap_tick(self.playhead, "floor")
                new = [c.moved(tick=t0 + c.tick) for c in self.clip if t0 + c.tick < self.pat.length]
                H.push(NotesEdit(f"Paste {len(new)} notes at {self.fmt(t0)}", self.pat, [], new))
                self.sel = {n.id for n in new}
        elif ctrl and k == Qt.Key_D:
            if sel:
                t0 = min(n.tick for n in sel)
                t1 = max(n.end for n in sel)
                span = self.snap_tick(t1 - t0) or (t1 - t0)
                span = max(span, PPQ // 4)
                bar = PPQ * self.pat.beats
                span = ((t1 - t0 + bar - 1) // bar) * bar if (t1 - t0) > PPQ else span
                new = [n.moved(tick=n.tick + span) for n in sel if n.tick + span < self.pat.length]
                H.push(NotesEdit(f"Duplicate {len(new)} notes", self.pat, [], new))
                self.sel = {n.id for n in new}
        elif k == Qt.Key_Q and not ctrl:
            if sel and self.snap > 1:
                after = []
                for n in sel:
                    c = n.copy()
                    c.tick = min(self.pat.length - 1, self.snap_tick(n.tick))
                    after.append(c)
                H.push(NotesEdit(f"Quantize {len(sel)} notes to {self.snap_name()}", self.pat, sel, after))
        elif k in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down) and sel:
            step = self.snap if self.snap > 1 else 1
            after = []
            for n in sel:
                c = n.copy()
                if mods & Qt.ShiftModifier and k in (Qt.Key_Left, Qt.Key_Right):
                    c.length = max(step, c.length + (step if k == Qt.Key_Right else -step))
                elif k == Qt.Key_Left:
                    c.tick = max(0, c.tick - step)
                elif k == Qt.Key_Right:
                    c.tick = min(self.pat.length - 1, c.tick + step)
                elif k == Qt.Key_Up:
                    c.pad = max(0, c.pad - 1)
                else:
                    c.pad = min(47, c.pad + 1)
                after.append(c)
            H.push(NotesEdit("Nudge notes" if not mods & Qt.ShiftModifier else "Length of notes", self.pat, sel, after))
        elif k == Qt.Key_Escape:
            self.sel = set()
        else:
            super().keyPressEvent(e)
            return
        self.update()

    def snap_name(self):
        return next((n for n, v in SNAPS if v == self.snap), str(self.snap))


# ------------------------------------------------------------------ the page: toolbar + grid + scrollbars
class GridPage(QWidget):
    message = Signal(str)

    def __init__(self, project, link, parent=None):
        super().__init__(parent)
        self.project, self.link = project, link
        self.grid = GridView(project, link)
        self.player = None
        self.recording = False
        self.rec_take = []             # notes recorded in this pass
        self.rec_open = {}             # pad -> Note (waiting for note-off)
        self.app_pad_times = {}
        self.grid.message.connect(self.message)
        self.grid.seek.connect(self._on_seek)

        bar = QHBoxLayout()
        bar.setContentsMargins(8, 6, 8, 6)
        bar.setSpacing(6)
        self.pat_box = QComboBox()
        self.pat_box.setMinimumWidth(130)
        self.pat_box.currentIndexChanged.connect(self._pick_pattern)
        pat_menu = QToolButton()
        pat_menu.setText("⋯")
        pat_menu.setPopupMode(QToolButton.InstantPopup)
        m = QMenu(pat_menu)
        m.addAction("New pattern", self.new_pattern)
        m.addAction("Duplicate pattern", self.dup_pattern)
        m.addAction("Rename…", self.rename_pattern)
        m.addSeparator()
        m.addAction("Import MIDI file…", self.import_midi)
        m.addAction("Export MIDI file… (load it on the MPC)", self.export_midi)
        m.addSeparator()
        m.addAction("Clear all notes", self.clear_notes)
        pat_menu.setMenu(m)

        # the MPC's own sequence (read-only: PEEK only, see seqread.py)
        self.reader = SeqReader(link)
        self.reader.progress.connect(self._read_progress)
        self.reader.done.connect(self._read_done)
        self.reader.failed.connect(self._read_failed)
        self.read_btn = QPushButton("⬇  Read from MPC")
        self.read_btn.setToolTip("Copy the sequence that is open on the MPC into a pattern here (read-only:\n"
                                 "nothing on the MPC changes; edits you make here stay in the app).")
        self.read_btn.clicked.connect(self.read_from_mpc)
        self.track_box = QComboBox()
        self.track_box.setMinimumWidth(220)
        self.track_box.setToolTip("Highlight one MPC track (the others fade). Dashed notes = muted track.")
        self.track_box.currentIndexChanged.connect(self._pick_track)

        self.play_btn = QPushButton("▶  Play")
        self.play_btn.setCheckable(True)
        self.play_btn.toggled.connect(self.set_playing)
        self.rec_btn = QPushButton("●  Rec")
        self.rec_btn.setCheckable(True)
        self.rec_btn.setToolTip("Record what you play on the MPC's pads (or the pads in MPC mode) into this pattern,\n"
                                "while it loops. Each pass is one step in the history.")
        self.rec_btn.toggled.connect(self.set_recording)
        self.rec_btn.setStyleSheet(f"QPushButton:checked {{ color: {C['danger']}; border-color: {C['danger']};"
                                   f" background: #3a1612; }}")
        self.qrec = QCheckBox("quantize rec")
        self.qrec.setChecked(True)
        self.bars = QSpinBox()
        self.bars.setRange(1, 64)
        self.bars.setSuffix(" bars")
        self.bars.valueChanged.connect(self._bars)
        self.tempo = QDoubleSpinBox()
        self.tempo.setRange(30, 300)
        self.tempo.setDecimals(1)
        self.tempo.setSuffix(" bpm")
        self.tempo.valueChanged.connect(self._tempo)
        self.snap = QComboBox()
        for name, v in SNAPS:
            self.snap.addItem(f"snap {name}", v)
        self.snap.setCurrentIndex(3)
        self.snap.currentIndexChanged.connect(lambda i: setattr(self.grid, "snap", self.snap.itemData(i)))
        self.clock = QCheckBox("MIDI clock out")
        self.clock.setToolTip("Send MIDI clock + start/stop to the MPC while playing.\n"
                              "Set the MPC to Sync: Slave (MODE + PAD 7) and it follows this tempo.")
        fit = QPushButton("Fit")
        fit.clicked.connect(self.grid.fit)
        undo = QPushButton("↶")
        undo.setToolTip("Undo (Ctrl+Z)")
        undo.clicked.connect(self.project.history.undo)
        redo = QPushButton("↷")
        redo.setToolTip("Redo (Ctrl+Y)")
        redo.clicked.connect(self.project.history.redo)
        for w in (QLabel("PATTERN"), self.pat_box, pat_menu, self.read_btn, self.track_box, self._sep(),
                  self.play_btn, self.rec_btn, self.qrec,
                  self._sep(), self.bars, self.tempo, self.snap, self.clock):
            if isinstance(w, QLabel) and w.text() == "PATTERN":
                w.setObjectName("h")
            bar.addWidget(w)
        bar.addStretch(1)
        for w in (undo, redo, fit):
            bar.addWidget(w)

        self.hbar = QScrollBar(Qt.Horizontal)
        self.vbar = QScrollBar(Qt.Vertical)
        self.grid.hbar, self.grid.vbar = self.hbar, self.vbar
        self.hbar.valueChanged.connect(self.grid.set_hscroll)
        self.vbar.valueChanged.connect(self.grid.set_vscroll)
        mid = QHBoxLayout()
        mid.setContentsMargins(0, 0, 0, 0)
        mid.setSpacing(0)
        mid.addWidget(self.grid, 1)
        mid.addWidget(self.vbar)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        top = QWidget()
        top.setLayout(bar)
        top.setStyleSheet(f"background: {C['chrome']};")
        lay.addWidget(top)
        lay.addLayout(mid, 1)
        lay.addWidget(self.hbar)

        link.note_in.connect(self._note_in)
        link.pad_hit.connect(self._pad_hit)
        project.changed.connect(self.refresh)
        project.history.changed.connect(self._sync_fields)
        self.refresh()
        QTimer.singleShot(0, self.grid.fit)

    def _sep(self):
        s = QLabel("│")
        s.setStyleSheet(f"color: {C['line']};")
        return s

    # ---- pattern management
    def refresh(self):
        self.pat_box.blockSignals(True)
        self.pat_box.clear()
        for p in self.project.patterns:
            self.pat_box.addItem(p.name)
        self.pat_box.setCurrentIndex(self.project.current)
        self.pat_box.blockSignals(False)
        self._fill_tracks()
        self._sync_fields()
        self.grid.sel = set()
        self.grid.update()

    def _sync_fields(self):
        p = self.project.pattern
        for w, v in ((self.bars, p.bars), (self.tempo, p.tempo)):
            w.blockSignals(True)
            w.setValue(v)
            w.blockSignals(False)
        if self.player:
            self.player.set_pattern(p, self._loop())
        self.grid._clamp()
        self.grid._sync_bars()
        self.grid.update()

    def _pick_pattern(self, i):
        if 0 <= i < len(self.project.patterns):
            self.project.current = i
            self.grid.loop = None
            self._fill_tracks()
            self._sync_fields()
            self.grid.fit()

    # ---- the MPC's sequence
    def read_from_mpc(self):
        if self.reader.busy:                     # second click = cancel
            self.reader.cancel()
            self._read_reset()
            self.message.emit("Reading cancelled")
            return
        self.read_btn.setText("Reading…  (click = cancel)")
        self.reader.start()

    def _read_reset(self):
        self.read_btn.setText("⬇  Read from MPC")

    def _read_progress(self, got, total):
        self.read_btn.setText(f"Reading {min(100, 100 * got // max(1, total))}%  (click = cancel)")

    def _read_failed(self, text):
        self._read_reset()
        self.message.emit(text)

    def _read_done(self, seq):
        """seq (from seqread) -> a pattern. MPC notes are MIDI notes + a track; the grid has pads as rows, so each
        note goes to the pad that plays it in the current program (the same table the app uses to play pads)."""
        self._read_reset()
        L = self.link
        name = f"{seq['name']} (MPC)"
        p = Pattern(name, seq["bars"], seq["tempo"] or self.project.pattern.tempo)
        p.tracks = seq["tracks"]
        lost = 0
        for e in seq["notes"]:
            pad = L.pad_for_note(e["note"])
            if pad is None:                      # no pad in this program plays that note
                lost += 1
                continue
            p.set_note(Note(pad, e["tick"], max(1, e["len"]), e["vel"], track=e["track"], level=e["level"]))
        same = [i for i, q in enumerate(self.project.patterns) if q.name == name]
        if same:                                 # read again = replace the earlier copy
            self.project.patterns[same[0]] = p
            self.project.current = same[0]
        else:
            self.project.patterns.append(p)
            self.project.current = len(self.project.patterns) - 1
        muted = sum(1 for t in p.tracks.values() if t["muted"])
        info = f"Read '{seq['name']}' from the MPC: {len(p.notes)} notes on {len(p.tracks)} tracks ({muted} muted)"
        self.project.history.log(info, "edit-info")
        extra = []
        if lost:
            extra.append(f"{lost} notes skipped (no pad plays them in the current program)")
        if seq["skipped"]:
            extra.append(f"{seq['skipped']} non-note event{'' if seq['skipped'] == 1 else 's'} skipped (SysEx...)")
        if not L.note_map_real:
            extra.append("pad mapping not read from the MPC yet: rows may be off")
        self.message.emit(info + ("  ·  " + "  ·  ".join(extra) if extra else ""))
        self.grid.loop = None
        self.refresh()
        self.grid.fit()

    def _fill_tracks(self):
        p = self.project.pattern
        box = self.track_box
        box.blockSignals(True)
        box.clear()
        box.setVisible(bool(p.tracks))
        if p.tracks:
            count = {}
            for n in p.notes.values():
                count[n.track] = count.get(n.track, 0) + 1
            box.addItem("All tracks", None)
            for t in sorted(p.tracks):
                tr = p.tracks[t]
                box.addItem(f"{t:02d} {tr['name']} · {tr['program']}{' · muted' if tr['muted'] else ''}"
                            f"  ({count.get(t, 0)})", t)
        box.blockSignals(False)
        self.grid.focus_track = None

    def _pick_track(self, i):
        self.grid.focus_track = self.track_box.itemData(i)
        self.grid.update()

    def new_pattern(self):
        p = Pattern(f"Pattern {len(self.project.patterns) + 1}", self.project.pattern.bars,
                    self.project.pattern.tempo)
        self.project.patterns.append(p)
        self.project.current = len(self.project.patterns) - 1
        self.project.history.log(f"New pattern '{p.name}'", "edit-info")
        self.refresh()
        self.grid.fit()

    def dup_pattern(self):
        src = self.project.pattern
        p = Pattern(src.name + " copy", src.bars, src.tempo, src.beats)
        p.tracks = {k: dict(v) for k, v in src.tracks.items()}
        for n in src.notes.values():
            p.set_note(n.moved())
        self.project.patterns.append(p)
        self.project.current = len(self.project.patterns) - 1
        self.project.history.log(f"Duplicated '{src.name}'", "edit-info")
        self.refresh()

    def rename_pattern(self):
        p = self.project.pattern
        name, ok = QInputDialog.getText(self, "Rename pattern", "Name:", text=p.name)
        if ok and name.strip():
            self.project.history.push(SetAttr(f"Rename pattern to '{name.strip()}'", p, "name", p.name,
                                              name.strip(), self.project.changed))

    def clear_notes(self):
        p = self.project.pattern
        if p.notes:
            self.project.history.push(NotesEdit(f"Clear '{p.name}' ({len(p.notes)} notes)", p,
                                                list(p.notes.values()), []))

    def _bars(self, v):
        p = self.project.pattern
        if v != p.bars:
            self.project.history.push(SetAttr(f"Length {p.bars} → {v} bars", p, "bars", p.bars, v, p.changed))
            self.grid.fit()

    def _tempo(self, v):
        p = self.project.pattern
        if abs(v - p.tempo) > 1e-6:
            # merge quick tempo changes into one history step
            H = self.project.history
            last = H.entries[-1] if H.entries else None
            if last and last.kind == "edit" and isinstance(last.action, SetAttr) and last.action.attr == "tempo" \
                    and last.action.obj is p and time.time() - last.time < 2:
                last.action.new = v
                last.label = f"Tempo {last.action.old:g} → {v:g}"
                last.time = time.time()
                p.tempo = v
                H.changed.emit()
            else:
                H.push(SetAttr(f"Tempo {p.tempo:g} → {v:g}", p, "tempo", p.tempo, v, p.changed))
            if self.player:
                self.player.tempo = v

    # ---- transport
    def _loop(self):
        return self.grid.loop or (0, self.project.pattern.length)

    def toggle_play(self):
        self.play_btn.setChecked(not self.play_btn.isChecked())

    def set_playing(self, on):
        if on:
            self.player = Player(self.link)
            self.player.set_pattern(self.project.pattern, self._loop())
            self.player.loop = self._loop()
            self.player.clock_out = self.clock.isChecked()
            self.player.start_tick = self.grid.playhead if self.grid.playhead < self._loop()[1] else self._loop()[0]
            self.player.position.connect(self._on_pos)
            self.player.start()
            self.grid.playing = True
            self.play_btn.setText("■  Stop")
            self.project.history.changed.connect(self._live_update)
            self.project.pattern.changed.connect(self._live_update)
        else:
            if self.player:
                try:
                    self.project.history.changed.disconnect(self._live_update)
                    self.project.pattern.changed.disconnect(self._live_update)
                except (RuntimeError, TypeError):
                    pass
                self.player.requestInterruption()
                self.player.wait(500)
                self.player = None
            self.grid.playing = False
            self.play_btn.setText("▶  Play")
            if self.recording:
                self._commit_take()
            self.grid.update()

    def _live_update(self):
        if self.player:
            self.player.set_pattern(self.project.pattern, self._loop())
            self.player.loop = self._loop()

    def _on_pos(self, t):
        lo, hi = self._loop()
        if self.recording and t < self.grid.playhead - (hi - lo) / 2:
            self._commit_take()             # wrapped around: one history step per pass
        self.grid.playhead = t
        g = self.grid
        x = g.x_of(t)
        if x > g.width() - 40 or x < 168:
            g.scroll_x = max(0.0, t - 20 / g.ppt)
            g._clamp()
            g._sync_bars()
        g.update()

    def _on_seek(self, t):
        if self.player:
            self.set_playing(False)
            self.play_btn.blockSignals(True)
            self.play_btn.setChecked(False)
            self.play_btn.blockSignals(False)

    def set_recording(self, on):
        self.recording = on
        self._rec_notes_in = 0
        if on:
            QTimer.singleShot(4000, self._check_rec_input)
        if on and not self.play_btn.isChecked():
            self.play_btn.setChecked(True)
        if not on:
            self._commit_take()
        self.message.emit("Recording: play the pads on the MPC" if on else "Recording off")

    # ---- recording
    def _pad_hit(self, absolute, vel):
        self.grid.flash[absolute] = time.perf_counter()
        self.grid.update()

    def _check_rec_input(self):
        if self.recording and not self._rec_notes_in:
            self.message.emit("Recording, but no notes from the MPC yet. Is the track's MIDI out channel Off? "
                              "On the MPC: TRACK → PARAMS → set a MIDI channel.")

    def _note_in(self, note, vel, ch):
        if vel:
            self._rec_notes_in = getattr(self, "_rec_notes_in", 0) + 1
        pad = self.link.pad_for_note(note)
        if pad is None:
            return
        self.grid.flash[pad] = time.perf_counter()
        if not (self.recording and self.player):
            return
        t = self.grid.playhead
        p = self.project.pattern
        if vel > 0:
            if self.qrec.isChecked() and self.grid.snap > 1:
                t = self.grid.snap_tick(t) % p.length
            n = Note(pad, int(t), self.grid.snap if self.grid.snap > 1 else 24, vel)
            self.rec_open[pad] = (n, self.grid.playhead)
            self.rec_take.append(n)
            p.set_note(n)
            p.changed.emit()
        elif pad in self.rec_open:
            n, t0 = self.rec_open.pop(pad)
            held = (self.grid.playhead - t0) % p.length
            n.length = max(n.length if self.qrec.isChecked() else 6, int(held))
            if self.qrec.isChecked() and self.grid.snap > 1:
                n.length = max(self.grid.snap, self.grid.snap_tick(n.length))
            n.length = min(n.length, p.length - n.tick)
        self.grid.update()

    def _commit_take(self):
        if not self.rec_take:
            return
        p = self.project.pattern
        take = [n for n in self.rec_take if n.id in p.notes]
        for n in take:
            p.remove(n.id)
        self.rec_take, self.rec_open = [], {}
        if take:
            self.project.history.push(NotesEdit(f"Recorded {len(take)} notes from the MPC pads", p, [], take))

    # ---- MIDI files
    def export_midi(self):
        import mido
        path, _ = QFileDialog.getSaveFileName(self, "Export MIDI file", f"{self.project.pattern.name}.mid",
                                              "MIDI files (*.mid)")
        if not path:
            return
        p = self.project.pattern
        mf = mido.MidiFile(type=0, ticks_per_beat=PPQ)
        tr = mido.MidiTrack()
        mf.tracks.append(tr)
        tr.append(mido.MetaMessage("track_name", name=p.name[:16], time=0))
        tr.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(p.tempo), time=0))
        tr.append(mido.MetaMessage("time_signature", numerator=p.beats, denominator=4, time=0))
        ev = []
        for n in p.notes.values():
            note = self.link.note_map[n.pad]
            ev.append((n.tick, 1, mido.Message("note_on", note=note, velocity=n.vel, channel=0)))
            ev.append((n.end, 0, mido.Message("note_off", note=note, velocity=0, channel=0)))
        ev.sort(key=lambda e: (e[0], e[1]))
        now = 0
        for t, _, msg in ev:
            msg.time = t - now
            now = t
            tr.append(msg)
        tr.append(mido.MetaMessage("end_of_track", time=max(0, p.length - now)))
        mf.save(path)
        self.project.history.log(f"Exported '{p.name}' to {path.split('/')[-1]}", "edit-info")
        self.message.emit(f"Saved {path}: copy it to the CF card and LOAD it on the MPC")

    def import_midi(self):
        import mido
        path, _ = QFileDialog.getOpenFileName(self, "Import MIDI file", "", "MIDI files (*.mid *.midi)")
        if not path:
            return
        mf = mido.MidiFile(path)
        k = PPQ / mf.ticks_per_beat
        notes, open_, tempo = [], {}, None
        for track in mf.tracks:
            t = 0
            for msg in track:
                t += msg.time
                if msg.type == "set_tempo" and tempo is None:
                    tempo = mido.tempo2bpm(msg.tempo)
                elif msg.type == "note_on" and msg.velocity > 0:
                    open_[msg.note] = (t, msg.velocity)
                elif msg.type in ("note_off", "note_on") and msg.note in open_:
                    t0, vel = open_.pop(msg.note)
                    pad = self.link.pad_for_note(msg.note)
                    if pad is not None:
                        notes.append(Note(pad, int(t0 * k), max(6, int((t - t0) * k)), vel))
        if not notes:
            QMessageBox.information(self, "Import MIDI", "No notes in that file match the pads of the current program.")
            return
        bar = PPQ * 4
        bars = max(1, min(64, (max(n.end for n in notes) + bar - 1) // bar))
        p = Pattern(path.replace("\\", "/").split("/")[-1].rsplit(".", 1)[0][:16], bars, tempo or 92.0)
        for n in notes:
            p.set_note(n)
        self.project.patterns.append(p)
        self.project.current = len(self.project.patterns) - 1
        self.project.history.log(f"Imported {len(notes)} notes from {path.split('/')[-1]}", "edit-info")
        self.refresh()
        self.grid.fit()
