"""
track_learn.py - READ-ONLY: watch one track record of the current sequence and print every byte that changes.

Use it to find where a track setting lives (first job: the MIDI channel). It only uses PEEK; it never writes.

    python track_learn.py                 watch track 1 (A01) of the sequence that is selected on the MPC
    python track_learn.py --track 5       watch track 5 (A05)
    python track_learn.py --all           no watching: list type + MIDI channel of all 48 tracks, then stop

Close duncehat.py first (one MIDI port). Then on the MPC: [TRACK] + [PARAMS], Parameter = MIDI channel, pick the same
track, and turn the value with the DATA wheel slowly: OFF -> 1 -> 2 -> 3 ... Every change shows up here as
    +0x23: 00 -> 01
Ctrl+C to stop.

Track records (project doc sequence-findings-2026-12-12.md): 0x30 bytes each at sequence block + 0xFD0 + 0x30 * track.
Known: +0x00 name (16 B), +0x11 program name, +0x24 track type (0 DRUM, 1 MIDI), +0x25 MIDI channel (0 OFF, 1..16),
+0x29 bit 7 = muted (all confirmed on HW). Unknown: +0x22, +0x23, +0x2A, +0x2B ...
"""
import argparse
import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from seq_probe import MidiPeek, CURSEQ, ARENA_LO, ARENA_HI     # noqa: E402  (reuse the PEEK code we already have)

TRACK_OFF, TRACK_SIZE = 0xFD0, 0x30
TYPE_OFF, CHAN_OFF, FLAGS_OFF = 0x24, 0x25, 0x29        # found with this tool 2026-12-13 (Sequence 27, track 1)


def list_all(mpc, seq):
    """Name, program, type, MIDI channel and mute of every track: 48 x one PEEK of 0x2A bytes (name ... flags).
    Also +0x22 / +0x23 (unknown; +0x22 might be the program's index: compare with prog_probe / the PADS panel)."""
    sending = []
    print(f"{'trk':>3}  {'name':16} {'program':16} +22 +23 {'type':5} {'MIDI':4} muted")
    for t in range(1, 49):
        rec = mpc.peek(seq + TRACK_OFF + TRACK_SIZE * t, FLAGS_OFF + 1)   # up to and including the flags byte
        name = rec[:16].split(b"\0")[0].decode("ascii", "replace")
        typ = "MIDI" if rec[TYPE_OFF] == 1 else "DRUM" if rec[TYPE_OFF] == 0 else f"?{rec[TYPE_OFF]:02X}"
        ch = rec[CHAN_OFF]
        prog = rec[0x11:0x21].split(b"\0")[0].decode("ascii", "replace")
        print(f"{t:3}  {name:16} {prog:16} {rec[0x22]:3} {rec[0x23]:3} {typ:5} {('ch ' + str(ch)) if ch else 'OFF':4} "
              f"{'M' if rec[FLAGS_OFF] & 0x80 else ''}")
        if ch:
            sending.append(t)
    print(f"\ntracks that send to MIDI OUT (channel not OFF): {sending if sending else 'none'}")


def show(rec):
    """One record as two hex rows of 24 bytes, with the offset in front: easy to compare by eye."""
    for row in range(0, TRACK_SIZE, 24):
        part = rec[row:row + 24]
        print(f"  +0x{row:02X}: " + " ".join(f"{b:02X}" for b in part))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--track", type=int, default=1, help="track number 1..48 (A01 = 1, B01 = 13, ...)")
    ap.add_argument("--all", action="store_true", help="list type + MIDI channel of all 48 tracks and stop")
    args = ap.parse_args()
    if not 1 <= args.track <= 48:
        sys.exit("track must be 1..48")

    mpc = MidiPeek()
    seq = struct.unpack("<I", mpc.peek(CURSEQ, 4))[0]
    if not ARENA_LO <= seq < ARENA_HI:
        sys.exit("No sequence selected on the MPC.")
    if args.all:
        list_all(mpc, seq)
        return
    addr = seq + TRACK_OFF + TRACK_SIZE * args.track
    old = mpc.peek(addr, TRACK_SIZE)                     # 0x30 = 48 bytes -> MidiPeek splits it into 32 + 16
    name = old[:16].split(b"\0")[0].decode("ascii", "replace")
    print(f"sequence 0x{seq:08X}, track {args.track} = '{name}' (record at 0x{addr:08X}):")
    show(old)
    print("Now change ONE setting of this track on the MPC (e.g. MIDI channel). Ctrl+C to stop.\n")

    try:
        while True:
            time.sleep(0.5)
            if struct.unpack("<I", mpc.peek(CURSEQ, 4))[0] != seq:
                sys.exit("Another sequence was selected on the MPC: start again.")
            new = mpc.peek(addr, TRACK_SIZE)
            # zip() walks both records side by side; enumerate() adds the offset
            diffs = [f"+0x{i:02X}: {o:02X} -> {n:02X}" for i, (o, n) in enumerate(zip(old, new)) if o != n]
            if diffs:
                print(time.strftime("%H:%M:%S") + "   " + "   ".join(diffs))
                old = new
    except KeyboardInterrupt:
        print("\nstopped. Final record:")
        show(old)


if __name__ == "__main__":
    main()
