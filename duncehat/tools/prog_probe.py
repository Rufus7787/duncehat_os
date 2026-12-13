"""
prog_probe.py - learn where the MPC500 keeps each program setting. READ-ONLY (PEEK only).

How it works: it reads the whole current program from the MPC's memory (8 KB, ~7 s), you change ONE setting on
the MPC, it reads again and shows which bytes changed. You type what you changed; everything goes into a log
(prog_learn.md) that we use to build the live pad panel in the app.

    python prog_probe.py learn            the loop above (Enter with nothing typed = stop)
    python prog_probe.py dump NAME        save the current program to prog_NAME.bin (+ print the pad samples)
    python prog_probe.py diff A B         compare two saved dumps (prog_A.bin, prog_B.bin), no MPC needed
    add --demo to try it without the MPC (a pretend program; the 2nd read has one setting changed)

Close duncehat.py first (only one program can use the MIDI port).

Where the program lives (proven by Open500's Grid Seq and the app's pad->note map):
    *(u16*)0x8847C0E2  = index of the current program
    program            = 0x8837B5AC + index * 0x1F98   (0x1F98 = 8088 bytes per program)
Layout = the MPC1000 .PGM file format (community-documented), CONFIRMED on the MPC500 2026-12-12 (the probe printed
Rufus' own sample names per pad, and changes on pads D01/D03/D04/D12 all landed on the same per-pad offsets):
    +0x0000  0x18 bytes header
    +0x0018  48 pads x 0xA4 bytes   (0x18 + 48 * 0xA4 = 0x1ED8 = where we already found the pad->note table)
             per pad: 4 sample layers x 0x18 (name 16, ..., level, range, tuning, play mode), then pad settings
             (voice overlap, mute group, attack, decay, filters, mixer level, pan, output, FX send ...)
    +0x1ED8  pad -> note (48)      +0x1F08  note -> pad (128)      +0x1F88  16 bytes ?
"""
import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PROG_BASE, PROG_IDX, PROG_SIZE = 0x8837B5AC, 0x8847C0E2, 0x1F98
HEAD, PADS, PAD_SIZE, LAYER_SIZE = 0x18, 48, 0xA4, 0x18
PAD_TO_NOTE, NOTE_TO_PAD, TAIL = 0x1ED8, 0x1F08, 0x1F88

# What each byte means. "!" = confirmed on Rufus' MPC500 (prog_learn.md, 2026-12-12); "?" = guess.
# The MPC1000 .PGM docs put the pad settings ONE byte earlier than the MPC500 really has them: every confirmed pad
# setting is at doc offset + 1, so the remaining guesses below are shifted by +1 too.
LAYER_FIELDS = {0x10: "?", 0x11: "sample level (0-100) !", 0x13: "?",
                0x14: "tune (s16, cents: -2400 = -24 semitones) !", 0x15: "tune (high byte) !",
                0x16: "play mode (0 one shot, 1 note on) !"}
PAD_FIELDS = {0x62: "voice (0 poly, 1 mono) !", 0x63: "mute group (0 off) !", 0x66: "attack !", 0x67: "decay !",
              0x68: "decay mode (0 end, 1 start) !", 0x6B: "velocity -> level depth !",
              0x71: "filter type (1 lowpass, 3 highpass) !", 0x72: "filter freq !", 0x73: "filter resonance !",
              0x78: "filter vel->freq?", 0x8F: "pad level? (mixer)", 0x90: "pan (0 left, 50 centre) !"}


def pad_name(p):
    return f"{'ABCD'[p // 12]}{p % 12 + 1:02d}"


def where(off):
    """Byte offset in the program -> human description."""
    if off < HEAD:
        return f"header +0x{off:02X}" + (" (program name !)" if 4 <= off < 20 else "")
    if off < PAD_TO_NOTE:
        p, r = divmod(off - HEAD, PAD_SIZE)
        if r < 4 * LAYER_SIZE:
            layer, f = divmod(r, LAYER_SIZE)
            what = "sample name" if f < 16 else LAYER_FIELDS.get(f, "?")
            return f"pad {pad_name(p)} layer {layer + 1} +0x{f:02X} ({what})   [pad +0x{r:02X}]"
        return f"pad {pad_name(p)} +0x{r:02X} ({PAD_FIELDS.get(r, '?')})"
    if off < NOTE_TO_PAD:
        return f"pad->note table, pad {pad_name(off - PAD_TO_NOTE)}"
    if off < TAIL:
        return f"note->pad table, note {off - NOTE_TO_PAD}"
    return f"tail +0x{off - TAIL:02X}"


def cstr(b):
    return bytes(b).split(b"\0")[0].decode("latin-1").strip()


def sample_names(prog):
    """Layer-1 sample name of every pad: if these are your samples, the layout guess is right."""
    out = []
    for p in range(PADS):
        o = HEAD + p * PAD_SIZE
        out.append(cstr(prog[o:o + 16]))
    return out


def is_16bit(off):
    """Settings that take two bytes (low, high). Only those are shown as one value; everything else per byte."""
    if HEAD <= off < PAD_TO_NOTE:
        r = (off - HEAD) % PAD_SIZE
        return r < 4 * LAYER_SIZE and r % LAYER_SIZE == 0x14        # layer tune
    return False


def diff(a, b):
    """Changed bytes -> list of lines, one per setting."""
    lines = []
    i = 0
    while i < len(a):
        if a[i] == b[i]:
            i += 1
            continue
        if is_16bit(i) or (i > 0 and is_16bit(i - 1)):
            i -= i > 0 and is_16bit(i - 1)                          # start at the low byte
            o16, n16 = struct.unpack_from("<h", a, i)[0], struct.unpack_from("<h", b, i)[0]
            val = f"{a[i:i + 2].hex(' ')} -> {b[i:i + 2].hex(' ')}   (16-bit signed {o16} -> {n16})"
            lines.append(f"  +0x{i:04X}  {where(i):58s}  {val}")
            i += 2
            continue
        o, n = a[i], b[i]
        val = f"{o:3d} -> {n:3d}   (0x{o:02X} -> 0x{n:02X}, signed {o - 256 * (o > 127)} -> {n - 256 * (n > 127)})"
        lines.append(f"  +0x{i:04X}  {where(i):58s}  {val}")
        i += 1
    return lines


# ------------------------------------------------------------------ reading
class FakeMPC:
    """--demo: a pretend program; every 2nd read has pad A01's 'attack?' byte changed."""

    def __init__(self):
        self.count = 0
        p = bytearray(PROG_SIZE)
        p[4:20] = b"MPC1000 PGM 1.00"
        for k, name in enumerate(["KICK_01", "SNARE_02", "HAT_CL", "HAT_OP"]):
            o = HEAD + k * PAD_SIZE
            p[o:o + 16] = name.encode().ljust(16, b"\0")
            p[o + 0x11] = 100
        self.prog = p

    def peek(self, addr, n):
        self.count += (n + 31) // 32
        if addr == PROG_IDX:
            return bytes([0, 0])[:n]
        off = addr - PROG_BASE
        return bytes(self.prog[off:off + n])

    def next_read(self):
        self.prog[HEAD + 0x65] += 10               # "you turned up A01's attack"


def read_program(mpc):
    idx = struct.unpack("<H", mpc.peek(PROG_IDX, 2))[0]
    base = PROG_BASE + idx * PROG_SIZE
    t0 = time.time()
    data = mpc.peek(base, PROG_SIZE)
    return idx, data, time.time() - t0


def connect(demo):
    if demo:
        return FakeMPC()
    from seq_probe import MidiPeek
    return MidiPeek()


def show_names(prog):
    names = sample_names(prog)
    for bank in range(4):
        row = [f"{pad_name(bank * 12 + k)} {(names[bank * 12 + k] or '-')[:12]:<12}" for k in range(12)]
        print("  " + "  ".join(row[:6]))
        print("  " + "  ".join(row[6:]))


def main():
    args = [a for a in sys.argv[1:] if a != "--demo"]
    demo = "--demo" in sys.argv
    if not args or args[0] not in ("learn", "dump", "diff"):
        print(__doc__)
        return
    os.chdir(HERE)

    if args[0] == "diff":
        a = open(f"prog_{args[1]}.bin", "rb").read()
        b = open(f"prog_{args[2]}.bin", "rb").read()
        print("\n".join(diff(a, b)) or "no differences")
        return

    mpc = connect(demo)
    if args[0] == "dump":
        idx, prog, dt = read_program(mpc)
        name = args[1] if len(args) > 1 else "dump"
        open(f"prog_{name}.bin", "wb").write(prog)
        print(f"program #{idx}: {len(prog)} bytes in {dt:.1f} s -> prog_{name}.bin\nlayer-1 sample per pad:")
        show_names(prog)
        return

    # learn
    log = open("prog_learn.md", "a", encoding="utf-8")
    print("Reading the current program…")
    idx, prev, dt = read_program(mpc)
    print(f"program #{idx}, {len(prev)} bytes in {dt:.1f} s. Sample names per pad (layer 1) - are these yours?")
    show_names(prev)
    log.write(f"\n## Session {time.strftime('%Y-%m-%d %H:%M')} (program #{idx})\n")
    while True:
        print("\nChange ONE setting on the MPC (e.g. pad A01 attack 0 -> 20), then come back here.")
        what = input("What did you change? (Enter with nothing = stop): ").strip()
        if not what:
            break
        if demo:
            mpc.next_read()
        print("Reading again…")
        idx2, cur, dt = read_program(mpc)
        if idx2 != idx:
            print(f"Careful: the MPC is on another program now (#{idx2}, was #{idx}). Starting over from this one.")
            idx, prev = idx2, cur
            log.write(f"\n(switched to program #{idx})\n")
            continue
        lines = diff(prev, cur)
        print(f"{len(lines)} change(s):" if lines else "No bytes changed. (Did the MPC take the change? Some pages "
                                                       "only apply when you leave the field.)")
        print("\n".join(lines))
        log.write(f"\n### {what}\n```\n" + ("\n".join(lines) or "  (no change)") + "\n```\n")
        log.flush()
        prev = cur
    log.close()
    print("Saved to prog_learn.md - paste it to Claude.")


if __name__ == "__main__":
    main()
