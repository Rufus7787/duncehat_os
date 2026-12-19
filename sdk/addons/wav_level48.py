#!/usr/bin/env python3
"""48 LEVELS (duncehatOS add-on) -> duncehat/build/LEVEL48.WAV

12 LEVELS, but over all four pad banks: A01..D12 = 48 levels of the assigned pad. Step 1 = Type Velo only:
    stock  Velo: velocity = 127 * (k+1) / 12,  k = pad 0..11 (the bank you hit is ignored)
    48 LVL Velo: velocity = 127 * (k+1) / 48,  k = bank * 12 + pad = 0..47  (A01 = 2 ... D12 = 127)
Type Tune stays stock for now (that needs the octave byte, next step). With 12 LEVELS off nothing changes at all.

MODE -> OTHER -> "48 Levels":
    row 0  "48 LEVELS     ON"   (OFF / ON field: the wheel, or DO IT, switches the hook)
    row 1  status: "ON  Velo:48 lvls" / "OFF  DO IT = ON" / "OS MISMATCH" / "NO LOADER AREA"
The page is only for status: the hook works whatever page is open. Default ON as soon as the add-on is loaded.

HOW (firmware RE 2026-12-19, OS 1.31, RAM = file offset + 0x8849495C; see claude/48levels-findings-2026-12-19.md)
  * Pad press 0x884E5736 already sends pad48 = pad + 12 * bank to the sequencer. 0x884B81B0 = the 12 LEVELS
    translator (r4 seq, r5 &pad, r6 &vel, r7 &note, @(0,r15) &type, @(4,r15) &value), state object S = 0x8849C98C
    (+8 on, +12 assigned pad 0..47, +16 type 0 Velo / 1 Tune, +20 T). It does k = pad48 % 12: the bank is lost there.
  * It is called through 4 literals, each loaded by exactly one mov.l: 0x884B75BC, 0x884B791C, 0x884B7C6C (live press
    and release), 0x884B9838. HOOK = those 4 aligned literals -> T48 (one atomic store each; between two stores
    both translators are valid, so no interrupt masking). No OS code bytes are changed at all.
  * T48 (parked, position-independent): S off or type != Velo -> tail-jump to the OS translator (registers, stack and
    PR untouched, so it behaves exactly as stock). Velo: pad = S+12, note = (*(seq+0xAF0))[0x1ED8 + pad] (the OS's
    own pad->note lookup), release (vel 0) returns there like the OS; press: type = value = 0, vel = table[k48].
    Uses r0-r3 only (caller-saved; the OS translator saves r8-r14 and clobbers r0-r7 + MACL itself).
  * Parked at B + 0x5FE00 (after OCTNOTES at B+0x5FC00..+0x200, before the FX buffer at B+0x60000): survives the HUB
    uninstalling this add-on when its WAV leaves the sample list. Before touching anything the add-on checks the
    translator's first 18 OS words and the 4 literals; any surprise = "OS MISMATCH", nothing written.
  * Never writes flash. Power-off = stock behaviour again.

Run:  python3 sdk/addons/wav_level48.py   (builds the WAV and runs the emulator test; needs OPEN500_FIRMWARE)
"""
import sys, os, struct
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from pages import PageAddon, ld, st, sti
from mpcmod import EVQ, SCRATCH_MAGIC

# ---------------------------------------------------------------- OS 1.31 addresses (all verified, see header)
MGR = 0x8848ED30                      # sample manager: MGR[1] (+4) = B, the loader's reserved area
SIG2 = 0x8B2A3D01                     # loader signature at B+0x44
TRANS = 0x884B81B0                    # OS 12 LEVELS translator (original value of every literal)
LITS = [0x884B75BC, 0x884B791C, 0x884B7C6C, 0x884B9838]
S_OBJ = 0x8849C98C                    # pad / 12 LEVELS state object
SEQ_PROG = 0xAF0                      # seq + 0xAF0 = current program pointer (translator 0x884B8206..0x884B8214)
PAD2NOTE = 0x1ED8                     # program + 0x1ED8 + pad = MIDI note
PARK_OFF = 0x5FE00
MAGIC, VERSION = 0x3134384C, 1        # 'L481'
NLEV = 48
VTAB = [127 * (k + 1) // NLEV for k in range(NLEV)]

class Blob:
    """2-pass SH-3 assembler for the position-independent blob (same as OCTNOTES)."""
    def __init__(self): self.items = []
    def w(self, word): self.items.append(('w', word))
    def label(self, n): self.items.append(('label', n))
    def bt(self, n): self.items.append(('br', 0x8900, n))
    def bf(self, n): self.items.append(('br', 0x8B00, n))
    def mova(self, n): self.items.append(('mova', n))
    def movl(self, n, rn): self.items.append(('movl', n, rn))
    def movw(self, n, rn): self.items.append(('movw', n, rn))
    def align4(self): self.items.append(('align',))
    def long(self, v): self.items.append(('long', v))
    def short(self, v): self.items.append(('short', v))
    def assemble(self):
        def walk(labels, out):
            pc = 0
            for it in self.items:
                k = it[0]
                if k == 'label': labels[it[1]] = pc; continue
                if k == 'align':
                    while pc % 4: out.append(0x0009); pc += 2
                    continue
                if k == 'long': out += [it[1] & 0xFFFF, it[1] >> 16]; pc += 4; continue
                t = labels.get(it[-1] if k in ('br', 'mova') else it[1], 0)
                fin = labels.get('_final')
                if k in ('w', 'short'): word = it[1]
                elif k == 'br':
                    d = (t - (pc + 4)) // 2; assert -128 <= d < 128 or not fin; word = it[1] | (d & 0xFF)
                elif k in ('mova', 'movl'):
                    d = (t - ((pc & ~3) + 4)) // 4
                    if fin: assert t % 4 == 0 and 0 <= d < 256, (it, hex(t), hex(pc))
                    word = (0xC700 | d) if k == 'mova' else (0xD000 | (it[2] << 8) | (d & 0xFF))
                elif k == 'movw':
                    d = (t - (pc + 4)) // 2
                    if fin: assert 0 <= d < 256
                    word = 0x9000 | (it[2] << 8) | (d & 0xFF)
                out.append(word); pc += 2
            return pc
        labels = {}; walk(labels, [])
        labels['_final'] = 1; out = []; walk(labels, out)
        self.labels = labels
        return out

def make_blob():
    b = Blob()
    b.long(MAGIC); b.long(VERSION)
    # ---- T48: entered like the OS translator (r4 seq, r5 &pad, r6 &vel, r7 &note, @r15 &type, @(4,r15) &value) ----
    b.label('T')
    b.movl('SADDR', 1)                              # mov.l SADDR,r1     r1 = S
    b.w(0x5012)                                     # mov.l @(8,r1),r0   12 LEVELS on?
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('tail')                                    # off: the OS does nothing either -> let it
    b.w(0x5014)                                     # mov.l @(16,r1),r0  type
    b.w(0x2008)                                     # tst   r0,r0
    b.bf('tail')                                    # Tune (or other): stock translator
    b.w(0x6250)                                     # mov.b @r5,r2       k = pad48
    b.w(0x622C)                                     # extu.b r2,r2
    b.w(0xE300 | (NLEV - 1))                        # mov   #47,r3
    b.w(0x3236)                                     # cmp/hi r3,r2       T = k > 47 (unsigned)
    b.bf('k_ok')
    b.w(0x6233)                                     # mov   r3,r2        clamp (never happens: pad48 <= 47)
    b.label('k_ok')
    b.w(0x841C)                                     # mov.b @(12,r1),r0  assigned pad
    b.w(0x6303)                                     # mov   r0,r3
    b.w(0x633C)                                     # extu.b r3,r3
    b.w(0x2530)                                     # mov.b r3,@r5       *pad = assigned pad
    b.movw('POFF', 0)                               # mov.w POFF,r0      0xAF0
    b.w(0x014E)                                     # mov.l @(r0,r4),r1  r1 = current program
    b.movw('NOFF', 0)                               # mov.w NOFF,r0      0x1ED8
    b.w(0x303C)                                     # add   r3,r0
    b.w(0x001C)                                     # mov.b @(r0,r1),r0  note of the assigned pad
    b.w(0x2700)                                     # mov.b r0,@r7       *note
    b.w(0x6060)                                     # mov.b @r6,r0       velocity
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('done')                                    # release: the OS returns here too
    b.w(0x60F2)                                     # mov.l @r15,r0      &type
    b.w(0xE300)                                     # mov   #0,r3
    b.w(0x2030)                                     # mov.b r3,@r0       type = 0
    b.w(0x50F1)                                     # mov.l @(4,r15),r0  &value
    b.w(0x2030)                                     # mov.b r3,@r0       value = 0
    b.mova('VT')                                    # mova  VT,r0
    b.w(0x032C)                                     # mov.b @(r0,r2),r3  VT[k]
    b.w(0x2630)                                     # mov.b r3,@r6       *vel
    b.label('done')
    b.w(0x000B); b.w(0x0009)                        # rts / nop
    b.label('tail')
    b.movl('ORIG', 1)                               # mov.l ORIG,r1
    b.w(0x412B); b.w(0x0009)                        # jmp @r1 / nop     (r4-r7, stack, PR as the caller left them)
    b.label('POFF'); b.short(SEQ_PROG)
    b.label('NOFF'); b.short(PAD2NOTE)
    b.align4()
    b.label('SADDR'); b.long(S_OBJ)
    b.label('ORIG'); b.long(TRANS)
    b.label('VT')
    for i in range(0, NLEV, 2): b.short(VTAB[i] | (VTAB[i + 1] << 8))
    words = b.assemble()
    return words, b.labels

BLOB, BL = make_blob()
T_OFF = BL['T']
assert len(BLOB) * 2 <= 0x200

# OS signature: the translator's first 18 words (prologue, S lookup, k = pad % 12, S+12 / program note lookup)
FW_FILE = os.environ.get('OPEN500_FIRMWARE')
SIGW = [0x2F86, 0x2F96, 0x2FA6, 0x2FB6, 0x2FC6, 0x2FD6, 0x2FE6, 0x4F22, 0x4F12, 0x4F02, 0x7FFC, 0xDAA6,
        0x6C73, 0x6B63, 0x6E53, 0x4A0B, 0x6D43, 0x5602]

# ---------------------------------------------------------------- the add-on
pg = PageAddon("level48", open_press=None)
pg.other_menu("48 Levels")
pg.label("48 LEVELS", 0, 0)
STL = pg.dlabel(0, 1, 16)
WANT = pg.choice(" ", 12, 0, ["OFF", "ON"], default=1)
STATUS = pg.alloc_slot(0)          # 1 ON, 2 OFF, 3 OS MISMATCH, 4 NO LOADER AREA
SHOWN = pg.alloc_slot(-1)
CNT = pg.alloc_slot(0)
PARK = pg.alloc_slot(0)
CHECK_EVERY = 32
TEXTS = {1: "ON  Velo:48 lvls", 2: "OFF  DO IT = ON", 3: "OS MISMATCH", 4: "NO LOADER AREA"}

def subs(m):
    a = m.a
    a.movl_pool('lv_end', 2); a.jmp(2); a.nop()
    m.pool_jump()

    # ---- lv_sync: hook to the wanted state; STATUS = result. Uses r0-r7, saves r8-r11 ----
    a.deflabel('lv_sync')
    a.stsl_pr()
    for r in (8, 9, 10, 11): a.movl_st_dec(r, 15)
    done = m.newlabel('done'); noload = m.newlabel('noload'); mism = m.newlabel('mism')
    on = m.newlabel('on'); off = m.newlabel('off')
    m.imm32(MGR, 1); a.movl_ld_disp(1, 4, 2); a.tst_rr(2, 2); m.bt_far(noload)
    a.mov_rm_rn(2, 1); a.add_imm(0x40, 1)
    a.movl_ld(1, 0); m.imm32(SCRATCH_MAGIC, 3); a.cmpeq(3, 0); m.bf_far(noload)
    a.movl_ld_disp(1, 4, 0); m.imm32(SIG2, 3); a.cmpeq(3, 0); m.bf_far(noload)
    m.imm32(PARK_OFF, 8); a.add_rr(2, 8); m.imm32(0xDFFFFFFF, 1); a.and_rr(1, 8)     # r8 = P (cached alias)
    st(m, 8, PARK)
    # OS signature
    m.imm32(TRANS, 4); a.movl_pool('lv_sig', 5); a.mov_imm(len(SIGW), 6)
    l = m.newlabel('eq'); a.deflabel(l)
    a.movw_ld(4, 0); a.extu_w(0, 0); a.movw_ld(5, 1); a.extu_w(1, 1); a.cmpeq(1, 0); m.bf_far(mism)
    a.add_imm(2, 4); a.add_imm(2, 5); a.dt(6); a.bf_lbl(l)
    # count literals: r9 = original, r10 = ours
    a.mov_imm(0, 9); a.mov_imm(0, 10)
    m.imm32(T_OFF, 11); a.add_rr(8, 11)                                     # r11 = P + T
    a.movl_pool('lv_lits', 5); a.mov_imm(len(LITS), 6)
    l = m.newlabel('cl'); a.deflabel(l)
    a.movl_ld(5, 1); a.movl_ld(1, 3)
    m.imm32(TRANS, 4); a.cmpeq(4, 3); n1 = m.newlabel('n1'); a.bf_lbl(n1); a.add_imm(1, 9); a.deflabel(n1)
    a.cmpeq(11, 3); n2 = m.newlabel('n2'); a.bf_lbl(n2); a.add_imm(1, 10); a.deflabel(n2)
    a.add_imm(4, 5); a.dt(6); a.bf_lbl(l)
    a.mov_rm_rn(9, 0); a.add_rr(10, 0); a.cmp_imm(len(LITS)); m.bf_far(mism)     # a literal we don't know
    # blob current?
    a.mov_imm(0, 7)
    a.movl_ld(8, 3); m.imm32(MAGIC, 4); a.cmpeq(4, 3); l5 = m.newlabel('l5'); a.bf_lbl(l5)
    a.movl_ld_disp(8, 4, 3); m.imm32(VERSION, 4); a.cmpeq(4, 3); a.bf_lbl(l5); a.mov_imm(1, 7)
    a.deflabel(l5)
    ld(m, WANT, 0); a.extu_b(0, 0)
    a.tst_rr(10, 10); allorig = m.newlabel('allorig'); m.bt_far(allorig)
    # some or all ours: wanted, all ours and blob current -> ON; otherwise unhook (retry next time)
    a.tst_rr(0, 0); unh = m.newlabel('unh'); m.bt_far(unh)
    a.tst_rr(7, 7); m.bt_far(unh)
    a.mov_rm_rn(10, 0); a.cmp_imm(len(LITS)); m.bf_far(unh)
    a.bra_lbl(on); a.nop()
    a.deflabel(unh)
    a.movl_pool('lv_unhook', 2); a.jsr(2); a.nop()
    a.bra_lbl(off); a.nop()
    m.pool_jump()
    a.deflabel(allorig)
    a.tst_rr(0, 0); m.bt_far(off)
    a.movl_pool('lv_hook', 2); a.jsr(2); a.nop()
    a.bra_lbl(on); a.nop()
    a.deflabel(on); a.mov_imm(1, 0); a.bra_lbl(done); a.nop()
    a.deflabel(off); a.mov_imm(2, 0); a.bra_lbl(done); a.nop()
    a.deflabel(mism); a.mov_imm(3, 0); a.bra_lbl(done); a.nop()
    a.deflabel(noload); a.mov_imm(4, 0)
    a.deflabel(done)
    st(m, 0, STATUS)
    for r in (11, 10, 9, 8): a.movl_ld_inc(15, r)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()

    # ---- lv_hook (r8 = P, r11 = P + T): copy the blob, then the 4 literals (one atomic store each) ----
    a.deflabel('lv_hook')
    a.movl_pool('lv_blob', 4); a.mov_rm_rn(8, 5); m.imm32(len(BLOB), 6)
    l = m.newlabel('cp'); a.deflabel(l)
    a.movw_ldinc(4, 0); a.movw_st(0, 5); a.add_imm(2, 5); a.dt(6); a.bf_lbl(l)
    a.movl_pool('lv_lits', 5); a.mov_imm(len(LITS), 6)
    l = m.newlabel('hl'); a.deflabel(l)
    a.movl_ld(5, 1); a.movl_st(11, 1); a.add_imm(4, 5); a.dt(6); a.bf_lbl(l)
    a.rts(); a.nop()
    m.pool_jump()

    # ---- lv_unhook: the 4 literals back to the OS translator. Blob stays parked ----
    a.deflabel('lv_unhook')
    m.imm32(TRANS, 3)
    a.movl_pool('lv_lits', 5); a.mov_imm(len(LITS), 6)
    l = m.newlabel('ul'); a.deflabel(l)
    a.movl_ld(5, 1); a.movl_st(3, 1); a.add_imm(4, 5); a.dt(6); a.bf_lbl(l)
    a.rts(); a.nop()
    m.pool_jump()

    # ---- data ----
    a.deflabel('lv_lits')
    for v in LITS: a._emit(v & 0xFFFF); a._emit(v >> 16)
    a.deflabel('lv_sig')
    for w in SIGW: a._emit(w)
    a.deflabel('lv_blob')
    for w in BLOB: a._emit(w)
    for k, t in TEXTS.items():
        a.deflabel('lv_t%d' % k)
        for i in range(0, 16, 2):
            s = t.ljust(16)[i:i + 2]; a._emit(ord(s[0]) | (ord(s[1]) << 8))
    a.deflabel('lv_end')

def tick(m, force=False):
    a = m.a
    skip = m.newlabel('skip')
    if not force:
        ld(m, CNT, 0); a.add_imm(-1, 0); a.cmppl(0); st(m, 0, CNT); m.bt_far(skip)
    sti(m, CHECK_EVERY, CNT)
    a.movl_pool('lv_sync', 2); a.jsr(2); a.nop()
    a.deflabel(skip)

def show(m):
    a = m.a
    same = m.newlabel('same')
    ld(m, STATUS, 0); ld(m, SHOWN, 1); a.cmpeq(1, 0); m.bt_far(same)
    st(m, 0, SHOWN)
    for k in TEXTS:
        nx = m.newlabel('nx'); a.cmp_imm(k); m.bf_far(nx)
        a.movl_pool('lv_t%d' % k, 4); a.bra_lbl(same + '_cp'); a.nop()
        a.deflabel(nx)
    a.bra_lbl(same); a.nop()
    a.deflabel(same + '_cp')
    m.imm32(pg.addr['dlabels'][STL], 5); a.mov_imm(16, 6)
    l = m.newlabel('lc'); a.deflabel(l); a.movb_ldinc(4, 0); a.movb_st(0, 5); a.add_imm(1, 5); a.dt(6); a.bf_lbl(l)
    m.imm32(EVQ + 0x70, 1); a.mov_imm(1, 0); a.movl_st(0, 1)
    a.deflabel(same)
    m.pool_jump()

def fire(m):
    tick(m); show(m)
    subs(m)
pg.on_fire(fire)

def inactive(m):
    tick(m)
pg.on_inactive(inactive)

def doit(m):
    a = m.a
    ld(m, WANT, 0); a.mov_imm(1, 1); a.xor_rr(1, 0); st(m, 0, WANT)
    tick(m, force=True); show(m)
    m.imm32(EVQ + 0x70, 1); a.mov_imm(1, 0); a.movl_st(0, 1)
pg.on_doit(doit)


# ================================================================ emulator test
def _test(out):
    from testkit import PageTest
    fwb = open(FW_FILE, 'rb').read(); FBASE = 0x8849495C
    t = PageTest(pg, out); h, e = t.h, t.e
    r16 = lambda ad: e.rd(ad, 2)
    lits = lambda: [h.ram_r32(x) for x in LITS]
    B = h.ram_r32(MGR + 4); P = (B + PARK_OFF) & 0xDFFFFFFF

    # 0. no OS code in the emulator's RAM: OS MISMATCH, nothing written
    t.fire(CHECK_EVERY + 2)
    assert h.ram_r32(STATUS) == 3 and lits() == [0] * 4, (h.ram_r32(STATUS), lits())
    print("  ok 0: OS code not there -> OS MISMATCH, nothing written")

    def load_os(a0, a1):
        for ad in range(a0, a1, 2): h.ram_w16(ad, struct.unpack('<H', fwb[ad - FBASE:ad - FBASE + 2])[0])
    RANGES = ((0x884B81B0, 0x884B8470), (0x884E56B8, 0x884E56BE), (0x884E58D0, 0x884E58D4),
              (0x884B7AB0, 0x884B7AC0)) + tuple((x, x + 4) for x in LITS)
    for r in RANGES: load_os(*r)
    assert lits() == [TRANS] * 4 and [r16(TRANS + 2 * k) for k in range(len(SIGW))] == SIGW
    before = {ad: r16(ad) for r in RANGES for ad in range(*r, 2)}

    # 1. hooks by itself (default ON): only the 4 literals change, blob parked
    t.fire(CHECK_EVERY + 2)
    assert h.ram_r32(STATUS) == 1, h.ram_r32(STATUS)
    assert h.ram_r32(PARK) == P and h.ram_r32(P) == MAGIC and [r16(P + 2 * k) for k in range(len(BLOB))] == BLOB
    assert lits() == [P + T_OFF] * 4
    changed = {ad for ad, v in before.items() if r16(ad) != v}
    assert changed <= {x + d for x in LITS for d in (0, 2)}, [hex(x) for x in sorted(changed)]
    print("  ok 1: hooked: 4 literals -> T48 %08x (blob %d bytes at P=%08x), no OS code changed" % (P + T_OFF, len(BLOB) * 2, P))

    # 2. the live press/release call site 0x884B7AB6..0x884B7ABC with the real OS translator vs T48
    SEQ, PROG, FR = 0x88350000, 0x88360000, 0x88370000
    h.ram_w32(SEQ + SEQ_PROG, PROG)
    for i in range(48): e.wr(PROG + PAD2NOTE + i, 35 + i, 1)
    def call(lit_val, on, apad, typ, T, pad48, vel):
        h.ram_w32(0x884B7C6C, lit_val)
        e.wr(S_OBJ + 8, on, 4); e.wr(S_OBJ + 12, apad, 1); e.wr(S_OBJ + 16, typ, 4); e.wr(S_OBJ + 20, T & 0xFF, 1)
        e.wr(FR + 24, pad48, 1); e.wr(FR + 28, vel, 1); e.wr(FR + 32, 0xEE, 1); e.wr(FR + 36, 0xAA, 1); e.wr(FR + 40, 0xBB, 1)
        e.wr(FR, FR + 36, 4); e.wr(FR + 4, FR + 40, 4)
        regs = [0x33330000 + i for i in range(16)]
        regs[4] = SEQ; regs[5] = FR + 24; regs[6] = FR; regs[7] = FR + 32; regs[15] = FR
        e.r = regs[:]; e.pc = 0x884B7AB6; e.pr = 0xDEADBEEE; e.maxsteps = 5000
        assert e.run(stop_pc=0x884B7ABC), "call site did not come back"
        for i in range(8, 16): assert e.r[i] == regs[i], "r%d changed" % i
        return tuple(e.rd(FR + o, 1) for o in (24, 28, 32, 36, 40))      # pad, vel, note, type, value
    OURS = P + T_OFF
    n = 0
    for on in (0, 1):
        for typ in (0, 1):
            for apad in (0, 5, 13, 47):
                for T in (-12, -3, 0, 7):
                    for pad48 in range(48):
                        for vel in (0, 100):
                            os_r = call(TRANS, on, apad, typ, T, pad48, vel)
                            our = call(OURS, on, apad, typ, T, pad48, vel)
                            if on and typ == 0:
                                want = (apad, VTAB[pad48] if vel else 0, 35 + apad, 0 if vel else 0xAA, 0 if vel else 0xBB)
                                assert our == want, (on, typ, apad, T, pad48, vel, our, want, os_r)
                                if vel: assert os_r[1] == 127 * (pad48 % 12 + 1) // 12   # stock = 12 steps (HW-measured)
                            else:
                                assert our == os_r, (on, typ, apad, T, pad48, vel, our, os_r)
                            n += 1
    h.ram_w32(0x884B7C6C, OURS)
    print("  ok 2: %d calls through the real call site: Velo = 48 steps over A01..D12 (%d..%d), pad/note = assigned pad,"
          " release untouched; 12 LEVELS off and Tune exactly as the OS" % (n, VTAB[0], VTAB[-1]))

    # 3. DO IT = off: literals back to the OS, blob stays; DO IT again = on
    t.open(); t.doit(); t.fire(2)
    assert h.ram_r32(STATUS) == 2 and lits() == [TRANS] * 4 and t.label(STL, 16).rstrip() == TEXTS[2]
    assert all(r16(ad) == v for ad, v in before.items()) and h.ram_r32(P) == MAGIC
    t.doit(); t.fire(2)
    assert h.ram_r32(STATUS) == 1 and lits() == [OURS] * 4 and t.label(STL, 16).rstrip() == TEXTS[1]
    print("  ok 3: DO IT off -> OS bytes exactly back (blob kept); DO IT on -> hooked again; label follows")

    # 4. stale blob version -> unhook, then re-hook (page closed)
    h.ram_w32(P + 4, 99); t.close(); t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 2 and lits() == [TRANS] * 4
    t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 1 and h.ram_r32(P + 4) == VERSION and lits() == [OURS] * 4
    print("  ok 4: stale blob version -> unhooked, then re-hooked with the current one (from inactive)")

    # 5. half state (one literal back) -> all back, then hooked; unknown literal / OS words -> OS MISMATCH
    h.ram_w32(LITS[2], TRANS); t.fire(CHECK_EVERY + 1); assert lits() == [TRANS] * 4
    t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1
    h.ram_w32(LITS[1], 0x12345678); t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 3 and h.ram_r32(LITS[1]) == 0x12345678 and h.ram_r32(LITS[0]) == OURS
    h.ram_w32(LITS[1], OURS); t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1
    h.ram_w16(TRANS + 20, 0x1234); t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 3 and lits() == [OURS] * 4
    h.ram_w16(TRANS + 20, SIGW[10]); t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1
    print("  ok 5: half-done hook repaired; unknown literal or OS words -> OS MISMATCH, nothing written")

if __name__ == '__main__':
    here = os.path.dirname(os.path.abspath(__file__))
    out = os.path.join(here, '..', '..', 'duncehat', 'build', 'LEVEL48.WAV')
    pg.build_wav(out)
    print("blob: %d bytes, T48=+%#x" % (len(BLOB) * 2, T_OFF))
    _test(out)
    print("OK: LEVEL48.WAV built and tested in the emulator (NOT yet on hardware)")
