"""
test_piano_roll.py - the FL Studio style piano roll in SEQ + TRACK, against the VIRTUAL MPC (no hardware, no window).

    python test_piano_roll.py

The demo sequence has a 12 LEVELS run on pad A09 (track 3): tunes -12 .. -1. Checks:
    1. double-click the pad name A09: the grid becomes its piano roll (73 rows +36..-36, 0 row in the middle),
       only A09's notes of the highlighted track, each in the row of its tune; the velocity lane shows A09 only
    2. keyboard on the left: press +5 = A09's layer tune +500 cents, then its note; glide to +7; release = note-off;
       a key beyond the pad's reach is refused
    3. drag a note up 2 rows = only its tune byte changes on the MPC (-5 -> -3)
    4. double-click in a darker row (+20, beyond what a note holds) = refused, nothing added;
       double-click in the +3 row = a new note on the highlighted track with tune byte 0x1E
    5. Esc = selection cleared, Esc again = back to all pads (rows as before, the ▸ unfold state kept), the pad's tune is put back
    5b. the roll has its own zoom: starts at 12 px rows, zooms down to 6 px (73 keys fit), the pads keep theirs
    6. ◂ PADS in the corner closes it too; no highlighted track and no MPC track = asks to pick a track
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
from grid import HEADER_W, ROLL_RANGE, RULER_H, ROLL_ROW, ROLL_ROW_MIN

app = QApplication(sys.argv)
made, midi = [], []
_orig_vt = LK.VirtualTransport
PAD = 8                                              # A09
LAYER0 = 0x18 + PAD * 0xA4


class SpyTransport(_orig_vt):
    def __init__(self):
        super().__init__()
        made.append(self.mpc)

    def send_bytes(self, raw):
        if raw and raw[0] & 0xF0 in (0x80, 0x90):
            on = raw[0] & 0xF0 == 0x90 and raw[2] > 0
            midi.append(("on" if on else "off", raw[1], struct.unpack_from("<h", self.mpc.prog, LAYER0 + 0x14)[0]))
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
msgs, logs = [], []
page.message.connect(msgs.append)
page.logged.connect(logs.append)
L.start()
page.show()
live, grid = page.live, page.grid
wait(lambda: made and L.connected, what="link up")
mpc = made[0]
wait(lambda: live.seq is not None, 15, "sequence read")
settle(0.3)
grid.fit()
grid.update()
settle(0.1)


def blk():
    return bytes(mpc.seq_blk)


def pad8():
    return sorted((n for n in grid.pat.notes.values() if n.pad == PAD), key=lambda n: n.tick)


def key_y(t):
    return int(grid.y_of_tune(PAD, t) + grid.row_h / 2)


# ---- 1. open
page._focus(3)
pads_h = grid.row_h
grid.unfolded = {2}                                  # some other pad unfolded: must come back after the roll
grid._lay = None
y = int(grid.y_of(PAD) + grid.row_h / 2)
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(40, y))
wait(lambda: grid.roll == PAD, what="roll open")
assert grid.row_h == ROLL_ROW, grid.row_h
assert grid.unfolded == {PAD} and grid.sub_h == grid.row_h
rows = grid._layout()["rows"][PAD]
assert rows == list(range(ROLL_RANGE, -ROLL_RANGE - 1, -1)) and grid.content_h() == 73 * grid.row_h
mid = grid.grid_rect().center().y()
assert abs(grid.y_of_tune(PAD, 0) + grid.row_h / 2 - mid) <= grid.row_h, "0 row not in the middle"
vis = grid.visible_notes()
assert vis and all(n.pad == PAD and n.track == 3 for n in vis)
assert len(vis) == len([n for n in pad8() if n.track == 3])
for n in vis:
    r = grid.note_rect(n)
    assert grid.tune_at(r.center().y()) == (PAD, round(S.tune_of(n.level))), n.level
    assert grid.note_at(r.center()) is n
assert grid.active_pad == PAD and all(grid.lane_scope(n) == (n.pad == PAD and n.track == 3) for n in grid.pat.notes.values())
wait(lambda: page.aud.ready, what="pad read for the keyboard")
img = grid.grab()
img.save("/tmp/roll.png")
print(f"ok  1. double-click A09: piano roll, 73 rows (+36..-36), 0 row in the middle, {len(vis)} notes of track 03 "
      f"each in its tune row, velocity lane = A09 / track 03")

# ---- 2. keyboard
orig = struct.unpack_from("<h", mpc.prog, LAYER0 + 0x14)[0]
note = mpc.prog[0x1ED8 + PAD]
del midi[:]
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPoint(30, key_y(5)))
wait(lambda: any(m[0] == "on" for m in midi), what="note on +5")
assert midi[-1] == ("on", note, orig + 500), midi
assert grid.roll_down == {5}
QTest.mouseMove(grid, QPoint(30, key_y(7)))
wait(lambda: midi[-1] == ("on", note, orig + 700), what="glide to +7")
assert grid.roll_down == {7}
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, QPoint(30, key_y(7)))
wait(lambda: midi[-1][0] == "off" and page.aud.idle(), what="note off")
assert grid.roll_down == set()
lo = page.aud.lo
n_on = sum(m[0] == "on" for m in midi)
if lo > -ROLL_RANGE:                                   # a key below what this pad's tune allows
    QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPoint(30, key_y(lo - 1)))
    QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, QPoint(30, key_y(lo - 1)))
    settle(0.2)
    assert sum(m[0] == "on" for m in midi) == n_on and "out of reach" in " ".join(msgs[-3:]), msgs[-3:]
print(f"ok  2. keyboard: +5 = layer tune {orig}+500 then note {note}; glide to +7; release = note-off; reach "
      f"{page.aud.lo:+d}..{page.aud.hi:+d}")

# ---- 3. drag a note up 2 rows = retune
page._set_live(True)
L.playing = False
grid.update()
settle(0.1)
n5 = next(n for n in grid.visible_notes() if round(S.tune_of(n.level)) == -5)
r = grid.note_rect(n5)
p0 = QPoint(int(r.left() + min(8, r.width() / 2)), int(r.center().y()))
p1 = QPoint(p0.x(), p0.y() - 2 * grid.row_h)
n_logs = len(logs)
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, p0)
for k in range(1, 7):
    QTest.mouseMove(grid, QPoint(p0.x(), p0.y() + (p1.y() - p0.y()) * k // 6))
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, p1)
wait(lambda: not grid.busy and len(logs) > n_logs, 10, "tune write")
settle(0.3)
o = S.EV_OFF + S.EV_SIZE * n5.ev + S.EV_FIELDS["level"][0]
assert blk()[o] == S.tune_byte(-3) and grid.roll == PAD, hex(blk()[o])
print(f"ok  3. drag a note up 2 rows in the roll: tune −5 → −3 on the MPC; history: {logs[-1]!r}")

# ---- 4. double-click: darker row refused, +3 row adds
grid.update()
settle(0.1)
free_t = next(t for t in range(0, live.length, 24) if all(e["tick"] != t for e in live.seq["notes"]))
x = int(grid.x_of(free_t) + 2)
n0 = len(live.seq["notes"])
grid.scroll_y = grid.y_of_tune(PAD, 20) - RULER_H + grid.scroll_y - 40        # bring +20 into view
grid._clamp()
grid.update()
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(x, key_y(20)))
settle(0.4)
assert len(live.seq["notes"]) == n0 and "±12" in msgs[-1], msgs[-1]
grid.scroll_y = grid.y_of_tune(PAD, 3) - RULER_H + grid.scroll_y - 100
grid._clamp()
grid.update()
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(x, key_y(3)))
wait(lambda: len(live.seq["notes"]) == n0 + 1 and live._sw is None, 15, "add in +3 row")
settle(0.3)
new = [e for e in S.parse_events(blk()[S.EV_OFF:])[0] if e["tick"] == free_t and e["track"] == 3]
assert new and new[0]["level"] == S.tune_byte(3) == 0x1E and new[0]["note"] == L.note_map[PAD], new
assert grid.roll == PAD
print(f"ok  4. double-click in +20 (darker) refused; in +3: new note, track 03, tune byte 0x1E; {logs[-1]!r}")

# ---- 4b. OCTNOTES add-on hooked in on the MPC: the app sees it, +20 becomes writable (octave byte +0x0C = 1, tune +8)
mpc.octnotes = True
live._n = 0                                          # the app looks every 20th watch: make the next one look
wait(lambda: S.OCT_ACTIVE, 20, "app sees the OCTNOTES hooks")
assert "±36" in page.state.text(), page.state.text()
free_t2 = next(t for t in range(0, live.length, 24) if all(e["tick"] != t for e in live.seq["notes"]))
x2 = int(grid.x_of(free_t2) + 2)
grid.scroll_y = grid.y_of_tune(PAD, 20) - RULER_H + grid.scroll_y - 40
grid._clamp()
grid.update()
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(x2, key_y(20)))
wait(lambda: len(live.seq["notes"]) == n0 + 2 and live._sw is None, 15, "add in +20 row")
settle(0.3)
raw = blk()[S.EV_OFF:]
new2 = [(k, e) for k, e in enumerate(S.parse_events(raw)[0]) if e["tick"] == free_t2 and e["track"] == 3]
assert new2 and new2[0][1]["level"] == S.tune_byte(20) == 0x0150, new2
ev = raw[new2[0][1]["idx"] * S.EV_SIZE:][:S.EV_SIZE]
assert ev[0x0B] == 80 and ev[0x0C] == 1 and ev[0x0D:0x10] == bytes(3), ev.hex(" ")
n20 = next(n for n in pad8() if n.tick == free_t2 and n.track == 3)
assert grid.tune_at(grid.note_rect(n20).center().y()) == (PAD, 20)
# drag it down 25 rows to -5: octave byte back to 0, tune -5 (one 2-byte POKE of +0x0B..+0x0C)
r = grid.note_rect(n20)
p0 = QPoint(int(r.center().x()), int(r.center().y()))
p1 = QPoint(p0.x(), int(grid.y_of_tune(PAD, -5) + grid.row_h / 2))
grid.scroll_y = grid.scroll_y        # (rows -5..+20 fit at 12 px)
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, p0)
for k in range(1, 11):
    QTest.mouseMove(grid, QPoint(p0.x(), p0.y() + (p1.y() - p0.y()) * k // 10))
    settle(0.01)
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, p1)
wait(lambda: live._sw is None and live._ew is None, 15, "retune -5")
settle(0.4)
ev = blk()[S.EV_OFF + new2[0][1]["idx"] * S.EV_SIZE:][:S.EV_SIZE]
assert ev[0x0B] == S.tune_byte(-5) and ev[0x0C] == 0, ev.hex(" ")
mpc.octnotes = False
live._n = 0
wait(lambda: not S.OCT_ACTIVE, 20, "app sees the hooks gone")
print("ok  4b. OCTNOTES seen: +20 written as octave 1 + tune 8 (+0x0B 50, +0x0C 01); drag to -5 = octave 0; hooks gone seen")

# ---- 5. Esc
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPoint(30, key_y(4)))     # leave a key retuned
wait(lambda: page.aud.cur == 4, what="retuned")
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, QPoint(30, key_y(4)))
grid.setFocus()
assert grid.sel                                      # (the note added in 4b is selected)
QTest.keyClick(grid, Qt.Key_Escape)                  # first Esc: the selection goes, still in the roll
assert grid.roll == PAD and not grid.sel
QTest.keyClick(grid, Qt.Key_Escape)                  # next Esc: back to the pads
assert grid.roll is None and grid.unfolded == {2}, grid.unfolded
wait(lambda: page.aud.idle() and page.aud.cur == 0, what="restore")
assert struct.unpack_from("<h", mpc.prog, LAYER0 + 0x14)[0] == orig
assert all(n.pad != PAD or True for n in grid.visible_notes()) and len(grid.visible_notes()) > len(vis)
assert grid.row_h == pads_h, (grid.row_h, pads_h)
print("ok  5. Esc = selection cleared, Esc again = all pads again (A03's unfold kept, pad row height back), A09's tune put back")
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(40, int(grid.y_of(PAD) + grid.row_h / 2)))
wait(lambda: grid.roll == PAD)
for _ in range(20):
    grid.zoom_y(1 / 1.15)
assert grid.row_h == ROLL_ROW_MIN and grid.content_h() == 73 * ROLL_ROW_MIN
for n in grid.visible_notes():
    assert grid.tune_at(grid.note_rect(n).center().y()) == (PAD, round(S.tune_of(n.level)))
grid.grab().save("/tmp/roll_small.png")
grid.zoom_y(1.15)
z = grid.row_h
QTest.keyClick(grid, Qt.Key_Escape)
assert grid.row_h == pads_h
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(40, int(grid.y_of(PAD) + grid.row_h / 2)))
wait(lambda: grid.roll == PAD)
assert grid.row_h == z, (grid.row_h, z)                 # the roll's own zoom was kept
QTest.keyClick(grid, Qt.Key_Escape)
print(f"ok  5b. own zoom: {ROLL_ROW} px to start, down to {ROLL_ROW_MIN} px (all 73 keys = {73 * ROLL_ROW_MIN} px), "
      f"kept for the next roll; pads keep {pads_h} px")

# ---- 6. ◂ PADS + no track
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(40, int(grid.y_of(PAD) + grid.row_h / 2)))
wait(lambda: grid.roll == PAD)
QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(30, RULER_H // 2))
assert grid.roll is None
page._focus(None)
L.mpc_track, page._last_track = None, None
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(40, int(grid.y_of(PAD) + grid.row_h / 2)))
settle(0.2)
assert grid.roll is None and "track" in msgs[-1], msgs[-1]
print("ok  6. ◂ PADS closes the roll; no track to show = asks to click a track")
page.shutdown()
L.stop()
print("ALL OK")
