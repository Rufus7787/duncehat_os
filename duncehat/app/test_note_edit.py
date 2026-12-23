"""
test_note_edit.py - note editing in the live SEQ + TRACK grid, against the VIRTUAL MPC (no hardware, no window).

    python test_note_edit.py

Bugs Claude found while making a song on the real MPC through the app (2026-12-23), one check each:
    1. a paste leaves the pasted notes selected (FL Studio style) and Esc clears that selection, also when Esc comes
       while the paste is still being written (and nothing was selected when it started); in the piano roll the first Esc clears a selection, the next one goes
       back to the pads
    2. a press on an empty spot right next to a (narrow) note starts a box, it doesn't grab the note's length; the
       length grip is the right end INSIDE the note; Ctrl+drag = box, also when it starts on a note
    3. a box catches notes at tick 0: drag from a pad name into the grid (the only spot left of tick 0)
    4. paste snaps to the CURRENT grid (the marker was put with another grid); Ctrl+Shift+V = exactly at the marker
    5. Del while a write runs: refused with a clear message, the selection stays, the 'done' message repeats it;
       Del again afterwards removes them
    6. the 'live · N notes' counter is right after every add / remove / paste (and counts along during a job)
    7. adding notes keeps the view where it is (zoom, scroll, the grid's place on screen); so does a re-read of the
       same sequence (the app reads again after e.g. a timeout: that used to Fit the view)
    8. Ctrl+A doesn't move the view either, also when the info line (selection summary / note info) is longer than
       the page is wide (that line used to widen the page: the grid moved and refitted)
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt, QPoint, QPointF, QStandardPaths
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

QStandardPaths.setTestModeEnabled(True)
import link as LK
from grid import HEADER_W

app = QApplication(sys.argv)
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
wait(lambda: L.connected, what="link up")
wait(lambda: live.seq is not None, 15, "sequence read")
wait(lambda: live.tc_word is not None, 15, "Timing Correct read")   # (else the first read resets the grid mid-test)
settle(0.3)
grid.fit()
grid.update()
settle(0.1)
msgs, logs = [], []
page.message.connect(msgs.append)
page.logged.connect(logs.append)
L.allow_writes = True


def center(n):
    c = grid.note_rect(n).center()
    return QPoint(int(c.x()), int(c.y()))


def drag(p0, p1, mods=Qt.NoModifier, check=None):
    """Press at p0, move to p1 in two steps, release (what a mouse drag sends). check(drag dict) runs mid-drag."""
    QTest.mousePress(grid, Qt.LeftButton, mods, p0)
    QTest.mouseMove(grid, QPoint(p0.x() + (p1.x() - p0.x()) // 2, p0.y() + (p1.y() - p0.y()) // 2))
    QTest.mouseMove(grid, p1)
    if check:
        check(grid.drag)
    QTest.mouseRelease(grid, Qt.LeftButton, mods, p1)
    settle(0.05)


def done(start):
    """The structure job that started is over (its history line is in), nothing busy."""
    wait(lambda: not grid.busy and logs and logs[-1].startswith(start), 15, start)
    settle(0.05)


def mine(t):
    return [n for n in grid.visible_notes() if n.track == t and n.ev is not None]


def count_ok():
    return page.state.text().startswith(f"live · {len(live.seq['notes'])} notes")


def view():
    return round(grid.scroll_x, 3), round(grid.ppt, 5), grid.scroll_y, grid.mapTo(page, QPoint(0, 0)).x(), grid.width()


tracks = sorted({n.track for n in grid.pat.notes.values()})
T = max(tracks, key=lambda t: len(mine(t)))
page._focus(T)
settle(0.05)

# ---- 4 + 1. paste: snaps to the grid of now, the pasted notes stay selected, Esc clears them
src = sorted(mine(T), key=lambda n: (n.tick, n.pad))[:2]
grid.sel = {n.id for n in src}
grid.setFocus()
QTest.keyClick(grid, Qt.Key_C, Qt.ControlModifier)
assert len(grid.live_clip) == 2
grid.snap = 8                                        # 1/32T: the marker goes on a 1/32T line ...
row = src[0].pad
spot = QPoint(int(round(grid.x_of(441.5))), int(grid.y_of(row) + grid.row_h / 2))   # 441: 1/32T -> 440, 1/16 -> 432
assert grid.note_at(QPointF(spot)) is None, "test needs an empty spot there"
QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, spot)
assert grid.cursor_tick == 440, grid.cursor_tick
grid.snap = 24                                       # ... then the grid goes 1/16 before Ctrl+V
QTest.keyClick(grid, Qt.Key_V, Qt.ControlModifier)
done("Paste 2")
pasted = sorted((n for n in grid.pat.notes.values() if n.id in grid.sel), key=lambda n: (n.tick, n.pad))
assert len(pasted) == 2 and pasted[0].tick == 432, [(n.tick, n.pad) for n in pasted]
assert pasted[1].tick - pasted[0].tick == src[1].tick - src[0].tick
assert count_ok(), (page.state.text(), len(live.seq["notes"]))
print(f"ok  4. paste snaps to the grid of NOW: marker put at {grid.fmt(440)} with 1/32T, pasted with 1/16 at "
      f"{grid.fmt(432)}, spacing kept")
QTest.keyClick(grid, Qt.Key_Escape)
assert not grid.sel, grid.sel
assert page.info.text().startswith("Click a note"), page.info.text()
# Ctrl+Shift+V = no snapping (exactly at the marker), and Esc while that paste is still being written
# (from an empty spot: nothing selected when the paste starts, the usual case)
t_raw = next(t for t in range(500, live.length - 200) if t % 24 and grid.note_at(QPointF(grid.x_of(t + 0.8), spot.y()))
             is None and grid.other_note_at(QPointF(grid.x_of(t + 0.8), spot.y())) is None)
spot2 = QPoint(int(grid.x_of(t_raw + 0.8)), spot.y())
QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, spot2)
assert grid.cursor_raw == t_raw and not grid.sel, (grid.cursor_raw, t_raw, grid.sel)
QTest.keyClick(grid, Qt.Key_V, Qt.ControlModifier | Qt.ShiftModifier)
assert grid.busy
QTest.keyClick(grid, Qt.Key_Escape)
done("Paste 2")
assert not grid.sel, f"the paste selected its notes again after Esc: {len(grid.sel)}"
free = sorted((n for n in grid.pat.notes.values() if n.tick == t_raw), key=lambda n: n.pad)
assert [n.pad for n in free] == [src[0].pad], [(n.tick, n.pad) for n in free]
free += [n for n in grid.pat.notes.values() if n.tick == free[0].tick + src[1].tick - src[0].tick
         and n.pad == src[1].pad and n.track == src[1].track]
assert len(free) == 2 and count_ok(), (free, page.state.text())
print(f"ok  4b. Ctrl+Shift+V = free: pasted at {grid.fmt(free[0].tick)} (the marker's exact spot)")
print("ok  1. the pasted notes come in selected (move them right away); Esc clears that selection, also an Esc "
      "while the paste was still being written (it used to come back when the write was done)")
# the piano roll: the first Esc clears the selection, the next one goes back to the pads
page._focus(3)
page._open_roll(8)
assert grid.roll == 8
rn = next(n for n in grid.visible_notes() if n.ev is not None)
grid.sel = {rn.id}
QTest.keyClick(grid, Qt.Key_Escape)
assert grid.roll == 8 and not grid.sel, (grid.roll, grid.sel)
QTest.keyClick(grid, Qt.Key_Escape)
assert grid.roll is None
print("ok  1b. piano roll: Esc = selection cleared (still in the roll), Esc again = back to the pads")
page._focus(T)
settle(0.3)

# ---- 5 + 6. Del while a write runs: refused, selection kept, said again when the job is done; the counter
want = {(n.tick, n.pad, n.track) for n in free + pasted}       # (find them again: every job builds the notes anew)
undo = [n for n in grid.pat.notes.values() if (n.tick, n.pad, n.track) in want]
assert len(undo) == 4, len(undo)
grid.sel = {n.id for n in undo}
QTest.keyClick(grid, Qt.Key_Delete)                  # the 4 pasted notes go again (a job of 4 removes) ...
assert grid.busy
others = [n for n in mine(T) if n.id not in {m.id for m in undo}][:3]
grid.sel = {n.id for n in others}                    # ... meanwhile: other notes picked, Del
msgs.clear()
QTest.keyClick(grid, Qt.Key_Delete)
assert any("press Del again in a moment (the 3 notes stay selected)" in m for m in msgs), msgs
done("Remove 4")
keys = {(o.tick, o.pad, o.track) for o in others}
assert grid.sel == {n.id for n in grid.pat.notes.values() if (n.tick, n.pad, n.track) in keys} and len(grid.sel) == 3
assert "press Del again now" in msgs[-1], msgs[-3:]
assert count_ok(), page.state.text()
print(f"ok  5. Del while writing: '{[m for m in msgs if 'press Del again' in m][0]}'; the 3 notes stay selected, "
      f"nothing removed; then '{msgs[-1]}'")
n0 = len(live.seq["notes"])
QTest.keyClick(grid, Qt.Key_Delete)
seen = []
wait(lambda: seen.append(page.state.text()) or (not grid.busy and logs[-1].startswith("Remove 3")), 15, "remove 3")
assert len(live.seq["notes"]) == n0 - 3 and count_ok(), page.state.text()
counts = sorted({int(s.split(" · ")[1].split()[0]) for s in seen if s.startswith("live · ")}, reverse=True)
assert counts[-1] == n0 - 3 and len(counts) >= 3, counts   # it counted down along the way, not only at the end
print(f"ok  6. 'live · N notes' right after every paste / remove, counting along: "
      f"{' -> '.join(map(str, [n0] + [c for c in counts if c != n0]))} notes")

# ---- 2. hit zones = what is drawn: next to a note = empty spot (box); length grip only inside the note's right end
grid.fit()
grid.scroll_y = 0
grid._clamp()
settle(0.05)
cands = [n for n in mine(T) if grid.grid_rect().contains(grid.note_rect(n).center())]


def free_right(n, dx):
    """Is the spot dx px right of note n (its row's middle) empty, also of other tracks' notes?"""
    r = grid.note_rect(n)
    p = QPointF(r.right() + dx, r.center().y())
    return grid.note_at(p) is None and grid.other_note_at(p) is None and p.x() < grid.grid_rect().right() - 60


def zoom_to(n, px):
    """Zoom so note n is px wide, scrolled to it."""
    grid.ppt = px / n.length
    grid.auto_fit = False
    grid.scroll_x = max(0.0, n.tick - 200 / grid.ppt)
    grid._clamp()
    settle(0.05)
    return grid.note_rect(n)


a = next(n for n in sorted(cands, key=lambda n: n.length) if zoom_to(n, 12) and free_right(n, 3) and free_right(n, 40))
r = zoom_to(a, 12)                                   # a narrow note: 12 px (zoomed out, short hats)
assert 9 <= r.width() < 16, r.width()
len0, t0 = a.length, a.tick
modes = []
grid.sel = set()
drag(QPoint(int(r.right() + 3), int(r.center().y())), QPoint(int(r.right() + 40), int(r.bottom() + 30)),
     check=lambda d: modes.append(d and d.get("mode")))
assert modes == ["box"] and a.length == len0 and a.tick == t0, (modes, a.length, len0)
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(r.right() - 1), int(r.center().y())))
assert grid.drag and grid.drag["mode"] == "len", grid.drag
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(r.right() - 1), int(r.center().y())))
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(r.left() + 3), int(r.center().y())))
assert grid.drag and grid.drag["mode"] == "move", grid.drag
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(r.left() + 3), int(r.center().y())))
r6 = zoom_to(a, 6)                                   # narrower than 9 px: all of it = move (zoom in for the length)
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(r6.right() - 1), int(r6.center().y())))
assert grid.drag and grid.drag["mode"] == "move", grid.drag
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(r6.right() - 1), int(r6.center().y())))
modes.clear()
r = zoom_to(a, 12)
drag(center(a), QPoint(int(r.right() + 40), int(r.bottom() + 30)), Qt.ControlModifier,
     check=lambda d: modes.append(d and d.get("mode")))
assert modes == ["box"] and a.tick == t0 and a.id in grid.sel, (modes, a.tick, t0)
print(f"ok  2. note {r.width():.0f} px wide: a press 3 px right of it starts a box (it used to grab the length); the "
      "length grip is its right end inside; under 9 px all = move; Ctrl+drag on a note = box")

# ---- 3. a box catches notes at tick 0: start it on a pad name, drag into the grid
page._focus(None)                                    # overview: every track's tick 0 notes can be picked
grid.fit()
grid.scroll_y = 0
grid._clamp()
settle(0.05)
z = [n for n in grid.visible_notes() if n.tick == 0 and n.ev is not None]
assert len(z) >= 2, "demo: notes at tick 0"
top = min(grid.note_rect(n).top() for n in z)
bot = max(grid.note_rect(n).bottom() for n in z)
grid.sel = set()
modes.clear()
drag(QPoint(60, int(top + 2)), QPoint(int(grid.x_of(4)), int(bot - 2)), check=lambda d: modes.append(d["mode"]))
assert modes == ["box"] and grid.sel == {n.id for n in z}, (modes, sorted(grid.sel), [n.id for n in z])
assert page.info.text().startswith(f"{len(z)} notes selected"), page.info.text()
print(f"ok  3. box from the pad names into the grid: the {len(z)} notes at tick 0 selected")

# ---- 7 + 8. the view stays put: adding notes (double-click), a re-read of the same sequence, Ctrl+A
page._focus(T)
for zoomed in (False, True):
    grid.fit()
    if zoomed:
        grid.zoom_x(3)
        grid.scroll_x = 150
        grid._clamp()
        grid._sync_bars()
    settle(0.1)
    v0 = view()
    for k in range(3):
        row = sorted({n.pad for n in mine(T)})[k % 2]
        t_free = next(t for t in range(int(grid.tick_of(HEADER_W + 40)), int(grid.tick_of(grid.width() - 40)), 24)
                      if not any(n.pad == row and n.tick <= t + 30 and n.tick + n.length >= t - 6
                                 for n in grid.pat.notes.values()))
        pt = QPoint(int(grid.x_of(t_free + 3)), int(grid.y_of(row) + grid.row_h / 2))
        assert grid.note_at(QPointF(pt)) is None
        n0 = len(live.seq["notes"])
        QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, pt)
        done("Add")
        assert view() == v0 and len(live.seq["notes"]) == n0 + 1 and count_ok(), (zoomed, k, v0, view())
    g0 = live.reader.gen
    live.read()                                      # the app reads the same sequence again (timeout, MPC change...)
    wait(lambda: live.reader.gen > g0 and not live.reader.busy, 20, "re-read")
    settle(0.1)
    assert view() == v0, ("re-read moved the view", zoomed, v0, view())
    QTest.keyClick(grid, Qt.Key_A, Qt.ControlModifier)
    settle(0.1)
    assert len(grid.sel) > 3 and view() == v0, (v0, view())
    w0 = page.width()                                # a real song's summary line can be much longer than the demo's:
    page.info.setText("  ·  ".join([page.info.text()] * 4))   # it used to widen the page (the grid moved + refit)
    settle(0.2)
    assert view() == v0 and page.width() == w0, ("long info line moved the view", v0, view(), w0, page.width())
    QTest.keyClick(grid, Qt.Key_Escape)
print("ok  7. 3 notes added by double-click, fitted and zoomed in (x3, scrolled): zoom, scroll and the grid's place "
      "stay put; a re-read of the same sequence keeps them too (it used to Fit)")
print("ok  8. Ctrl+A selects all, the view doesn't move (also with a summary line wider than the page)")

page.shutdown()
L.stop()
print("ALL OK")
