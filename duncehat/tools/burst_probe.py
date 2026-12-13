"""
burst_probe.py - find out WHY the MPC500 crackles while the app talks to it (crackle hunt, 2026-12-13).

READ-ONLY: it only sends PING and PEEK (read memory). It never writes anything to the MPC.

How to use:
    1. Close duncehat.py (on Windows only one program at a time can open the MIDI port).
    2. On the MPC: select your busiest sequence (Sequence 27) and press PLAY.
    3. python burst_probe.py
    4. Listen. The terminal says which phase is running; note for each phase: clean / slight / clear crackle.

    python burst_probe.py --seconds 20         longer phases (default 15 s)
    python burst_probe.py --only peek32,ping   run just these phases (names below)
    python burst_probe.py --sweep              size sweep: idle, then back-to-back PEEKs of 4, 8, 12, 16, 24, 32 bytes
                                               -> where does the crackle start? (peekN works for any N from 1 to 32)

The phases (with a few seconds of silence between them, so you can hear the difference):
    idle      nothing sent                                         -> reference (like test A)
    ping      PING, next one as soon as the reply is in            -> many requests, tiny replies (6 bytes)
    peek1     PEEK 1 byte, back-to-back                            -> many requests, small replies (8 bytes)
    peek32    PEEK 32 bytes (program memory), back-to-back         -> many requests, big replies (70 bytes) = like a load
    paced     PEEK 32 bytes, but at most ~1/3 of the MIDI line     -> big replies with air in between
    seq32     PEEK 32 bytes from the PLAYING sequence, back-to-back -> same as peek32, other memory

How to read the result:
    ping clean, peek32 crackles, paced clean  -> the reply BYTES are the problem (MIDI OUT line / TX queue full)
    ping already crackles                     -> every REQUEST costs the MPC too much (CPU)
    peek32 clean but seq32 crackles           -> reading the sequence memory while it plays is the problem
    everything clean                          -> it's something else in SEQ + TRACK (we test the app part by part)
"""
import argparse
import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))          # use the app's protocol.py (newest copy)
import protocol as P                                         # noqa: E402

CURSEQ = 0x8847CBC8              # pointer to the current sequence (same as seq_probe.py)
ARENA_LO, ARENA_HI = 0x881DB59C, 0x881DB59C + 0x1A0000
EV_OFF = 0x1C10                  # where the events start inside a sequence block

LINE_BPS = 31250 / 10            # MIDI = 31250 bit/s, 10 bits per byte (start + 8 + stop) -> 3125 bytes/s
PACED_SHARE = 0.33               # 'paced' phase: our replies may use at most a third of the line

# Reply sizes on the wire, counted the way MIDI Screen builds them (see sdk/addons/wav_midiscreen.py):
#   PONG       F0 7D 11 id ver F7                 = 6 bytes
#   PEEK reply F0 7D 13 id n <2n nibbles> F7      = 6 + 2n bytes (each data byte is sent as two 4-bit halves)
def reply_bytes(kind, n=0):
    return 6 if kind == "ping" else 6 + 2 * n


class Mpc:
    """One MIDI connection. Sends one request, waits for its reply, and counts EVERYTHING the MPC sends meanwhile."""

    def __init__(self, port_hint=("u2midi", "mpc500", "mpc")):
        import mido                       # imported here so '--help' works without mido installed
        self.mido = mido
        ins, outs = mido.get_input_names(), mido.get_output_names()
        # next(...) returns the first port whose name contains one of the hints, or None
        pick = lambda names: next((n for h in port_hint for n in names if h in n.lower()), None)
        i, o = pick(ins), pick(outs)
        if not i or not o:
            sys.exit(f"No MPC MIDI port found.\n  in:  {ins}\n  out: {outs}")
        self.inp, self.out = mido.open_input(i), mido.open_output(o)
        self.rid = 0
        self.bytes_in = 0                 # every byte the MPC sent us (LCD packets, notes, replies...)
        print(f"MIDI: {i} / {o}")

    def drain(self):
        """Read whatever has arrived. Returns the decoded Open500 replies; counts all bytes."""
        replies = []
        for m in self.inp.iter_pending():
            if m.type == "sysex":
                self.bytes_in += len(m.data) + 2          # + F0 and F7
                d = P.decode(m.data)
                if d and d.get("type") == "reply":
                    replies.append(d)
            elif m.type == "clock":
                self.bytes_in += 1
            else:
                self.bytes_in += len(m.bytes())           # note on/off = 3 bytes
        return replies

    def request(self, kind, addr=0, n=0, timeout=0.6):
        """Send PING or PEEK and wait for the matching reply. Returns round-trip seconds, or None on timeout."""
        self.rid = (self.rid + 1) & 0x7F                  # request id: 1..127, wraps around
        body = P.encode_ping(self.rid) if kind == "ping" else P.encode_peek(self.rid, addr, n)
        want = P.PONG if kind == "ping" else P.PEEK_R
        t0 = time.perf_counter()
        self.out.send(self.mido.Message("sysex", data=body))
        while time.perf_counter() - t0 < timeout:
            for d in self.drain():
                if d.get("cmd") == want and d.get("id") == self.rid:
                    return time.perf_counter() - t0
            time.sleep(0.0005)
        return None

    def read_u32(self, addr):
        for _ in range(3):
            self.rid = (self.rid + 1) & 0x7F
            self.out.send(self.mido.Message("sysex", data=P.encode_peek(self.rid, addr, 4)))
            t0 = time.perf_counter()
            while time.perf_counter() - t0 < 0.6:
                for d in self.drain():
                    if d.get("cmd") == P.PEEK_R and d.get("id") == self.rid and len(d.get("bytes") or []) >= 4:
                        return struct.unpack("<I", bytes(d["bytes"][:4]))[0]
                time.sleep(0.001)
        sys.exit("The MPC doesn't answer PEEK. Is it on, is MIDISCR.WAV (MIDI Screen) loaded, cable both ways?")


def run_phase(mpc, name, seconds, seq_addr):
    """Run one phase for `seconds`. Returns a dict with the numbers for the summary."""
    # What each phase sends: (kind, address, byte count, paced?)
    plan = {
        "idle":   (None, 0, 0, False),
        "ping":   ("ping", 0, 0, False),
        "peek1":  ("peek", P.PROG_BASE, 1, False),
        "peek32": ("peek", P.PROG_BASE, 32, False),
        "paced":  ("peek", P.PROG_BASE, 32, True),
        "seq32":  ("peek", seq_addr, 32, False),
    }.get(name)
    if plan is None:                                      # 'peek12' etc.: back-to-back PEEKs of N bytes
        plan = ("peek", P.PROG_BASE, int(name[4:]), False)
    kind, addr, n, paced = plan
    # paced: the time one reply needs on the line, divided by our share -> minimum time between two requests
    gap = reply_bytes(kind, n) / LINE_BPS / PACED_SHARE if paced else 0.0

    mpc.drain()
    in_before = mpc.bytes_in
    reqs = timeouts = 0
    rtts = []
    t_start = time.perf_counter()
    t_end = t_start + seconds
    next_send = t_start
    last_print = 0
    while (now := time.perf_counter()) < t_end:          # ':=' assigns and tests in one go (Python 3.8+)
        if int(t_end - now) != last_print:                # countdown, once per second, on the same line
            last_print = int(t_end - now)
            print(f"\r  {name:7} running ... {last_print:2d} s left ", end="", flush=True)
        if kind is None or now < next_send:
            mpc.drain()                                   # keep counting what the MPC sends by itself
            time.sleep(0.002)
            continue
        rtt = mpc.request(kind, addr, n)
        reqs += 1
        if rtt is None:
            timeouts += 1
        else:
            rtts.append(rtt)
        next_send = now + gap
    took = time.perf_counter() - t_start
    mpc.drain()
    ok = reqs - timeouts
    res = {
        "phase": name,
        "req_s": reqs / took,
        "reply_Bps": ok * reply_bytes(kind, n) / took if kind else 0.0,
        "line_Bps": (mpc.bytes_in - in_before) / took,    # everything that came out of the MPC's MIDI OUT
        "rtt_ms": 1000 * sum(rtts) / len(rtts) if rtts else 0.0,
        "timeouts": timeouts,
    }
    print(f"\r  {name:7} done: {res['req_s']:5.1f} req/s, MPC MIDI OUT {res['line_Bps']:5.0f} B/s "
          f"({100 * res['line_Bps'] / LINE_BPS:3.0f}% of the line), rtt {res['rtt_ms']:4.1f} ms, "
          f"timeouts {timeouts}")
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=15, help="length of each phase (default 15)")
    ap.add_argument("--pause", type=float, default=4, help="silence between phases (default 4)")
    ap.add_argument("--only", help="comma separated phase names, e.g. ping,peek32")
    ap.add_argument("--sweep", action="store_true", help="PEEK size sweep: 4, 8, 12, 16, 24, 32 bytes")
    args = ap.parse_args()

    order = ["idle", "ping", "peek1", "peek32", "paced", "seq32"]
    if args.sweep:
        phases = ["idle", "peek4", "peek8", "peek12", "peek16", "peek24", "peek32"]
    else:
        phases = args.only.split(",") if args.only else order

    def known(p):                                         # a fixed phase, or 'peek' + a number 1..32
        return p in order or (p.startswith("peek") and p[4:].isdigit() and 1 <= int(p[4:]) <= 32)
    bad = [p for p in phases if not known(p)]
    if bad:
        sys.exit(f"unknown phase(s): {bad}. Choose from: {', '.join(order)}, or peekN (N = 1..32)")

    mpc = Mpc()
    # Where to read for 'seq32': the events of the sequence that is playing (a bit after the start).
    seq = mpc.read_u32(CURSEQ)
    if not ARENA_LO <= seq < ARENA_HI:
        sys.exit("No sequence selected on the MPC. Select Sequence 27 and press PLAY, then start again.")
    seq_addr = seq + EV_OFF + 16 * 64
    print(f"current sequence at 0x{seq:08X}. Is it PLAYING? Starting in 3 s ...")
    time.sleep(3)

    results = []
    try:
        for i, name in enumerate(phases):
            print(f"\n>>> PHASE {i + 1}/{len(phases)}: {name.upper()}   (listen now)")
            results.append(run_phase(mpc, name, args.seconds, seq_addr))
            if i + 1 < len(phases):
                print(f"  ... {args.pause:.0f} s pause (nothing sent)")
                t = time.perf_counter() + args.pause
                while time.perf_counter() < t:
                    mpc.drain()
                    time.sleep(0.01)
    except KeyboardInterrupt:                             # Ctrl+C: stop, but still print what we have
        print("\n(stopped)")

    print("\nSUMMARY (paste this into the chat, with clean / slight / clear crackle per phase)")
    print(f"{'phase':8} {'req/s':>6} {'replies B/s':>12} {'MPC OUT B/s':>12} {'line %':>7} {'rtt ms':>7} {'t/o':>4}")
    for r in results:
        print(f"{r['phase']:8} {r['req_s']:6.1f} {r['reply_Bps']:12.0f} {r['line_Bps']:12.0f} "
              f"{100 * r['line_Bps'] / LINE_BPS:6.0f}% {r['rtt_ms']:7.1f} {r['timeouts']:4}")


if __name__ == "__main__":
    main()
