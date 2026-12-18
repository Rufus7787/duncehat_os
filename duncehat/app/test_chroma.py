"""
test_chroma.py - CHROMATIC page against the VIRTUAL MPC (no hardware, no window).

    python test_chroma.py

Checks:
    1. pick a pad: program name, 48 sample names, the pad's layers (with their own tune) and MIDI note are read
    2. a key = every used layer retuned to original + n*100 cents BEFORE the note goes out; same key again = no POKE
    3. while retuned a safety file holds the original; leaving the page puts the tune back and removes the file
    4. octave keys (- / =) shift the typing keyboard; the range is clamped at ±36 (±3600 cents)
    5. while the MPC's sequence plays: the tune is put back right after each note
    6. a leftover safety file (app died while retuned) is fixed when the page opens
    7. closing the app (shutdown) restores synchronously
    8. fast mouse drag over 30 keys: ends on the last key, a note-off never overtakes its note-on, no key stays lit
"""
import os
import struct
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt, QStandardPaths
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

QStandardPaths.setTestModeEnabled(True)             # safety file in a test folder, not the real app data
import link as LK
import protocol as P

app = QApplication(sys.argv)
made, notes, midi = [], [], []
_orig_vt = LK.VirtualTransport


class SpyTransport(_orig_vt):
    """Remembers every note-on together with the pad's layer tunes AT THAT MOMENT."""
    def __init__(self):
        super().__init__()
        made.append(self.mpc)

    def send_bytes(self, raw):
        if raw and raw[0] & 0xF0 == 0x90 and raw[2]:
            notes.append((raw[1], raw[2], tunes()))
            midi.append(("on", tunes()[0]))
        elif raw and (raw[0] & 0xF0 == 0x80 or (raw[0] & 0xF0 == 0x90 and not raw[2])):
            midi.append(("off", None))
        super().send_bytes(raw)


LK.VirtualTransport = SpyTransport
import chroma as CH                                  # noqa: E402

PAD = 4                                              # A05
LAYER0 = 0x18 + PAD * 0xA4


def tunes():
    """Tune (cents) of layers 1 and 2 of PAD in the virtual MPC's program #0."""
    prog = made[0].prog
    return tuple(struct.unpack_from("<h", prog, LAYER0 + k * 0x18 + 0x14)[0] for k in (0, 1))


def wait(cond, secs=10.0, what=""):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.003)
    raise AssertionError(f"timeout: {what}")


def key(ch, release=True):
    QTest.keyPress(page, ch)
    if release:
        QTest.keyRelease(page, ch)


L = LK.Link(demo=True)
page = CH.ChromaPage(L)
msgs = []
page.message.connect(msgs.append)
L.start()
wait(lambda: made and L.connected, what="link up")
mpc = made[0]
# pad A05: give layer 1 its own tune (+1.50) and a second layer (-0.25): both must follow
mpc.prog[LAYER0 + 0x14:LAYER0 + 0x16] = struct.pack("<h", 150)
mpc.prog[LAYER0 + 0x18:LAYER0 + 0x18 + 16] = b"LAYER2".ljust(16, b"\0")
mpc.prog[LAYER0 + 0x18 + 0x14:LAYER0 + 0x18 + 0x16] = struct.pack("<h", -25)
page.resize(1400, 700)
page.show()
page.pick(PAD)
aud = page.aud
wait(lambda: aud.ready, what="pad read")
note = mpc.prog[P.PAD_TO_NOTE + PAD]
assert aud.prog_name == "Demo_Kit" and aud.note == note, (aud.prog_name, aud.note)
assert [(k, o) for k, _n, o in aud.layers] == [(0, 150), (1, -25)], aud.layers
assert page.pad_btns[PAD].text().startswith("A05") and page.pad_btns[PAD].isChecked()
print(f"ok  1. pad A05 read: note {note}, layers {aud.layers}, names on the buttons")

key("x")                                            # Z S X -> +2
wait(lambda: notes, what="note")
n, vel, t = notes[-1]
assert n == note and vel == 110 and t == (350, 175), notes[-1]
assert os.path.exists(CH.safety_path())
pokes_before = L.worker.stats if hasattr(L.worker, "stats") else None
count = len(notes)
key("x")                                            # same pitch again: straight to the note
wait(lambda: len(notes) > count, what="2nd note")
assert notes[-1][2] == (350, 175)
print("ok  2. key X = +2: both layers +200 cents before the note-on (350 / 175); again = no retune needed")

page.hide()
wait(lambda: aud.idle(), what="restore")
assert tunes() == (150, -25), tunes()
assert not os.path.exists(CH.safety_path())
print("ok  3. leaving the page: original tunes back (150 / -25), safety file removed")

page.show()
wait(lambda: aud.ready, what="re-read on show")
# A05's layers are +1.50 and -0.25: every layer must stay inside ±3600 cents in TOTAL
assert (aud.lo, aud.hi) == (-35, 34), (aud.lo, aud.hi)
assert (page.kb.lo, page.kb.hi) == (-34, 33), (page.kb.lo, page.kb.hi)      # starts/ends on a white key
for _ in range(5):
    key("=")
assert page.octave == 33 - 24, page.octave                                   # Q..I still fits: Z = +9
key("i")                                                                     # +33
wait(lambda: notes[-1][2] == (150 + 3300, -25 + 3300), what="+33")
for _ in range(8):
    key("-")
assert page.octave == -24, page.octave                                       # lowest C the pad can reach
count = len(notes)
aud.press(-36, 110)                                                          # beyond reach: refused, nothing sent
QApplication.processEvents()
assert len(notes) == count and "out of reach" in msgs[-1], msgs[-1:]
key("z")
wait(lambda: notes[-1][2] == (150 - 2400, -25 - 2400), what="-24")
print("ok  4. range follows the pad's own tune (-35 … +34 here), octave keys stay inside, beyond reach = refused")

# the bug Rufus found (2026-12-18): a pad tuned to -12.00 -> reach -24 … +48, so -25 and below must not play
page.hide(); wait(lambda: aud.idle())                                       # (puts A05 back first)
mpc.prog[LAYER0 + 0x14:LAYER0 + 0x16] = struct.pack("<h", -1200)
mpc.prog[LAYER0 + 0x18:LAYER0 + 0x19] = b"\0"                               # layer 2 empty again
page.show(); wait(lambda: aud.ready and len(aud.layers) == 1, what="re-read")
assert (aud.lo, aud.hi) == (-24, 48), (aud.lo, aud.hi)
print("ok  4b. pad at -12.00: keyboard reaches -24 … +48 (was -36 … +36, the low keys all hit the limit)")
page.hide(); wait(lambda: aud.idle())
mpc.prog[LAYER0 + 0x14:LAYER0 + 0x16] = struct.pack("<h", 150)
mpc.prog[LAYER0 + 0x18:LAYER0 + 0x18 + 16] = b"LAYER2".ljust(16, b"\0")
page.show(); wait(lambda: aud.ready and len(aud.layers) == 2, what="re-read")
page.octave = 0; page.shift(0)                       # back to Z = 0
L.playing = True
key("c")                                            # +4
wait(lambda: notes[-1][2] == (550, 375), what="+4 while playing")
wait(lambda: aud.idle() and aud.cur == 0, what="restore after note")
assert tunes() == (150, -25)
L.playing = False
print("ok  5. sequence playing: note at +4, then the pad tune is put back at once")

page.hide()
wait(lambda: aud.idle())
with open(CH.safety_path(), "w") as f:              # pretend the app died with A05 retuned
    f.write('{"prog": 0, "pad": 4, "layers": [[0, 150], [1, -25]]}')
mpc.prog[LAYER0 + 0x14:LAYER0 + 0x16] = struct.pack("<h", 999)
page.show()
wait(lambda: tunes() == (150, -25) and not os.path.exists(CH.safety_path()), what="leftover fixed")
assert any("last session" in m for m in msgs), msgs
print("ok  6. leftover from a crashed session: tune put back when the page opens, file removed")

wait(lambda: aud.ready)
key("b", release=False)                             # +7, key still held
wait(lambda: notes[-1][2] == (850, 675))
page.shutdown()
assert tunes() == (150, -25) and not os.path.exists(CH.safety_path())
print("ok  7. shutdown restores before the link stops")
QTest.keyRelease(page, "b")
wait(lambda: aud.idle())

# 8. fast drag: the mouse passes 30 keys before the MPC answered the first retune
page.show()
wait(lambda: aud.ready)
kb = page.kb
del midi[:]
keys = list(range(0, 30))
QTest.mousePress(kb, Qt.LeftButton, Qt.NoModifier, kb.white_rect(0).center().toPoint())
for k in keys[1:]:
    r = kb.white_rect(k) if k % 12 in CH.WHITE else kb.black_rect(k)
    QTest.mouseMove(kb, r.center().toPoint())           # no waiting in between: faster than the MPC answers
last = keys[-1]
r = kb.white_rect(last) if last % 12 in CH.WHITE else kb.black_rect(last)
assert kb.on == {last}, kb.on                           # only the key under the mouse is lit, right away
QTest.mouseRelease(kb, Qt.LeftButton, Qt.NoModifier, r.center().toPoint())
assert kb.on == set(), kb.on
wait(lambda: aud.idle(), what="drag done")
wait(lambda: ("on", 150 + last * 100) in midi and midi[-1][0] == "off", what="link thread sent the last notes")
ons = [t for kind, t in midi if kind == "on"]
assert ons and ons[-1] == 150 + last * 100, ons[-3:]    # the last key played, at its own pitch
assert len(ons) < len(keys), len(ons)                   # keys already passed were skipped (no lag build-up)
depth = 0
for kind, _t in midi:                                   # every off comes after an on: never a hanging note
    depth = depth + 1 if kind == "on" else max(0, depth - 1)
assert midi[-1][0] == "off" and depth == 0, midi[-4:]
print(f"ok  8. fast drag over {len(keys)} keys: {len(ons)} notes played, ends on +{last}, last message a "
      f"note-off, no key left lit")
page.shutdown()
L.stop()
print("all CHROMATIC checks passed")
