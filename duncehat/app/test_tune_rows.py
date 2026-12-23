"""
test_tune_rows.py - 12 LEVELS Tune in the SEQ + TRACK grid, against the VIRTUAL MPC (no hardware, no window).

    python test_tune_rows.py

The demo sequence has a 12 LEVELS run on pad A09 (track 3): tune bytes 0x88..0xF6 = -12 .. -1 semitones
(signed byte, 10 per semitone: HW 2026-12-17, twelve-levels-findings). Checks:
    1. byte helpers: tune_of / tune_byte / tune_label (incl. the HW values 0x50 = +8, 0xE2 = -3)
    2. folded: the row looks like before (same geometry), the pad gets a ▸, the info line says the tune
    3. click ▸ = one row per semitone under the pad (highest on top), every note in its tune's row, pads below
       shift down, pad_of / note_at still right; ▾ folds back to the old geometry
    4. drag a note up 2 rows = only its +0x0B byte changes on the MPC (-5 -> -3), history says "Tune"
    5. drag up AND far sideways (passes other events, MPC stopped) = the MPC reorders + the new tune is POKEd
    6. drag out of the pad's rows into another pad = a normal pad move, tune kept
    7. double-click in a tune row = a new note with that tune
    8. LIVE EDIT off: the drag is refused, nothing written
After every write the app's copy of the sequence = a fresh read of the MPC's memory.
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt, QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import link as LK
import seqread as S
from grid import HEADER_W, ARROW_W

app = QApplication(sys.argv)
made = []
_orig_vt = LK.VirtualTransport


class SpyTransport(_orig_vt):
    def __init__(self):
        super().__init__()
        made.append(self.mpc)


LK.VirtualTransport = SpyTransport
from seqtrack import SeqTrackPage            # noqa: E402  (after the spy, so the page's link uses it)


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


# ---- 1. byte helpers
for b, t, lab in ((0, 0, ""), (0x0A, 1, "+1"), (0x50, 8, "+8"), (0xE2, -3, "\u22123"), (0x88, -12, "\u221212"),
                  (0xF6, -1, "\u22121"), (0x7F, 12.7, "+12.7"), (0x80, -12.8, "\u221212.8")):
    assert S.tune_of(b) == t and S.tune_label(b) == lab and S.tune_byte(t) == b, (hex(b), S.tune_of(b), S.tune_label(b))
assert S.tune_byte(99) == 0x7F and S.tune_byte(-99) == 0x80          # kept inside the byte
print("ok  tune byte: signed, 10 per semitone (0x50 = +8, 0xE2 = -3, 0x88 = -12), labels, kept inside -12.8..+12.7")

L = LK.Link(demo=True)
page = SeqTrackPage(L)
page.fold_btn.setChecked(False)     # these checks count on all 48 pad rows (Fold: test_note_select.py)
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
page._focus(None)                          # every track pickable
grid.ppt = 1.6
grid.scroll_x = 0
grid.scroll_y = 0
grid.update()
settle(0.1)


def blk():
    return bytes(mpc.seq_blk)


def in_sync(what):
    mem = S.parse_events(blk()[S.EV_OFF:])[0]
    key = lambda e: (e["idx"], e["tick"], e["track"], e["note"], e["vel"], e["len"], e["level"])
    assert sorted(map(key, mem)) == sorted(map(key, live.seq["notes"])), f"app copy != MPC memory after {what}"


def pad8():
    return sorted((n for n in grid.pat.notes.values() if n.pad == 8), key=lambda n: n.tick)


def drag(p0, p1, steps=6):
    QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, p0)
    for k in range(1, steps + 1):
        QTest.mouseMove(grid, QPoint(p0.x() + (p1.x() - p0.x()) * k // steps, p0.y() + (p1.y() - p0.y()) * k // steps))
    QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, p1)


def centre(n):
    r = grid.note_rect(n)
    return QPoint(int(r.left() + min(8, r.width() / 2)), int(r.center().y()))


def changed(before, after):
    return [i for i in range(len(after)) if i >= len(before) or after[i] != before[i]]


# ---- 2. folded
notes = pad8()
assert [round(S.tune_of(n.level)) for n in notes] == list(range(-12, 0)), [n.level for n in notes]
assert grid.tuned_pads() == {8} and grid.content_h() == 48 * grid.row_h and not grid.unfolded
geo = [grid.y_of(p) for p in range(48)]
page._pick_note(notes[3])
assert "tune \u22129 semitones" in page.info.text(), page.info.text()
grid.grab()                                # paints (folded labels '-12'...)
print("ok  folded: same rows as before, pad A09 has a ▸, info line 'tune −9 semitones (12 LEVELS)'")

# ---- 3. unfold with a click on ▸
arrow = QPoint(HEADER_W - ARROW_W // 2 - 4, int(grid.y_of(8) + grid.row_h / 2))
QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, arrow)
assert grid.unfolded == {8}, grid.unfolded
rows = grid._layout()["rows"][8]
assert rows == list(range(0, -13, -1)) or rows == list(range(1, -13, -1)), rows   # -12..0 plus a spare row on top
assert rows[0] == 1 and rows[-1] == -12, rows
assert grid.content_h() == 48 * grid.row_h + len(rows) * grid.sub_h
assert grid.y_of(9) == geo[9] + len(rows) * grid.sub_h and grid.y_of(7) == geo[7]
for n in pad8():
    r = grid.note_rect(n)
    assert grid.tune_at(r.center().y()) == (8, round(S.tune_of(n.level))), (n.level, grid.tune_at(r.center().y()))
    assert grid.pad_of(r.center().y()) == 8 and grid.note_at(r.center()) is n
assert grid.pad_of(grid.y_of(9) + 2) == 9 and grid.tune_at(grid.y_of(8) + 2) == (8, None)
grid.grab()
print(f"ok  ▸ unfolds pad A09: {len(rows)} tune rows (+1 .. −12, highest on top), every note in its row, pads below "
      f"shifted {len(rows) * grid.sub_h}px, pad_of / note_at right")

# ---- 8. LIVE EDIT off: refused
L.allow_writes = False
n5 = next(n for n in pad8() if round(S.tune_of(n.level)) == -5)
before = blk()
p0 = centre(n5)
drag(p0, QPoint(p0.x(), p0.y() - 2 * grid.sub_h))
settle(0.4)
assert blk() == before and n5.level == S.tune_byte(-5), "wrote with LIVE EDIT off"
print("ok  LIVE EDIT off: tune drag refused, MPC untouched")

# ---- 4. drag up 2 rows: only the tune byte
page._set_live(True)
L.playing = False
before = blk()
n_logs = len(logs)
p0 = centre(n5)
drag(p0, QPoint(p0.x(), p0.y() - 2 * grid.sub_h))
wait(lambda: not grid.busy and len(logs) > n_logs, 10, "tune write")
settle(0.3)
o = S.EV_OFF + S.EV_SIZE * n5.ev + S.EV_FIELDS["level"][0]
assert changed(before, blk()) == [o], (changed(before, blk()), o)
assert blk()[o] == S.tune_byte(-3) == 0xE2 and n5.level == 0xE2
assert logs[-1].startswith("Tune ·") and "\u22125 → \u22123" in logs[-1], logs[-1]
in_sync("tune drag")
print(f"ok  drag up 2 rows: only byte +0x{o:X} changed (−5 → −3 = 0xE2); history: {logs[-1]!r}")

# ---- 5. up + far sideways while stopped: NOTE_MOVE reorders, the tune is POKEd first
grid.update()
settle(0.1)
n8 = next(n for n in pad8() if round(S.tune_of(n.level)) == -8)
t_old = n8.tick
p0 = centre(n8)
dx = int(200 * grid.ppt)                   # ~200 ticks later: passes kick, snare, hats
n_logs = len(logs)
drag(p0, QPoint(p0.x() + dx, p0.y() - grid.sub_h), steps=10)
wait(lambda: live._sw is None and not grid.busy and len(logs) > n_logs, 15, "reorder + tune")
settle(0.4)
mem = [e for e in S.parse_events(blk()[S.EV_OFF:])[0] if e["track"] == 3 and e["tick"] > t_old + 100]
assert any(e["level"] == S.tune_byte(-7) for e in mem), [(e["tick"], hex(e["level"])) for e in mem]
in_sync("reorder + tune")
assert "tune \u22128 → \u22127" in logs[-1], logs[-1]
print(f"ok  up 1 row + far sideways (MPC stopped): reordered by the MPC, tune −8 → −7 written; history: {logs[-1]!r}")

# ---- 6. out of the pad's rows into pad A11's row: a pad move, tune kept
grid.update()
settle(0.1)
n2 = next(n for n in pad8() if round(S.tune_of(n.level)) == -2)
lv, ev_tick = n2.level, n2.tick
p0 = centre(n2)
target_y = int(grid.y_of(10) + grid.row_h / 2)
n_logs = len(logs)
drag(p0, QPoint(p0.x(), target_y))
wait(lambda: live._sw is None and not grid.busy and len(logs) > n_logs, 15, "pad move")
settle(0.3)
mem = [e for e in S.parse_events(blk()[S.EV_OFF:])[0] if e["tick"] == ev_tick and e["track"] == 3]
assert any(e["note"] == L.note_map[10] and e["level"] == lv for e in mem), mem
in_sync("pad move out of the tune rows")
print(f"ok  dragged out of A09's rows onto A11: a pad move, tune byte 0x{lv:02X} kept")

# ---- 7. double-click in the +1 row: a new note with tune +1
grid.update()
settle(0.1)
page._focus(3)
y1 = grid.y_of_tune(8, 1) + grid.sub_h // 2
free_t = next(t for t in range(0, live.length, 24) if all(e["tick"] != t for e in live.seq["notes"]))
x = int(grid.x_of(free_t) + 2)
n0 = len(live.seq["notes"])
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(x, int(y1)))
wait(lambda: len(live.seq["notes"]) == n0 + 1 and live._sw is None, 15, "add in tune row")
settle(0.3)
new = [e for e in S.parse_events(blk()[S.EV_OFF:])[0] if e["tick"] == free_t and e["track"] == 3]
assert new and new[0]["level"] == 0x0A and new[0]["note"] == L.note_map[8], new
in_sync("add in a tune row")
assert "tune +1" in logs[-1], logs[-1]
print(f"ok  double-click in the +1 row: new note on track 03 pad A09 with tune byte 0x0A; history: {logs[-1]!r}")

# ---- zoom: ⇕ (row height) keeps the pad in the middle in place, tune rows scale along; ⇔ keeps the middle tick
grid.update()
settle(0.1)
QTest.mouseMove(grid, QPoint(HEADER_W - ARROW_W // 2 - 4, int(grid.y_of(8) + grid.row_h / 2)))
assert grid.hover_arrow == 8, grid.hover_arrow
QTest.mouseMove(grid, QPoint(HEADER_W + 200, int(grid.y_of(8) + grid.row_h / 2)))
assert grid.hover_arrow is None
mid = grid.grid_rect().center().y()
pad_mid = grid.pad_of(mid)
sub0, h0 = grid.sub_h, grid.row_h
for _ in range(3):
    grid.zoom_y(1.15)
assert grid.row_h > h0 and grid.sub_h > sub0 and grid.pad_of(mid) == pad_mid, (grid.row_h, grid.sub_h)
for n in pad8():                           # notes still in their tune rows at the new size
    assert grid.tune_at(grid.note_rect(n).center().y()) == (8, round(S.tune_of(n.level)))
for _ in range(30):
    grid.zoom_y(1 / 1.15)
assert grid.row_h == 14 and grid.sub_h == 11
for _ in range(30):
    grid.zoom_y(1.15)
assert grid.row_h == 44
grid.row_h = h0
grid._lay = None
grid.scroll_y = 0
grid._clamp()
# ⇔ keeps the middle tick. NOT from the ppt = 1.6 set at the top: whether the sequence is wider than the grid at
# 1.6 px/tick depends on the window width (the page's minimum width follows the font: Windows' is wider), and when
# it isn't, the view may not scroll past the end (_clamp: at most 40 px after the last bar), so the middle can't stay
# (failed on Windows only, 2026-12-23; on Linux with a page 1900 px wide). From the app's own fit (any width), and
# from zoomed in + scrolled into the middle (sequence 3 grid widths long).
for zoomed in (False, True):
    grid.fit()
    if zoomed:
        grid.zoom_x(3 * grid.grid_rect().width() / grid.pat.length / grid.ppt)
        grid.scroll_x = grid.pat.length / 3
        grid._clamp()
    t_mid = grid.tick_of(grid.grid_rect().center().x())
    grid.zoom_x(1.3)
    assert abs(grid.tick_of(grid.grid_rect().center().x()) - t_mid) < 1 and not grid.auto_fit, \
        (zoomed, grid.ppt, grid.scroll_x, grid.grid_rect().width(), t_mid)
grid.fit()
print("ok  zoom: ⇕ rows 14..44 px (tune rows scale along, the middle pad stays put), ⇔ keeps the middle tick; "
      "▸ hover highlight")

# ---- fold back
grid.update()
settle(0.1)
QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(HEADER_W - ARROW_W // 2 - 4, int(grid.y_of(8) + grid.row_h / 2)))
assert not grid.unfolded and grid.content_h() == 48 * grid.row_h
assert [grid.y_of(p) for p in range(48)] == [grid.y_of(0) + p * grid.row_h for p in range(48)]
grid.grab()
print("ok  ▾ folds back: even rows again")

L.stop()
print("ALL OK")
