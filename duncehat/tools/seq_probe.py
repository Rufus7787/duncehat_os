"""
seq_probe.py - READ-ONLY look at the sequence that is open on the MPC500 right now.

It only uses PEEK (read memory). It never writes anything to the MPC.

    python seq_probe.py                 read the current sequence and print its notes
    python seq_probe.py --max 200       print up to 200 events (default 64)
    python seq_probe.py --dump hdr.bin  also save the whole sequence header (7 KB) to a file, to compare with .ALL files
    python seq_probe.py --demo          no MPC needed: runs on Open500's built-in test sequence (sdk/testseq.py)

Close duncehat.py first: on Windows only one program at a time can open the MIDI port.

What the memory looks like (from Open500's Grid Seq add-on, sdk/addons/wav_grid.py, proven on the 500):
    *(u32*)0x8847CBC8  = address of the current sequence block
    block +0x00  u32   size of the block in bytes
    block +0x1C  u16   number of bars
    block +0x30  u32[] bar table: low 24 bits = start tick of each bar, high byte = time signature (0x60 = 4/4)
    block +0x1C10      the events, 16 bytes each, sorted by time, ended by an event with tick 0x7FFFFFFF:
                       u32 tick | u8 track | u8 type (0x90 = note) | u8 note | u8 velocity | u16 length | 6 bytes 0
"""
import argparse
import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))          # use the app's protocol.py (newest copy)
import protocol as P                                         # noqa: E402

CURSEQ = 0x8847CBC8              # pointer to the current sequence
ARENA_LO, ARENA_HI = 0x881DB59C, 0x881DB59C + 0x1A0000       # where all sequences live
EV_OFF, BARS_OFF, BART_OFF = 0x1C10, 0x1C, 0x30
EV_SIZE, END = 16, 0x7FFFFFFF
PPQ = 96                         # ticks per quarter note

# One event = 16 bytes. struct format: '<' little-endian, I = u32, B = u8, H = u16, '6s' = the 6 bytes we don't know yet.
EVENT_FMT = "<IBBBBH6s"


# ------------------------------------------------------------------ two ways to "PEEK"
class MidiPeek:
    """PEEK over real MIDI: send one request, wait for its reply. Max 32 bytes per request (Open500 limit)."""

    def __init__(self, port_hint=("u2midi", "mpc500", "mpc")):
        import mido
        self.mido = mido
        ins, outs = mido.get_input_names(), mido.get_output_names()
        pick = lambda names: next((n for h in port_hint for n in names if h in n.lower()), None)
        i, o = pick(ins), pick(outs)
        if not i or not o:
            sys.exit(f"No MPC MIDI port found.\n  in:  {ins}\n  out: {outs}")
        self.inp, self.out = mido.open_input(i), mido.open_output(o)
        self.rid = 0
        self.count = 0
        print(f"MIDI: {i} / {o}")

    def peek(self, addr, n):
        out = b""
        while n > 0:                                 # split big reads into 32-byte requests
            k = min(32, n)
            out += self._peek32(addr, k)
            addr, n = addr + k, n - k
        return out

    def _peek32(self, addr, n):
        for _try in range(3):
            self.rid = (self.rid + 1) & 0x7F
            self.out.send(self.mido.Message("sysex", data=P.encode_peek(self.rid, addr, n)))
            self.count += 1
            t_end = time.time() + 0.6
            while time.time() < t_end:
                for m in self.inp.iter_pending():
                    if m.type != "sysex":
                        continue                     # pad notes, clock... not for us
                    d = P.decode(m.data)
                    if d and d.get("cmd") == P.PEEK_R and d.get("id") == self.rid:
                        return bytes(d["bytes"][:n])
                time.sleep(0.002)
        sys.exit(f"No PEEK reply for 0x{addr:08X} (is the MPC on, Open500 loaded, cable both ways?)")


class FakePeek:
    """Pretend MPC memory, filled with Open500's test sequence (8 bars of drums). For testing without hardware."""

    def __init__(self):
        sys.path.insert(0, os.path.join(HERE, "..", "..", "sdk"))
        from testseq import make_seq
        self.ram = {}
        self.count = 0
        blk = make_seq()
        self._write(ARENA_LO, blk)
        self._write(CURSEQ, struct.pack("<I", ARENA_LO))

    def _write(self, addr, data):
        for i, b in enumerate(data):
            self.ram[addr + i] = b

    def peek(self, addr, n):
        self.count += (n + 31) // 32
        return bytes(self.ram.get(addr + i, 0) for i in range(n))


# ------------------------------------------------------------------ turning bytes into something readable
def parse_events(raw):
    """raw = bytes from block+0x1C10 -> list of dicts, stops at the end marker."""
    events = []
    for off in range(0, len(raw) - EV_SIZE + 1, EV_SIZE):
        tick, track, typ, note, vel, length, rest = struct.unpack_from(EVENT_FMT, raw, off)
        if tick == END:
            break
        events.append({"tick": tick, "track": track, "type": typ, "note": note, "vel": vel, "len": length,
                       "rest": rest})
    return events


def bar_beat(tick, bar_starts):
    """tick -> 'bar.beat.tick' like the MPC shows it (1-based bar and beat)."""
    bar = 0
    while bar + 1 < len(bar_starts) and bar_starts[bar + 1] <= tick:
        bar += 1
    t = tick - bar_starts[bar]
    return f"{bar + 1:3}.{t // PPQ + 1}.{t % PPQ:02}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--demo", action="store_true", help="test sequence, no MPC")
    ap.add_argument("--max", type=int, default=64, help="max events to read (each 2 events = 1 PEEK)")
    ap.add_argument("--dump", help="save the 0x1C10-byte header to this file")
    args = ap.parse_args()

    mpc = FakePeek() if args.demo else MidiPeek()
    t0 = time.time()

    # 1. where is the current sequence?
    seq = struct.unpack("<I", mpc.peek(CURSEQ, 4))[0]
    print(f"current sequence block: 0x{seq:08X}")
    if not ARENA_LO <= seq < ARENA_HI:
        sys.exit("-> no sequence (pointer is outside the sequence memory). Select a sequence on the MPC.")

    # 2. the first 32 bytes: size, name text, bars
    head = mpc.peek(seq, 32)
    size = struct.unpack_from("<I", head, 0)[0]
    bars = struct.unpack_from("<H", head, BARS_OFF)[0]
    n_events = (size - EV_OFF) // EV_SIZE - 1          # minus the end marker
    print(f"header text: {head[4:20]!r}")
    print(f"block size: {size} bytes  ->  {n_events} events, {bars} bars")
    print("first 32 bytes:", head.hex(" "))

    # 3. bar table: one u32 per bar, plus one for the end
    bt = mpc.peek(seq + BART_OFF, 4 * (bars + 1))
    words = struct.unpack(f"<{bars + 1}I", bt)
    bar_starts = [w & 0xFFFFFF for w in words]
    sigs = sorted({w >> 24 for w in words})
    print(f"bar starts (first 8): {bar_starts[:8]}  end tick: {bar_starts[-1]}  time-sig bytes: "
          + ", ".join(f"0x{s:02X}" for s in sigs))

    # 4. events
    want = min(n_events, args.max)
    raw = mpc.peek(seq + EV_OFF, EV_SIZE * want + EV_SIZE)   # +1 event so we also see the end marker if it's there
    events = parse_events(raw)
    print(f"\n{'#':>4}  {'bar.beat.tick':13} {'tick':>6}  trk  type  note  vel   len  other bytes")
    for i, e in enumerate(events):
        odd = "" if e["rest"] == bytes(6) else e["rest"].hex(" ")
        print(f"{i:4}  {bar_beat(e['tick'], bar_starts):13} {e['tick']:6}  {e['track']:3}  0x{e['type']:02X}  "
              f"{e['note']:4}  {e['vel']:3}  {e['len']:4}  {odd}")
    if want < n_events:
        print(f"... {n_events - want} more (use --max)")
    types = sorted({e["type"] for e in events})
    tracks = sorted({e["track"] for e in events})
    print(f"\nevent types seen: {', '.join(f'0x{t:02X}' for t in types)}   track bytes seen: {tracks}")

    # 5. optional: whole header to a file
    if args.dump:
        with open(args.dump, "wb") as f:
            f.write(mpc.peek(seq, EV_OFF))
        print(f"header ({EV_OFF} bytes) saved to {args.dump}")

    print(f"\n{mpc.count} PEEK requests in {time.time() - t0:.1f} s")


if __name__ == "__main__":
    main()
