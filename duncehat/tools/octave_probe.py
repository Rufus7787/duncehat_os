"""
octave_probe.py - does a note keep a value in its SPARE bytes (+0x0C..+0x0F)? Test for the per-note octave byte.

The idea (octave-byte-findings-2026-12-18.md): 133,794 notes in Rufus' backups all have 00 00 00 00 at +0x0C..+0x0F,
and the sequencer's note player (0x884B6300) never reads them. A duncehatOS add-on could put an octave there. First
we need to know whether the MPC KEEPS such a value: through SAVE + LOAD, and through its own edit routines (some of
them rebuild events field by field, which would drop it).

    python octave_probe.py set            mark the FIRST note of the current sequence: +0x0C = 5A, +0x0D = A5
    python octave_probe.py set 3          ... the first note on track 03
    python octave_probe.py check          find the marked note again + count every note with non-zero spare bytes
    python octave_probe.py check "SAVE+LOAD"   the same, and the result goes into octave_probe_log.md with that label
    python octave_probe.py clear         put 00 00 back in every marked note (the MPC doesn't care either way)

With the OCTNOTES add-on (sdk/addons/wav_octnotes.py, MODE -> OTHER -> "Octave Notes"):
    python octave_probe.py status        are the hooks in? (reads the note player's literal 0x884B6550)
    python octave_probe.py octave 1      first note of the current sequence: +0x0C = +1 (one octave up)
    python octave_probe.py octave -2 4   first note on track 04: two octaves down
    python octave_probe.py octave 1 4 --all    every note on track 04 (easy to hear); `clear` puts them all back to 0
    python octave_probe.py dump 3        every note on track 03 with all 16 bytes (compare an original with its copy)
    Listen test: octave 1 -> play: that note one octave higher? OFF on the page -> normal again, ON -> higher again.

Close duncehat.py first (one MIDI user). Only RAM is written (POKE), like every edit in the app.

Test plan (write down what `check` says after each step):
    1. set → check                          (the mark is there)
    2. play the sequence                    (sounds normal? the stock OS should ignore the bytes)
    3. SAVE (all sequences), LOAD it back → check      (survives the card?)
    4. SEQ EDIT copy events (bars with the note) to another bar → check   (copies carry it?)
    5. TRACK copy (the marked note's track) → check
    6. overdub a few hits on the same track → check     (recording rebuilds the block: kept?)
"""
import json
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from seq_probe import MidiPeek, P              # noqa: E402

CURSEQ, EV_OFF, EV, END = 0x8847CBC8, 0x1C10, 16, 0x7FFFFFFF
LIT_A, TRIG, OCT_MAGIC = 0x884B6550, 0x884C2E1A, b"OCT1"      # see sdk/addons/wav_octnotes.py
W_OFF = 8                                                   # wrapper offset inside the parked blob
MARK = bytes([0x5A, 0xA5])
STATE = os.path.join(HERE, "octave_probe.json")
LOG = os.path.join(HERE, "octave_probe_log.md")


class Mpc(MidiPeek):
    def poke(self, addr, data):
        import time
        self.rid = (self.rid + 1) & 0x7F
        self.out.send(self.mido.Message("sysex", data=P.encode_poke(self.rid, addr, data)))
        t0 = time.time()
        while time.time() - t0 < 0.6:
            for m in self.inp.iter_pending():
                if m.type == "sysex":
                    d = P.decode(m.data)
                    if d and d.get("cmd") == P.POKE_R and d.get("id") == self.rid:
                        return True
            time.sleep(0.001)
        sys.exit("POKE got no answer")


def events(mpc):
    """(block address, [(event address, 16 bytes)]) of the MPC's current sequence."""
    blk = struct.unpack("<I", mpc.peek(CURSEQ, 4))[0]
    size = struct.unpack("<I", mpc.peek(blk, 4))[0]
    n = (size - EV_OFF) // EV
    print(f"sequence block 0x{blk:08X}, {n - 1} events, reading…")
    raw = mpc.peek(blk + EV_OFF, n * EV)
    out = []
    for k in range(n):
        e = raw[k * EV:(k + 1) * EV]
        if struct.unpack_from("<I", e)[0] == END:
            break
        out.append((blk + EV_OFF + k * EV, e))
    return blk, out


def show(e):
    tick, track, typ, note, vel = struct.unpack_from("<IBBBB", e)
    return f"tick {tick:6d}  track {track:02d}  note {note:3d}  vel {vel:3d}  spare {e[12:16].hex(' ')}"


def hook_status(mpc):
    """'ON (blob v1 at 0x...)', 'OFF (stock literal)' or 'UNKNOWN literal 0x...'"""
    lit = struct.unpack("<I", mpc.peek(LIT_A, 4))[0]
    if lit == TRIG:
        return "OFF (stock voice-trigger literal: add-on not loaded, or switched OFF)"
    head = mpc.peek(lit - W_OFF, 8)
    if head[:4] == OCT_MAGIC:
        return f"ON (blob v{struct.unpack_from('<I', head, 4)[0]} at 0x{lit - W_OFF:08X})"
    return f"UNKNOWN literal 0x{lit:08X}"


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in ("set", "check", "clear", "status", "octave", "dump"):
        sys.exit(__doc__)
    mpc = Mpc()
    if cmd == "status":
        print("OCTNOTES hooks:", hook_status(mpc))
        return
    _blk, evs = events(mpc)
    notes = [(a, e) for a, e in evs if e[5] == 0x90]
    if cmd == "dump":
        want = int(sys.argv[2]) if len(sys.argv) > 2 else None
        print("OCTNOTES hooks:", hook_status(mpc))
        print("  tick   trk note vel  len  +0A +0B(tune) +0C(oct)   all 16 bytes")
        for a, e in notes:
            if want is None or e[4] == want:
                tick, track, _t, note, vel, ln = struct.unpack_from("<IBBBBH", e)
                tune = (e[11] - 256 if e[11] >= 128 else e[11]) / 10
                octv = e[12] - 256 if e[12] >= 128 else e[12]
                print(f"  {tick:6d}  {track:02d}  {note:3d} {vel:3d} {ln:5d}  {e[10]:02x}  {tune:+5.1f}     {octv:+d}       {e.hex(' ')}")
        return
    if cmd == "octave":
        args = [x for x in sys.argv[2:] if x != "--all"]
        every = "--all" in sys.argv
        if not args:
            sys.exit("octave N [track] [--all]   (N = -3..+3)")
        octv = int(args[0])
        if not -3 <= octv <= 3:
            sys.exit("the add-on plays -3..+3 (bigger values are clamped): use -3..+3")
        want = int(args[1]) if len(args) > 1 else None
        pick = [(a, e) for a, e in notes if want is None or e[4] == want]
        if not pick:
            sys.exit("no note found" + (f" on track {want:02d}" if want else ""))
        if not every:
            pick = pick[:1]
        print("OCTNOTES hooks:", hook_status(mpc))
        for a, e in pick:
            mpc.poke(a + 12, bytes([octv & 0xFF]))
        back = mpc.peek(pick[0][0], 16)
        print(f"{len(pick)} note(s) set to octave {octv:+d}; first:", show(back))
        return
    if cmd == "set":
        want = int(sys.argv[2]) if len(sys.argv) > 2 else None
        pick = next(((a, e) for a, e in notes if want is None or e[4] == want), None)
        if not pick:
            sys.exit("no note found" + (f" on track {want:02d}" if want else ""))
        a, e = pick
        mpc.poke(a + 12, MARK)
        back = mpc.peek(a, 16)
        print("marked:", show(back))
        tick, track, _t, note = struct.unpack_from("<IBBB", e)
        json.dump({"tick": tick, "track": track, "note": note}, open(STATE, "w"))
    elif cmd == "check":
        st = json.load(open(STATE)) if os.path.exists(STATE) else None
        tail = [(a, e) for a, e in notes if e[12:16] != bytes(4)]
        print(f"{len(notes)} notes, {len(tail)} with non-zero spare bytes:")
        for a, e in tail[:20]:
            print("  ", show(e))
        if st:
            same = [e for _a, e in notes if struct.unpack_from("<IBBB", e)[:2] == (st["tick"], st["track"])
                    and e[6] == st["note"]]
            print(f"the marked note (tick {st['tick']}, track {st['track']:02d}, note {st['note']}):",
                  " / ".join(show(e) for e in same) if same else "NOT FOUND (moved or deleted?)")
            result = ("KEPT" if any(e[12:14] == MARK for e in same) else "LOST (spare bytes zeroed)"
                      if same else "NOT FOUND (another sequence selected? note moved/deleted?)")
            print("RESULT:", result)
            if len(sys.argv) > 2:                        # a label: write it down
                import time
                with open(LOG, "a", encoding="utf-8") as f:
                    f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} **{sys.argv[2]}**: {result} · {len(notes)} notes, "
                            f"{len(tail)} with spare bytes"
                            + (f" (ticks {', '.join(str(struct.unpack_from('<I', e)[0]) for _a, e in tail[:8])})"
                               if tail else "") + "\n")
                print(f"(written to {os.path.basename(LOG)})")
    else:
        for a, e in notes:
            if e[12:16] != bytes(4):
                mpc.poke(a + 12, bytes(4))
        print("spare bytes cleared")


if __name__ == "__main__":
    main()
