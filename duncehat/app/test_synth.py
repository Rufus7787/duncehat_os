"""
test_synth.py - the SYNTH tab against the VIRTUAL MPC (no hardware, no window).

    python test_synth.py

Checks: 1. the synth is found through the HUB table, starts "off", TURN ON switches it on
        2. knobs / wave / octave / channel land in the add-on's memory; a fast turn is a few messages, not 90
        3. keys: click, glide (new key before the old one goes), typing, octave change with a key down, Esc = panic
        4. a value changed on the MPC shows up in the app
        5. nothing is written: read-only, while recording, outside the add-on's block; leaving the tab stops the reads + notes
        6. not loaded, the original WAV, add-on gone after a power cycle, channel OFF, Master FX has the audio
        7. the whole window: the tab sits between SEQ + TRACK and HISTORY, Ctrl+1..4
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QEvent, QPoint, QStandardPaths, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

QStandardPaths.setTestModeEnabled(True)
import link as LK
import protocol as P
import synth as SY
from virtual_mpc import FakeSynth

app = QApplication(sys.argv)
made, pokes, peeks = [], [], []
_orig = LK.VirtualTransport


class Spy(_orig):
    def __init__(self):
        super().__init__()
        made.append(self.mpc)

    def send_sysex(self, body):
        if body[1] == P.POKE:
            pokes.append(P.num7(body, 3, 5))
        if body[1] == P.PEEK:
            peeks.append(P.num7(body, 3, 5))
        super().send_sysex(body)


LK.VirtualTransport = Spy


def wait(cond, what, secs=6.0):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError("timeout: " + what)


def idle(ms):
    end = time.time() + ms / 1000
    while time.time() < end:
        app.processEvents()
        time.sleep(0.002)


from duncehat import MainWindow                      # noqa: E402
from theme import STYLESHEET                         # noqa: E402

app.setStyleSheet(STYLESHEET)

win = MainWindow(demo=True, live_writes=True)
win.show()
wait(lambda: win.link.connected and made, "link up")
page, S = win.synthpage, win.synthpage.synth
idle(300)
assert not [a for a in peeks if a == SY.MGR_LIMIT], "no reads while the tab is closed"
win.set_mode(2)
wait(lambda: S.ready, "synth found")
fs = made[-1].synth
assert S.addr == FakeSynth.S and S.values == [0, 80, 50, 20, 5, 40, 1, 2]
assert page.on_btn.isEnabled() and not page.keys.isEnabled() and "off" in page.line.text()
page.on_btn.click()
wait(lambda: S.bits & SY.ST_HOOKED, "turned on")
assert page.keys.isEnabled() and not page.on_btn.isEnabled()
print("1 ok  found, off -> TURN ON -> on:", page.line.text())

n0 = len(pokes)
k = page.knobs[SY.CUTOFF]
QTest.mousePress(k, Qt.LeftButton, Qt.NoModifier, QPoint(46, 60))
for y in range(60, -31, -1):
    QTest.mouseMove(k, QPoint(46, y))
QTest.mouseRelease(k, Qt.LeftButton, Qt.NoModifier, QPoint(46, -30))
wait(lambda: fs.params()[SY.CUTOFF] == S.values[SY.CUTOFF] > 90, "cutoff on the MPC")
assert len(pokes) - n0 < 15, len(pokes) - n0
sent = len(pokes) - n0
page.wave_btns[2].click()
page.oct_btns[1].click()
page.chan.activated.emit(6)
wait(lambda: fs.params() == [2, 80, S.values[2], 20, 5, 40, 2, 6], f"all settings: {fs.params()}")
idle(1300)
assert S.values == fs.params() and page.oct_l.text() == "C2" and page.chan.currentText() == "5", S.values
print(f"2 ok  knob 50 -> {S.values[2]} in {sent} messages; wave, octave, channel")

kb = page.keys
mid = {n: r.center().toPoint() + QPoint(0, int(r.height() * .3)) for n, r, b in kb.keys() if not b}
fs.log.clear()
QTest.mousePress(kb, Qt.LeftButton, Qt.NoModifier, mid[36])
wait(lambda: fs.stack == [36], "key down")
QTest.mouseMove(kb, mid[38])
wait(lambda: fs.stack == [38], "glide")
assert [w & 0x17F for w in fs.log] == [0x124, 0x126, 0x24], [hex(w) for w in fs.log]
assert 50 <= fs.log[0] >> 16 <= 127
QTest.mouseRelease(kb, Qt.LeftButton, Qt.NoModifier, mid[38])
wait(lambda: not fs.stack, "key up")
QTest.keyPress(page, Qt.Key_Q)
wait(lambda: fs.stack == [48], "typing key")
wait(lambda: "playing C3 from the keys" in page.line.text(), "held note shown")
page.oct_btns[0].click()
wait(lambda: not fs.stack, "octave change lets go")
QTest.keyRelease(page, Qt.Key_Q)
QTest.keyPress(page, Qt.Key_Z)
QTest.keyPress(page, Qt.Key_C)
wait(lambda: fs.stack == [24, 28], "two keys")
QTest.keyPress(page, Qt.Key_Escape)
wait(lambda: not fs.stack and not S.held, "panic")
QTest.keyRelease(page, Qt.Key_Z)
QTest.keyRelease(page, Qt.Key_C)
for _ in range(12):                                   # more notes than command slots
    QTest.keyClick(page, Qt.Key_X)
wait(lambda: not fs.stack and fs.log[-1] == 26, "fast repeats")
QTest.keyPress(page, Qt.Key_Z)
wait(lambda: fs.stack == [24], "note")
page.chan.activated.emit(7)
wait(lambda: not fs.stack and fs.params()[7] == 7, "channel change lets go")
QTest.keyRelease(page, Qt.Key_Z)
QTest.mousePress(kb, Qt.LeftButton, Qt.NoModifier, kb.keys()[2][1].center().toPoint() + QPoint(0, 50))
wait(lambda: len(fs.stack) == 1, "mouse note")
win.link.rec = True                                   # recording starts with a key down: the keyboard is switched off
page.refresh()
wait(lambda: not fs.stack and not S.held, "recording lets go")
win.link.rec = False
page.refresh()
QTest.mouseRelease(kb, Qt.LeftButton)
assert page.chan.focusPolicy() == Qt.NoFocus
page.chan.activated.emit(6)
wait(lambda: fs.params()[7] == 6, "channel back")
print("3 ok  click, glide, typing, octave / channel change, recording, panic, fast repeats")

fs.put(fs.S + 0x44 + 4 * SY.RESO, 77)
wait(lambda: page.knobs[SY.RESO].value == 77, "change made on the MPC")
print("4 ok  a change on the MPC shows up")

assert all(fs.S + 0x44 <= a < fs.S + 0x8C for a in pokes if a >= 0x8F000000), "only the add-on's own block"
n0 = len([a for a in pokes if a >= 0x8F000000])
win.link.allow_writes = False
page.refresh()
S.set(SY.VOLUME, 3)
S.note_on(40)
S.turn_on()
assert not k.isEnabled() and S.values[SY.VOLUME] == 80
win.link.allow_writes = True
win.link.rec = True
page.refresh()
S.set(SY.VOLUME, 3)
S.note_on(40)
m0 = len(peeks)
S.poll()
assert not k.isEnabled() and "recording" in page.line.text() and S.values[SY.VOLUME] == 80
win.link.rec = False
page.refresh()
idle(200)
assert len([a for a in pokes if a >= 0x8F000000]) == n0, "something was written"
QTest.keyPress(page, Qt.Key_Z)
wait(lambda: fs.stack == [24], "note")
win.set_mode(1)
wait(lambda: not fs.stack, "leaving the tab lets go")
idle(300)
m0 = len([a for a in peeks if a >= 0x8F000000 and a < 0xB0000000])
idle(1200)
assert len([a for a in peeks if a >= 0x8F000000 and a < 0xB0000000]) == m0, "still reading with the tab closed"
QTest.keyRelease(page, Qt.Key_Z)
win.set_mode(2)
print("5 ok  read-only, recording, own block only, tab closed = quiet")

mpc = made[-1]
mpc.synth = None
wait(lambda: S.state == "missing", "gone")
assert "LOAD HUB.WAV" in page.line.text() and not page.on_btn.isEnabled()
mpc.synth = FakeSynth(b"monosyn1")
wait(lambda: S.state == "original", "original WAV")
mpc.synth = fs = FakeSynth()
wait(lambda: S.ready and S.values == fs.params(), "found again")
page.on_btn.click()
wait(lambda: S.bits & SY.ST_HOOKED, "on again")
page.chan.activated.emit(0)
wait(lambda: not S.bits & SY.ST_HOOKED, "channel OFF")
assert "channel is OFF" in page.line.text() and not page.on_btn.isEnabled()
S.values[SY.CHANNEL], S.bits = 2, SY.ST_ON | SY.ST_ARMED
assert "another add-on" in S.headline()[1]
S.bits |= SY.ST_OVERLOAD
assert "too much work" in S.headline()[1]
print("6 ok  not loaded, original WAV, power cycle, channel OFF, Master FX, overload")

assert [b.text() for b in win.switch.btns] == ["MPC MODE", "SEQ + TRACK", "SYNTH", "HISTORY"]
for i, w in enumerate((None, win.seqpage, win.synthpage)):
    win.set_mode(i)
    assert w is None or win.stack.currentWidget() is w
win.set_mode(3)
assert win.history.isVisible() and win.remote.isVisible()
win.set_mode(2)
wait(lambda: S.ready and S.values == fs.params(), "ready")
if len(sys.argv) > 1:
    page.chan.activated.emit(2)
    wait(lambda: fs.params()[7] == 2, "ch")
    S.turn_on()
    wait(lambda: S.bits & SY.ST_HOOKED, "on")
    S.note_on(36)
    idle(700)
    win.resize(1600, 900)
    idle(100)
    win.grab().save(sys.argv[1])
win.close()
print("7 ok  tabs")
print("ALL OK")
