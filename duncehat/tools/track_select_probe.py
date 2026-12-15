"""
track_select_probe.py - find where the MPC500 remembers its CURRENT TRACK. READ-ONLY (PEEK only, never writes).

How it works: you pick a track on the MPC, type its number here and press Enter. The tool then copies a few
pieces of the MPC's memory (~5 s). Do that for 4-5 different tracks. Then press Enter with nothing typed and the
tool lists every memory spot whose value followed your track numbers, e.g.

    0x8847CBxx  u8   value = track - 1          <- "track 5" was stored as 4
    0x8847Cxxx  u32  value = 0x30 * track + ... <- a pointer to the track's record (records are 0x30 bytes)

    python track_select_probe.py                 the loop above (snapshots are also saved to track_select_log.json)
    python track_select_probe.py --again         analyse track_select_log.json again, no MPC needed
    python track_select_probe.py --window 0x88483F00:0x200   also watch an extra piece of memory (repeatable)
    python track_select_probe.py --demo          no MPC needed: a pretend MPC with a hidden "current track"

Close duncehat.py first (only one program can use the MIDI port). On the MPC: MAIN screen, cursor on the
track field (Trk), turn the DATA wheel. Keep the MPC STOPPED and on the same sequence the whole time.

What it watches by default:
    0x8847C000..0x8847D000  the OS's "current things" (current program index 0x8847C0E2, current sequence
                            pointer 0x8847CBC8 and play pointer 0x8847CBD0 all live here)
    sequence header +0x00..+0x30  (+0x1F flipped 0E <-> 0F once when "something that wasn't notes" changed)
"""
import argparse
import json
import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

CURSEQ = 0x8847CBC8                                   # pointer to the current sequence block
ARENA_LO, ARENA_HI = 0x881DB59C, 0x881DB59C + 0x1A0000
PROG_IDX = 0x8847C0E2                                 # u16 index of the current program
TRACK_OFF, TRACK_SIZE, PROGNAME_OFF = 0xFD0, 0x30, 0x11
LOG = os.path.join(HERE, "track_select_log.json")

DEFAULT_WINDOWS = [(0x8847C000, 0x1000),              # (start address, number of bytes)
                   # Found in the firmware 2026-12-15: code that reads a byte, * 0x30, + sequence + 0xFD0 (= a track
                   # record). 0x881D3B88 (u16) = global current track? (written only by 884DD856 / 884DD946, clamped
                   # 1..48, copied from 0x881C4E3B); the others look like per-screen copies.
                   (0x881D3B80, 0x10), (0x881C4E38, 0x08), (0x881C3E30, 0x08), (0x881C5680, 0x08),
                   (0x8849ABB0, 0x08), (0x8849BD28, 0x04)]
SEQ_HEAD = 0x30                                       # bytes of the sequence header we also watch


# ------------------------------------------------------------------ pretend MPC (for --demo and for testing)
class FakePeek:
    """Memory with a hidden current track in three places, to prove the analysis finds all three:
       a u8 'track - 1' at 0x8847CB40, a u32 pointer to the track record at 0x8847C3A0, and seq header +0x1F."""

    SEQ = ARENA_LO + 0x1000

    def __init__(self):
        self.ram = bytearray(0x10000)                 # covers 0x8847C000.. (we only map what we need)
        self.seq_ram = bytearray(0x2000)
        self.count = 0
        self.track = 1
        self.noise = 0

    def select(self, t):                              # what turning the DATA wheel on the MPC would do
        self.track = t

    def _render(self):
        base = 0x8847C000
        struct.pack_into("<I", self.ram, CURSEQ - base, self.SEQ)
        self.ram[0x8847CB40 - base] = self.track - 1
        struct.pack_into("<I", self.ram, 0x8847C3A0 - base, self.SEQ + TRACK_OFF + TRACK_SIZE * self.track)
        self.noise += 7                                # a timer that changes all the time: must NOT be reported
        struct.pack_into("<I", self.ram, 0x8847C800 - base, self.noise)
        struct.pack_into("<H", self.ram, PROG_IDX - base, 2 if self.track > 2 else 0)
        self.seq_ram[0x1F] = 0x0E + (self.track & 1)   # flips with the track, but not "track" itself
        name = b"Prog%02d" % (2 if self.track > 2 else 0)
        off = TRACK_OFF + TRACK_SIZE * self.track + PROGNAME_OFF
        self.seq_ram[off:off + 16] = name.ljust(16, b"\0")

    def peek(self, addr, n):
        self._render()
        self.count += (n + 31) // 32
        if 0x8847C000 <= addr < 0x8848C000:
            o = addr - 0x8847C000
            return bytes(self.ram[o:o + n])
        if self.SEQ <= addr < self.SEQ + len(self.seq_ram):
            o = addr - self.SEQ
            return bytes(self.seq_ram[o:o + n])
        return bytes(n)


def connect(demo):
    if demo:
        return FakePeek()
    from seq_probe import MidiPeek                    # reuse the PEEK-over-MIDI code we already have
    return MidiPeek()


# ------------------------------------------------------------------ one snapshot
def snapshot(mpc, windows):
    """Read every window + the sequence header. Returns a dict that can be saved as JSON (bytes -> hex text)."""
    seq = struct.unpack("<I", mpc.peek(CURSEQ, 4))[0]
    if not ARENA_LO <= seq < ARENA_HI:
        sys.exit("No sequence selected on the MPC.")
    snap = {"seq": seq, "mem": {}}
    for start, size in windows + [(seq, SEQ_HEAD)]:
        snap["mem"][f"{start:08X}"] = mpc.peek(start, size).hex()
    return snap


def track_info(mpc, seq, t):
    """Program name stored in track t's record + the MPC's current program index (handy for step 2)."""
    rec = mpc.peek(seq + TRACK_OFF + TRACK_SIZE * t + PROGNAME_OFF, 16)
    prog = rec.split(b"\0")[0].decode("ascii", "replace")
    idx = struct.unpack("<H", mpc.peek(PROG_IDX, 2))[0]
    return prog, idx


# ------------------------------------------------------------------ the analysis
def fit(tracks, values):
    """Is value = a * track + b for every snapshot? Returns (a, b) or None.

    We take two snapshots with different tracks, work out a and b from them (a line through two points), then
    check that line against ALL snapshots. A value that never changes is not interesting (a = 0) -> None."""
    pairs = list(zip(tracks, values))
    t1, v1 = pairs[0]
    other = next(((t, v) for t, v in pairs if t != t1), None)
    if other is None:
        return None
    t2, v2 = other
    if (v2 - v1) % (t2 - t1):                         # slope must be a whole number
        return None
    a = (v2 - v1) // (t2 - t1)
    if a == 0:
        return None
    b = v1 - a * t1
    return (a, b) if all(v == a * t + b for t, v in pairs) else None


def analyse(snaps):
    """Every spot in memory whose value follows the track number, as u8, u16 or u32 (little-endian)."""
    tracks = [s["track"] for s in snaps]
    if len(set(tracks)) < 3:
        print("Need at least 3 DIFFERENT tracks to be sure. Do a few more.")
        return []
    hits, changed = [], []
    seqs = {s["seq"] for s in snaps}
    for key in snaps[0]["mem"]:
        if not all(key in s["mem"] for s in snaps):
            continue                                  # (sequence header moved: skip it)
        start = int(key, 16)
        blobs = [bytes.fromhex(s["mem"][key]) for s in snaps]
        label = (lambda o: f"seq +0x{o:02X}") if start in seqs else (lambda o: f"0x{start + o:08X}")
        for o in range(len(blobs[0])):
            col = [b[o] for b in blobs]
            if len(set(col)) > 1:
                changed.append((label(o), col))
            for size, fmt in ((1, "<B"), (2, "<H"), (4, "<I")):
                if o % size or o + size > len(blobs[0]):
                    continue                          # the SH3 CPU only reads u16/u32 at even/4-aligned spots
                vals = [struct.unpack_from(fmt, b, o)[0] for b in blobs]
                f = fit(tracks, vals)
                if f:
                    hits.append((label(o), size, f, vals))
    # A u8 'track - 1' also shows up as u16 and u32 (the upper bytes are 0), and the lower half of a u32 pointer
    # also fits as a u16. Same spot + same step (a) = the same thing: keep only the most natural size.
    def same(h, other):
        return h[0] == other[0] and h[2][0] == other[2][0]
    small = [h for h in hits if h[2][0] == 1]          # step 1: plain track numbers -> keep the u8
    big = [h for h in hits if h[2][0] != 1]            # step 0x30 etc.: pointers -> keep the widest (u32)
    small = [h for h in small if not any(same(h, o) and o[1] < h[1] for o in small)]
    big = [h for h in big if not any(same(h, o) and o[1] > h[1] for o in big)]
    return small + big, changed


def describe(a, b):
    if a == 1:
        return f"track {'+' if b >= 0 else '-'} {abs(b)}" if b else "track"
    return f"0x{a:X} * track + 0x{b:X}" + ("   <- pointer to a 0x30-byte record!" if a == TRACK_SIZE else "")


def report(snaps):
    res = analyse(snaps)
    if not res:
        return
    hits, changed = res
    tracks = [s["track"] for s in snaps]
    print(f"\nTracks you picked: {tracks}")
    print(f"\n== {len(hits)} spot(s) that follow the track number ==")
    for lab, size, (a, b), vals in hits:
        shown = " ".join(f"{v:X}" for v in vals)
        print(f"  {lab:12} u{size * 8:<3} value = {describe(a, b):40} [{shown}]")
    other = [c for c in changed if not any(c[0] == h[0] for h in hits)]
    print(f"\n== {len(other)} other byte(s) that changed (timers, screen, program...; first 40) ==")
    for lab, col in other[:40]:
        print(f"  {lab:12} " + " ".join(f"{v:02X}" for v in col))


# ------------------------------------------------------------------ main loop
def parse_window(text):
    a, n = text.split(":")
    return int(a, 0), int(n, 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--demo", action="store_true", help="pretend MPC, no hardware")
    ap.add_argument("--again", action="store_true", help="only analyse the saved log")
    ap.add_argument("--window", action="append", type=parse_window, default=[], help="extra ADDR:LEN to watch")
    args = ap.parse_args()

    if args.again:
        with open(LOG) as f:
            report(json.load(f))
        return

    mpc = connect(args.demo)
    windows = DEFAULT_WINDOWS + args.window
    snaps = []
    print("MAIN screen, cursor on the track field. Keep the MPC stopped, same sequence the whole time.")
    while True:
        text = input("\nPick a track on the MPC, then type its number (Enter with nothing = analyse): ").strip()
        if not text:
            done = len({s["track"] for s in snaps})
            if done >= 3:
                break
            print(f"  {done} different track(s) so far; need 3. Type a track number (Ctrl+C = quit).")
            continue
        if not text.isdigit() or not 1 <= int(text) <= 64:
            print("  a number please, like 5")
            continue
        t = int(text)
        if args.demo:
            mpc.select(t)
        t0 = time.time()
        snap = snapshot(mpc, windows)
        if snaps and snap["seq"] != snaps[0]["seq"]:
            print("  The sequence changed (or moved in memory). Start again on one sequence.")
            return
        snap["track"] = t
        prog, idx = track_info(mpc, snap["seq"], t)
        snap["prog"], snap["prog_idx"] = prog, idx
        snaps.append(snap)
        with open(LOG, "w") as f:                    # save after every snapshot: nothing lost if it crashes
            json.dump(snaps, f)
        print(f"  saved snapshot {len(snaps)} ({time.time() - t0:.1f} s). Track {t}: program '{prog}', "
              f"MPC's current program index = {idx}")
    report(snaps)


if __name__ == "__main__":
    main()
