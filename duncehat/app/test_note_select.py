"""
test_note_select.py - finding and picking notes in SEQ + TRACK, against the VIRTUAL MPC (no hardware, no window).

    python test_note_select.py

Checks:
    1. Fold (on by default): only pads with notes get a row; every note sits in its own pad's row and can be
       clicked there; a highlighted track folds to its own pads; Fold off = all 48 rows again
    2. Tab / Shift+Tab: next / previous note in time order (highlighted track only), wraps around, and the grid
       scrolls so the note is on screen (zoomed in)
    3. audition: clicking a note plays its pad on the MPC (note-on with its velocity, then note-off);
       checkbox off = silent; never while the MPC records
    4. Shift+click / Ctrl+A: the info line sums up the selection ("N notes selected", "mixed lo–hi")
"""
import os
import struct
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt, QPoint, QStandardPaths
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

QStandardPaths.setTestModeEnabled(True)
import link as LK
import seqread as S

app = QApplication(sys.argv)
made, midi, tunes_at_on = [], [], []
_orig_vt = LK.VirtualTransport


class SpyTransport(_orig_vt):
    def __init__(self):
        super().__init__()
        made.append(self.mpc)

    def send_bytes(self, raw):
        if raw and raw[0] & 0xF0 in (0x80, 0x90):
            on = raw[0] & 0xF0 == 0x90 and raw[2] > 0
            midi.append(("on" if on else "off", raw[1], raw[2]))
            if on:                                   # pad A09's layer-1 tune (cents) at that moment (step 3b)
                tunes_at_on.append(struct.unpack_from("<h", self.mpc.prog, 0x18 + 8 * 0xA4 + 0x14)[0])
        super().send_bytes(raw)


LK.VirtualTransport = SpyTransport
from seqtrack import SeqTrackPage                    # noqa: E402


def wait(cond, secs=10.0, what=""):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError(f"timeout: {what}")


def settle(secs):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        time.sleep(0.005)


L = LK.Link(demo=True)
page = SeqTrackPage(L)
page.resize(1400, 900)
L.start()
page.show()
live, grid = page.live, page.grid
wait(lambda: made and L.connected, what="link up")
wait(lambda: live.seq is not None, 15, "sequence read")
settle(0.3)
grid.fit()
grid.update()
settle(0.1)


def center(n):
    c = grid.note_rect(n).center()
    return QPoint(int(c.x()), int(c.y()))


def click(n, mods=Qt.NoModifier):
    QTest.mouseClick(grid, Qt.LeftButton, mods, center(n))
    settle(0.05)


# ---- 1. Fold
page._focus(None)
assert page.fold_btn.isChecked() and grid.fold
used = {n.pad for n in grid.visible_notes()}
hidden = grid.fold_hidden()
assert used and hidden == frozenset(range(48)) - used, (sorted(used), sorted(hidden))
assert grid.content_h() == len(used) * grid.row_h, (grid.content_h(), len(used))
for n in grid.visible_notes():
    r = grid.note_rect(n)
    assert grid.pad_of(r.center().y()) == n.pad, (n.pad, grid.pad_of(r.center().y()))
grid.scroll_y = 0
grid.update()
settle(0.05)
shown = [n for n in grid.visible_notes() if grid.grid_rect().contains(grid.note_rect(n).center())]
assert shown and grid.note_at(grid.note_rect(shown[0]).center()) is shown[0]
grid.grab().save("/tmp/fold.png")
tracks = sorted({n.track for n in grid.pat.notes.values()})
t = max(tracks, key=lambda t: len({n.pad for n in grid.pat.notes.values() if n.track == t}))
page._focus(t)
settle(0.05)
mine = {n.pad for n in grid.visible_notes() if n.track == t}
assert grid.fold_hidden() == frozenset(range(48)) - mine and grid.content_h() == len(mine) * grid.row_h
grid.update()
settle(0.05)
hid = grid.fold_hidden()
others = [n for n in grid.pat.notes.values() if n.pad in hid]
assert others, "demo: other tracks should have notes on pads track t doesn't use"
assert not any(n.pad in hid for n in grid.visible_notes()), "notes of folded pads still drawn (squashed)"
for n in grid.visible_notes():                       # every drawn note sits in its own pad's row
    assert grid.pad_of(grid.note_rect(n).center().y()) == n.pad, n.pad
# All = overview: no highlight, Fold over every track's pads, and it stays when the MPC changes track
page.all_btn.click()
assert page.all_btn.isChecked() and grid.focus_track is None
assert grid.fold_hidden() == frozenset(range(48)) - used
other = next(x for x in tracks if x != t)
L.mpc_track = other
page._mpc_track_check()
assert grid.focus_track is None and page.all_btn.isChecked(), "overview lost when the MPC changed track"
page._focus(t, from_list=True)                       # clicking a track leaves the overview
assert grid.focus_track == t and not page.all_btn.isChecked()
page.all_btn.click()
page.all_btn.click()                                 # All off again = back to the MPC's track
assert grid.focus_track == other and not page.all_btn.isChecked()
page._focus(t)
page.fold_btn.setChecked(False)
assert not grid.fold and grid.content_h() == 48 * grid.row_h and grid.fold_hidden() == frozenset()
page.fold_btn.setChecked(True)
print(f"ok  1. Fold: {len(used)} of 48 pad rows (pads with notes), every note in its own row and clickable; "
      f"track {t:02d} highlighted = {len(mine)} rows; All = overview that stays when the MPC changes track; "
      "Fold off = 48 rows")

# ---- 2. Tab / Shift+Tab
order = sorted((n for n in grid.visible_notes() if n.track == t and n.ev is not None),
               key=lambda n: (n.tick, n.pad, n.id))
grid.sel, grid.cursor_tick = set(), None
grid.setFocus()
for k in range(3):
    QTest.keyClick(grid, Qt.Key_Tab)
    assert grid.sel == {order[k].id}, (k, grid.sel)
QTest.keyClick(grid, Qt.Key_Backtab)
assert grid.sel == {order[1].id}
assert grid.hasFocus(), "Tab left the grid"
grid.sel = {order[-1].id}
QTest.keyClick(grid, Qt.Key_Tab)
assert grid.sel == {order[0].id}, "no wrap-around"
grid.zoom_x(8)                                       # zoomed in: the last note is far off screen
grid.zoom_y(1.6)
grid.scroll_x, grid.scroll_y = 0, 0
grid.sel = {order[-2].id}
QTest.keyClick(grid, Qt.Key_Tab)
last = order[-1]
g, r = grid.grid_rect(), grid.note_rect(last)
assert grid.sel == {last.id} and g.contains(r.center()), (g, r)
assert grid.active_pad == last.pad and page.info.text().startswith(f"Track {last.track:02d}")
grid.fit()
print(f"ok  2. Tab / Shift+Tab: {len(order)} notes of track {t:02d} in time order, wraps, focus stays in the grid, "
      "zoomed in it scrolls the note into view, info line + velocity lane follow")

# ---- 3. audition
grid.scroll_y = 0
grid.update()
settle(0.05)
n = next(n for n in grid.visible_notes() if n.track == t and grid.grid_rect().contains(grid.note_rect(n).center()))
note = L.note_map[n.pad]
settle(0.3)                                          # note-offs of the Tab steps (they audition too)
del midi[:]
click(n)
wait(lambda: any(m[0] == "off" for m in midi), 2, "note-off")
assert midi[0] == ("on", note, n.vel) and midi[-1][:2] == ("off", note), midi
page.audition_cb.setChecked(False)
del midi[:]
click(n)
settle(0.3)
assert not midi, midi
page.audition_cb.setChecked(True)
L.rec = True
click(n)
settle(0.3)
L.rec = False
assert not midi, midi
print(f"ok  3. audition: click = note {note} velocity {n.vel} on the MPC, then note-off; off = silent; "
      "recording = silent")

# ---- 3b. audition of a TUNED note (12 LEVELS on A09, track 03): the pad is retuned for the hit, then put back
page._focus(3)
settle(0.1)
grid.scroll_y = 0
grid._clamp()
grid.update()
settle(0.05)
tn = next(x for x in grid.visible_notes() if x.pad == 8 and x.track == 3 and x.level
          and grid.grid_rect().contains(grid.note_rect(x).center()))
semis = int(round(S.tune_of(tn.level)))
mpc = made[0]
orig = struct.unpack_from("<h", mpc.prog, 0x18 + 8 * 0xA4 + 0x14)[0]
settle(0.3)
del midi[:], tunes_at_on[:]
click(tn)
wait(lambda: any(m[0] == "off" for m in midi), 3, "tuned note-off")
wait(lambda: struct.unpack_from("<h", mpc.prog, 0x18 + 8 * 0xA4 + 0x14)[0] == orig and page.aud.idle(), 3, "tune back")
assert midi[0][:2] == ("on", L.note_map[8]) and tunes_at_on[0] == orig + 100 * semis, (midi, tunes_at_on, orig, semis)
print(f"ok  3b. tuned note ({semis:+d}): A09 retuned {orig} -> {tunes_at_on[0]} cents for the hit, note-off, put back")
page._focus(t)                                       # back to step 3's track for the rest
grid.scroll_y = 0
grid._clamp()
settle(0.3)

# ---- 4. selection summary
vis = [n for n in grid.visible_notes() if n.track == t and grid.grid_rect().contains(grid.note_rect(n).center())]
a = vis[0]
b = next((m for m in vis if m.vel != a.vel), vis[1])
click(a)
click(b, Qt.ShiftModifier)
txt = page.info.text()
assert txt.startswith("2 notes selected"), txt
if a.vel != b.vel:
    assert f"velocity mixed {min(a.vel, b.vel)}–{max(a.vel, b.vel)}" in txt, txt
QTest.keyClick(grid, Qt.Key_A, Qt.ControlModifier)
k = len(grid.selected())
assert page.info.text().startswith(f"{k} notes selected"), page.info.text()
QTest.keyClick(grid, Qt.Key_Escape)
assert page.info.text().startswith("Click a note")
print(f"ok  4. Shift+click: '{txt[:70]}…'; Ctrl+A: {k} notes summed up; Esc = back to the hint")

# ---- 5. the note menu (right-click a note): header, notes here, go to track, play, select, delete, move / copy
from PySide6.QtGui import QContextMenuEvent           # noqa: E402
shown = []
grid._popup = lambda menu, at: shown.append(menu)    # keep the menu to look at (a real one would block)


def menu_at(n):
    c = center(n)
    grid.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Mouse, c, grid.mapToGlobal(c)))
    return shown[-1]


def acts(m):
    out = []
    for a in m.actions():
        out.append(a)
        if a.menu():
            out += acts(a.menu())
    return out


def act(m, start):
    return next(a for a in acts(m) if a.text().startswith(start))


QTest.keyClick(grid, Qt.Key_Escape)
page.all_btn.click()                                 # overview
grid.scroll_y = 0
grid.update()
settle(0.05)
n = next(n for n in grid.visible_notes() if n.track != t and grid.grid_rect().contains(grid.note_rect(n).center()))
y0 = grid.note_rect(n).center().y()
settle(0.3)
del midi[:]
click(n)                                             # left-click: selects, does NOT jump any more
assert grid.focus_track is None and grid.sel == {n.id}
settle(0.3)
del midi[:]
grid.sel = set()
m = menu_at(n)
assert grid.sel == {n.id}, "right-click didn't pick the note"
settle(0.3)
assert not any(x[0] == "on" for x in midi), "right-click auditioned"
head = m.actions()[0].defaultWidget().text()
assert f"{n.vel}" in head and grid.fmt(n.tick) in head, head
for start in (f"Go to track {n.track:02d}", "Piano roll for", "Play it", "All ", "Delete 1 note", "Move 1 note",
              "Copy 1 note"):
    act(m, start)
assert "border-left: 4px" in m.styleSheet()
act(m, "Play it").trigger()
wait(lambda: any(x[0] == "on" for x in midi), 2, "play")
selects = []
page.sel.select = selects.append                     # don't walk the MPC's DATA wheel here, just see the ask
act(m, f"Go to track {n.track:02d}").trigger()
maxy = max(0, grid.content_h() - grid.grid_rect().height())
kept = abs(grid.note_rect(n).center().y() - y0) <= 1 or grid.scroll_y in (0, maxy)   # (clamped: few rows left)
assert grid.focus_track == n.track and grid.sel == {n.id} and kept and selects == [n.track]
assert not act(menu_at(n), f"Go to track {n.track:02d}").isEnabled()     # already there: greyed out
# select all of this pad on this track
k = len([x for x in grid.visible_notes() if x.pad == n.pad and x.track == n.track])
act(menu_at(n), "All ").trigger()
assert len(grid.sel) == k and page.info.text().startswith(f"{k} notes" if k > 1 else "Track"), page.info.text()
# a faded note of another track (Fold off): menu = go there; "Notes here" lists stacked notes
page.fold_btn.setChecked(False)
grid.update()
settle(0.05)
o = next((x for x in grid.visible_notes() if x.track != n.track
          and grid.grid_rect().contains(grid.note_rect(x).center())
          and grid.note_at(grid.note_rect(x).center()) is None), None)
extra = " (no faded note on screen to try)"
if o is not None:
    m = menu_at(o)
    assert any("to select or edit" in a.text() for a in m.actions()), [a.text() for a in m.actions()]
    act(m, f"Go to track {o.track:02d}").trigger()
    assert grid.focus_track == o.track and grid.sel == {o.id}
    extra = f"; faded note of track {o.track:02d}: menu → go there"
stack = None
for x in grid.visible_notes():
    if len(grid.notes_here(grid.note_rect(x).center())) > 1 and grid.grid_rect().contains(grid.note_rect(x).center()):
        stack = x
        break
if stack is not None:
    m = menu_at(stack)
    sub = act(m, "Notes here")
    assert len(sub.menu().actions()) == len(grid.notes_here(grid.note_rect(stack).center()))
    extra += f"; 'Notes here' lists {len(sub.menu().actions())} stacked notes"
page.fold_btn.setChecked(True)
# LIVE EDIT off: Delete greyed out with the reason on hover
L.allow_writes = False
d = act(menu_at(grid.selected()[0]), "Delete")
assert not d.isEnabled() and "LIVE EDIT" in d.toolTip()
print(f"ok  5. note menu: left-click only selects; right-click = picked quietly, LCD header, Play, Go to track "
      f"{n.track:02d} (+ MPC select, note stays put), select pad notes, Delete / Move / Copy{extra}; "
      "LIVE EDIT off = Delete greyed with the reason")

# ---- 6. Grid box + Quantize (top bar, Q, note menu)
wait(lambda: live.tc_word is not None, 15, "Timing Correct read")   # (else the first read resets the grid mid-test)
settle(0.2)
assert page.grid_box.currentText() == "Grid 1/16" and grid.snap == 24
page._focus(None)
page.grid_box.setCurrentIndex(next(i for i in range(page.grid_box.count()) if page.grid_box.itemText(i) == "Grid 1/4"))
assert grid.snap == 96
off = [x for x in grid.visible_notes() if x.ev is not None and x.tick % 96]
assert off, "demo: need notes off the 1/4 grid"
x = off[0]
grid.sel = {x.id}
msgs = []
page.message.connect(msgs.append)
page.quant_btn.click()                               # LIVE EDIT off: refused, nothing moves
assert any("LIVE EDIT" in m for m in msgs) and x.tick % 96, msgs
L.allow_writes = True
want = max(0, min(grid.pat.length - 1, int(round(x.tick / 96)) * 96))
ev_before = live.note_event(x.ev)["tick"]
QTest.keyClick(grid, Qt.Key_Q)
wait(lambda: not grid.busy and live.seq is not None, 15, "quantize written")
settle(1.0)
wait(lambda: any(n.tick == want and n.pad == x.pad and n.track == x.track for n in grid.pat.notes.values()), 15,
     "note on the grid after the re-read")
ticks_on_mpc = [live.note_event(n.ev)["tick"] for n in grid.pat.notes.values()
                if n.pad == x.pad and n.track == x.track and n.ev is not None]
assert want in ticks_on_mpc, (want, ticks_on_mpc)
n2 = next(n for n in grid.pat.notes.values() if n.tick == want and n.pad == x.pad and n.track == x.track)
m = menu_at(n2)
assert act(m, "Quantize 1 note to 1/4").isEnabled()
grid.fit()                                                        # grid lines = exactly the grid
for name, ticks in (("1/32", 12), ("1/16T", 16), ("1/8", 48)):
    page.grid_box.setCurrentIndex(next(i for i in range(page.grid_box.count())
                                       if page.grid_box.itemText(i) == f"Grid {name}"))
    assert grid.snap == ticks and ticks * grid.ppt >= 3 and grid.line_step() == ticks, (name, grid.line_step())
grid.ppt = 0.2                                                    # far out: 1/32 = 2.4 px, too close to draw
page.grid_box.setCurrentIndex(next(i for i in range(page.grid_box.count()) if page.grid_box.itemText(i) == "Grid 1/32"))
assert grid.line_step() == 96 and "zoom in" in msgs[-1], (grid.line_step(), msgs[-1])
grid.fit()
page.grid_box.setCurrentIndex(page.grid_box.count() - 1)          # off
assert grid.line_step() in (96, 96 * grid.pat.beats) and "Grid off" in msgs[-1]
assert grid.snap == 1 and not act(menu_at(n2), "Quantize").isEnabled()
page.grid_box.setCurrentIndex(3)                                  # back to 1/16
L.allow_writes = False
print(f"ok  6. Grid box (1/16 default, 1/4, off) sets the snap, lines = exactly the grid (1/32 = 12 ticks, too fine = beats "
      "+ 'zoom in', off = beats only); Quantize: LIVE EDIT off = refused; Q = note "
      f"{ev_before} -> {want} on the MPC; note menu 'Quantize … to 1/4', greyed with the grid off")

# ---- 7. the MPC's Timing Correct + swing: the grid follows it, and (LIVE EDIT on) sets it
import protocol as P                                  # noqa: E402
mpc = made[0]
wait(lambda: live.tc_word is not None, 15, "Timing Correct read")
assert grid.snap == 24 and grid.swing == 50
mpc.tc_word = (0 << 13) | (50 << 6) | 0x15            # MPC: TC 1/8 (and some other bits set: must stay)
wait(lambda: grid.snap == 48, 15, "grid follows TC 1/8")
assert page.grid_box.currentText() == "Grid 1/8" and mpc.tc_word & 0x3F == 0x15
mpc.tc_word = (2 << 13) | (60 << 6) | 0x15            # MPC: 1/16, swing 60 %
wait(lambda: grid.snap == 24 and grid.swing == 60, 15, "grid follows 1/16 swing 60")
assert page.swing_box.value() == 60 and page.swing_box.isEnabled()
assert grid.snap_tick(30) == 29 and list(grid.line_ticks(0, 96)) == [0, 29, 48, 77, 96], list(grid.line_ticks(0, 96))
w0 = mpc.tc_word
L.allow_writes = False
page.grid_box.setCurrentIndex(next(i for i in range(page.grid_box.count()) if page.grid_box.itemText(i) == "Grid 1/32"))
settle(1.0)
assert mpc.tc_word == w0 and grid.snap == 12 and "LIVE EDIT off" in msgs[-1], (hex(mpc.tc_word), msgs[-1])
settle(3.5)                                           # app-only choice stays (the MPC didn't change)
assert grid.snap == 12
L.allow_writes = True
rd0 = mpc.redraws
page.grid_box.setCurrentIndex(next(i for i in range(page.grid_box.count()) if page.grid_box.itemText(i) == "Grid 1/8"))
wait(lambda: mpc.tc_word >> 13 == 0, 10, "TC 1/8 written to the MPC")
wait(lambda: mpc.redraws > rd0, 5, "MPC page redrawn after the TC write (v15)")
page.swing_box.setValue(54)
wait(lambda: (mpc.tc_word >> 6) & 0x7F == 54, 10, "swing 54 written")
assert mpc.tc_word & 0x3F == 0x15 and mpc.tc_word >> 13 == 0, hex(mpc.tc_word)
settle(3.5)
assert grid.snap == 48 and grid.swing == 54, (grid.snap, grid.swing)    # our own write doesn't bounce back
page.grid_box.setCurrentIndex(0)                      # 1/4: app only (the MPC has no 1/4)
settle(1.0)
assert mpc.tc_word >> 13 == 0 and grid.snap == 96 and not page.swing_box.isEnabled()
page.grid_box.setCurrentIndex(page.grid_box.count() - 1)    # off -> TC OFF on the MPC
wait(lambda: mpc.tc_word >> 13 == 6, 10, "TC OFF written")
L.allow_writes = False
print("ok  7. Timing Correct: grid follows the MPC (1/8, 1/16 + swing 60 % = swung lines 0/29/48/77 and snap); "
      "LIVE EDIT off = app only, kept; on = Grid 1/8 + swing 54 % written (other bits kept, no bounce), "
      "1/4 = app only, off = TC OFF")

page.shutdown()
L.stop()
print("ALL OK")
