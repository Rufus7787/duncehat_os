"""
level48_probe.py - what is the LEVEL48 add-on (sdk/addons/wav_level48.py) really doing on the MPC right now?

    python level48_probe.py        reads the 4 translator literals, the parked blob and the 12 LEVELS state

Close duncehat.py first (one MIDI user). Only reads (PEEK), writes nothing.
"""
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from seq_probe import MidiPeek              # noqa: E402

TRANS = 0x884B81B0
LITS = [0x884B75BC, 0x884B791C, 0x884B7C6C, 0x884B9838]
S_OBJ = 0x8849C98C
T_OFF = 8


def main():
    mpc = MidiPeek()
    for a in LITS:
        v = struct.unpack("<I", mpc.peek(a, 4))[0]
        if v == TRANS:
            what = "stock translator (hook OFF)"
        else:
            head = mpc.peek(v - T_OFF, 8)
            what = (f"LEVEL48 blob v{struct.unpack_from('<I', head, 4)[0]} (hook ON)" if head[:4] == b"L481"
                    else "UNKNOWN")
        print(f"literal 0x{a:08X} = 0x{v:08X}  {what}")
    s = mpc.peek(S_OBJ, 24)
    on, = struct.unpack_from("<I", s, 8)
    typ, = struct.unpack_from("<I", s, 16)
    print(f"12 LEVELS: {'ON' if on else 'off'}   type {('Velo', 'Tune')[typ] if typ < 2 else typ}   "
          f"assigned pad {s[12]} ({'ABCD'[s[12] // 12]}{s[12] % 12 + 1:02d})   T {struct.unpack_from('b', s, 20)[0]}   "
          f"current bank {'ABCD'[s[0]] if s[0] < 4 else s[0]}")


if __name__ == "__main__":
    main()
