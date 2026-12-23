"""
test_layout.py - text and layout of the main window (SEQ + TRACK page) against the VIRTUAL MPC, offscreen.

    python test_layout.py

Checks (window sizes from Rufus' screens: 1600x980 default, 1920x1010 maximised, 1366x740 laptop):
    1. top bar line: '1 SysEx event' (not 'events'), the same words in the status line; at 1600 px the note count
       is readable (no 'live · 37 not…'), the full text is in the tooltip; at 1920 the whole line
    2. TRACKS help wraps inside its column (nothing runs off the right edge)
    3. 740 px high: the help gives its room to the list (every track visible), still in the TRACKS tooltip
    4. minimum window width <= 1340 px (a 1366 screen); the bar keeps its full labels from 1600 px on
    5. PADS: the program is named once; maximised, sliders / Tune box keep a sensible width
    6. notes past the end of the sequence: counted in the top bar ('N past the end' + tooltip), Tab / Shift+Tab and
       Ctrl+A skip them, nothing deleted
    7. MPC on an unused sequence number: bars / BPM boxes blank ('—') and greyed, values back afterwards
    8. help (?): SEQ + TRACK part up to date (no 'not tested' mute note, PADS / Card → PC / piano roll ...), one line
       per bullet (no hard breaks inside), the DAW one short line
    9. demo data: kick / snare on A01 KICK_01 / A02 SNARE_02; every demo sequence's notes inside its own bars, with
       programs on its tracks
"""
import os
import struct
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt, QStandardPaths
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QSlider

QStandardPaths.setTestModeEnabled(True)
import link as LK
import protocol as P
import seqread as S
import seqlist as SL

app = QApplication(sys.argv)
made = []
_orig = LK.VirtualTransport


class Spy(_orig):
    def __init__(self):
        super().__init__()
        made.append(self.mpc)


LK.VirtualTransport = Spy


def wait(cond, what, secs=15.0):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError("timeout: " + what)


def settle(secs):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        time.sleep(0.005)


from duncehat import MainWindow                      # noqa: E402
from progedit import SLIDER_MAX_W, TUNE_MAX_W        # noqa: E402
from theme import STYLESHEET                         # noqa: E402

app.setStyleSheet(STYLESHEET)
win = MainWindow(demo=True)
win.show()
win.set_mode(1)
page, live = win.seqpage, win.seqpage.live
grid = page.grid
wait(lambda: win.link.connected and made, "link up")
mpc = made[-1]
wait(lambda: live.seq is not None and page.state.text().startswith("live"), "sequence read")
settle(0.5)


def shown(label):
    """What a FitLabel shows right now (text() = the full text)."""
    return QLabel.text(label)


def size(w, h):
    win.resize(w, h)
    settle(0.4)


# ---- 1. the top bar line
# Qt's offscreen plugin on WINDOWS (what the duncehat MCP's run_tests uses) draws text about 2x wider than the real
# Windows app and Linux offscreen do (measured 2026-12-23: this line 672 px there, 309 px here and ~ the same in the
# real app), while frames and padding grow only ~1.3x. Window sizes in px then mean nothing, so the checks that are
# about pixels (what fits at 1366 / 1600 / 1920, the minimum width, 740 px high) are skipped there; the rest runs.
REF_LINE = "live · 37 notes · 4 tracks · ⚠ 1 SysEx event (not shown)"
FAKE_METRICS = page.state.fontMetrics().horizontalAdvance(REF_LINE) > 1.5 * 309
if FAKE_METRICS:
    print(f"note: text drawn {page.state.fontMetrics().horizontalAdvance(REF_LINE) / 309:.1f}x wider than real "
          f"screens ({QApplication.platformName()} on {sys.platform}): pixel checks skipped, run on Linux or look "
          "at the real app")

size(1920, 1010)
full = page.state.text()
assert "1 SysEx event (not shown)" in full and "events" not in full.split("SysEx")[1], full
assert page.state.toolTip().startswith(full), (page.state.toolTip(), full)
assert FAKE_METRICS or shown(page.state) == full, (shown(page.state), full)
page._rebuild()                                      # the status line says it again on a rebuild
assert "DemoSeq01: ⚠ 1 SysEx event (not shown)" in win.info.text(), win.info.text()
size(1600, 980)
s = shown(page.state)
if not FAKE_METRICS:
    assert win.width() == 1600, win.width()
    assert s.startswith(f"{len(live.seq['notes'])} notes") or f" {len(live.seq['notes'])} notes" in s, s
    assert "…" not in s, s
print(f"ok  1. top bar: '1 SysEx event' (singular), same words in the status line; 1600 px shows {s!r}, "
      f"1920 the whole line, tooltip = full text")

# ---- 2. TRACKS help wraps inside its column
hint = page.hint
assert hint.wordWrap() and hint.isVisible()
assert hint.width() <= hint.parentWidget().width(), (hint.width(), hint.parentWidget().width())
assert hint.heightForWidth(hint.width()) <= hint.height() + 1, (hint.heightForWidth(hint.width()), hint.height())
print(f"ok  2. TRACKS help wraps in its column ({hint.width()} px wide, {hint.height()} px high)")

# ---- 3. 740 px high: the list gets every track, the help hides (and lives on in the TRACKS tooltip)
size(1366, 740)
lst = page.tracks
settle(0.3)
if not FAKE_METRICS:
    assert not hint.isVisible(), "help still shown at 740 px"
last = lst.visualItemRect(lst.item(lst.count() - 1))
assert last.bottom() <= lst.viewport().height(), (last, lst.viewport().height())
heading = next(w for w in page.findChildren(QLabel) if w.text() == "TRACKS")
assert heading.toolTip() == hint.text()
size(1600, 980)
if not FAKE_METRICS:
    assert hint.isVisible()
print(f"ok  3. 740 px high: help hidden, all {lst.count()} tracks in view; back at 980 px it's shown again")

# ---- 4. minimum width; the full bar from 1600 on
mw = win.minimumSizeHint().width()
size(1366, 740)
lvl1366 = page.topbar.level
if FAKE_METRICS:                                     # only: the tightest level is used when it is too narrow
    assert lvl1366 == page.topbar.levels - 1 or win.width() >= mw, (lvl1366, win.width(), mw)
else:
    assert mw <= 1340, mw
    assert win.width() == 1366 and page.topbar.level >= 3, (win.width(), page.topbar.level)
    assert str(len(live.seq["notes"])) in shown(page.state), shown(page.state)
    size(1600, 980)
    assert page.topbar.level <= 1 and page.again_btn.text() == "↻  Read again" and "LIVE EDIT: O" in page.writes.text()
    size(1920, 1010)
    assert page.topbar.level == 0 and page.topbar.layout().spacing() == 8
print(f"ok  4. minimum width {mw} px; 1366 = short labels (level {lvl1366}), 1600 = full labels, "
      "1920 = as designed")

# ---- 5. PADS panel
pads = page.pads
wait(lambda: pads.live.prog_name, "program read")
settle(0.3)
texts = [pads.state.text(), pads.context.text()]
assert sum(pads.live.prog_name in t for t in texts) == 1, texts
assert all(s_.width() <= SLIDER_MAX_W for s_ in pads.findChildren(QSlider))
assert pads.ctrl["tune"].width() <= TUNE_MAX_W
assert max(b.geometry().right() for b in pads.pad_btns) < pads.ctrl["attack"].geometry().left()
print(f"ok  5. PADS: program named once ({texts}); maximised: sliders {pads.ctrl['attack'].width()} px, "
      f"Tune {pads.ctrl['tune'].width()} px")

# ---- 6. notes past the end
n0 = len(live.seq["notes"])
ev0 = bytes(mpc.seq_blk)
struct.pack_into("<H", mpc.seq_blk, S.BARS_OFF, 1)    # shortened on the MPC itself: bar 2's notes stay in memory
wait(lambda: live.seq and live.seq["bars"] == 1, "re-read after the length change")
settle(0.3)
past = sum(1 for e in live.seq["notes"] if e["tick"] >= 384)
assert past and live.past_end() == past and len(live.seq["notes"]) == n0
assert f"{n0} notes · {past} past the end" in page.state.text(), page.state.text()
assert "doesn't play them" in page.state.toolTip(), page.state.toolTip()
page._overview(True)
grid.setFocus()
seen = set()
for _ in range(n0 + 2):
    QTest.keyClick(grid, Qt.Key_Tab)
    seen |= {n.tick for n in grid.selected()}
for _ in range(4):
    QTest.keyClick(grid, Qt.Key_Backtab)
    seen |= {n.tick for n in grid.selected()}
assert seen and max(seen) < 384, sorted(seen)
QTest.keyClick(grid, Qt.Key_A, Qt.ControlModifier)
assert grid.sel and all(n.tick < 384 for n in grid.selected())
grid.sel = set()
assert bytes(mpc.seq_blk[S.EV_OFF:]) == ev0[S.EV_OFF:], "notes changed"
struct.pack_into("<H", mpc.seq_blk, S.BARS_OFF, 2)
wait(lambda: live.seq and live.seq["bars"] == 2, "back to 2 bars")
wait(lambda: "past the end" not in page.state.text(), "past the end gone")
print(f"ok  6. 1 bar with notes in bar 2: '{n0} notes · {past} past the end' + tooltip; Tab / Shift+Tab / Ctrl+A "
      "skip them; nothing deleted")

# ---- 7. unused sequence number: blank boxes
assert page.bars_box.isEnabled() and page.bars_box.text() == "2 bars"
mpc._select(5)                                       # like turning the wheel to an unused number on the MPC
wait(lambda: live.seq is None, "app sees no sequence")
settle(0.2)
assert not page.bars_box.isEnabled() and not page.tempo_box.isEnabled()
assert page.bars_box.text() == "—" and page.tempo_box.text() == "—", (page.bars_box.text(), page.tempo_box.text())
mpc._select(1)
wait(lambda: live.seq is not None and live.seq["name"] == "DemoSeq01", "back on 01")
settle(0.2)
assert page.bars_box.text() == "2 bars" and page.tempo_box.text() == "92.0 bpm" and page.bars_box.isEnabled()
print("ok  7. unused sequence: bars / BPM show '—', greyed; back on 01: '2 bars', '92.0 bpm'")

# ---- 8. help text
h = win.help_text()
from PySide6.QtCore import QTimer                    # noqa: E402
from PySide6.QtWidgets import QMessageBox            # noqa: E402
box_size = []


def close_box():
    b = next(w for w in app.topLevelWidgets() if isinstance(w, QMessageBox) and w.isVisible())
    box_size.append(b.size())
    b.done(0)


QTimer.singleShot(500, close_box)
win.show_help()
assert box_size and (FAKE_METRICS or box_size[0].height() <= 720 and box_size[0].width() <= 1340), box_size
assert "not tested" not in h and "L1–L12" not in h and "Ctrl+Z / Ctrl+Y" not in h
for want in ("LIVE EDIT", "piano roll", "12 LEVELS", "SEQUENCES", "Fix tempo", "S = solo", "PADS", "Card → PC",
             "double-click = add", "M = mute"):
    assert want in h, want
lines = h.split("\n")
assert not any(ln.startswith(" ") for ln in lines), [ln for ln in lines if ln.startswith(" ")]
daw = [ln for ln in lines if "DAW" in ln and "Ctrl+5" not in ln]
assert len(daw) == 1 and len(daw[0]) < 60, daw
print(f"ok  8. help: SEQ + TRACK up to date, {len(lines)} lines, no hard breaks inside a bullet, DAW = {daw[0]!r}; "
      f"box {box_size[0].width()} x {box_size[0].height()} (fits a 1366 x 740 screen)")

# ---- 9. demo data
t1 = sorted({n.pad for n in grid.pat.notes.values() if n.track == 1})
assert t1 == [0, 1], t1                              # A01 KICK_01, A02 SNARE_02
for blk in mpc.blocks():
    h_ = S.parse_header(bytes(blk[:S.HEAD_LEN]))
    notes = S.parse_events(bytes(blk[S.EV_OFF:]))[0]
    assert all(e["tick"] < h_["bars"] * 384 for e in notes), h_["name"]
    for t in {e["track"] for e in notes}:
        o = S.TRACK_OFF + S.TRACK_SIZE * t
        prog = bytes(blk[o + 0x11:o + 0x21]).split(b"\0")[0]
        assert prog and prog != b"OFF", (h_["name"], t, prog)
print(f"ok  9. demo: track 01 = A01 / A02; {len(mpc.blocks())} demo sequences, notes inside their bars, programs set")

win.close()
print("ALL OK")
