"""
chaos.py - a badly behaved virtual MPC, to shake out bugs that only show up on the real hardware now and then.

    set DUNCEHAT_CHAOS=1                      (PowerShell: $env:DUNCEHAT_CHAOS="1")
    python duncehat.py --demo

or with settings:   DUNCEHAT_CHAOS="lat=10-120,drop=0.03,dup=0.01,baud=1,move=0.05,mpcnote=0.05,seed=7"

What it fakes (all on the MPC -> PC side, which is where the real trouble comes from):
    lat=A-B    every message from the MPC arrives A..B ms late (random each time)
    baud=1     ...and no faster than 5-pin MIDI: 31250 baud = 3125 bytes/s, one after the other
    drop=P     a SysEx reply gets lost with chance P (the app's 0.3 s timeout + retry must cope)
    dup=P      a SysEx message arrives twice with chance P
    move=P     per second, chance P that the MPC moves the open sequence's block to the end of the arena
               (the real recorder does this after a take: sequence-findings-2026-12-12.md)
    mpcnote=P  per second, chance P that "someone on the MPC" adds a note (like overdubbing) AND the block moves
    seed=N     same N = same chaos, so a bug can be replayed

Every chaos action is printed as "[chaos] ..." (shows up in the MCP's log / console tail).
"""
import heapq
import os
import random
import struct
import sys
import time

import protocol as P
import seqread as S
from link import VirtualTransport

DEFAULTS = {"lat": (10.0, 120.0), "drop": 0.03, "dup": 0.01, "baud": 1, "move": 0.05, "mpcnote": 0.05, "seed": None}


def chaos_settings():
    """None = chaos off. Else a dict of settings from DUNCEHAT_CHAOS."""
    raw = os.environ.get("DUNCEHAT_CHAOS", "").strip()
    if not raw or raw == "0":
        return None
    cfg = dict(DEFAULTS)
    if raw != "1":
        for part in raw.split(","):
            k, _, v = part.partition("=")
            k = k.strip()
            if k not in cfg:
                raise ValueError(f"DUNCEHAT_CHAOS: unknown setting {k!r} (know: {', '.join(cfg)})")
            if k == "lat":
                lo, _, hi = v.partition("-")
                cfg[k] = (float(lo), float(hi or lo))
            elif k in ("baud", "seed"):
                cfg[k] = int(v)
            else:
                cfg[k] = float(v)
    return cfg


def say(text):
    print("[chaos]", text, file=sys.stderr, flush=True)


class ChaosTransport(VirtualTransport):
    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.rng = random.Random(cfg["seed"])
        self.name = "virtual MPC500 (demo, CHAOS)"
        self.queue = []                 # heap of (release_time, n, message): messages "on the wire"
        self.n = 0
        self.wire_free = 0.0            # when the 5-pin line is free again (baud limit)
        self.last_mess = time.perf_counter()
        say(f"on: {cfg}")

    # ---------------------------------------------------------------- MPC -> PC: late, slow, lost, doubled
    def poll(self):
        self.mpc.tick()
        now = time.perf_counter()
        for msg in self.mpc.take_output():
            sysex = msg and msg[0] == 0xF0
            if sysex and self.rng.random() < self.cfg["drop"]:
                say(f"dropped a SysEx ({len(msg)} B, {bytes(msg[:6]).hex(' ')} ...)")
                continue
            copies = 2 if sysex and self.rng.random() < self.cfg["dup"] else 1
            if copies == 2:
                say(f"doubled a SysEx ({len(msg)} B)")
            for _ in range(copies):
                t = now + self.rng.uniform(*self.cfg["lat"]) / 1000
                if self.cfg["baud"]:
                    t = max(t, self.wire_free) + len(msg) / 3125
                    self.wire_free = t
                self.n += 1
                heapq.heappush(self.queue, (t, self.n, msg))
        out = []
        while self.queue and self.queue[0][0] <= now:
            out.append(heapq.heappop(self.queue)[2])
        if now - self.last_mess >= 1.0:          # once a second: maybe mess with the sequence
            self.last_mess = now
            self._mess_with_sequence()
        return out

    # ---------------------------------------------------------------- the MPC changing things by itself
    def _mess_with_sequence(self):
        m = self.mpc
        if m.seq_dummy:
            return
        if self.rng.random() < self.cfg["mpcnote"]:
            self._add_note()
            self._move_block("after an overdub note")
        elif self.rng.random() < self.cfg["move"]:
            self._move_block("like the recorder does")

    def _move_block(self, why):
        """Put the open block at the end of the chain: its address changes, the others close up."""
        m = self.mpc
        old = m.seq_addr
        m.arena_pre = m.arena_pre + m.arena_post
        m.arena_post = b""
        m.seq_addr = S.ARENA_LO + len(m.arena_pre)
        if m.seq_addr != old:
            say(f"moved sequence {m.seq_num:02d} block 0x{old:08X} -> 0x{m.seq_addr:08X} ({why})")

    def _add_note(self):
        """Insert a note (sorted by tick, before the end marker) and grow the block, like a recorded pad hit."""
        m = self.mpc
        blk = m.seq_blk
        hd = S.parse_header(bytes(blk[:S.HEAD_LEN]))
        length = max(1, hd["bars"]) * 384
        tick = self.rng.randrange(0, length, 24)
        note = self.rng.choice(P.DEFAULT_NOTES[:12])          # one of bank A's pads
        track = getattr(m, "track", 1) or 1
        ev = struct.pack(S.EVENT_FMT, tick, track, S.TYPE_NOTE, note, self.rng.randint(40, 127), 24, 0, 0, bytes(4))
        o = S.EV_OFF
        while o + S.EV_SIZE <= len(blk):
            t = struct.unpack_from("<I", blk, o)[0]
            if t == S.END or t > tick:
                break
            o += S.EV_SIZE
        blk[o:o] = ev
        struct.pack_into("<I", blk, 0, len(blk))
        say(f"MPC added a note: seq {m.seq_num:02d} track {track:02d} note {note} tick {tick}")
