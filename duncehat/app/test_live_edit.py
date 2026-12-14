"""
test_live_edit.py - SEQ + TRACK live note edits against the VIRTUAL MPC (no hardware, no window).

    python test_live_edit.py

What it does: opens the SEQ + TRACK page offscreen on the virtual MPC, waits for the sequence read, switches LIVE EDIT
on and drags in the velocity lane with a simulated mouse. Then it checks the virtual MPC's memory:
    1. one note       -> only that event's velocity byte changed, every other byte of the sequence untouched
    2. LIVE EDIT off  -> the drag is refused, nothing written
    3. a note changed behind the app's back (like a step edit on the MPC) -> the write stops, nothing written,
       the app reads the sequence again and the screen shows what the MPC really has
    4. one lane drag over several notes        5. lane scope: a picked pad row = only that row's notes
    6-8. length: drag a note's right edge (snaps; Shift = free; refused with LIVE EDIT off)
    9-12. move: click = no write; one pad row down = only the note byte; small nudge = only the tick bytes;
          dragged far = stops at the next event, memory stays sorted
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt, QPoint, QPointF, QEvent
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import link as LK
import seqread as S

app = QApplication(sys.argv)

# keep a handle on the virtual MPC the link creates in its worker thread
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


L = LK.Link(demo=True)
page = SeqTrackPage(L)
page.resize(1400, 800)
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
idxs = [n["idx"] for n in live.seq["notes"]]
gap = next(i for i in range(len(idxs)) if idxs[i] != i)
print(f"read: {len(idxs)} notes; event {gap} is the SysEx (skipped), the notes after it count it along")
assert idxs == [i for i in range(len(idxs) + 1) if i != gap]


def blk():
    return bytes(mpc.seq_blk)


def lane_point(note, vel):
    v = grid.vel_rect()
    x = grid.x_of(note.tick) + 1
    y = v.bottom() - 3 - vel / 127 * (v.height() - 10)
    return QPoint(int(round(x)), int(round(y)))


def drag_vel(note, vel):
    p = lane_point(note, vel)
    QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, p)
    QTest.mouseMove(grid, p)
    QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, p)


def ev_bytes(b, idx):
    o = S.EV_OFF + S.EV_SIZE * idx
    return b[o:o + S.EV_SIZE]


# pick the long note on track 4: alone at its tick (no other note within the lane's tolerance)
grid.ppt = 1.0
grid.scroll_x = 0
target = next(n for n in grid.pat.notes.values() if n.track == 4)
grid.sel = {target.id}
grid.update()

# ---- 2. LIVE EDIT off: refused, nothing written
before = blk()
L.allow_writes = False
drag_vel(target, 40)
settle(0.5)
assert blk() == before, "wrote with LIVE EDIT off"
assert any("LIVE EDIT" in m for m in msgs), msgs[-3:]
assert target.vel == 100
print("ok  LIVE EDIT off: drag refused, MPC untouched")

# ---- 1. one note: only its velocity byte changes
page._set_live(True)
drag_vel(target, 64)
want = target.vel
assert want != 100 and abs(want - 64) <= 2, want
wait(lambda: not grid.busy and any(l.startswith("Velocity") for l in logs), 10, "velocity write")
after = blk()
diff = [i for i in range(len(after)) if after[i] != before[i]]
o = S.EV_OFF + S.EV_SIZE * target.ev + S.EV_FIELDS["vel"][0]
assert diff == [o], (diff, o)
assert after[o] == want
assert live.note_event(target.ev)["vel"] == want
print(f"ok  one note: only byte +0x{o:X} (event {target.ev} velocity) changed, 100 -> {want}; history: {logs[-1]!r}")

# ---- 3. the note changed on the MPC behind the app's back: stop, write nothing, read again
k = S.EV_OFF + S.EV_SIZE * target.ev + S.EV_FIELDS["len"][0]
mpc.seq_blk[k] = (mpc.seq_blk[k] + 5) & 0xFF                 # "step edit on the MPC": length changed in place
before = blk()
n_logs = len(logs)
drag_vel(target, 20)
wait(lambda: not grid.busy and not live.reader.busy and live.seq is not None and
     any("changed on the MPC" in m for m in msgs), 15, "abort + re-read")
settle(0.5)
assert blk() == before, "wrote although the event didn't match"
assert len(logs) == n_logs, logs[n_logs:]
t2 = next(n for n in grid.pat.notes.values() if n.track == 4)
assert t2.vel == want and t2.length == (300 + 5), (t2.vel, t2.length)
print("ok  note changed on the MPC: nothing written, sequence read again, grid shows the MPC's values")

# ---- 4. several notes in one drag: nothing selected, the lane takes every visible note under the mouse
kick = next(n for n in grid.pat.notes.values() if n.track == 1 and n.tick == 0)
grid.sel = set()
before = blk()
drag_vel(kick, 90)                    # at tick 0: kick, hat and the 12-LEVELS note share the tick -> all three
wait(lambda: not grid.busy, 10, "multi write")
settle(0.3)
after = blk()
changed_events = sorted({(i - S.EV_OFF) // S.EV_SIZE for i in range(len(after)) if after[i] != before[i]})
at0 = sorted(n.ev for n in grid.pat.notes.values() if n.tick == 0)
assert changed_events == at0, (changed_events, at0)
assert all(after[S.EV_OFF + S.EV_SIZE * e + 7] == kick.vel for e in at0)
print(f"ok  one drag over tick 0: events {at0} written (only their velocity bytes); history: {logs[-1]!r}")

# ---- 5. velocity lane scope: a pad row picked -> only that row's notes, even where other notes share the tick
grid.sel = set()
grid.set_active_pad(kick.pad)
assert "pad" in grid.scope_text()
before = blk()
drag_vel(kick, 50)
wait(lambda: not grid.busy, 10, "scoped write")
settle(0.3)
after = blk()
changed_events = sorted({(i - S.EV_OFF) // S.EV_SIZE for i in range(len(after)) if after[i] != before[i]})
assert changed_events == [kick.ev], (changed_events, kick.ev)
print(f"ok  lane scope (pad {kick.pad}): only event {kick.ev} written, the other notes at tick 0 untouched")
grid.set_active_pad(None)


def press_edge(note, dx, mods=Qt.NoModifier):
    r = grid.note_rect(note)
    p0 = QPoint(int(r.right() - 2), int(r.center().y()))
    p1 = QPoint(p0.x() + dx, p0.y())
    QTest.mousePress(grid, Qt.LeftButton, mods, p0)
    QTest.mouseMove(grid, p1)
    ev = QMouseEvent(QEvent.MouseMove, QPointF(p1), QPointF(grid.mapToGlobal(p1)), Qt.NoButton, Qt.LeftButton, mods)
    QApplication.sendEvent(grid, ev)                 # QTest.mouseMove carries no modifiers: send one that does
    QTest.mouseRelease(grid, Qt.LeftButton, mods, p1)


def len_bytes_changed(before, after, note):
    o = S.EV_OFF + S.EV_SIZE * note.ev + S.EV_FIELDS["len"][0]
    diff = [i for i in range(len(after)) if after[i] != before[i]]
    return diff, o, int.from_bytes(after[o:o + 2], "little")


# ---- 6. length: drag the right edge (snaps to 1/16 = 24 ticks)
t4 = next(n for n in grid.pat.notes.values() if n.track == 4)
grid.sel = set()
grid.ppt, grid.scroll_x = 1.0, 0                     # the re-read in test 3 refitted the zoom: 1 px = 1 tick again
grid.update()
settle(0.1)
old = t4.length
before = blk()
press_edge(t4, 100)                                   # ppt 1.0: +100 ticks -> snapped to +96
wait(lambda: not grid.busy and logs and logs[-1].startswith("Length"), 10, "length write")
diff, o, val = len_bytes_changed(before, blk(), t4)
assert val == old + 96 == t4.length, (val, old, t4.length)
assert set(diff) <= {o, o + 1} and diff, (diff, o)
print(f"ok  length: right edge +100 px -> {old} -> {val} (snapped +96), only the 2 length bytes changed; {logs[-1]!r}")

# ---- 7. Shift = free (no snap)
old = t4.length
before = blk()
press_edge(t4, -10, Qt.ShiftModifier)
wait(lambda: not grid.busy and t4.length == old - 10 and live.note_event(t4.ev)["len"] == old - 10, 10, "free length")
diff, o, val = len_bytes_changed(before, blk(), t4)
assert val == old - 10 and set(diff) <= {o, o + 1}, (val, diff)
print(f"ok  length with Shift: {old} -> {val} (free, -10)")

# ---- 7b. Shift pressed DURING the drag (mouse not moving): label says free, length follows without snapping
grid.sel = {t4.id}                                    # selected + Shift on the edge must NOT deselect it
r = grid.note_rect(t4)
p0 = QPoint(int(r.right() - 2), int(r.center().y()))
QTest.mousePress(grid, Qt.LeftButton, Qt.ShiftModifier, p0)
assert t4.id in grid.sel and grid.drag and grid.drag["free"], (grid.sel, grid.drag)
assert grid._len_mode() == "free"
QTest.mouseRelease(grid, Qt.LeftButton, Qt.ShiftModifier, p0)
old = t4.length
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, p0)
assert grid._len_mode().startswith("snap 1/16")
QTest.mouseMove(grid, QPoint(p0.x() + 13, p0.y()))
assert t4.length == old + 24, (t4.length, old)          # snapped: +13 px -> +24
QTest.keyPress(grid, Qt.Key_Shift)                      # now hold Shift without moving
img = grid.grab(); img.save("/tmp/len_free.png")
assert grid._len_mode() == "free" and t4.length == old + 13, (grid._len_mode(), t4.length, old)
QTest.keyRelease(grid, Qt.Key_Shift)
assert t4.length == old + 24
QTest.keyPress(grid, Qt.Key_Shift)
QTest.mouseRelease(grid, Qt.LeftButton, Qt.ShiftModifier, QPoint(p0.x() + 13, p0.y()))
wait(lambda: not grid.busy and live.note_event(t4.ev)["len"] == old + 13, 10, "shift mid-drag write")
print(f"ok  Shift during the drag: snap +24 -> Shift free +13 -> written {old} -> {old + 13}; selection kept")

# ---- 9. move: a plain click on a note's middle writes nothing
def mid(note):
    r = grid.note_rect(note)
    return QPoint(int(r.left() + min(6, r.width() / 3)), int(r.center().y()))


def drag_note(note, dx, dy, mods=Qt.NoModifier):
    p0 = mid(note)
    p1 = QPoint(p0.x() + dx, p0.y() + dy)
    QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, p0)   # press plain (Shift+press = add to selection),
                                                                 # then hold `mods` (Shift = free) while dragging
    if dx:
        QTest.mouseMove(grid, QPoint(p0.x() + (5 if dx > 0 else -5), p0.y()))     # start: sideways
    else:
        QTest.mouseMove(grid, QPoint(p0.x(), p0.y() + (5 if dy > 0 else -5)))     # start: straight up/down
    ev = QMouseEvent(QEvent.MouseMove, QPointF(p1), QPointF(grid.mapToGlobal(p1)), Qt.NoButton, Qt.LeftButton, mods)
    QApplication.sendEvent(grid, ev)
    QTest.mouseRelease(grid, Qt.LeftButton, mods, p1)


def changed_offsets(before, after, note):
    base = S.EV_OFF + S.EV_SIZE * note.ev
    return sorted(i - base for i in range(len(after)) if after[i] != before[i])


grid.sel = set()
hat = sorted((n for n in grid.pat.notes.values() if n.track == 2), key=lambda n: n.tick)[3]   # a hat in bar 1
before = blk()
QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, mid(hat))
settle(0.3)
assert blk() == before
print("ok  click on a note (no drag): selects, writes nothing")

# ---- 10. move to another pad (one row down): only the note-number byte changes
old_pad, old_tick = hat.pad, hat.tick
before = blk()
drag_note(hat, 0, grid.row_h)
wait(lambda: not grid.busy and logs[-1].startswith("Move"), 10, "pad move")
diff = changed_offsets(before, blk(), hat)
assert hat.pad == old_pad + 1 and hat.tick == old_tick, (hat.pad, hat.tick)
assert diff == [S.EV_FIELDS["note"][0]], diff
assert blk()[S.EV_OFF + S.EV_SIZE * hat.ev + 6] == L.note_map[hat.pad]
print(f"ok  move to the next pad row: only the note byte changed (note {L.note_map[hat.pad]}); {logs[-1]!r}")

# ---- 11. small nudge in time, free (Shift): only the tick bytes change
lo, hi = live.move_bounds({hat.ev})[hat.ev]
assert lo < hat.tick < hi, (lo, hat.tick, hi)
want = min(hi, hat.tick + 2)
before = blk()
old = hat.tick
drag_note(hat, want - old, 0, Qt.ShiftModifier)
wait(lambda: not grid.busy and live.note_event(hat.ev)["tick"] == want, 10, "time nudge")
diff = changed_offsets(before, blk(), hat)
assert set(diff) <= {0, 1, 2, 3} and diff, diff
print(f"ok  nudge in time with Shift: tick {old} -> {want} (bounds {lo}..{hi}), only the tick bytes changed")

# ---- 12. dragged far: stops at the next event (order in memory kept), label says so
before = blk()
hi = live.move_bounds({hat.ev})[hat.ev][1]
p0 = mid(hat)
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, p0)
QTest.mouseMove(grid, QPoint(p0.x() + 5, p0.y()))
far = QPoint(p0.x() + 300, p0.y())
QApplication.sendEvent(grid, QMouseEvent(QEvent.MouseMove, QPointF(far), QPointF(grid.mapToGlobal(far)), Qt.NoButton,
                                         Qt.LeftButton, Qt.ShiftModifier))
assert grid.drag["blocked"] and "can't pass" in grid._move_text() and hat.tick == hi, (hat.tick, hi)
grid.grab().save("/tmp/move_blocked.png")
QTest.mouseRelease(grid, Qt.LeftButton, Qt.ShiftModifier, far)
wait(lambda: not grid.busy and live.note_event(hat.ev)["tick"] == hi, 10, "blocked move")
ticks = S.event_ticks(blk()[S.EV_OFF:])
assert ticks == sorted(ticks), "events out of order!"
print(f"ok  dragged far: stopped at the next event's tick {hi}, memory still sorted")

# ---- 8. LIVE EDIT off: the edge does nothing
page._set_live(False)
before = blk()
old = t4.length
press_edge(t4, 60)
settle(0.5)
assert blk() == before and t4.length == old
print("ok  length with LIVE EDIT off: nothing changes")

L.stop()
print("ALL OK")
