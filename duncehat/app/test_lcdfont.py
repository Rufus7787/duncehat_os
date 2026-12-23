"""
test_lcdfont.py - the MPC's LCD character codes (no window, no MPC).

    python test_lcdfont.py

Checks:
    1. 0x01 = the tempo note ♩ (HW 2026-12-23), known: no "not known yet" message
    2. a code nobody has seen is drawn as '?' and IS reported (once), so a new one gets noticed
    3. the virtual MPC sends the same code for its tempo note as the real one
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import lcdfont
import virtual_mpc

ch, unsure = lcdfont.char_for_code(0x01)
assert ch == "♩" and not unsure, (ch, unsure)
assert lcdfont.glyph("♩") != lcdfont.glyph("?"), "♩ needs its own dots"
print("ok  1. 0x01 = ♩, known (no status-bar message)")

ch, unsure = lcdfont.char_for_code(0x02)
assert ch == "?" and unsure, (ch, unsure)
for c in (0x06, 0x07, 0x0E, 0x16, 0x7E, 0x7F, 0xFF):
    assert not lcdfont.char_for_code(c)[1], hex(c)
print("ok  2. unknown low code -> '?' and reported; the mapped ones are not")

from PySide6.QtWidgets import QApplication   # noqa: E402
app = QApplication(sys.argv)
import link as LK                             # noqa: E402
L = LK.Link(demo=True)
seen = []
L.lcd_unknown.connect(seen.append)
L._on_message({"type": "display", "codes": [ord(c) for c in "001.01 "] + [0x01] + [ord(c) for c in ":120.0 ASq:01-Sequence01"],
               "cursor": -1})
L._on_message({"type": "display", "codes": [0x02] * 32, "cursor": -1})
L._on_message({"type": "display", "codes": [0x02] * 32, "cursor": -1})
assert seen == [0x02], seen
assert virtual_mpc.NOTE_CHAR == 0x01, virtual_mpc.NOTE_CHAR
print("ok  3. Link reports only the unknown code (once); the virtual MPC uses 0x01 like the real one")
print("ALL OK")
