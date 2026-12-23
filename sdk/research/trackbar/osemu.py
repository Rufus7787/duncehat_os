#!/usr/bin/env python3
"""osemu - run single MPC500 OS 1.31 routines (stock firmware) in the SDK's SH emulator on a fake RAM image.

The OS runs from RAM at 0x8849495C (= file offset + 0x8849495C). We copy the stock image there, set up the sequence
object (0x881D3218: arena at +0x8384, 0x1A0000 bytes, chain of blocks ended by a size-0 word), build sequence blocks
with the OS's OWN initialiser (0x884BBA00, the code that makes a fresh "Sequence" block), add note events, then
call one routine with r4-r7 (+ stack words) and look at what changed.

No hardware, no HUB, no add-on: only the OS's own code. GUI calls that need live page objects are stubbed and
recorded (popup 0x884CD396, GUI root 0x884BF79C, redraw 0x884E6E38, goto page 0x884E6EF4 ...).

    from osemu import OS
    os_ = OS(); os_.arena([os_.seq(1, bars=4, notes=[(0, 1, 36)])], cur=1)
    r0 = os_.call(0x884B35E2, os_.SQ, 1, 2, 2)            # delete bars 2..2 of sequence 1
    print(os_.dump(1))

Written 2026-12-23 for task I (track / bar operations, see /home/claude/patches/I-track-bar-ops-findings.md).
"""
import os, sys, struct
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', '..'))
import shemu
from shdis import FW, RAMB, Img

SQ = 0x881D3218                  # sequence object (OS's "C_Seq" manager)
ARENA_LO, ARENA_SIZE = SQ + 0x8384, 0x1A0000
SQ_DUMMY, SQ_TEMPLATE = SQ + 0x1FA0, SQ + 0x3BC0   # "(unused)" block returned by find, user-default image
SQ_CURNUM, SQ_CURTRK = SQ + 0x96E, SQ + 0x970      # u16 current sequence number, u16 current track (0x881D3B86 / 88)
LOCKC = SQ + 0x1A8390            # OS lock counter (0x884B39E8 / 0x884B39F2)
SEQOBJ = 0x8847C10C              # sequencer object: +0xA84 play state (0x8847CB90), +0xABC current block (0x8847CBC8)
PLAYSTATE, CURSEQ, PLAYPTR, CURTREC = SEQOBJ + 0xA84, SEQOBJ + 0xABC, SEQOBJ + 0xAC4, SEQOBJ + 0x1E5C
OS_SEQ_INIT = 0x884BBA00         # init(block): size 0x1C20, "Sequence", 2 bars 4/4, 120.0 BPM, 49 track records, end event
EV_OFF, BART_OFF, TRK_OFF, TRK_SIZE = 0x1C10, 0x30, 0xFD0, 0x30
END_EV = struct.pack('<I', 0x7FFFFFFF) + b'\xFF' * 12          # the OS's own end event (init writes it this way)
SENT = 0xDEADBEEE
STUBS = {0x884CD396: 'POPUP', 0x884BF79C: 'GUI', 0x884E6E38: 'REDRAW', 0x884E6EF4: 'GOTO_PAGE', 0x884E6EF8: 'GOTO_PAGE2',
         0x884E6EC0: 'PAGE_FN', 0x884E6EAA: 'PAGE_FN2', 0x884DC2F0: 'SEQEDIT_AFTER_ERR'}
GUI_FAKE = 0x88E40000           # what the stubbed GUI root returns
DIGITS = 0x881C03F8              # "0123456789" (BSS, written at boot): used for the default track names "Track01"..
WORKBUF = 0x88483F58            # OS work buffer {u32 start, u32 end}: boot (0x884BF9D6) puts it at the first free RAM,
WORKBUF_LO, WORKBUF_SIZE = 0x88600000, 0x80000   #   512 KB right below the sample list (MGR[0]); copy track uses it

class OS:
    SQ = SQ
    def __init__(self, fw=FW):
        e = self.e = shemu.SH(); self.img = Img(fw)
        e.map_ram(0x88000000, 0x1000000)
        buf, off = e._region(RAMB); buf[off:off + len(self.img.d)] = self.img.d
        e.maxsteps = 200_000_000
        self.calls = []; self.stub_hits = []; self.stubs = dict(STUBS); self.track_calls = True
        st0 = e.step
        def step():
            pc = e.pc
            if pc in self.stubs:
                self.stub_hits.append((self.stubs[pc], e.r[4], e.r[5], e.r[6], e.r[7]))
                e.r[0] = GUI_FAKE if self.stubs[pc] == 'GUI' else 0
                e.pc = e.pr; return
            w = e.rd(pc, 2)
            if w & 0xF0FF in (0x400E, 0x4007): self.sr_writes += 1          # ldc rn,sr / ldc.l @rn+,sr (interrupt mask)
            if self.track_calls:
                if w & 0xF0FF == 0x400B: self.calls.append((pc, e.r[(w >> 8) & 15]))
                elif w >> 12 == 0xB: self.calls.append((pc, (pc + 4 + ((w & 0xFFF) - (0x1000 if w & 0x800 else 0)) * 2) & 0xFFFFFFFF))
            st0()
        e.step = step
        self.wr(DIGITS, b'0123456789')                                  # boot fills it (0x884B9012 reads it)
        self.w32(WORKBUF, WORKBUF_LO); self.w32(WORKBUF + 4, WORKBUF_LO + WORKBUF_SIZE)
        # the empty "(unused)" block and the user-default image, made by the OS's own initialiser
        self.call(OS_SEQ_INIT, SQ_DUMMY); self.call(OS_SEQ_INIT, SQ_TEMPLATE)
    # ---- memory helpers ----
    def rd(self, a, n): buf, o = self.e._region(a); return bytes(buf[o:o + n])
    def wr(self, a, b): buf, o = self.e._region(a); buf[o:o + len(b)] = b
    def r32(self, a): return self.e.rd(a, 4)
    def w32(self, a, v): self.e.wr(a, v, 4)
    def r16(self, a): return self.e.rd(a, 2)
    def w16(self, a, v): self.e.wr(a, v, 2)
    def call(self, addr, *regs, stack=(), sp=0x88F00000):
        """run the OS routine at addr with r4.. = regs, the words in stack at @r15, @(4,r15)...; returns r0"""
        e = self.e; e.r = [0] * 16
        for i, v in enumerate(regs): e.r[4 + i] = v & 0xFFFFFFFF
        e.r[15] = sp - 4 * len(stack)
        for i, v in enumerate(stack): self.w32(e.r[15] + 4 * i, v & 0xFFFFFFFF)
        e.pr = SENT; e.pc = addr; self.calls = []; self.stub_hits = []; self.sr_writes = 0
        keep = [0x5A5A0000 + i for i in range(8, 15)]
        for i, v in zip(range(8, 15), keep): e.r[i] = v
        assert e.run(stop_pc=SENT), "routine 0x%08X did not return" % addr
        self.steps = e.steps
        assert e.r[15] == sp - 4 * len(stack), "stack not balanced"
        assert [e.r[i] for i in range(8, 15)] == keep, "r8-r14 not preserved"
        return e.r[0]
    # ---- sequences ----
    def seq(self, num, bars=2, notes=(), name=None, tsig=None):
        """a sequence block made by the OS's init, then: number, name, bars, bar table (tsig = [(num, den)] per bar,
        default 4/4), note events notes = [(tick, track, note[, vel, dur])], sorted like the OS keeps them"""
        tmp = 0x88E00000; self.call(OS_SEQ_INIT, tmp)
        b = bytearray(self.rd(tmp, 0x1C20)); b[0x15] = num
        nm = (name or 'Seq%02d' % num).encode()[:16]; b[4:0x14] = nm.ljust(16, b'\0')
        struct.pack_into('<H', b, 0x1C, bars)
        ts = list(tsig or []) + [(4, 4)] * (1000 - len(tsig or []))
        t = 0
        for i, (n_, d_) in enumerate(ts[:1000]):
            tpb = 384 // d_; struct.pack_into('<I', b, BART_OFF + 4 * i, (tpb << 24) | t); t += n_ * tpb
        evs = []
        for x in sorted(notes, key=lambda x: x[0]):
            tk, tr, nt = x[:3]; vel = x[3] if len(x) > 3 else 100; dur = x[4] if len(x) > 4 else 24
            evs.append(struct.pack('<IBBBBH6x', tk, tr, 0x90, nt, vel, dur))
            b[TRK_OFF + TRK_SIZE * tr + 0x23] = 1                        # "recorded on" (as after a real recording)
        b = b[:EV_OFF] + b''.join(evs) + END_EV
        struct.pack_into('<I', b, 0, len(b))
        return bytes(b)
    def arena(self, blocks, cur):
        """put the blocks in the arena (chain ended by size 0) and select sequence cur like the OS does"""
        img = b''.join(blocks) + bytes(4); self.wr(ARENA_LO, img)
        self.w32(PLAYSTATE, 0); self.w32(LOCKC, 0)
        self.w16(SQ_CURNUM, 0)
        self.call(0x884B0710, SQ, cur)                                   # OS select: CURSEQ, play pointer, track ptr
    def blocks(self):
        out = []; p = ARENA_LO
        while True:
            sz = self.r32(p)
            if sz == 0: return out
            assert 0x1C20 <= sz and p + sz <= ARENA_LO + ARENA_SIZE and sz % 16 == 0, hex(sz)
            out.append((self.e.rd(p + 0x15, 1), p, self.rd(p, sz))); p += sz
    def block(self, num):
        for n, p, b in self.blocks():
            if n == num: return b
        return None
    def addr(self, num):
        for n, p, b in self.blocks():
            if n == num: return p
        return SQ_DUMMY

def events(b):
    out = []; o = EV_OFF
    while o + 16 <= len(b):
        tk = struct.unpack_from('<I', b, o)[0]
        if tk == 0x7FFFFFFF: break
        out.append((tk, b[o + 4], b[o + 5], b[o + 6], b[o + 7], struct.unpack_from('<H', b, o + 8)[0])); o += 16
    return out

def bartable(b, n=None):
    """[(start tick, num, den)] for the bars of block b (num from the next bar's start)"""
    bars = struct.unpack_from('<H', b, 0x1C)[0]; n = bars if n is None else n; out = []
    for i in range(n):
        w = struct.unpack_from('<I', b, BART_OFF + 4 * i)[0]; w2 = struct.unpack_from('<I', b, BART_OFF + 4 * i + 4)[0]
        tpb = w >> 24; st = w & 0xFFFFFF; ln = (w2 & 0xFFFFFF) - st
        out.append((st, ln // tpb if tpb else 0, 384 // tpb if tpb else 0))
    return out

def summary(b, label=''):
    if b is None: return '%s: (none)' % label
    bars = struct.unpack_from('<H', b, 0x1C)[0]
    bt = bartable(b)
    sig = ' '.join('%d/%d' % (n, d) for _, n, d in bt) if bars <= 16 else '%d bars' % bars
    used = [t for t in range(1, 49) if b[TRK_OFF + TRK_SIZE * t + 0x23]]
    ev = events(b); bytrk = {}
    for x in ev: bytrk.setdefault(x[1], []).append(x)
    s = '%s #%d "%s" size 0x%X bars %d [%s] end tick %d used tracks %s' % (
        label, b[0x15], b[4:0x14].split(b'\0')[0].decode('latin-1'), len(b), bars, sig,
        struct.unpack_from('<I', b, BART_OFF + 4 * bars)[0] & 0xFFFFFF, used)
    for t in sorted(bytrk):
        s += '\n      track %2d: %d notes: %s' % (t, len(bytrk[t]), ' '.join('%d:%d' % (x[0], x[3]) for x in bytrk[t][:24]) +
                                                   (' ...' if len(bytrk[t]) > 24 else ''))
    return s

def diff_fields(a, b):
    """offsets that differ between two blocks' first min(len) bytes, grouped in runs"""
    n = min(len(a), len(b)); runs = []; i = 0
    while i < n:
        if a[i] != b[i]:
            j = i
            while j < n and a[j] != b[j]: j += 1
            runs.append((i, j)); i = j
        else: i += 1
    return runs
