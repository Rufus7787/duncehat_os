"""
chroma_probe.py - can the MPC500 play one pad CHROMATICALLY, driven from the PC? (test for the chromatic page)

The idea: a pad hit over MIDI has no pitch, but the pad has its own tune setting in the program (layer +0x14, signed
16-bit, in cents: -2400 = -24 semitones, found with prog_probe 2026-12-12). So per key press we:
    1. POKE the pad's layer tune = original + n * 100 cents     (one small SysEx, the MPC answers "done")
    2. send the pad's MIDI note                                  (the MPC plays it at the new pitch)
On exit the original tunes are written back and checked. Only RAM is changed (like the PADS panel), never flash.

    python chroma_probe.py A01            play pad A01 from the keyboard (close duncehat.py first: one MIDI user)
    python chroma_probe.py A01 --vel 100  other velocity (default 110)
    python chroma_probe.py A01 --hold     never send note-offs while playing (for TEST 2: notes ring out fully;
                                          a "note on" pad then keeps sounding until the next hit or Esc)

Keys (piano layout, like FL Studio's typing keyboard):
    lower row   Z S X D C V G B H N J M ,   = semitones 0..12 above the pad's own pitch
    upper row   Q 2 W 3 E R 5 T 6 Y 7 U I   = 12..24
    - / =       whole keyboard an octave down / up        Esc = quit (restores the pad)

What to listen for (write it down for the findings doc):
    TEST 1  latency: does a key press feel playable? The script prints the POKE round trip in ms.
    TEST 2  ringing notes: use a long sample (pad), play a low key, then quickly a high key while the first still
            rings. Does the first note keep its pitch (good: real chords/legato possible) or jump to the new one?
    TEST 3  the edge: go up/down with - / = until the MPC stops following. Where is the real limit (±24? ±36?)
"""
import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from seq_probe import MidiPeek, P                  # noqa: E402  (MidiPeek = PEEK over the real MIDI cable)

PROG_BASE, PROG_IDX, PROG_SIZE = 0x8837B5AC, 0x8847C0E2, 0x1F98
HEAD, PAD_SIZE, LAYER_SIZE = 0x18, 0xA4, 0x18
TUNE = 0x14                                         # in a layer: s16, cents
PAD_TO_NOTE = 0x1ED8
NOTE_LEN = 0.35                                     # seconds before the note-off (matters for "note on" pads)

LOWER = "zsxdcvgbhnjm,"                             # 13 keys: semitones 0..12
UPPER = "q2w3er5t6y7ui"                             # 13 keys: semitones 12..24


class Mpc(MidiPeek):
    """MidiPeek + POKE + a plain MIDI note. Same request/reply idea as PEEK: send, wait for the answer with our id."""

    def poke(self, addr, data):
        self.rid = (self.rid + 1) & 0x7F
        t0 = time.time()
        self.out.send(self.mido.Message("sysex", data=P.encode_poke(self.rid, addr, data)))
        while time.time() - t0 < 0.6:
            for m in self.inp.iter_pending():
                if m.type == "sysex":
                    d = P.decode(m.data)
                    if d and d.get("cmd") == P.POKE_R and d.get("id") == self.rid:
                        return (time.time() - t0) * 1000          # round trip in ms
            time.sleep(0.001)
        return None                                               # no answer: treat as failed

    def note(self, note, vel):
        kind = "note_on" if vel else "note_off"
        self.out.send(self.mido.Message(kind, channel=0, note=note, velocity=vel))


def pad_index(label):
    """'A01' -> 0, 'D12' -> 47."""
    label = label.upper()
    bank, num = "ABCD".index(label[0]), int(label[1:])
    if not 1 <= num <= 12:
        raise ValueError
    return bank * 12 + num - 1


def read_key():
    """One key press without Enter (Windows: msvcrt). Returns a lower-case character, or 'esc'."""
    import msvcrt
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):                       # arrow/function keys come as two characters: ignore
        msvcrt.getwch()
        return ""
    return "esc" if ch == "\x1b" else ch.lower()


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    vel = int(sys.argv[sys.argv.index("--vel") + 1]) if "--vel" in sys.argv else 110
    hold = "--hold" in sys.argv
    if not args:
        sys.exit(__doc__)
    try:
        pad = pad_index(args[0])
    except (ValueError, IndexError):
        sys.exit("Pad must look like A01 .. D12")

    mpc = Mpc()
    idx = struct.unpack("<H", mpc.peek(PROG_IDX, 2))[0]          # which program is selected on the MPC
    prog = PROG_BASE + idx * PROG_SIZE
    rec = mpc.peek(prog + HEAD + pad * PAD_SIZE, 4 * LAYER_SIZE)  # the pad's 4 sample layers
    note = mpc.peek(prog + PAD_TO_NOTE + pad, 1)[0]               # the MIDI note that plays this pad

    # Only layers with a sample matter. Keep their original tune so we can put it back.
    layers = []
    for k in range(4):
        b = rec[k * LAYER_SIZE:(k + 1) * LAYER_SIZE]
        name = b[:16].split(b"\0")[0].decode("latin-1").strip()
        if name:
            tune = struct.unpack_from("<h", b, TUNE)[0]
            layers.append((k, name, tune))
    if not layers:
        sys.exit(f"Pad {args[0].upper()} has no sample in program #{idx}")
    print(f"Program #{idx}, pad {args[0].upper()} = MIDI note {note}" + ("   (--hold: no note-offs)" if hold else ""))
    for k, name, tune in layers:
        print(f"  layer {k + 1}: {name:<16} tune {tune / 100:+.2f} semitones")

    def addr(k):
        return prog + HEAD + pad * PAD_SIZE + k * LAYER_SIZE + TUNE

    def set_offset(semis):
        """Write original + semis to every used layer. Returns the slowest round trip in ms (None = failed)."""
        worst = 0
        for k, _name, orig in layers:
            cents = max(-3600, min(3600, orig + semis * 100))
            ms = mpc.poke(addr(k), struct.pack("<h", cents))
            if ms is None:
                return None
            worst = max(worst, ms)
        return worst

    octave, current, off_at = 0, None, None
    print("\nPlay with Z S X D C … and Q 2 W 3 E …   - / = octave   Esc quits (pad tune restored)\n")
    try:
        import msvcrt
        while True:
            if off_at and time.time() >= off_at:            # note-off after NOTE_LEN (for "note on" pads)
                mpc.note(note, 0)
                off_at = None
            if not msvcrt.kbhit():
                time.sleep(0.002)
                continue
            key = read_key()
            if key == "esc":
                break
            if key in ("-", "="):
                octave += -12 if key == "-" else 12
                print(f"  octave shift {octave:+d} semitones")
                continue
            if key in LOWER:
                semis = LOWER.index(key)
            elif key in UPPER:
                semis = 12 + UPPER.index(key)
            else:
                continue
            semis += octave
            if semis != current:                            # same pitch again: no POKE needed
                ms = set_offset(semis)
                if ms is None:
                    print("  POKE got no answer: stopping")
                    break
                current = semis
            else:
                ms = 0
            mpc.note(note, vel)
            off_at = None if hold else time.time() + NOTE_LEN
            print(f"  {semis:+3d} semitones   POKE {ms:5.1f} ms")
    finally:
        # Always put the pad back, also after Ctrl+C or an error, and check it with a PEEK.
        mpc.note(note, 0)
        mpc.out.send(mpc.mido.Message("control_change", channel=0, control=123, value=0))   # all notes off
        for k, name, orig in layers:
            mpc.poke(addr(k), struct.pack("<h", orig))
            back = struct.unpack("<h", mpc.peek(addr(k), 2))[0]
            print(f"restored layer {k + 1} ({name}): {back / 100:+.2f}" + ("" if back == orig else "  !! CHECK"))


if __name__ == "__main__":
    main()
