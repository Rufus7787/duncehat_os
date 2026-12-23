"""
test_tracklist.py - the track list and the pad rows of SEQ + TRACK, against the VIRTUAL MPC (no hardware, no window).

    python test_tracklist.py

Checks:
    1. right-click on a track row = the menu only: the MPC stays on its track (nothing sent), the highlight stays;
       the menu acts on the right-clicked row (Program for track NN writes THAT track; no re-pick of the MPC's
       track); Program for the MPC's own track (right-clicked) still re-picks it
    2. history: a track select from the app = ONE line that says which track ("TRACK → Track 03"); the re-pick after
       a program change = one line too
    3. tracks without notes: the MPC's empty track stays listed when the MPC moves on after a while (or after you
       clicked it); one the MPC only passed goes again; a track whose last note you removed stays after a re-read;
       another sequence starts afresh
    4. the note count in a row has room for its digits ("5560"), the M / S buttons stay in sight in a narrow list,
       the program line stays
    5. Fold: removing a pad's last note doesn't fold its row away (the rows below don't move); the first note on an
       empty highlighted track doesn't fold the other 47 rows away; Fold off / on tidies up
    6. the 48 button: the whole track table is read once per sequence; with 48 off an empty track that is set up
       on the MPC (own name, program, MIDI channel) is listed, a plain one isn't; 48 on lists all 48 (empty ones
       dimmed, the top bar still counts tracks with notes), a re-read keeps them; 48 off goes back without pinning
       what 48 showed; the track menu has no "Show a track without notes" while 48 is on
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt, QPoint, QStandardPaths
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

QStandardPaths.setTestModeEnabled(True)
import link as LK
import protocol as P
import seqread as S
from theme import STYLESHEET

app = QApplication(sys.argv)
app.setStyleSheet(STYLESHEET)                        # the real fonts: the count's room depends on them (check 4)
made = []
_orig_vt = LK.VirtualTransport


class SpyTransport(_orig_vt):
    def __init__(self):
        super().__init__()
        made.append(self.mpc)


LK.VirtualTransport = SpyTransport
import seqtrack                                      # noqa: E402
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
sent, msgs, logs = [], [], []
L.sent.connect(sent.append)
page.message.connect(msgs.append)
page.logged.connect(logs.append)
L.start()
page.show()
live, grid = page.live, page.grid
wait(lambda: made and L.connected, what="link up")
mpc = made[0]
wait(lambda: live.seq is not None, 15, "sequence read")
settle(0.3)


def blk():
    return bytes(mpc.seq_blk)


def rec_off(t):
    return S.TRACK_OFF + S.TRACK_SIZE * t


def row_index(num):
    return next(i for i in range(page.tracks.count()) if page.tracks.item(i).data(Qt.UserRole) == num)


def current_num():
    it = page.tracks.currentItem()
    return it.data(Qt.UserRole) if it else None


def mpc_on(t):
    mpc.page, mpc.trk_field = "MAIN", 0
    mpc.track = t
    wait(lambda: L.mpc_track == t and grid.focus_track == t and not page.sel.busy, 10, f"MPC on {t:02d}")
    settle(0.2)


shown = []
page._popup = lambda menu, at: shown.append(menu)    # keep the menu to look at (a real one would block)


def right_click(num):
    """Like the mouse: right press on the row's name label (QListWidget would make it current), the context menu
    event, right release."""
    lbl = page.rows[num].name
    pos = lbl.rect().center()
    QTest.mousePress(lbl, Qt.RightButton, Qt.NoModifier, pos)
    QApplication.sendEvent(lbl, QContextMenuEvent(QContextMenuEvent.Mouse, pos, lbl.mapToGlobal(pos)))
    QTest.mouseRelease(lbl, Qt.RightButton, Qt.NoModifier, pos)
    settle(0.05)
    return shown[-1]


def right_click_win(num):
    """The same through the window (Qt makes the context menu event itself, as on the real screen). Only once per
    test: QTest's own timestamps make a second right press there look like a double-click."""
    lbl = page.rows[num].name
    win, wp = page.window().windowHandle(), lbl.mapTo(page.window(), lbl.rect().center())
    QTest.mousePress(win, Qt.RightButton, Qt.NoModifier, wp)
    QTest.mouseRelease(win, Qt.RightButton, Qt.NoModifier, wp)
    settle(0.05)
    return shown[-1]


def left_click(num):
    lbl = page.rows[num].name
    QTest.mouseClick(lbl, Qt.LeftButton, Qt.NoModifier, lbl.rect().center())


listed = sorted(page.rows)
assert len(listed) >= 3, listed
a, b = listed[0], listed[2]

# ---- 1. right-click = menu only
mpc_on(a)
sent.clear()
n_menus = len(shown)
menu = right_click_win(b)
settle(1.0)
assert len(shown) == n_menus + 1 and menu.actions()[0].text() == f"Rename track {b:02d}…", \
    [x.text() for x in menu.actions()]
assert not page.sel.busy and mpc.track == a and L.mpc_track == a, (mpc.track, L.mpc_track, sent)
assert not any(x.startswith("TRACK") for x in sent), sent
assert grid.focus_track == a and current_num() == a, (grid.focus_track, current_num())
print(f"ok  right-click track {b:02d} (MPC on {a:02d}): menu for {b:02d}, nothing sent, MPC + highlight stay on {a:02d}")

# the menu's Program acts on the right-clicked row, the MPC's track stays
mpc.add_program("Other_Kit", P.DEFAULT_NOTES[1:48] + P.DEFAULT_NOTES[:1])
page.maps.scanned = False                             # (the names were read before Other_Kit existed)
page.maps.scan()
wait(lambda: page.maps.scanned and not page.maps.busy, 10, "program names")
progs = dict((n, i) for i, n in page.maps.programs())
page._set_live(True)
seen = []
real_select = page.sel.select
page.sel.select = lambda v, log=True: (seen.append(v), real_select(v, log))[1]
sub = next(x.menu() for x in right_click(b).actions() if x.text() == f"Program for track {b:02d}")
next(x for x in sub.actions() if x.text().startswith("Other_Kit")).trigger()
wait(lambda: blk()[rec_off(b) + 0x22] == progs["Other_Kit"] and live._bw is None, 10, "program written")
settle(0.8)
assert blk()[rec_off(a) + 0x22] != progs["Other_Kit"] and seen == [] and mpc.track == a and L.mpc_track == a
print(f"ok  right-click {b:02d} > Program > Other_Kit: track {b:02d}'s record written, MPC stays on {a:02d}, no re-pick")

# Program for the MPC's own track (right-clicked): still re-picks it (one step away and back)
sent.clear()
sub = next(x.menu() for x in right_click(a).actions() if x.text() == f"Program for track {a:02d}")
next(x for x in sub.actions() if x.text().startswith("Other_Kit")).trigger()
wait(lambda: seen == [a + 1, a] and not page.sel.busy and mpc.track == a and L.mpc_track == a, 20, "re-picked")
page.sel.select = real_select
assert blk()[rec_off(a) + 0x22] == progs["Other_Kit"]
picks = [x for x in sent if x.startswith("TRACK")]
assert picks == [f"TRACK → Track {a:02d}"], picks
print(f"ok  right-click {a:02d} (the MPC's track) > Program: re-picked ({a + 1:02d} and back); history: {picks}")

# ---- 2. one history line per track select, with the track number
sent.clear()
left_click(b)
wait(lambda: mpc.track == b and L.mpc_track == b and not page.sel.busy, 10, "select on the MPC")
settle(0.5)
picks = [x for x in sent if x.startswith("TRACK")]
assert picks == [f"TRACK → Track {b:02d}"], sent
assert grid.focus_track == b
print(f"ok  click track {b:02d}: MPC selects it; history: {picks} (once, with the track)")
live.rename_track(b, "Snare")
wait(lambda: live.seq["tracks"][b]["name"] == "Snare" and live._bw is None, 10, "renamed")
assert page.sel.describe(b) == f"Track {b:02d} (Snare)", page.sel.describe(b)
print(f"ok  a named track says so: {page.sel.describe(b)!r}")

# ---- 3. tracks without notes
mpc_on(a)
page.GHOST_KEEP = 0.5
empty1, empty2, empty3 = [t for t in range(1, 49) if t not in page.rows][:3]
mpc.track = empty1                                    # the MPC goes to an empty track and stays there a while
wait(lambda: empty1 in page.rows and grid.focus_track == empty1, 10, "empty track listed (ghost)")
settle(0.8)
mpc_on(a)
settle(0.3)
assert empty1 in page.rows, sorted(page.rows)
print(f"ok  MPC stayed on empty track {empty1:02d}, then moved on: {empty1:02d} stays listed")
page.GHOST_KEEP = 60
mpc.track = empty2                                    # only passing by (the wheel turning on)
wait(lambda: empty2 in page.rows, 10, "passing ghost listed")
mpc_on(a)
wait(lambda: empty2 not in page.rows, 5, "passing ghost gone")
print(f"ok  the MPC only passed empty track {empty2:02d}: gone again")
mpc.track = empty3                                    # this one you click in the list: stays
wait(lambda: empty3 in page.rows and grid.focus_track == empty3, 10, "ghost 3")
page.sel_cb.setChecked(False)
left_click(empty3)
mpc_on(a)
settle(0.3)
assert empty3 in page.rows, sorted(page.rows)
print(f"ok  empty track {empty3:02d} clicked in the list: stays listed after the MPC moves on")
page._hide_track(empty3)
assert empty3 not in page.rows
# a track whose last note is removed stays (also after a re-read of the sequence)
counts = {t: sum(n["track"] == t for n in live.seq["notes"]) for t in page.rows}
small = min((t for t in counts if counts[t] and t != a), key=lambda t: counts[t])
mine = [n for n in grid.pat.notes.values() if n.track == small]
page._focus(small)
page._delete_notes(mine)
wait(lambda: not grid.busy and live._sw is None and not any(n["track"] == small for n in live.seq["notes"]), 15,
     "removed")
assert small in page.rows and page.rows[small].cnt.text() == "0"
r0 = live.reader.gen
live.read()
wait(lambda: live.reader.gen > r0 and not live.reader.busy, 15, "re-read")
settle(0.3)
assert small in page.rows and empty1 in page.rows and page.rows[small].cnt.text() == "0", sorted(page.rows)
mpc_on(small)
mpc_on(a)
assert small in page.rows
print(f"ok  removed all {len(mine)} notes of track {small:02d}: still listed (0 notes), also after a re-read and "
      f"after the MPC moves")
page.sel_cb.setChecked(True)

# ---- 4. the note count has room; the buttons stay in sight in a narrow list
orig_row = seqtrack.TrackRow
seqtrack.TrackRow = lambda num, tr, count, m, s_: orig_row(num, tr, 5560 if num == a else count, m, s_)
page.tracks.setFixedWidth(190)
page._fill_tracks()
seqtrack.TrackRow = orig_row
page._focus(a)
settle(0.3)
vp = page.tracks.viewport()
for num, row in page.rows.items():
    c = row.cnt
    need = c.fontMetrics().horizontalAdvance(c.text())
    assert c.width() >= need, (num, c.text(), c.width(), need)
    assert c.geometry().right() < row.mute.geometry().left(), (num, c.geometry(), row.mute.geometry())
    right = row.solo.mapTo(vp, row.solo.rect().bottomRight()).x()
    assert right < vp.width(), (num, right, vp.width())
    assert row.prog.isVisible() and row.prog.height() >= row.prog.fontMetrics().height() - 2 and \
        row.prog.geometry().bottom() <= row.height(), (num, row.prog.geometry(), row.height())
assert page.rows[a].cnt.text() == "5560"
page.tracks.grab().save("/tmp/tracklist_narrow.png")
page.tracks.setMinimumWidth(0)
page.tracks.setMaximumWidth(16777215)
page._fill_tracks()
page._focus(a)
print(f"ok  count '5560' gets {page.rows[a].cnt.fontMetrics().horizontalAdvance('5560')}+ px, M / S in sight in a "
      "190 px list, program line shown")

# ---- 5. Fold: rows you saw stay while you edit
assert page.fold_btn.isChecked() and grid.fold
page._focus(a)
grid.scroll_y = 0
grid._clamp()
settle(0.1)
mine = [n for n in grid.pat.notes.values() if n.track == a]
pads = sorted({n.pad for n in mine})
lone = next((p for p in pads if sum(n.pad == p for n in mine) == 1 and p != pads[-1]), None)
if lone is None:                                      # no pad with one note: make one (remove all but one there)
    lone = pads[0]
    extra = [n for n in mine if n.pad == lone][1:]
    page._delete_notes(extra)
    wait(lambda: not grid.busy and live._sw is None, 15, "thinned")
    page.fold_btn.setChecked(False)
    page.fold_btn.setChecked(True)
y0 = {p: grid.y_of(p) for p in range(48) if not grid.is_hidden(p)}
assert lone in y0 and len(y0) >= 2, y0
victim = next(n for n in grid.pat.notes.values() if n.track == a and n.pad == lone)
page._delete_notes([victim])
wait(lambda: not grid.busy and live._sw is None, 15, "last note of the row removed")
settle(0.1)
assert not any(n.track == a and n.pad == lone for n in grid.pat.notes.values())
y1 = {p: grid.y_of(p) for p in range(48) if not grid.is_hidden(p)}
assert y1 == y0, (sorted(y0.items()), sorted(y1.items()))
print(f"ok  Fold: last note of pad row {lone + 1} removed: the row stays, no row moved")
page.fold_btn.setChecked(False)
page.fold_btn.setChecked(True)
assert grid.is_hidden(lone) and lone not in {n.pad for n in grid.pat.notes.values() if n.track == a}
print("ok  Fold off / on: that empty row folds away now")

# first note on an empty highlighted track: the 48 rows stay
e = next(t for t in range(1, 49) if t not in page.rows)
page._pin_track(e)
wait(lambda: e in page.rows and grid.focus_track == e and not page.sel.busy, 10, "pinned empty track")
settle(0.2)
y0 = {p: grid.y_of(p) for p in range(48) if not grid.is_hidden(p)}
assert len(y0) == 48, len(y0)
n0 = len(live.seq["notes"])
page._add_note(5, 96)
wait(lambda: not grid.busy and live._sw is None and len(live.seq["notes"]) == n0 + 1, 15, "first note")
settle(0.1)
y1 = {p: grid.y_of(p) for p in range(48) if not grid.is_hidden(p)}
assert y1 == y0, (len(y0), len(y1))
page.fold_btn.setChecked(False)
page.fold_btn.setChecked(True)
assert sum(not grid.is_hidden(p) for p in range(48)) == 1
print(f"ok  first note on empty track {e:02d}: all 48 rows stay (none moved); Fold off / on: its one row")

# ---- 3b. another sequence: the kept empty tracks go (its own tracks)
page._rebuilt_name = "(another sequence)"            # like after a sequence switch: the next read starts afresh
r0 = live.reader.gen
live.read()
wait(lambda: live.reader.gen > r0 and not live.reader.busy, 15, "read as another sequence")
wait(lambda: page._table_name == live.seq["name"], 15, "its track table")   # (37 reads with v18: often in 0.3 s)
settle(0.3)
# not carried over = not pinned any more; a track that is SET UP on the MPC is listed anyway (48 off, check 6):
# the demo's tracks 01-04 have program Demo_Kit, so `small` may come back for that reason (not as a kept one)
assert not page._pinned, page._pinned
for t in (empty1, small):
    has_notes = any(n["track"] == t for n in live.seq["notes"])
    assert (t in page.rows) == (has_notes or page._set_up(t, page._table.get(t, {}))), (t, sorted(page.rows))
print("ok  another sequence: the kept empty tracks are not carried over (only tracks set up on the MPC are listed)")

# ---- 6. the 48 button
def reread_as_other():
    page._rebuilt_name = "(another sequence)"
    r0 = live.reader.gen
    live.read()
    wait(lambda: live.reader.gen > r0 and not live.reader.busy, 15, "read as another sequence")
    wait(lambda: page._table_name == live.seq["name"] and live._tr is None, 15, "track table read")
    settle(0.3)


mpc_on(a)
notes_t = {n["track"] for n in live.seq["notes"]}
named, plain, midi = [t for t in range(1, 49) if t not in notes_t and t != a][-3:]
b = bytearray(mpc.seq_blk)
b[rec_off(named):rec_off(named) + 16] = b"Bassline".ljust(16, b"\0")
b[rec_off(midi) + 0x24], b[rec_off(midi) + 0x25] = 1, 3                  # MIDI track on channel 3, no notes
for t in (named, plain, midi):
    assert bytes(b[rec_off(t) + 0x11:rec_off(t) + 0x14]) == b"OFF", t
mpc.seq_blk[:] = b
reread_as_other()
assert len(page._table) == 48 and page.all48_btn.isChecked() is False
assert named in page.rows and midi in page.rows and plain not in page.rows, sorted(page.rows)
assert page.rows[named].cnt.text() == "0" and "font-weight: normal" in page.rows[named].name.styleSheet()
assert page.rows[named].empty and not page.rows[a].empty
print(f"ok  48 off: set-up empty tracks listed (named {named:02d}, MIDI {midi:02d}), plain {plain:02d} not")
used_rows = sorted(page.rows)
top = live.live_text()
page.all48_btn.setChecked(True)
settle(0.2)
assert sorted(page.rows) == list(range(1, 49)), sorted(page.rows)
assert page.live.live_text() == top, (top, live.live_text())          # 'N tracks' = tracks with notes
assert page.rows[plain].empty and "font-weight: normal" in page.rows[plain].name.styleSheet()
assert "font-weight: bold" in page.rows[a].name.styleSheet()
r0 = live.reader.gen
live.read()                                          # a re-read of the same sequence: still all 48
wait(lambda: live.reader.gen > r0 and not live.reader.busy, 15, "re-read in 48")
settle(0.3)
assert sorted(page.rows) == list(range(1, 49)), sorted(page.rows)
shown.clear()
right_click(plain)
menu = shown[-1]
assert not any("Show a track without notes" in x.text() for x in menu.actions()), [x.text() for x in menu.actions()]
assert not any("Hide track" in x.text() for x in menu.actions())
menu.close()
print(f"ok  48 on: all 48 listed (empty ones dimmed), top bar unchanged ({top!r}), kept after a re-read, "
      f"no 'Show a track without notes'")
page.all48_btn.setChecked(False)
settle(0.2)
assert sorted(page.rows) == used_rows, (sorted(page.rows), used_rows)
print("ok  48 off again: back to the tracks in use (nothing pinned by 48)")
page.all48_btn.setChecked(True)                      # 48 stays on for another sequence: its table is read too
reread_as_other()
assert sorted(page.rows) == list(range(1, 49)), sorted(page.rows)
page.all48_btn.setChecked(False)
settle(0.2)
print("ok  48 on + another sequence: its table read, all 48 listed")

L.stop()
print("ALL OK")
