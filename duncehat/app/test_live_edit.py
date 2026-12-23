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
          dragged far WHILE PLAYING = stops at the next event, memory stays sorted
    13-21. MIDI Screen v13 (MPC stopped): dragged far = the MPC reorders (NOTE_MOVE), also with another pad;
          double-click empty = add (picked track), double-click note = remove (memory back byte for byte),
          Del on a selection, Ctrl+C / click / Ctrl+V = paste; refused: playing (app side and MPC side), changed
          behind the app's back, old MIDI Screen. After every step the app's copy = a fresh read of the memory.
    ...
    58-64. MIDI Screen v14 SEQ_OP from the sequences list's right-click menu: new / copy / copy over (asks) /
          delete (asks) / delete the open one; greyed out with the reason (LIVE EDIT off, playing, old MIDI Screen);
          refused by the MPC = message + list read again.
    67-70. tracks without notes: the MPC's current track is listed anyway (new sequence), double-click with nothing
          highlighted = first note on the MPC's track, right-click > 'Show a track without notes' pins one,
          an add waits for the track's program table when it isn't read yet.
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
from theme import C
from grid import pad_label
from seqtrack import note_map_for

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
page.fold_btn.setChecked(False)     # these checks count on all 48 pad rows (Fold: test_note_select.py)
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


# The page starts focused on the MPC's current track (track 1 here): un-focus so the lane shows every track.
assert grid.focus_track == mpc.track == 1, grid.focus_track
page._focus(None)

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

# ---- 12. dragged far while the MPC PLAYS: stops at the next event (order in memory kept), label says so
L.playing = mpc.playing = True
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
L.playing = mpc.playing = False
settle(0.6)                                       # (the LED poll sees the stop too)
print(f"ok  dragged far while playing: stopped at the next event's tick {hi}, memory still sorted")


# ---- v13: add / remove / reorder (the virtual MPC answers NOTE_ADD / NOTE_DEL / NOTE_MOVE like MIDI Screen v13)
def in_sync(what):
    """The app's copy of the sequence = what a fresh read of the MPC's memory gives."""
    b = blk()
    notes, _ = S.parse_events(b[S.EV_OFF:])
    mine = sorted(({k: n[k] for k in ("tick", "track", "note", "vel", "len", "idx")} for n in live.seq["notes"]),
                  key=lambda n: n["idx"])
    fresh = [{k: n[k] for k in ("tick", "track", "note", "vel", "len", "idx")} for n in notes]
    assert mine == fresh, (what, [(a, c) for a, c in zip(mine, fresh) if a != c][:3], len(mine), len(fresh))
    assert live.seq["ticks"] == S.event_ticks(b[S.EV_OFF:]), what
    assert live.seq["head_raw"][:4] == b[:4], (what, "block size")
    ticks = S.event_ticks(b[S.EV_OFF:])
    assert ticks == sorted(ticks), (what, "events out of order!")
    app_notes = sorted((n.ev, n.tick, n.track, n.vel, n.length) for n in grid.pat.notes.values())
    assert app_notes == sorted((n["idx"], n["tick"], n["track"], n["vel"], n["len"]) for n in notes
                               if L.pad_for_note(n["note"]) is not None), (what, "grid")


def n_events():
    return S.parse_header(blk()[:S.HEAD_LEN])["events"]


def reads():
    return live.reader.gen


assert L.version >= 13, L.version          # v13 = notes, v14 = also sequences (virtual MPC says 14)
in_sync("start")
r0 = reads()

# ---- 13. dragged far while stopped: the MPC reorders (NOTE_MOVE)
hat = sorted((n for n in grid.pat.notes.values() if n.track == 2), key=lambda n: n.tick)[2]
old_tick, n0 = hat.tick, n_events()
lo, hi = live.move_bounds({hat.ev})[hat.ev]
drag_note(hat, int(200 * grid.ppt), 0, Qt.ShiftModifier)
wait(lambda: not grid.busy and logs[-1].startswith("Move"), 10, "reorder move")
moved = [n for n in grid.pat.notes.values() if n.id in grid.sel]
assert len(moved) == 1 and moved[0].tick == old_tick + 200 and moved[0].tick > hi, (moved, old_tick, hi)
assert n_events() == n0 and reads() == r0
in_sync("move far")
print(f"ok  dragged far, MPC stopped: tick {old_tick} -> {old_tick + 200} past the neighbour ({hi}); the MPC "
      f"reordered, app copy = memory, no re-read")

# ---- 14. far + another pad in one drag
hat = moved[0]
old_pad = hat.pad
drag_note(hat, -int(150 * grid.ppt), grid.row_h, Qt.ShiftModifier)
wait(lambda: not grid.busy and logs[-1].startswith("Move"), 10, "reorder + pad")
moved = [n for n in grid.pat.notes.values() if n.id in grid.sel][0]
assert moved.pad == old_pad + 1 and moved.tick == old_tick + 50, (moved.pad, moved.tick)
assert blk()[S.EV_OFF + S.EV_SIZE * moved.ev + 6] == L.note_map[moved.pad]
in_sync("move far + pad")
print(f"ok  far + one pad row down: note byte written, then NOTE_MOVE; {logs[-1]!r}")

# ---- 15. double-click an empty spot: add a note on the picked track
page._focus(2)
grid.snap = 24
pad = 20
grid.scroll_y = pad * grid.row_h - 60                 # bring row 20 into view (the pad panel takes space)
grid._clamp()
grid.update()
t_click = 2 * 96 + 10                                 # bar 1, beat 3 + a bit -> snaps back to beat 3
pt = QPoint(int(grid.x_of(t_click)), int(grid.y_of(pad) + grid.row_h / 2))
assert grid.note_at(QPointF(pt)) is None
before, n0 = blk(), n_events()
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, pt)
wait(lambda: not grid.busy and logs[-1].startswith("Add"), 10, "add")
assert n_events() == n0 + 1
new = [n for n in grid.pat.notes.values() if n.id in grid.sel]
assert len(new) == 1 and (new[0].tick, new[0].pad, new[0].track, new[0].length) == (192, pad, 2, 24), new
e = S.parse_events(ev_bytes(blk(), new[0].ev) + bytes(16))[0][0]
assert (e["tick"], e["track"], e["note"], e["len"]) == (192, 2, L.note_map[pad], 24), e
in_sync("add")
print(f"ok  double-click empty spot: note added (track 02, pad {pad + 1}, tick 192 = snapped, length 24, "
      f"velocity {e['vel']}); {logs[-1]!r}")

# ---- 16. double-click that note: removed, memory back byte for byte
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, mid(new[0]))
wait(lambda: not grid.busy and logs[-1].startswith("Remove"), 10, "remove")
assert blk() == before and n_events() == n0
in_sync("remove")
print("ok  double-click the note: removed, memory exactly as before the add")

# ---- 17. Del on a selection of 2 notes
page._focus(1)                                        # highlight track 01: only its notes can be picked
kicks = sorted((n for n in grid.pat.notes.values() if n.track == 1), key=lambda n: n.tick)[:2]
grid.sel = {n.id for n in kicks}
n0 = n_events()
grid.setFocus()
QTest.keyClick(grid, Qt.Key_Delete)
wait(lambda: not grid.busy and logs[-1].startswith("Remove 2"), 10, "delete key")
assert n_events() == n0 - 2
in_sync("delete 2")
print(f"ok  Del with 2 selected notes: both removed; {logs[-1]!r}")

# ---- 18. box select (drag on an empty spot), then copy / paste: Ctrl+C, click an empty spot in bar 2, Ctrl+V
grid.scroll_y = 0                                     # back to the top rows (test 15 scrolled down)
grid._clamp()
grid.update()
t2 = [n for n in grid.pat.notes.values() if n.track == 2]
row = max({n.pad for n in t2}, key=lambda p_: sum(n.pad == p_ for n in t2))      # the hat row
src = sorted((n for n in t2 if n.pad == row and n.tick < 192), key=lambda n: n.tick)[:3]
others = [n for n in grid.pat.notes.values() if n.pad == row and src[0].tick <= n.tick <= src[-1].tick]
assert sorted(n.id for n in others) == sorted(n.id for n in src), "test needs a row with only these 3 notes there"
b0 = QPoint(max(int(grid.x_of(src[0].tick) - 3), int(grid.grid_rect().left()) + 1), int(grid.y_of(row) - 2))
b1 = QPoint(int(grid.x_of(src[-1].tick) + 4), int(grid.y_of(row) + grid.row_h - 6))
page._focus(2)                                        # highlight track 02: the box picks its notes
assert grid.note_at(QPointF(b0)) is None
grid.sel = set()
before = blk()
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, b0)
QTest.mouseMove(grid, QPoint(b0.x() + 6, b0.y() + 2))
QTest.mouseMove(grid, b1)
QApplication.sendEvent(grid, QMouseEvent(QEvent.MouseMove, QPointF(b1), QPointF(grid.mapToGlobal(b1)), Qt.NoButton,
                                         Qt.LeftButton, Qt.NoModifier))
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, b1)
assert grid.sel == {n.id for n in src}, (len(grid.sel), [n.tick for n in grid.selected()])
assert blk() == before
print(f"ok  box select: dragged over {len(src)} hats -> exactly those selected, nothing written")
QTest.keyClick(grid, Qt.Key_C, Qt.ControlModifier)
empty = next(p_ for p_ in range(1, 12) if not any(n.pad == p_ for n in grid.pat.notes.values()))
spot = QPoint(int(grid.x_of(384 + 5)), int(grid.y_of(empty) + grid.row_h / 2))   # empty row, bar 2 (snaps to 384)
QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, spot)
assert grid.cursor_tick == 384, grid.cursor_tick
n0 = n_events()
QTest.keyClick(grid, Qt.Key_V, Qt.ControlModifier)
wait(lambda: not grid.busy and logs[-1].startswith(f"Paste {len(src)}"), 10, "paste")
assert n_events() == n0 + len(src)
pasted = sorted((n for n in grid.pat.notes.values() if n.id in grid.sel), key=lambda n: n.tick)
t0 = src[0].tick
assert [(n.tick, n.pad, n.vel, n.length, n.track) for n in pasted] == \
       [(384 + s_.tick - t0, s_.pad, s_.vel, s_.length, 2) for s_ in src], pasted
in_sync("paste")
grid.grab().save("/tmp/pasted.png")
print(f"ok  Ctrl+C, click bar 2, Ctrl+V: {len(src)} notes at 384 + their spacing, selected; {logs[-1]!r}")

# ---- 19. refused while playing: the app says so (nothing sent), and the MPC says so too (LED behind)
before = blk()
L.playing = mpc.playing = True
msgs.clear()
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, pt)
settle(0.3)
assert blk() == before and any("Stop the MPC first" in m for m in msgs), msgs[-3:]
L.playing = False                                     # app thinks it stopped; the MPC still plays
msgs.clear()
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, pt)
wait(lambda: not grid.busy and any("Not done" in m for m in msgs), 10, "MPC refuses")
assert blk() == before and any("playing" in m for m in msgs), msgs
mpc.playing = False
settle(0.7)
in_sync("refused while playing")
print("ok  while playing: refused by the app; and when the app missed it, refused by the MPC (status 5), "
      "nothing changed")

# ---- 20. a note changed on the MPC behind the app's back: remove is refused before anything is sent
grid.scroll_y = 0                                     # the hat rows again
grid._clamp()
victim = next(n for n in grid.pat.notes.values() if n.ev == pasted[1].ev)
o = S.EV_OFF + S.EV_SIZE * victim.ev + 7
mpc.seq_blk[o] ^= 0x01                                # like a step edit of its velocity on the MPC
before = blk()
r0 = reads()
msgs.clear()
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, mid(victim))
wait(lambda: reads() > r0 and live.seq and not live.reader.busy and not grid.busy, 20, "changed -> re-read")
assert blk() == before and any("changed on the MPC" in m for m in msgs), msgs
in_sync("changed behind the app")
print("ok  note changed on the MPC: nothing removed, the app read the sequence again")

# ---- 21. old MIDI Screen: refused with a hint
L.version = 12
msgs.clear()
before = blk()
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, pt)
settle(0.3)
assert blk() == before and any("v13" in m for m in msgs), msgs
wait(lambda: L.version == mpc.ms_version, 10, "ping again")      # the virtual MPC's own version (v18 now)
print("ok  MIDI Screen v12: refused ('needs MIDI Screen v13'), version asked again")

# ---- 8. LIVE EDIT off: the edge does nothing
page._set_live(False)
before = blk()
old = t4.length
press_edge(t4, 60)
settle(0.5)
assert blk() == before and t4.length == old
print("ok  length with LIVE EDIT off: nothing changes")

# ---- 24. track changed on the MPC: the app badges and focuses it; a track without notes only gets a message
listed = sorted(page.rows)
target = next(t for t in listed if t != L.mpc_track)
mpc.track = target                                    # like turning the DATA wheel on the MAIN screen's track field
wait(lambda: L.mpc_track == target and grid.focus_track == target, 5, "app follows the MPC's track")
assert page.rows[target].num_lbl.toolTip() and not any(page.rows[t].num_lbl.toolTip() for t in listed if t != target)
empty = next(t for t in range(1, 49) if t not in page.rows)
page.GHOST_KEEP = 60                                  # the MPC only passes it here (staying on one: test_tracklist.py)
mpc.track = empty
wait(lambda: L.mpc_track == empty and empty in page.rows and grid.focus_track == empty, 5,
     "MPC's empty track listed (ghost)")
assert page.rows[empty].num_lbl.toolTip() and page.rows[empty].cnt.text() == "0"
assert not any(page.rows[t].num_lbl.toolTip() for t in listed)
mpc.track = 0                                         # not a real track number: ignored
settle(1.2)
assert L.mpc_track == empty and empty in page.rows
mpc.track = target
wait(lambda: L.mpc_track == target and empty not in page.rows and grid.focus_track == target, 5, "ghost gone again")
assert sorted(page.rows) == listed, (sorted(page.rows), listed)
print(f"ok  MPC track change: list follows (track {target:02d} badged + focused); track {empty:02d} without notes "
      f"listed while the MPC is on it (0 notes, badged), gone when the MPC moves on; 0 ignored")

# ---- 25. click a track in the app -> the MPC selects it ([TRACK] + DATA wheel, checked step by step)
def click_row(num):
    i = next(i for i in range(page.tracks.count()) if page.tracks.item(i).data(Qt.UserRole) == num)
    if page.tracks.currentRow() == i:                 # already highlighted: a click still selects on the MPC
        page.tracks.itemClicked.emit(page.tracks.item(i))
    else:
        page.tracks.setCurrentRow(i)                  # same signal as a mouse click on another row


page.tracks.setCurrentRow(-1)
mpc.page, mpc.trk_field = "MAIN", 0
mpc.track = listed[0]
wait(lambda: L.mpc_track == listed[0] and not page.sel.busy, 5, "start track")
goal = listed[-1]
msgs.clear()
click_row(goal)
wait(lambda: not page.sel.busy and any("selected" in m for m in msgs), 8, "select on the MPC")
assert mpc.page == "TRACK" and mpc.track == goal and L.mpc_track == goal, (mpc.page, mpc.track, L.mpc_track)
assert page.rows[goal].num_lbl.toolTip() and grid.focus_track == goal
print(f"ok  click track {goal:02d}: MPC pressed [TRACK], wheel {listed[0]:02d} -> {goal:02d}, read back, badge moved")

# cursor on the Pgm field: the wheel must not be touched at all
mpc.trk_field = 1
msgs.clear()
click_row(listed[0])
wait(lambda: not page.sel.busy and any("not touched" in m for m in msgs), 8, "refused: cursor elsewhere")
assert mpc.track == goal and mpc.trk_pgm == 0, (mpc.track, mpc.trk_pgm)
mpc.trk_field = 0
print("ok  cursor not on the track number after [TRACK]: wheel not touched, program field unchanged")

# the LCD *looks* right but the wheel moves another field: one step, nothing on the track -> one step back, stop
mpc.trk_field = 1
real_text = mpc.text
mpc.text = lambda: (real_text()[0], 19)               # cursor drawn on the track (A1), but really elsewhere
msgs.clear()
click_row(listed[0])
wait(lambda: not page.sel.busy and any("stepped back" in m for m in msgs), 8, "probe guard")
settle(0.3)
assert mpc.track == goal and mpc.trk_pgm == 0, (mpc.track, mpc.trk_pgm)
mpc.text = real_text
mpc.trk_field = 0
print("ok  one test step didn't move the track: stepped back (program field +1 -1 = unchanged), stopped")

# recording: refused before anything is sent
L.rec = True
msgs.clear()
click_row(listed[1])
settle(0.5)
assert mpc.track == goal and any("recording" in m for m in msgs), msgs
L.rec = False
print("ok  while recording: refused, nothing sent")

# two quick clicks: ends on the second one
msgs.clear()
click_row(listed[1])
click_row(listed[2])
wait(lambda: not page.sel.busy and mpc.track == listed[2], 8, "re-aimed")
print(f"ok  two quick clicks ({listed[1]:02d}, {listed[2]:02d}): MPC ends on {listed[2]:02d}")

# big jump with the number blanked on the LCD: single clicks in batches, ends exactly there (OS: max 3 per message)
mpc.trk_blink = True
msgs.clear()
page.select_on_mpc(40)                                # a track with no notes is fine to select too
wait(lambda: not page.sel.busy, 15, "big jump")
assert mpc.track == 40 and L.mpc_track == 40, (mpc.track, msgs)
page.select_on_mpc(listed[2])
wait(lambda: not page.sel.busy, 15, "jump back")
assert mpc.track == listed[2], (mpc.track, msgs)
mpc.trk_blink = False
print(f"ok  jump {listed[2]:02d} -> 40 -> {listed[2]:02d} with the LCD showing 'Tr:D--': exact, single clicks")

# checkbox off: clicking only highlights
page.sel_cb.setChecked(False)
click_row(listed[0])
settle(0.8)
assert mpc.track == listed[2] and grid.focus_track == listed[0]
page.sel_cb.setChecked(True)
print("ok  'click = select on MPC' off: highlight only, MPC untouched")

# ---- 26. PADS panel says whose program it edits (always the MPC's current one)
wait(lambda: page.pads.live.prog is not None, 5, "pad panel read")
mpc.track = listed[0]
wait(lambda: L.mpc_track == listed[0], 5, "mpc track")
page._focus(listed[0])
ctx = page.pads.context
assert f"track {listed[0]:02d}" in ctx.text() and "danger" not in ctx.styleSheet() and C["danger"] not in ctx.styleSheet(), ctx.text()
trs = live.seq["tracks"]
saved = {t: trs[t]["program"] for t in listed}
trs[listed[1]]["program"] = "OTHER_PGM"
page._focus(listed[1])                                # highlighted, but not selected on the MPC
assert "OTHER_PGM" in ctx.text() and C["danger"] in ctx.styleSheet(), ctx.text()
trs[listed[0]]["program"] = "OFF"
page._focus(listed[0])
assert "OFF" in ctx.text() and C["danger"] in ctx.styleSheet(), ctx.text()
for t, v in saved.items():
    trs[t]["program"] = v
page._pads_context()
print(f"ok  PADS context: '{ctx.text()}'; warns for a highlighted track with another program and for OFF")

# ---- 27. move one pad's notes to another track (only the track byte, read-compare-write-verify per note)
page._set_live(True)
wait(lambda: not live.reader.busy and not grid.busy and live._ew is None, 10, "idle")
src_t = listed[0]
src_notes = [n for n in grid.pat.notes.values() if n.track == src_t and n.ev is not None]
pad = src_notes[0].pad
moving = [n for n in src_notes if n.pad == pad]
evs = sorted(n.ev for n in moving)
asked, answer = [], [False]
page._confirm = lambda text, title="": (asked.append(text), answer[0])[1]
before = blk()
msgs.clear()
page._move_to_track(moving, 40)                       # track 40 has no notes (its record is read first)
wait(lambda: asked or any("nothing" in m for m in msgs), 8, "asked")
settle(0.3)
assert blk() == before and asked and "track 40" in asked[0], (asked, msgs)
print(f"ok  move to empty track 40: record read, warning shown ({asked[0].splitlines()[-1][:70]}…), 'no' = unchanged")

answer[0] = True
msgs.clear()
page._move_to_track(moving, 40)
wait(lambda: any("now on track 40" in m for m in msgs), 15, "moved")
used40 = S.TRACK_OFF + S.TRACK_SIZE * 40 + S.USED_OFF
wait(lambda: blk()[used40] == 1 and live._bw is None, 10, "track 40 marked as recorded on")
after = blk()
diff = [i for i in range(len(after)) if after[i] != before[i]]
want = [S.EV_OFF + S.EV_SIZE * e + 4 for e in evs]
assert diff == sorted([used40] + want) and all(after[i] == 40 for i in want), (diff, want)
assert 40 in page.rows and all(n.track == 40 for n in grid.pat.notes.values() if n.ev in evs)
in_sync("moved to track 40")
print(f"ok  {len(evs)} notes of pad {pad_label(pad)} moved {src_t:02d} -> 40: only their track bytes changed + "
      "track 40's 'recorded on' byte (+0x23) 0 -> 1, track 40 now in the list")

asked.clear()
other = next(t for t in sorted(page.rows) if t != 40)
page._move_to_track([n for n in grid.pat.notes.values() if n.ev in evs], other)
wait(lambda: all(n.track == other for n in grid.pat.notes.values() if n.ev in evs), 15, "moved back")
assert asked and "OFF" in asked[0], asked              # from OFF track 40 back to a Demo_Kit track: asked
in_sync("moved back")
asked.clear()
one = next(n for n in grid.pat.notes.values() if n.track == listed[1] and n.ev is not None)
page._move_to_track([one], listed[2])
wait(lambda: one.ev is not None and live.note_event(one.ev)["track"] == listed[2], 15, "same-program move")
assert not asked, asked                               # same program + type: no question
in_sync("moved between Demo_Kit tracks")
print(f"ok  back from OFF track 40 to {other:02d}: asked (OFF); {listed[1]:02d} -> {listed[2]:02d} "
      "(both Demo_Kit): no question")

# ---- 28. right-click menu: pad name -> select its notes; then "Move N selected notes to track" -> move_requested
from PySide6.QtGui import QContextMenuEvent
shown = []
grid._popup = lambda menu, at: shown.append(menu)    # don't open a real (blocking) menu: keep it to look at


def actions(menu):
    out = []
    for act in menu.actions():
        out.append(act)
        if act.menu():
            out += actions(act.menu())
    return out


page._focus(listed[1])
grid.sel = set()
p2 = next(n.pad for n in grid.pat.notes.values() if n.track == listed[1])
y = next(y for y in range(int(grid.grid_rect().top()) + 1, int(grid.grid_rect().bottom())) if grid.pad_of(y) == p2)
grid.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Mouse, QPoint(20, y), grid.mapToGlobal(QPoint(20, y))))
sel_act = next(x for x in actions(shown[-1]) if x.text().startswith(f"Select pad {pad_label(p2)}'s notes on track"))
sel_act.trigger()
picked_now = [n for n in grid.selected()]
assert picked_now and all(n.pad == p2 and n.track == listed[1] for n in picked_now), picked_now
got = []
grid.move_requested.disconnect()
grid.move_requested.connect(lambda ns, t: got.append((ns, t)))
grid.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Mouse, QPoint(400, 200), grid.mapToGlobal(QPoint(400, 200))))
move_act = next(x for x in actions(shown[-1]) if x.text().startswith("D12"))
assert "Move" in shown[-1].actions()[-1].text() or any("Move" in x.text() for x in shown[-1].actions())
move_act.trigger()
assert got and got[0][1] == 48 and len(got[0][0]) == len(picked_now)
print(f"ok  right-click pad {pad_label(p2)} -> {len(picked_now)} notes selected; right-click -> 'Move … to track' "
      "-> D12 = track 48 asked")

# ---- 29. copy notes to another (empty) track: exact duplicates added there, originals untouched
assert any(x.text().startswith("Copy") for x in shown[-1].actions()), [x.text() for x in shown[-1].actions()]
grid.move_requested.disconnect()
grid.move_requested.connect(page._move_to_track)
src = [n for n in grid.pat.notes.values() if n.track == listed[1] and n.ev is not None]
pad = src[0].pad
src = [n for n in src if n.pad == pad]
orig = sorted((live.note_event(n.ev)["tick"], live.note_event(n.ev)["note"], live.note_event(n.ev)["vel"],
               live.note_event(n.ev)["len"], live.note_event(n.ev)["level"]) for n in src)
L.playing = True                                      # like the PLAY LED: adding notes is refused
msgs.clear()
before = blk()
page._copy_to_track(src, 41)
settle(0.3)
assert blk() == before and any("Stop the MPC" in m for m in msgs), msgs
L.playing = False
asked.clear()
answer[0] = True
n0 = n_events()
page._copy_to_track(src, 41)
wait(lambda: n_events() == n0 + len(src) and not grid.busy and live._sw is None, 20, "copied")
settle(0.3)
notes_now, _ = S.parse_events(blk()[S.EV_OFF:])
on41 = sorted((n["tick"], n["note"], n["vel"], n["len"], n["level"]) for n in notes_now if n["track"] == 41)
still = sorted((n["tick"], n["note"], n["vel"], n["len"], n["level"]) for n in notes_now
               if n["track"] == listed[1] and n["note"] == live.note_event(src[0].ev)["note"])
assert on41 == orig and still == orig, (on41, orig, still)
assert 41 in page.rows and asked                      # track 41 is OFF -> asked first, now in the list
in_sync("copied to 41")
print(f"ok  copy {len(src)} notes of pad {pad_label(pad)} {listed[1]:02d} -> 41: refused while playing; stopped: "
      "exact duplicates on 41 (tick/note/vel/len/12 LEVELS), originals kept")

# ---- 29b. copy to a track that already has notes
tgt = listed[2]
src = [n for n in grid.pat.notes.values() if n.track == listed[1] and n.ev is not None and n.pad == pad]  # fresh:
cnt0 = sum(1 for n in grid.pat.notes.values() if n.track == tgt)                         # event numbers moved
asked.clear()
n0 = n_events()
page._copy_to_track(src, tgt)
wait(lambda: n_events() == n0 + len(src) and not grid.busy and live._sw is None, 20, "copied to used track")
settle(0.3)
notes_now, _ = S.parse_events(blk()[S.EV_OFF:])
on_t = sorted((n["tick"], n["note"], n["vel"], n["len"], n["level"]) for n in notes_now
              if n["track"] == tgt and n["note"] == live.note_event(src[0].ev)["note"])
assert all(o in on_t for o in orig), (orig, on_t)
assert sum(1 for n in grid.pat.notes.values() if n.track == tgt) == cnt0 + len(src)
assert grid.focus_track == tgt, grid.focus_track     # the target is highlighted (copies lie on the originals)
in_sync("copied to used track")
print(f"ok  copy to track {tgt:02d} (has notes): +{len(src)} events on the MPC, track count {cnt0} -> "
      f"{cnt0 + len(src)}")

# ---- 30. narrow notes: the note itself = move; the length grip is inside the note's right end (from 9 px), never
# outside it: just after a note = an empty spot (box). (Claude 2026-12-23: the old grip 6 px past narrow notes made a
# box started next to a note grab its length instead.)
page._focus(None)
grid.sel = set()
nn = next(n for n in grid.pat.notes.values() if n.ev is not None and n.length <= 24)


def press_mode(pt):
    QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, pt)
    mode = (grid.drag or {}).get("mode")
    QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, pt)
    settle(0.2)
    return mode


def show(note, width_px):
    grid.auto_fit = False
    grid.ppt = width_px / note.length
    grid.scroll_x = max(0, note.tick - 40 / grid.ppt)
    grid.scroll_y = max(0, note.pad - 3)
    grid._clamp()
    grid.update()
    settle(0.1)
    return grid.note_rect(next(m for m in grid.pat.notes.values() if m.ev == note.ev))


before = blk()
r = show(nn, 4.0)
y = int(r.center().y())
assert press_mode(QPoint(int(r.center().x()), y)) == "move", "narrow note: middle should move"
assert press_mode(QPoint(int(r.right()) + 3, y)) == "box", "narrow note: just after it = empty spot (box)"
r = show(nn, 12.0)
assert press_mode(QPoint(int(r.right()) - 1, y := int(r.center().y()))) == "len", "12 px note: right end = length"
assert press_mode(QPoint(int(r.left()) + 3, y)) == "move"
r = show(nn, 60.0)
assert press_mode(QPoint(int(r.center().x()), y := int(r.center().y()))) == "move"
assert press_mode(QPoint(int(r.right()) - 2, y)) == "len"
assert blk() == before, "a press without dragging wrote something"
grid.fit()
print("ok  narrow note (4 px): body = move, just after = box (no grip outside the note); 12 px: right end = length; "
      "wide note (60 px): middle = move, end = length; no drag = nothing written")

# ---- 31. each track's notes on ITS OWN program's pad rows (HW 2026-12-15: rows jumped when the MPC changed program)
import protocol as P
other_map = P.DEFAULT_NOTES[1:48] + P.DEFAULT_NOTES[:1]          # same notes, every pad shifted by one
mpc.add_program("Other_Kit", other_map)
t3 = listed[2]
o = S.TRACK_OFF + S.TRACK_SIZE * t3 + 0x11
mpc.seq_blk[o:o + 16] = b"Other_Kit".ljust(16, b"\0")             # track t3 now plays Other_Kit
page._read_again()
wait(lambda: live.seq is not None and not live.reader.busy and page.maps.note_map("Other_Kit") is not None
     and not page.maps.busy, 30, "re-read + program maps")
settle(0.5)


def rows(track):
    return sorted((n.tick, n.pad) for n in grid.pat.notes.values() if n.track == track)


def want(track, table):
    return sorted((e["tick"], table.index(e["note"])) for e in live.seq["notes"] if e["track"] == track
                  and e["note"] in table)


assert page.maps.note_map("Demo_Kit") == list(P.DEFAULT_NOTES[:48])
assert rows(t3) == want(t3, other_map), "track 3 not on Other_Kit's rows"
assert rows(listed[0]) == want(listed[0], list(P.DEFAULT_NOTES[:48]))
before1 = rows(listed[0])
L.note_map = list(other_map)                          # the MPC switches to Other_Kit (its current program)
L.state_changed.emit()
settle(0.5)
assert rows(listed[0]) == before1, "track 1's notes moved when the MPC's current program changed"
assert rows(t3) == want(t3, other_map)
page._focus(t3)
pad = 20
tick = next(t for t in range(0, live.length, 24) if all(e["tick"] != t for e in live.seq["notes"]))
n0 = n_events()
page._add_note(pad, tick)
wait(lambda: n_events() == n0 + 1 and live._sw is None, 15, "add on track 3")
added = [e for e in S.parse_events(blk()[S.EV_OFF:])[0] if e["tick"] == tick and e["track"] == t3]
assert added and added[0]["note"] == other_map[pad], (added, other_map[pad])
in_sync("own program maps")
L.note_map = list(P.DEFAULT_NOTES[:48])
L.state_changed.emit()
print(f"ok  track {t3:02d} plays Other_Kit: its notes on Other_Kit's rows, track {listed[0]:02d} stays on Demo_Kit's "
      f"rows when the MPC's program changes; add on {t3:02d} pad {pad} wrote note {other_map[pad]} (Other_Kit's)")

# ---- 32. Rufus' test: copy a row onto another track, highlight that track, select all + Delete
#          -> only the copies go; the originals lying exactly under them stay
page._focus(listed[0])
L.playing = False
orig_notes = [n for n in grid.pat.notes.values() if n.track == listed[0] and n.ev is not None]
row = orig_notes[0].pad
orig_notes = [n for n in orig_notes if n.pad == row]
answer[0] = True
n0 = n_events()
page._copy_to_track(orig_notes, listed[1])
wait(lambda: n_events() == n0 + len(orig_notes) and live._sw is None and not grid.busy, 20, "copy for stack test")
settle(0.3)
page._focus(listed[1])                                # highlight the copies' track
QTest.keyClick(grid, Qt.Key_A, Qt.ControlModifier)    # select all
assert grid.selected() and all(n.track == listed[1] for n in grid.selected())
r = grid.note_rect(next(n for n in grid.pat.notes.values() if n.track == listed[0] and n.pad == row))
grid.sel = set()                                      # a box over the stacked row: only the highlighted track's notes
top = max(int(r.top()) - 2, int(grid.grid_rect().top()) + 1)   # (kick = A01 since 2026-12-23: the top row)
QTest.mousePress(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(r.left()) - 3, top))
QTest.mouseMove(grid, QPoint(int(grid.grid_rect().right()) - 2, int(r.bottom()) + 2))
QTest.mouseRelease(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(grid.grid_rect().right()) - 2, int(r.bottom()) + 2))
picked_box = grid.selected()
assert picked_box and all(n.track == listed[1] for n in picked_box), [n.track for n in picked_box]
copies = [n for n in grid.pat.notes.values() if n.track == listed[1] and n.pad == row]
grid.sel = {n.id for n in copies}
n1 = n_events()
QTest.keyClick(grid, Qt.Key_Delete)
wait(lambda: n_events() == n1 - len(copies) and live._sw is None and not grid.busy, 20, "delete copies")
settle(0.3)
left = sorted(e["tick"] for e in live.seq["notes"] if e["track"] == listed[0] and e["note"] ==
              note_map_for(listed[0], live.seq, L, page.maps)[row])
assert left == sorted(n.tick for n in orig_notes), "originals were touched"
in_sync("stacked delete")
print(f"ok  stacked copies on track {listed[1]:02d}: highlighted -> Ctrl+A and a box pick only track {listed[1]:02d}; "
      f"Delete removed the {len(copies)} copies, track {listed[0]:02d}'s originals untouched")

# ---- 33-39. tempo + names (LiveSeq.write_fields: guarded POKEs in the header / a track record)
def head_bytes():
    return blk()[:S.EV_OFF]


L.playing = False
wait(lambda: live._sw is None and live._bw is None and not live.reader.busy, 15, "idle before tempo tests")
settle(0.3)

# 33. LIVE EDIT off: turning the tempo box is refused and goes back, nothing written
page._set_live(False)
before, r0 = head_bytes(), reads()
old_tempo = live.seq["tempo"]
page.tempo_box.setValue(old_tempo + 7)
settle(0.8)
assert head_bytes() == before and abs(page.tempo_box.value() - old_tempo) < 0.01, page.tempo_box.value()
assert any("LIVE EDIT is off" in m for m in msgs[-3:]), msgs[-3:]
page._set_live(True)
print(f"ok  tempo box with LIVE EDIT off: refused, box back on {old_tempo:.1f}, nothing written")

# 34. tempo: several quick steps = ONE write, 500 ms after the last; only the 2 tempo bytes change; no full re-read
pokes = []
_orig_poke = L.poke
L.poke = lambda addr, data, tag: (pokes.append((addr, list(data))), _orig_poke(addr, data, tag))[1]
for v in (120.0, 125.5, 128.3):
    page.tempo_box.setValue(v)
    settle(0.1)
wait(lambda: mpc.tempo == 128.3, 5, "tempo in the MPC")
wait(lambda: live._bw is None, 5, "tempo write done")
L.poke = _orig_poke
after = head_bytes()
diff = [i for i in range(len(before)) if before[i] != after[i]]
assert diff and set(diff) <= {S.TEMPO_OFF, S.TEMPO_OFF + 1}, diff
assert len(pokes) == 1 and pokes[0] == (live.seq["addr"] + S.TEMPO_OFF, [1283 & 0xFF, 1283 >> 8]), pokes
assert reads() == r0, "tempo write caused a full re-read"
assert live.seq["tempo"] == 128.3 and live.seq["head_raw"] == after[:S.HEAD_LEN]
assert any("tempo 128.3" in x for x in logs[-2:]), logs[-2:]
print("ok  tempo 128.3: three quick steps -> one POKE of the 2 tempo bytes (+0x20 = 1283), no re-read, history line")

# 35. tempo turned on the MPC itself: the watch shows it without reading all notes again
mpc.tempo = 97.5
wait(lambda: abs(page.tempo_box.value() - 97.5) < 0.01, 8, "tempo from the MPC")
assert reads() == r0 and live.seq["tempo"] == 97.5
print("ok  tempo changed on the MPC (97.5): box follows, no re-read")

# 36. rename the sequence: only +0x04..+0x0E change; the ' 1.00' leftover after it stays
old_name = live.seq["name"]
mpc.seq_blk[0x0F:0x14] = b" 1.00"                      # like the real MPC's header
before = head_bytes()
page._ask_name = lambda title, cur: "Beat 07"
page._rename_seq()
wait(lambda: live._bw is None and live.seq["name"] == "Beat 07", 5, "rename seq")
after = head_bytes()
assert after[S.NAME_OFF:S.NAME_OFF + S.SNAME_LEN] == b"Beat 07\0\0\0\0", after[4:0x14]
diff = [i for i in range(len(before)) if before[i] != after[i]]
assert diff and min(diff) >= S.NAME_OFF and max(diff) < S.NAME_OFF + S.SNAME_LEN, diff
assert after[0x0F:0x14] == b" 1.00" and page.title.text() == "Beat 07" and reads() == r0
print(f"ok  sequence '{old_name}' renamed to 'Beat 07': only the name bytes changed, ' 1.00' kept, no re-read")

# 37. names the MPC can't take: refused, nothing written
before = head_bytes()
for bad in ("Much2LongName", "Bé@t", "   "):
    page._ask_name = lambda title, cur, bad=bad: bad
    page._rename_seq()
    settle(0.2)
    assert head_bytes() == before and live._bw is None, bad
    assert "Can't rename" in msgs[-1], msgs[-1]
print("ok  names refused: too long, characters the MPC can't show, empty")

# 38. rename a track (right-click in the list): only its 16 name bytes change
t = sorted(live.seq["tracks"])[0]
off = S.TRACK_OFF + S.TRACK_SIZE * t
before = head_bytes()
page._ask_name = lambda title, cur: "Kick+Snr"
picked = []
page._popup = lambda menu, at: picked.append(next(a for a in menu.actions() if "Rename" in a.text()).trigger())
item = next(page.tracks.item(i) for i in range(page.tracks.count()) if page.tracks.item(i).data(Qt.UserRole) == t)
page._track_menu(page.tracks.visualItemRect(item).center())
wait(lambda: live._bw is None and live.seq["tracks"][t]["name"] == "Kick+Snr", 5, "rename track")
after = head_bytes()
assert after[off:off + 16] == b"Kick+Snr".ljust(16, b"\0")
diff = [i for i in range(len(before)) if before[i] != after[i]]
assert diff and min(diff) >= off and max(diff) < off + 16, diff
assert page.rows[t].name.text() == "Kick+Snr" and reads() == r0
print(f"ok  track {t:02d} renamed 'Kick+Snr' (right-click menu): only its 16 name bytes changed, row shows it")

# 39. the track was renamed on the MPC meanwhile: no blind overwrite, the app reads again instead
mpc.seq_blk[off:off + 16] = b"OnTheMPC".ljust(16, b"\0")
before = head_bytes()
page._ask_name = lambda title, cur: "FromApp"
page._rename_track(t)
wait(lambda: live._bw is None and reads() > r0 and not live.reader.busy, 20, "re-read after mismatch")
assert head_bytes() == before, "overwrote a name that changed on the MPC"
wait(lambda: live.seq["tracks"][t]["name"] == "OnTheMPC", 5, "fresh name")
assert any("changed on the MPC" in m for m in msgs[-4:]), msgs[-4:]
print("ok  track renamed on the MPC behind the app's back: nothing written, read again, app shows 'OnTheMPC'")

# ---- 40. after our own write the app re-opens the MPC page so its screen shows it (MAIN / TRACK only)
presses = []
_orig_ev = mpc.on_event
mpc.on_event = lambda typ, code, data: (presses.append((typ, code)), _orig_ev(typ, code, data))[1]
import protocol as P


def page_shown(line2):
    wait(lambda: page._lcd and "".join(chr(c) if 32 <= c < 127 else " " for c in page._lcd[0][16:32])
         .startswith(line2), 5, f"LCD {line2}")


L.version = mpc.ms_version = 14                 # the old way (MIDI Screen v14 and older): page hopping with key presses
for mpc_page, line2, key in (("MAIN", "Sq:", "SEQUENCE"), ("TRACK", "Tr:", "TRACK"), ("LOAD", "", None)):
    mpc.page = mpc_page
    mpc.screen(force=True)
    if line2:
        page_shown(line2)
    else:
        settle(0.5)
    presses.clear()
    page.tempo_box.setValue(live.seq["tempo"] + 1)
    wait(lambda: not page._tempo_timer.isActive() and live._bw is None, 5, "tempo write")
    settle(0.3)
    pressed = [c for t, c in presses if t == P.EV_PRESS]
    if key:
        assert pressed == [P.KEY[key]], (mpc_page, pressed)
    else:
        assert not pressed, (mpc_page, pressed)
# mute from the app while the MPC shows TRACK MUTE -> [TRACK MUTE] pressed (page redraws); SOLO / MAIN -> nothing
mt = min(live.seq["tracks"])
for solo, mpc_page, want_press in ((False, "MUTE", True), (True, "MUTE", False), (False, "MAIN", False)):
    mpc.page, mpc.mute_solo, mpc.mute_row = mpc_page, solo, None
    mpc.screen(force=True)
    page_shown("A:" if mpc_page == "MUTE" else "Sq:")
    presses.clear()
    was = live.seq["tracks"][mt]["muted"]
    assert live.set_mute(mt, not was)
    wait(lambda: live._mw is None, 5, "mute write")
    settle(0.8)
    assert live.seq["tracks"][mt]["muted"] == (not was)
    pressed = [c for t, c in presses if t == P.EV_PRESS]
    assert pressed == ([P.KEY["SEQUENCE"], P.KEY["TRACK_MUTE"]] if want_press else []), (solo, mpc_page, pressed)
    if mpc_page == "MUTE" and not solo and mt <= 12:
        assert mpc.page == "MUTE"
        assert mpc.text()[0][18 + mt - 1] == ("M" if not was else "."), mpc.text()
mpc.mute_solo = False
mpc.page = "MAIN"
mpc.screen(force=True)
print("ok  v14: after a tempo write: MAIN -> [SEQUENCE] pressed, TRACK -> [TRACK] pressed, LOAD -> nothing pressed")
print("ok  v14: after a mute write: TRACK MUTE page -> [SEQUENCE] then [TRACK MUTE] (row redrawn), SOLO / MAIN -> nothing")

# ---- 40b. MIDI Screen v15: TRACK_OP = the OS's own mute / solo setters + its page redraw (no key presses at all)
L.version = mpc.ms_version = 15
MUTE_AT = lambda t: S.TRACK_OFF + S.TRACK_SIZE * t + 0x29
for mpc_page, line2 in (("MAIN", "Sq:"), ("LOAD", "")):            # tempo write: one redraw, on ANY page
    mpc.page = mpc_page
    mpc.screen(force=True)
    settle(0.3)
    presses.clear()
    r0 = mpc.redraws
    page.tempo_box.setValue(live.seq["tempo"] + 1)
    wait(lambda: not page._tempo_timer.isActive() and live._bw is None, 5, "tempo write")
    wait(lambda: mpc.redraws == r0 + 1, 5, "redraw")
    assert not [c for t, c in presses if t == P.EV_PRESS], presses
mpc.page, mpc.mute_solo, mpc.mute_row = "MUTE", False, None
mpc.screen(force=True)
page_shown("A:")
presses.clear()
was, cnt0 = live.seq["tracks"][mt]["muted"], mpc.seq_blk[S.MUTE_CNT_OFF]
assert live.set_mute(mt, not was)
wait(lambda: live._mw is None, 5, "mute write v15")
assert live.seq["tracks"][mt]["muted"] == (not was) and bool(mpc.seq_blk[MUTE_AT(mt)] & 0x80) == (not was)
assert mpc.seq_blk[S.MUTE_CNT_OFF] == (cnt0 + (1 if not was else -1)) & 0xFF, "the OS's mute counter"
assert not [c for t, c in presses if t == P.EV_PRESS], presses
if mt <= 12:
    assert mpc.page == "MUTE" and mpc.text()[0][18 + mt - 1] == ("M" if not was else "."), mpc.text()
assert live.set_mute(mt, was)
wait(lambda: live._mw is None, 5, "mute back")
assert mpc.seq_blk[S.MUTE_CNT_OFF] == cnt0
print("ok  v15: tempo write -> one OS redraw on any page (MAIN, LOAD), no keys pressed; mute -> TRACK_OP: bit 7 + the")
print("     OS's mute counter (+0x1F), the TRACK MUTE row redrawn in place, no page hopping")

# the MPC's own solo, both ways
tr_list = sorted(page._real_tracks(live.seq))
a_, b_ = tr_list[0], tr_list[1]
for t in tr_list:                                                  # start clean: no solo bits, switch off
    mpc.seq_blk[MUTE_AT(t)] &= 0xBF
mpc.seq_blk[S.SOLO_CNT_OFF], mpc.solo_switch = 0, 0
mpc.page = "MAIN"
mpc.screen(force=True)
L.allow_writes = True
page.rows[a_].solo.click()                                         # app: S on track a
wait(lambda: live._mw is None and live.solo_switch, 5, "solo on")
assert mpc.solo_switch == 1 and mpc.seq_blk[MUTE_AT(a_)] & 0x40 and not mpc.seq_blk[MUTE_AT(b_)] & 0x40
assert mpc.seq_blk[S.SOLO_CNT_OFF] == 1
assert all(bool(mpc.seq_blk[MUTE_AT(t)] & 0x80) == live.seq["tracks"][t]["muted"] for t in tr_list), "mutes touched"
assert page.rows[a_].solo.isChecked() and not page.rows[b_].solo.isChecked() and page.rows[b_].mute.isEnabled()
mpc.mute_solo = True                                               # MPC: open TRACK MUTE in SOLO mode -> row shows it
mpc.on_event(P.EV_PRESS, P.KEY["TRACK_MUTE"], 0)
mpc.on_event(P.EV_RELEASE, P.KEY["TRACK_MUTE"], 0)
if a_ <= 12:
    assert mpc.text()[0][18 + a_ - 1] == "S", mpc.text()
page.rows[b_].solo.click()                                         # app: S on b = solo b only
wait(lambda: live._mw is None and not mpc.seq_blk[MUTE_AT(a_)] & 0x40, 5, "solo b")
assert mpc.seq_blk[MUTE_AT(b_)] & 0x40 and mpc.seq_blk[S.SOLO_CNT_OFF] == 1 and mpc.solo_switch == 1
mpc.on_event(P.EV_PRESS, P.KEY["SEQUENCE"], 0)                     # MPC: leave the page -> the OS switches solo off
mpc.on_event(P.EV_RELEASE, P.KEY["SEQUENCE"], 0)
assert mpc.solo_switch == 0
wait(lambda: live.solo_switch is False and not page.solo_off.isVisible(), 15, "app sees solo off")
assert not page.rows[b_].solo.isChecked()
mpc.seq_blk[MUTE_AT(a_)] |= 0x40                                   # MPC: a joins the selection, SOLO page opened
mpc.seq_blk[S.SOLO_CNT_OFF] = 2
mpc.on_event(P.EV_PRESS, P.KEY["TRACK_MUTE"], 0)
mpc.on_event(P.EV_RELEASE, P.KEY["TRACK_MUTE"], 0)
assert mpc.solo_switch == 1
wait(lambda: page.rows[a_].solo.isChecked() and page.rows[b_].solo.isChecked(), 20, "app sees the MPC's solo")
assert page.solo_off.isVisible()
page.solo_off.click()                                              # app: solo off = switch off, selection kept
wait(lambda: live._mw is None and mpc.solo_switch == 0, 5, "solo off")
assert mpc.seq_blk[MUTE_AT(a_)] & 0x40 and mpc.seq_blk[MUTE_AT(b_)] & 0x40, "selection kept, like the MPC"
assert not page.rows[a_].solo.isChecked()
mpc.mute_solo = False
mpc.page = "MAIN"
mpc.screen(force=True)
mpc.on_event = _orig_ev
print("ok  v15 solo = the MPC's own: S sets bit 6 (+ counter) then the solo switch, mutes untouched, M stays usable;")
print("     SOLO page on the MPC shows it; leaving that page = app shows solo off; the MPC's own solo shows up in the app;")
print("     solo off = switch off, the selection stays (like the MPC)")

# ---- 41-45. sequence length (bars u16 at +0x1C; bar table must be plain 4/4; shorter = notes after the end go first)
def bars_now():
    return S.parse_header(blk()[:S.HEAD_LEN])["bars"]


def set_bars(v):
    page.bars_box.setValue(v)
    wait(lambda: not page._bars_timer.isActive(), 5, "bars timer")
    wait(lambda: live._bw is None and live._sw is None and not grid.busy, 20, "bars write")
    settle(0.3)


L.playing = False
start_bars = live.seq["bars"]
r0 = reads()

# 41. LIVE EDIT off: refused, box goes back
page._set_live(False)
before = head_bytes()
page.bars_box.setValue(start_bars + 2)
settle(1.0)
assert head_bytes() == before and page.bars_box.value() == start_bars
page._set_live(True)

# 42. longer (stopped): only the 2 bars bytes change, grid gets the new length, no re-read
before = head_bytes()
set_bars(start_bars + 2)
after = head_bytes()
diff = [i for i in range(len(before)) if before[i] != after[i]]
assert bars_now() == start_bars + 2 and set(diff) <= {S.BARS_OFF, S.BARS_OFF + 1} and diff, diff
assert grid.pat.bars == start_bars + 2 and live.length == (start_bars + 2) * 384 and reads() == r0
print(f"ok  length {start_bars} -> {start_bars + 2} bars: only +0x1C changed, grid follows, no re-read "
      "(LIVE EDIT off: refused)")

# 43. while playing: refused
L.playing = mpc.playing = True                          # both: the LED poll would otherwise reset it
before = head_bytes()
set_bars(start_bars + 3)
assert head_bytes() == before and page.bars_box.value() == start_bars + 2
L.playing = mpc.playing = False
settle(0.4)                                             # an LED reply sent while "playing" may still be on its way
L.playing = False
print("ok  length change while playing: refused, nothing written")

# 44. bar table not plain 4/4 at the new end (another time signature): refused, nothing written, no re-read
k = start_bars + 5
saved = bytes(mpc.seq_blk[S.BART_OFF + 4 * k:S.BART_OFF + 4 * k + 4])
mpc.seq_blk[S.BART_OFF + 4 * k:S.BART_OFF + 4 * k + 4] = (0x48 << 24 | 1234).to_bytes(4, "little")
before = head_bytes()
set_bars(k)
assert head_bytes() == before and reads() == r0 and "not plain 4/4" in msgs[-1], msgs[-1]
mpc.seq_blk[S.BART_OFF + 4 * k:S.BART_OFF + 4 * k + 4] = saved
print("ok  bar table not 4/4 at the new end: refused with an explanation, nothing written")

# 45. shorter with notes after the new end: 'no' = nothing; 'yes' = those notes removed first, then the length
cut = [n for n in live.seq["notes"] if n["tick"] >= 384]
assert cut, "demo sequence should have notes in bar 2"
answer[0] = False
before = blk()
set_bars(1)
assert blk() == before and page.bars_box.value() == start_bars + 2
answer[0] = True
n0 = n_events()
set_bars(1)
wait(lambda: bars_now() == 1, 10, "shortened")
assert n_events() == n0 - len(cut), (n_events(), n0, len(cut))
assert all(e["tick"] < 384 for e in S.parse_events(blk()[S.EV_OFF:])[0])
assert grid.pat.bars == 1 and page.bars_box.value() == 1
in_sync("shorten")
print(f"ok  shorten to 1 bar: 'no' = nothing changed; 'yes' = {len(cut)} notes after bar 1 removed, then length 1")

# ---- sequences panel (seqlist.py): every sequence on the MPC, read-only
SP = page.seqs


def list_read():
    SP.refresh()
    wait(lambda: not SP.lst.busy, 10, "sequence list")
    settle(0.1)


# 46. the walk finds all blocks (in creation order 3, 12, 7, then the open one = 1), sorted by number in the list
list_read()
E = SP.lst.entries
assert SP.lst.error is None, SP.lst.error
assert sorted(E) == [1, 3, 7, 12], sorted(E)
assert E[3]["name"] == "Verse" and E[3]["bars"] == 4 and E[3]["tempo"] == 120.0 and E[3]["events"] == 20
assert E[12]["events"] == 0 and E[1]["addr"] == live.seq["addr"] and E[1]["events"] == n_events()
assert SP.lst.used == len(mpc.arena_pre) + len(mpc.seq_blk) + 4, SP.lst.used
shown = [SP.tree.topLevelItem(i).data(0, Qt.UserRole) for i in range(SP.tree.topLevelItemCount())]
assert shown == list(range(1, 13)) and SP.row_text(2)[1] == "(unused)" and SP.row_text(3)[1] == "Verse", shown
assert SP.row_text(7)[1:] == ["Chorus", "8", "95.5", str(E[7]["events"])], SP.row_text(7)
print(f"ok  sequences list: 4 blocks walked (3, 12, 7, 1 in memory), shown 1/3/7/12 with name, bars, BPM, events; "
      f"memory {SP.mem.format()}")

# 47. the MPC's current sequence is marked; it changes on the MPC -> mark moves, list read again
wait(lambda: L.mpc_seq == 1, 5, "seq number poll")
wait(lambda: SP.row_text(1)[0].startswith("▶"), 5, "mark on 1")
walks = []
SP.lst.ready.connect(lambda: walks.append(1))
mpc.seq_num = 7
wait(lambda: SP.row_text(7)[0].startswith("▶") and not SP.row_text(1)[0].startswith("▶"), 5, "mark on 7")
wait(lambda: walks, 5, "list re-read after the change")
mpc.seq_num = 1
wait(lambda: SP.row_text(1)[0].startswith("▶"), 5, "mark back on 1")
print("ok  current sequence marked (u16 at 0x881D3B86, read with the track); MPC change -> mark moves + list re-read")

# 48. unused numbers on request
SP.unused_cb.setChecked(True)
assert SP.tree.topLevelItemCount() == 99 and SP.row_text(2)[1] == "(unused)" and SP.row_text(99)[1] == "(unused)"
SP.unused_cb.setChecked(False)
assert SP.tree.topLevelItemCount() == 12 and SP.row_text(13) is None
print("ok  gaps between sequences always shown as (unused) (01..12); 'unused' adds 13..99")

# 49. a note added from the app: the open sequence's row + memory follow without a new walk
wait(lambda: not SP.lst.busy, 10, "re-reads from 47 done")
settle(0.3)
used0, ev0 = SP.lst.used, n_events()
page._set_live(True)
L.playing = mpc.playing = False
walks.clear()
pick = next(iter(page.rows))
page._focus(pick)
page._last_track = pick
page._add_note(0, 5)
wait(lambda: n_events() == ev0 + 1, 10, "note added")
wait(lambda: SP.row_text(1)[4] == str(ev0 + 1), 5, "row follows")
assert SP.lst.used == used0 + S.EV_SIZE and not walks, (SP.lst.used, used0, walks)
print("ok  note added: sequence 1's row shows +1 event and memory +16 bytes, no new walk")

# 50. a broken chain (odd block size): the walk stops, says why, keeps the last good list
saved = mpc.arena_pre
bad = bytearray(saved)
bad[0:4] = (len(bad) + 3).to_bytes(4, "little")
mpc.arena_pre = bytes(bad)
list_read()
assert SP.lst.error and "odd size" in SP.lst.error and sorted(SP.lst.entries) == [1, 3, 7, 12], SP.lst.error
assert "not complete" in SP.state.text()
mpc.arena_pre = saved
list_read()
assert SP.lst.error is None
print("ok  broken chain: walk stops with a reason, last good list kept")

# 50b. the chain changes WHILE we walk (chaos test 2026-12-22: an END marker read as a block size) and is fine a
# moment later: the list walks again by itself, no 'not complete'
from PySide6.QtCore import QTimer as _QT                     # noqa: E402
mpc.arena_pre = bytes(bad)
_QT.singleShot(100, lambda: setattr(mpc, 'arena_pre', saved))
list_read()
assert SP.lst.error is None and sorted(SP.lst.entries) == [1, 3, 7, 12], SP.lst.error
assert "not complete" not in SP.state.text(), SP.state.text()
print("ok  chain changed mid-walk: walked again by itself, full list, no 'not complete'")

# 51. MPC recording: no walk (background SysEx could end up in the take)
L.rec = True
walks.clear()
SP.refresh()
settle(0.3)
assert not walks and not SP.lst.busy and "recording" in SP.state.text()
L.rec = False
print("ok  while recording: list not read")

# ---- sequence select (seqtrack.SeqSelect): click a sequence in the list -> the MPC switches, checked
SS = page.seqsel


def pick_seq(num, secs=15):
    msgs.clear()
    SP.picked.emit(num)
    wait(lambda: not SS.busy, secs, f"select sequence {num}")
    settle(0.2)


L.playing = mpc.playing = False
L.rec = mpc.rec = False
mpc.page, mpc.field = "TRACK", 1            # start elsewhere; [SEQUENCE] -> MAIN, cursor on the tempo field

# 52. cursor on tempo: walked to 'Sq:' with cursor keys, then the wheel, read back: MPC on 7
pick_seq(7)
assert mpc.seq_num == 7 and L.mpc_seq == 7, (mpc.seq_num, L.mpc_seq, msgs)
assert any("sequence 07 selected" in m for m in msgs), msgs
wait(lambda: SP.row_text(7)[0].startswith("▶"), 5, "list mark on 7")
print("ok  click sequence 07: [SEQUENCE], cursor walked from tempo to 'Sq:', wheel, read back = 07, list marks it")

# 53. a far jump (more than one batch of clicks) and back, tempo untouched
# (the virtual MPC switches blocks now, like the real OS: every sequence keeps its OWN tempo, none may change)
tempos = lambda: {b[S.NUM_OFF]: __import__("struct").unpack_from("<H", b, S.TEMPO_OFF)[0] for b in mpc.blocks()}
t0 = tempos()
pick_seq(30)
assert mpc.seq_num == 30 and L.mpc_seq == 30, (mpc.seq_num, msgs)
pick_seq(1)
assert mpc.seq_num == 1 and L.mpc_seq == 1 and tempos() == t0, (mpc.seq_num, tempos(), t0, msgs)
print("ok  07 -> 30 -> 01 in checked batches; the tempo field was never turned")

# 53b. PLAY from the app while the wheel is still switching (01 -> 02 -> 03): it waits until the switch is done,
#      so the MPC starts on 03, not on the empty 02 it passes (chaos test 2026-12-22)
msgs.clear()
SP.picked.emit(3)
wait(lambda: SS.busy, 2, 'switch started')
L.tap('PLAY')
settle(0.1)
assert not mpc.playing and L._held, (mpc.playing, L._held)
wait(lambda: not SS.busy, 15, 'select 03')
wait(lambda: mpc.playing, 3, 'PLAY sent after the switch')
assert mpc.seq_num == 3 and not L._held, (mpc.seq_num, L._held, msgs)
L.tap('STOP')
wait(lambda: not mpc.playing, 3, 'stopped')
L.playing = False
settle(0.3)
print('ok  PLAY during a switch waits for it: the MPC starts on 03, not on the 02 the wheel passed')

# 53c. PLAY on the MPC itself during the switch (the app can't hold that): the job sees it and queues the target
#      as 'next sequence' instead of giving up with 'MPC stays on 02'
pick_seq(1)
msgs.clear()
SP.picked.emit(7)
wait(lambda: SS.busy and SS.step in ('probe', 'check'), 5, 'wheel turning')
mpc.playing = True                                # someone pressed PLAY on the MPC
L.playing = True                                  # (the LED read sees it)
wait(lambda: not SS.busy, 15, 'select 07 / queue')
assert mpc.next_seq == 7, (mpc.seq_num, mpc.next_seq, msgs)
assert any('started playing during the switch' in m and 'queued' in m for m in msgs), msgs
mpc.playing = L.playing = False
mpc.next_seq = None; L.mpc_next = 0              # both sides: the fake MPC and the app's copy
pick_seq(1)
print('ok  PLAY on the MPC mid-switch: target 07 queued as next sequence ("started playing during the switch")')


# 54. playing = QUEUE ("next sequence", like the unit): the wheel queues, read back from P.NEXT_SEQ; the playing
#     sequence doesn't change; list shows the queued one
L.playing = mpc.playing = True
wait(lambda: L.playing, 3, "playing seen")
pick_seq(7)
assert mpc.next_seq == 7 and mpc.seq_num == 1, (mpc.next_seq, mpc.seq_num, msgs)
wait(lambda: L.mpc_next == 7 and SP.row_text(7)[0].startswith("⏭") and SP.next_row.isVisibleTo(SP), 5, "⏭ 07")
assert "queued" in msgs[-1], msgs
print("ok  playing: click 07 = queued as next (0x8847CBF0 read back), still playing 01, list shows ⏭ 07 + 'Next' line")

# 54b. the OS skips empty sequences: 07 -> 12 is ONE wheel click (08..11 unused); an empty one can't be queued
pick_seq(12)
assert mpc.next_seq == 12 and L.mpc_next == 12, (mpc.next_seq, msgs)
pick_seq(5)
assert mpc.next_seq == 12 and "empty" in msgs[-1], (mpc.next_seq, msgs)
print("ok  queue 07 -> 12 skips the empty 08..11 (one click, checked); empty 05 refused")

# 54c. click the playing sequence = cancel the queue ([<STEP])
pick_seq(1)                                     # (pick_seq clears msgs first)
# (any message since the click: a re-read's info line, e.g. "⚠ 1 SysEx event", can land after "cancelled")
assert mpc.next_seq is None and L.mpc_next == 0 and any("cancelled" in m for m in msgs), (mpc.next_seq, msgs)
wait(lambda: not SP.next_row.isVisibleTo(SP), 3, "Next line hidden")
print("ok  click the playing 01 = queue cancelled ([<STEP]), read back 0")

# 54d. '▶ now' = [STEP>]: the queued one plays right away
pick_seq(3)
assert mpc.next_seq == 3
wait(lambda: L.mpc_next == 3, 3, "next seen")
SP.next_now.click()
wait(lambda: mpc.seq_num == 3 and L.mpc_seq == 3 and L.mpc_next == 0, 5, "jumped to 03")
print("ok  '▶ now' = [STEP>]: 03 plays right away, queue empty")

# 54e. the loop end takes the queued one by itself (sequencer, like 884B695C)
pick_seq(7)
assert mpc.next_seq == 7
mpc.bar, mpc.beat = 8, 4
wait(lambda: mpc.seq_num == 7 and L.mpc_seq == 7 and L.mpc_next == 0, 8, "loop end -> 07")
print("ok  loop end: the queued 07 takes over, the app follows")
L.playing = mpc.playing = False
wait(lambda: not L.playing, 3, "stopped")
pick_seq(1)
assert mpc.seq_num == 1, msgs

# 55. recording: refused
L.rec = True
pick_seq(3)
assert mpc.seq_num == 1 and "recording" in msgs[-1], msgs
L.rec = False
print("ok  while recording: refused")

# 56. the wheel turns but the sequence doesn't change (cursor on another field than the LCD suggests): one step
#     back, stop, explain
real_wheel = mpc.on_wheel
turned = []
mpc.on_wheel = lambda d: turned.append(d)
pick_seq(3)
mpc.on_wheel = real_wheel
assert mpc.seq_num == 1 and turned == [1, -1] and "stepped back" in msgs[-1], (turned, msgs)
print("ok  probe guard: one DATA step changed nothing -> stepped back, stopped, MPC screen in the message")

# 57. track select busy: a sequence click waits its turn (both use the DATA wheel)
page.sel.step = "lcd"
pick_seq(3, 2)
page.sel.step = None
assert mpc.seq_num == 1 and "Busy selecting a track" in msgs[-1], msgs
print("ok  track select busy: sequence click refused (one DATA wheel job at a time)")

# ---- 58-64. MIDI Screen v14: new / copy / delete from the sequences list (right-click), virtual MPC = the OS's rules
import protocol as P                                      # noqa: E402
SP._popup = lambda menu, at: None
L.playing = mpc.playing = False
L.rec = mpc.rec = False
wait(lambda: not SS.busy and not page.sel.busy, 10, "selects done")
list_read()
asked, answer = [], [True]
page._confirm = lambda text, title="": (asked.append(text), answer[0])[1]


def menu_acts(num):
    return {a.text(): a for a in actions(SP.build_menu(num)) if not a.menu() and not a.isSeparator()}


def do(num, text_start, secs=10):
    acts = menu_acts(num)
    act = next((a for t, a in acts.items() if t.startswith(text_start)), None)
    assert act is not None and act.isEnabled(), (text_start, list(acts))
    msgs.clear()
    act.trigger()
    wait(lambda: page._seqop is None and not SP.lst.busy and not live.reader.busy, secs, text_start)
    settle(0.2)
    list_read()


def seq_blocks():
    return [(b[S.NUM_OFF], b[S.NAME_OFF:S.NAME_OFF + 16].split(b"\0")[0].decode(), len(b)) for b in mpc.blocks()]


# 58. greyed out with the reason: LIVE EDIT off / playing / old MIDI Screen
page._set_live(False)
acts = menu_acts(3)
assert not any(a.isEnabled() for a in acts.values()) and any("LIVE EDIT is off" in t for t in acts), list(acts)
page._set_live(True)
L.playing = True
acts = menu_acts(3)
assert not any(a.isEnabled() for t, a in acts.items() if not t.startswith("Fix tempo")) and \
    any("Stop the MPC first" in t for t in acts), list(acts)
assert next(a for t, a in acts.items() if t.startswith("Fix tempo")).isEnabled(), "Fix tempo works while playing"
L.playing = False
L.version = 13
assert any("Needs MIDI Screen v14" in t for t in menu_acts(3))
L.version = 14
acts = menu_acts(3)
assert all(a.isEnabled() for a in acts.values()), list(acts)
assert "New sequence 02" in acts and any(t.startswith("Delete 03 Verse") for t in acts), list(acts)
assert "30  (unused)" in acts and "07  Chorus  (replace)" in acts and "03  (unused)" not in acts, list(acts)
print("ok  v14 menu: new (first free number) / copy to ▸ 01-10 … (unused / replace) / delete; greyed out + why: "
      "LIVE EDIT off, playing, MIDI Screen v13")

# 58b. a full read still in flight when the MPC moves on (the 'after NEW' failure, 2026-12-23: the loop end of 54e
#      had started reading 07's 5560 notes, the MPC was back on 01, and NEW's "read again" was dropped because the
#      reader was busy: the app showed 07 while the MPC was on 01)
def mid_read(action):
    """Run action() once, from inside the read, after its first piece of events is in."""
    def hook(got, total):
        if got >= 32:
            live.reader.progress.disconnect(hook)
            action()
    live.reader.progress.connect(hook)


wait(lambda: not live.reader.busy, 15, "reader idle")
#  (a) the MPC switches to another sequence mid-read: the reader checks the pointer at the end, reads that one
mpc._select(3)
mid_read(lambda: mpc._select(1))
r0 = reads()
live.read()
wait(lambda: not live.reader.busy, 30, "read 03 -> 01")
assert live.seq["addr"] == mpc.seq_addr and reads() == r0 + 2, (hex(live.seq["addr"]), hex(mpc.seq_addr), reads(), r0)
in_sync("MPC switched mid-read")
#  (b) something changed on the MPC after the reader passed it, and the page asks to read again (what a sequence op
#      reply does): the ask isn't dropped, the old result isn't shown, the next read has the change
ev0 = live.seq["notes"][0]["idx"]
vel0 = mpc.seq_blk[S.EV_OFF + S.EV_SIZE * ev0 + 7]


def change_then_ask():
    mpc.seq_blk[S.EV_OFF + S.EV_SIZE * ev0 + 7] = 1
    page._read_again()


mid_read(change_then_ask)
r0 = reads()
live.read()
wait(lambda: not live.reader.busy, 30, "read again")
assert reads() == r0 + 2 and live.seq["notes"][0]["vel"] == 1, (reads(), r0, live.seq["notes"][0])
in_sync("changed mid-read, read again")
mpc.seq_blk[S.EV_OFF + S.EV_SIZE * ev0 + 7] = vel0
page._read_again()
wait(lambda: not live.reader.busy and not SP.lst.busy, 30, "read back")
in_sync("velocity back")
print("ok  read in flight: MPC switched to 01 mid-read -> 01 read (not the old 03); 'read again' asked mid-read ->")
print("     read once more when it ends, the old result not shown")

# 59. NEW 20 (from its own row): an empty 2-bar sequence at the end of the chain; the MPC stays on 01
SP.unused_cb.setChecked(True)
ev1, mem0 = n_events(), SP.lst.used
do(20, "New sequence 20")
assert seq_blocks()[-1] == (20, "Sequence20", P.SEQ_NEW_SIZE), seq_blocks()
assert 20 in SP.lst.entries and SP.lst.entries[20]["bars"] == 2 and SP.lst.entries[20]["events"] == 0
assert SP.lst.used == mem0 + P.SEQ_NEW_SIZE and mpc.seq_num == 1 and L.mpc_seq == 1 and n_events() == ev1
assert any("New sequence 20: done" in m for m in msgs), msgs
in_sync("after NEW")
print("ok  v14 NEW 20: block at the end, list shows it (2 bars, 0 events), memory +7200 B, MPC still on 01, grid intact")

# 60. COPY 3 -> 30: exact copy at the end; 01 stays open and intact
v3 = bytes(next(b for b in mpc.blocks() if b[S.NUM_OFF] == 3))
do(3, "30  (unused)")
c30 = bytes(next(b for b in mpc.blocks() if b[S.NUM_OFF] == 30))
assert c30[:S.NAME_OFF] == v3[:S.NAME_OFF] and c30[S.NUM_OFF + 1:] == v3[S.NUM_OFF + 1:]
assert SP.lst.entries[30]["name"] == "Verse2" and SP.lst.entries[30]["events"] == 20 and mpc.seq_num == 1
assert not asked, asked
in_sync("after COPY")
print("ok  v14 COPY 03 -> 30 (unused): no question, exact copy, name made unique like the OS ('Verse2'), 20 events")

# 61. COPY 7 -> 3 (in use): asks; 'no' = nothing sent; 'yes' = 03 becomes a copy of 07
before = mpc.blocks()
answer[0] = False
msgs.clear()
next(a for t, a in menu_acts(7).items() if t.startswith("03  Verse")).trigger()          # '03  Verse  (replace)'
settle(0.5)
assert len(asked) == 1 and "Replace it with a copy of 07" in asked[0] and "ERASE/UNDO" in asked[0], asked
assert mpc.blocks() == before and page._seqop is None
answer[0] = True
do(7, "03  Verse")
nums = [n for n, _, _ in seq_blocks()]
assert nums.count(3) == 1 and nums[-1] == 3 and SP.lst.entries[3]["name"] == "Chorus2", seq_blocks()
in_sync("after COPY over")
print("ok  v14 COPY 07 -> 03 (in use): asks first ('no' = nothing sent), 'yes' = the old 03 replaced by a copy of 07")

# 62. DELETE 12 (asks): gone, the open sequence 01 moved down in memory and the app follows it
asked.clear()
addr0 = mpc.seq_addr
do(12, "Delete 12 Break")
assert "Delete sequence 12 (Break)" in asked[0] and 12 not in SP.lst.entries and 12 not in mpc.used_seqs()
assert mpc.seq_addr < addr0 and live.seq["addr"] == mpc.seq_addr and SP.lst.entries[1]["addr"] == mpc.seq_addr
SP.unused_cb.setChecked(False)
assert SP.row_text(12)[1] == "(unused)", SP.row_text(12)                      # the gap stays visible
SP.unused_cb.setChecked(True)
in_sync("after DELETE")
print("ok  v14 DELETE 12: asked first, gone; sequence 01 moved down in memory and the grid read it again at its new place")

# 63. refused by the MPC (it started playing behind the app's back): message, nothing changed, list read again
before = mpc.blocks()
mpc.playing = True
logs.clear()
r0 = reads()
do(30, "Delete 30 Verse")
mpc.playing = False
assert mpc.blocks() == before and "refused" in msgs[-1] and "playing" in msgs[-1], msgs
assert any("refused by the MPC" in x for x in logs) and reads() == r0, (logs, reads(), r0)
print("ok  v14 refused on the MPC side (app thought stopped): message stays (no re-read over it), in HISTORY too")
wait(lambda: not L.playing, 5, "LED poll: stopped again")

# 64. DELETE the open sequence: the MPC is left on the empty number 01 (like the MPC), the grid says so;
#     NEW 01 makes it again (empty)
do(1, "Delete 01")
SP.unused_cb.setChecked(False)
assert 1 not in mpc.used_seqs() and mpc.seq_num == 1 and mpc.seq_dummy
assert SP.row_text(1)[0].startswith("▶") and SP.row_text(1)[1] == "(unused)", SP.row_text(1)   # shown without 'unused'
SP.unused_cb.setChecked(True)
wait(lambda: not live.reader.busy, 10, "read")
do(1, "New sequence 01")
assert 1 in mpc.used_seqs() and SP.lst.entries[1]["events"] == 0
wait(lambda: live.seq and live.seq["addr"] == mpc.seq_addr and not live.reader.busy, 15, "open 01 read again")
assert n_events() == 0
print("ok  v14 DELETE the open 01: MPC left on the empty number (row ▶ 01 (unused) shown); NEW 01 = empty again")
SP.unused_cb.setChecked(False)

# 64b. Fix tempo (SEQ EDIT's, from the menu): every sequence's +0x20 = one tempo, nothing else changes; while playing too
def tempos():
    return {b[S.NUM_OFF]: struct.unpack_from("<H", b, S.TEMPO_OFF)[0] for b in mpc.blocks()}


import struct                                              # noqa: E402
before_blocks = [bytes(b) for b in mpc.blocks()]
t0 = tempos()
assert len(set(t0.values())) > 1, t0                       # the demo set has different tempos
asks = []
page._ask_tempo = lambda cur: (asks.append(cur), 133.3)[1]
answer[0] = False                                          # "no" at the question: nothing written
asked.clear()
do(3, "Fix tempo")
assert asked and "133.3 BPM" in asked[-1] and tempos() == t0, (asked, tempos())
answer[0] = True
L.playing = True                                           # also while playing (plain header writes)
r0 = mpc.redraws
do(3, "Fix tempo")
wait(lambda: live._aw is None and not SP.lst.busy, 10, "fix tempo")
L.playing = False
assert set(tempos().values()) == {1333}, tempos()
for old_b, new_b in zip(before_blocks, mpc.blocks()):       # only the 2 tempo bytes changed in every block
    d = [i for i in range(len(old_b)) if old_b[i] != new_b[i]]
    assert all(S.TEMPO_OFF <= i < S.TEMPO_OFF + 2 for i in d), d
assert all(e["tempo"] == 133.3 for e in SP.lst.entries.values()), SP.lst.entries
wait(lambda: live.seq and live.seq["tempo"] == 133.3, 5, "current sequence's tempo shown")
assert any("Fix tempo: " in m and "133.3" in m for m in msgs), msgs
msgs.clear()
do(3, "Fix tempo")                                         # all there already: nothing to do
assert any("already at 133.3" in m for m in msgs), msgs
# a block that moved / changed since the list read it: stop, nothing more written
answer[0] = True
page._ask_tempo = lambda cur: 99.0
b0 = next(i for i, b in enumerate(mpc.blocks()) if b[S.NUM_OFF] != mpc.seq_num)
first = mpc.blocks()[b0][S.NUM_OFF]
SP.lst.entries[first]["tempo_raw"] = b"\x01\x02"             # pretend the list saw another tempo
msgs.clear()
do(3, "Fix tempo")
wait(lambda: live._aw is None, 10, "fix tempo refused")
assert tempos()[first] == 1333 and any("changed on the MPC" in m for m in msgs), (tempos(), msgs)
page._ask_tempo = lambda cur: 120.0                        # put the demo back to one tempo the tests don't mind
list_read()
do(3, "Fix tempo")
wait(lambda: live._aw is None and not SP.lst.busy, 10, "fix tempo 120")
list_read()
print("ok  Fix tempo (sequences menu, also while playing): asks the BPM + confirms; every block's +0x20 only, the list")
print("     and the open sequence follow; 'already there' = nothing sent; a block that changed = stop")

# 65. rename to a name another sequence has: refused (the MPC keeps names unique), nothing written
page._ask_name = lambda title, cur: "Chorus"
before = bytes(mpc.seq_blk)
msgs.clear()
page._rename_seq()
settle(0.3)
assert bytes(mpc.seq_blk) == before and any("already called 'Chorus'" in m for m in msgs), msgs
print("ok  rename to 'Chorus' (sequence 07 has it): refused, nothing written")

# 66. the MPC answers 'ok' but ends on another sequence than asked: said in the status + history (never hidden)
real_op = mpc.seq_op


def odd_op(body):
    st, cur = real_op(body)
    mpc._select(30)
    return st, 30


mpc.seq_op = odd_op
logs.clear()
do(1, "New sequence 02")
mpc.seq_op = real_op
assert any("the MPC is on 30 (the app asked for 01)" in m for m in msgs) and any("asked 01" in x for x in logs), (msgs, logs)
print("ok  MPC ends on another sequence than asked: status + history say so")

# ---- 67-70. the first note on a track without notes (a new sequence has none at all)
# 67. go to the empty sequence 01 (NEW in test 64): the MPC's current track is listed anyway (0 notes)
mpc._select(1)
mpc.track = 1
wait(lambda: live.seq and live.seq["addr"] == mpc.seq_addr and not live.reader.busy and 1 in page.rows
     and grid.focus_track == 1, 15, "empty 01 read, its track 01 listed")
assert n_events() == 0 and sorted(page.rows) == [1] and page.rows[1].cnt.text() == "0", sorted(page.rows)
def used(t):
    return blk()[S.TRACK_OFF + S.TRACK_SIZE * t + S.USED_OFF]


assert used(1) == 0 and used(7) == 0 and used(11) == 0    # a new sequence: no track recorded on yet
print("ok  empty sequence: the MPC's track 01 is listed (0 notes, badged, highlighted)")

# 68. nothing highlighted: double-click = the note goes on the MPC's current track
page.tracks.setCurrentRow(-1)
page._focus(None)
page._last_track = 5                                  # an older click elsewhere doesn't win over the MPC's track
grid.snap = 24
pad = 4
grid.scroll_y = 0
grid._clamp()
grid.update()
pt = QPoint(int(grid.x_of(96)) + 3, int(grid.y_of(pad) + grid.row_h / 2))
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, pt)
wait(lambda: not grid.busy and n_events() == 1 and live._sw is None, 10, "first note")
e = S.parse_events(blk()[S.EV_OFF:])[0][0]
assert (e["tick"], e["track"], e["note"]) == (96, 1, L.note_map[pad]), e
in_sync("first note on an empty sequence")
wait(lambda: used(1) == 1 and live._bw is None, 10, "track 01 marked as recorded on")
print(f"ok  double-click with nothing highlighted: first note on the MPC's track 01 (tick 96, pad {pad + 1}), its "
      f"+0x23 byte 0 -> 1 (else the MPC doesn't play it); "
      f"{logs[-1]!r}")

# 69. right-click the track list > Show a track without notes > 07: listed, highlighted, the MPC selects it;
#     double-click adds there; the MPC moving on doesn't drop it (pinned)
shown = []
page._popup = lambda menu, at: shown.append(menu)    # keep the menu to look at (a real one would block)
page._track_menu(QPoint(5, page.tracks.viewport().height() - 3))        # below the rows: empty space
sub = next(a.menu() for a in shown[-1].actions() if a.text().startswith("Show a track"))
bank_a = sub.actions()[0].menu()
item = next(a for a in bank_a.actions() if a.text().startswith("A7 "))
assert item.isEnabled() and not next(a for a in bank_a.actions() if a.text().startswith("A1 ")).isEnabled()
item.trigger()
wait(lambda: 7 in page.rows and grid.focus_track == 7 and not page.sel.busy and mpc.track == 7, 10, "pinned 07")
QTest.mouseDClick(grid, Qt.LeftButton, Qt.NoModifier, QPoint(int(grid.x_of(192)) + 3, int(grid.y_of(pad) + grid.row_h / 2)))
wait(lambda: not grid.busy and n_events() == 2 and live._sw is None, 10, "note on 07")
assert any(x["track"] == 7 and x["tick"] == 192 for x in S.parse_events(blk()[S.EV_OFF:])[0])
in_sync("note on pinned 07")
wait(lambda: used(7) == 1 and live._bw is None, 10, "track 07 marked as recorded on")
empty = 9
page._pin_track(empty)
wait(lambda: empty in page.rows and not page.sel.busy and mpc.track == empty, 10, "pinned 09, selected on the MPC")
mpc.track = 1
wait(lambda: L.mpc_track == 1 and not page.sel.busy, 10, "MPC back on 01")
settle(0.3)
assert empty in page.rows, sorted(page.rows)
page._hide_track(empty)
assert empty not in page.rows and sorted(page.rows) == [1, 7], sorted(page.rows)
print("ok  'Show a track without notes' 07: listed + selected on the MPC, double-click adds there; an empty pinned "
      "track stays when the MPC moves on, 'Hide' takes it away")

# 70. a track whose program's pad -> note table isn't read yet: the add waits for it (right note number)
third = P.DEFAULT_NOTES[2:48] + P.DEFAULT_NOTES[:2]
mpc.add_program("Third_Kit", third)
o = S.TRACK_OFF + S.TRACK_SIZE * 11 + 0x11
mpc.seq_blk[o:o + 16] = b"Third_Kit".ljust(16, b"\0")
page.maps.scanned = False                             # (the name list was read before Third_Kit existed)
page._focus(None)
page.tracks.setCurrentRow(-1)
page.sel_cb.setChecked(False)
mpc.track = 11
wait(lambda: 11 in page.rows and grid.focus_track == 11, 10, "ghost 11")
page._add_note(pad, 288)
wait(lambda: n_events() == 3 and live._sw is None, 15, "add after the program table")
e = next(x for x in S.parse_events(blk()[S.EV_OFF:])[0] if x["track"] == 11)
assert e["note"] == third[pad], (e["note"], third[pad])
in_sync("add on Third_Kit")
wait(lambda: used(11) == 1 and live._bw is None, 10, "track 11 marked as recorded on")
page.sel_cb.setChecked(True)
print(f"ok  empty track 11 plays Third_Kit (not read yet): the add waited for its table, note {third[pad]} "
      f"(Third_Kit's pad {pad + 1})")

# ---- 71. program for a track (right-click a track > Program for track NN): name +0x11, number +0x22 and +0x2B
from PySide6.QtWidgets import QMenu                   # noqa: E402
page.maps.scan()
wait(lambda: page.maps.scanned and not page.maps.busy, 10, "program names")
progs = dict((n, i) for i, n in page.maps.programs())
assert "Other_Kit" in progs and "Third_Kit" in progs, progs
rec7 = S.TRACK_OFF + S.TRACK_SIZE * 7


menus = []                                            # keep the menus alive (else Qt deletes their actions)


def prog_menu(t):
    m = QMenu()
    menus.append(m)
    page._program_menu(m, t)
    return {a.text().split()[0]: a for a in m.actions()}


acts = prog_menu(7)
assert "OFF" in acts and acts["OFF"].isChecked() if blk()[rec7 + 0x11:rec7 + 0x14] == b"OFF" else True
before = blk()
page._set_live(False)
acts["Other_Kit"].trigger()
settle(0.3)
assert blk() == before                                # LIVE EDIT off: nothing written
page._set_live(True)
acts = prog_menu(7)
acts["Other_Kit"].trigger()
wait(lambda: blk()[rec7 + 0x22] == progs["Other_Kit"] and live._bw is None, 10, "program written")
after = blk()
diff = [i - rec7 for i in range(len(after)) if after[i] != before[i]]
assert all(0x11 <= d <= 0x2B for d in diff), [hex(d) for d in diff]
assert after[rec7 + 0x11:rec7 + 0x21] == b"Other_Kit".ljust(16, b"\0") and after[rec7 + 0x2B] == progs["Other_Kit"]
wait(lambda: page.maps.note_map("Other_Kit") is not None and not page.maps.busy, 10, "maps")
settle(0.3)
assert rows(7) == want(7, other_map), "track 07's notes not on Other_Kit's rows"
assert page.rows[7].prog.text() == "Other_Kit" and prog_menu(7)["Other_Kit"].isChecked()
in_sync("program changed")
page._mute_clicked(7, True)                           # our own mute write (+0x29 lies inside the program span)
wait(lambda: blk()[rec7 + 0x29] & S.MUTE_BIT and live._mw is None and live._bw is None, 10, "muted 07")
prog_menu(7)["Third_Kit"].trigger()
wait(lambda: blk()[rec7 + 0x22] == progs["Third_Kit"] and live._bw is None, 10, "program after a mute")
page._mute_clicked(7, False)
wait(lambda: not blk()[rec7 + 0x29] & S.MUTE_BIT and live._mw is None, 10, "unmuted 07")
# 71b. a track never recorded on (+0x23 = 0): giving it a program marks it as used too (else the MPC ignores it)
page._pin_track(12)
wait(lambda: 12 in page.rows and not page.sel.busy, 10, "pinned 12")
rec12 = S.TRACK_OFF + S.TRACK_SIZE * 12
assert blk()[rec12 + S.USED_OFF] == 0
prog_menu(12)["Other_Kit"].trigger()
wait(lambda: blk()[rec12 + 0x22] == progs["Other_Kit"] and live._bw is None, 10, "program on 12")
assert blk()[rec12 + S.USED_OFF] == 1 and live.seq["tracks"][12]["used"] == 1
print("ok  program on never-recorded track 12: +0x23 set to 1 in the same write (like the MPC's Program assign)")

# 72. program of the MPC's CURRENT track: the app re-picks the track (one step away + back) so the MPC loads it
page.sel_cb.setChecked(True)
mpc.page, mpc.trk_field = "MAIN", 0
mpc.track = 7
wait(lambda: L.mpc_track == 7 and grid.focus_track == 7 and not page.sel.busy, 10, "MPC on 07")
seen = []
real_select = page.sel.select
page.sel.select = lambda v, **kw: (seen.append(v), real_select(v, **kw))[1]
prog_menu(7)["Other_Kit"].trigger()
wait(lambda: seen == [8, 7] and not page.sel.busy and mpc.track == 7 and L.mpc_track == 7, 20, "re-picked 07")
page.sel.select = real_select
assert blk()[rec7 + 0x22] == progs["Other_Kit"]
print("ok  program change on the MPC's current track: app re-picked it (08 and back to 07) so the MPC loads it")
prog_menu(7)["OFF"].trigger()
wait(lambda: blk()[rec7 + 0x22] == 0 and blk()[rec7 + 0x2B] == 0 and live._bw is None, 10, "OFF")
assert blk()[rec7 + 0x11:rec7 + 0x21] == b"OFF".ljust(16, b"\0")
print(f"ok  program for track 07: Other_Kit (#{progs['Other_Kit']}) -> name, +0x22, +0x2B written (nothing else), "
      "notes on its rows, list + menu follow; after our own mute too (Third_Kit); OFF -> 'OFF' / 0; LIVE EDIT off = nothing written")

L.stop()
print("ALL OK")
