#!/usr/bin/env python3
# load_probe.py - runs the MPC500 OS 1.31's OWN sample-load and pad-assign routines in the SH emulator (research for a
# future MIDI Screen LOAD_OP, duncehat 2026-12-23; findings: /home/claude/patches/H-load-sample-findings.md).
# Only the CF-card layer is replaced by Python (file read / skip / find / open / close) and the LCD progress window
# and debug print are stubbed: the WAV parser, the sample-memory routines, the name search and the pad assign are the
# real firmware code, copied to RAM at 0x8849495C like after boot. Nothing here talks to an MPC.
#   python3 load_probe.py            (firmware: ../../firmware/mpc500.bin or $OPEN500_FIRMWARE)
import sys, os, struct
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
import shemu

OSRAM = 0x8849495C
MGR, CARD, OPTS, PROG = 0x8848ED30, 0x881C6288, 0x881D0440, 0x8837B5AC
PROG_IDX, PROG_STRIDE, PAD_SIZE = 0x8847C0E2, 0x1F98, 0xA4
IOBUF_PTR = 0x88483F58          # *(this) = the OS's shared card I/O buffer (0x78000-byte reads)
LIST_HEAD, LIST_LIMIT, IOBUF = 0x88600000, 0x88A00000, 0x88C00000
SENT = 0xDEADBEEE
# OS routines (all verified by disassembly, see the findings)
OS_WAV_LOAD   = 0x884AD1AC      # (opts, name, file) exists? -> replace or skip; else load
OS_WAV_READ   = 0x884AEF68      # (opts, name, file) new block, open, mem check, parse, close, name
OS_FIND       = 0x884C5090      # (MGR, name) -> block or 0 (case-insensitive, 16 chars)
OS_ASSIGN     = 0x884B491E      # (PROG, pad 1..48 (0 = none), name) -> layer 0 of the pad = name, layers 1-3 cleared
OS_FREE       = 0x884C4FFA      # (MGR) -> free bytes (limit - end - 0x700)
# card layer (replaced by Python): all take r4 = card object 0x881C6288
C_FIND, C_OPEN, C_READ, C_SKIP, C_CLOSE = 0x884A57E0, 0x884A55F0, 0x884A5618, 0x884A564E, 0x884A5672
STUBS = {0x884C6C6A: 'debug print', 0x884DA5B0: 'progress line 2', 0x884DA5C6: 'progress open', 0x884DA5E2: 'progress close',
         0x884CD396: 'error popup', 0x884D4B54: 'goto sub-page', 0x884D4B74: 'close sub-pages'}
# the LOAD page's own DO IT on the "Assign to pad" sub-page (what the OS runs for a selected .WAV)
OS_ASSIGN_DOIT = 0x884D4EA0     # () file = list entry 0x881C9288 + 28 * u16 *(0x881C6288+0xA064), pad = byte 0x884956FC
FILES, FILE_IDX, ASSIGN_PAD = 0x881C9288, CARD + 0xA064, 0x884956FC

def wav(frames, ch=1, rate=44100, bits=16, extra=b''):
    pcm = b''.join(struct.pack('<h', ((i * 37) % 2000) - 1000) for i in range(frames * ch))
    fmt = struct.pack('<HHIIHH', 1, ch, rate, rate * ch * bits // 8, ch * bits // 8, bits)
    body = b'WAVE' + b'fmt ' + struct.pack('<I', 16) + fmt + extra + b'data' + struct.pack('<I', len(pcm)) + pcm
    return b'RIFF' + struct.pack('<I', len(body)) + body

class OS:
    def __init__(self, fw_path=None):
        fw_path = fw_path or os.environ.get('OPEN500_FIRMWARE') or os.path.join(HERE, '..', '..', 'firmware', 'mpc500.bin')
        self.fw = open(fw_path, 'rb').read()
        e = self.e = shemu.SH(); e.maxsteps = 50_000_000
        e.map_flash(self.fw, 0xA0000000)
        e.map_ram(0x88000000, 0x1000000)
        buf, off = e._region(OSRAM); buf[off:off + len(self.fw)] = self.fw
        self.w32(MGR, LIST_HEAD); self.w32(MGR + 4, LIST_LIMIT); self.w32(MGR + 8, 0); self.w32(LIST_HEAD, 0)
        self.w32(IOBUF_PTR, IOBUF)
        self.files = {}; self.cur = None; self.calls = []
    # memory helpers
    def w32(self, a, v): self.e.wr(a, v, 4)
    def r32(self, a): return self.e.rd(a, 4)
    def r16(self, a): return self.e.rd(a, 2)
    def wbytes(self, a, b):
        for i, c in enumerate(b): self.e.wr(a + i, c, 1)
    def rbytes(self, a, n): return bytes(self.e.rd(a + i, 1) for i in range(n))
    def cstr(self, a, n=16): return self.rbytes(a, n).split(b'\0')[0].decode('latin-1')
    def samples(self):
        out = []; p = self.r32(MGR)
        while p < self.r32(MGR + 4):
            sz = self.r32(p)
            if sz == 0: break
            out.append((p, sz, self.cstr(p + 4), self.r32(p + 0x18))); p += sz
        return out
    # the card layer in Python
    def _card(self, pc):
        e = self.e; r = e.r
        if pc == C_FIND:                                    # (card, name, ext) -> 0 found (size at *(card+0xA014)), 9
            key = (self.cstr(r[5], 17).upper(), self.cstr(r[6], 4).upper())
            if key not in self.files: return 9
            self.w32(CARD + 0xA014, len(self.files[key])); return 0
        if pc == C_OPEN:                                    # (card, name, ext) -> 0
            self.cur = [self.files[(self.cstr(r[5], 17).upper(), self.cstr(r[6], 4).upper())], 0]; return 0
        if pc == C_READ:                                    # (card, buf, n) -> 0 (n bytes or less at the end)
            d, pos = self.cur; chunk = d[pos:pos + r[6]]; self.wbytes(r[5], chunk); self.cur[1] += r[6]; return 0
        if pc == C_SKIP: self.cur[1] += r[5]; return 0      # (card, n)
        if pc == C_CLOSE: self.cur = None; return 0
    def call(self, fn, *args):
        e = self.e
        for i, v in enumerate(args): e.r[4 + i] = v & 0xffffffff
        e.r[15] = 0x88FF0000; e.pr = SENT; e.pc = fn; e.steps = 0
        while e.pc != SENT:
            pc = e.pc
            if pc in (C_FIND, C_OPEN, C_READ, C_SKIP, C_CLOSE):
                self.calls.append(('card', hex(pc))); e.r[0] = self._card(pc); e.pc = e.pr; continue
            if pc in STUBS: self.calls.append((STUBS[pc], e.r[4])); e.pc = e.pr; continue
            e.step(); e.steps += 1
            if e.steps > e.maxsteps: raise Exception('too many steps')
        return e.r[0]
    def name_at(self, a, s):
        self.wbytes(a, s.encode() + b'\0'); return a

def main():
    o = OS(); NAME, FILE = 0x88E00000, 0x88E00100
    def load(fname, data=None, name=None, replace=0, opts10=0):
        if data is not None: o.files[(fname.upper(), 'WAV')] = data
        o.w32(OPTS, 0); o.w32(OPTS + 4, 0); o.w32(OPTS + 8, 0); o.e.wr(OPTS, replace, 2)
        return o.call(OS_WAV_LOAD, OPTS, o.name_at(NAME, name or fname), o.name_at(FILE, fname))
    free0 = o.call(OS_FREE, MGR)
    assert free0 == LIST_LIMIT - LIST_HEAD - 0x700, hex(free0)
    print("ok  free memory = limit - end of list - 0x700 (0x884C4FFA): 0x%X" % free0)

    st = load('KICK01', wav(1000))
    s = o.samples(); assert st == 0 and len(s) == 1 and s[0][2] == 'KICK01' and s[0][3] == 1000, (st, s)
    blk, size = s[0][0], s[0][1]
    assert o.r32(MGR + 8) == blk and o.r32(blk + size) == 0
    pcm0 = struct.unpack('<h', o.rbytes(blk + 0x100, 2))[0]
    assert pcm0 == -1000, pcm0
    print("ok  mono 44.1k WAV: block at end of list, name +4, frames +0x18 = 1000, PCM from +0x100, MGR+8 = new block,"
          " terminator after it; size 0x%X" % size)
    print("    block header: start +0x20 %d, end +0x24 %d, +0x38 %d, rate +0x94 %d, channels +0x92 %d, tune +0x30 %d" % (
        o.r32(blk + 0x20), o.r32(blk + 0x24), o.rbytes(blk + 0x38, 1)[0], o.r32(blk + 0x94), o.r16(blk + 0x92),
        struct.unpack('<i', o.rbytes(blk + 0x30, 4))[0]))

    st = load('SNARE', wav(500, ch=2))
    s = o.samples(); assert st == 0 and len(s) == 2 and s[1][2] == 'SNARE' and s[1][3] == 500, (st, s)
    b2 = s[1][0]; rs = o.r32(b2 + 0x1C)                    # +0x1C = R stride: frames rounded up, (n + 0x2FF) & ~0x7F
    L0 = struct.unpack('<h', o.rbytes(b2 + 0x100, 2))[0]; R0 = struct.unpack('<h', o.rbytes(b2 + 0x100 + 2 * rs, 2))[0]
    assert (L0, R0) == (-1000, -963) and rs == (500 + 0x2FF) & ~0x7F and o.r32(blk + 0x1C) == 0, (L0, R0, rs)
    print("ok  stereo WAV: planar, L from +0x100, R from +0x100 + 2 * (+0x1C = %d = frames rounded up; 0 for mono), "
          "size 0x%X" % (rs, s[1][1]))

    st = load('BAD', b'RIFX' + bytes(40)); assert st == 4 and len(o.samples()) == 2, st
    st = load('B8', wav(100, bits=8)); assert st == 4 and len(o.samples()) == 2, st
    print("ok  not RIFF/WAVE or not 16-bit -> 4 ('Unknown file format'), nothing added (block size back to 0)")
    st = load('NOFILE'); assert st == 9 and len(o.samples()) == 2, st
    print("ok  file not in the folder -> 9 ('File not found')")

    blk_k = o.call(OS_FIND, MGR, o.name_at(NAME, 'kick01'))
    assert blk_k == blk
    print("ok  0x884C5090 find-by-name is case-insensitive ('kick01' finds 'KICK01')")
    st = load('Kick01', wav(300)); s = o.samples()
    assert st == 0 and len(s) == 2 and s[0][3] == 1000, (st, s)
    print("ok  same name, replace flag 0 -> returns 0 and loads NOTHING (the caller must check first: the OS page does)")
    st = load('KICK01', wav(300), replace=1); s = o.samples()
    assert st == 0 and [x[2] for x in s] == ['SNARE', 'KICK01'] and s[1][3] == 300 and s[0][0] == LIST_HEAD, s
    print("ok  replace flag 1 -> old KICK01 deleted (memory after it moved down: SNARE now first), new one at the end")

    o.e.wr(PROG_IDX, 1, 2)
    pad = PROG + 1 * PROG_STRIDE + 0x18 + 4 * PAD_SIZE
    for k in range(4): o.wbytes(pad + k * 0x18, b'OLDLAYER%d\0' % k)
    o.call(OS_ASSIGN, PROG, 5, o.name_at(NAME, 'SNARE'))
    names = [o.cstr(pad + k * 0x18) for k in range(4)]
    assert names == ['SNARE', '', '', ''], names
    assert o.rbytes(PROG + 0x100B38, 1)[0] == 4
    print("ok  0x884B491E(PROG, 5, 'SNARE'): pad 5 (A05) of program 1: layer 0 = 'SNARE', layers 1-3 cleared, "
          "+0x100B38 = 4 (pad - 1)")
    o.e.wr(PROG_IDX, 0, 2); pad0 = PROG + 0x18 + 4 * PAD_SIZE
    o.call(OS_ASSIGN, PROG, 5, o.name_at(NAME, 'KICK01'))
    assert o.cstr(pad0) == ''
    print("ok  with program index 0 (u16 0x8847C0E2 = 0) the assign does nothing (HW check: what index does Program01 have?)")
    o.call(OS_ASSIGN, PROG, 0, o.name_at(NAME, 'KICK01'))
    print("ok  pad 0 = 'no assign': returns at once")

    o.w32(MGR + 4, o.samples()[-1][0] + o.samples()[-1][1] + 0x2000)
    st = load('BIG', wav(20000)); assert st == 3 and len(o.samples()) == 2, st
    print("ok  memory full -> 3 ('Insufficient Memory'), nothing added")
    o.w32(MGR + 4, LIST_LIMIT)

    # ---- the whole OS chain of the LOAD page: DO IT on "Assign to pad" with file 2 of the list selected, pad A07 ----
    o.e.wr(PROG_IDX, 1, 2); o.files[('HAT', 'WAV')] = wav(800)
    for i, (nm, ext) in enumerate((('KICK01', 'WAV'), ('SNARE', 'WAV'), ('HAT', 'WAV'))):
        o.wbytes(FILES + 28 * i, nm.encode().ljust(17, b'\0') + ext.encode().ljust(4, b'\0'))
    o.e.wr(FILE_IDX, 2, 2); o.e.wr(ASSIGN_PAD, 7, 1); del o.calls[:]
    o.call(OS_ASSIGN_DOIT)
    s = o.samples(); pad7 = PROG + PROG_STRIDE + 0x18 + 6 * PAD_SIZE
    assert s[-1][2] == 'HAT' and s[-1][3] == 800 and o.cstr(pad7) == 'HAT', (s, o.cstr(pad7))
    ui = [c for c in o.calls if c[0] != 'card' and c[0] != 'debug print']
    assert ('error popup', 0) in ui and ui[-1] == ('close sub-pages', ui[-1][1]), ui
    print("ok  OS chain 0x884D4EA0 (DO IT): file 'HAT' loaded + pad A07 = 'HAT'; UI calls:", [c[0] for c in ui])
    o.e.wr(FILE_IDX, 1, 2); del o.calls[:]
    o.call(OS_ASSIGN_DOIT)
    ui = [c for c in o.calls if c[0] not in ('card', 'debug print')]
    assert ui == [('goto sub-page', 0x88495514)] and o.cstr(0x88495558) == 'SNARE', (ui, o.cstr(0x88495558))
    print("ok  same file again ('SNARE' already in memory): nothing loaded, goes to page 0x88495514 (File exists:"
          " Replace / Rename), name buffer 0x88495558 = 'SNARE' (first 9 chars of the file name)")
    print("ALL OK")

if __name__ == '__main__':
    main()
