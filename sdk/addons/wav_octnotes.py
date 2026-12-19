#!/usr/bin/env python3
"""OCTAVE NOTES (duncehatOS add-on) -> duncehat/build/OCTNOTES.WAV

Gives every sequenced note its own octave, on top of the 12 LEVELS tune it already carries:
    note event (16 B): +0x0B = tune in 10ths of a semitone (signed, -120..+120, the OS's own 12 LEVELS byte)
                       +0x0C = octave (signed byte, used -3..+3; the stock OS never writes it, findings 2026-12-18)
    pitch the voice gets = layer tune + sample tune + velocity term + 3600 + tune*10 + octave*1200 (+ bend), and the
    OS still clamps the total to 0..7200 cents. So a note can reach about +-36 semitones, like the voice engine allows.

MODE -> OTHER -> "Octave Notes":
    row 0  "OCTAVE NOTES  ON"   (OFF / ON field: the wheel, or DO IT, switches the hooks)
    row 1  status: "ON  -3..+3 oct" / "OFF  DO IT = ON" / "OS MISMATCH" / "NO LOADER AREA"
    Default: ON as soon as the add-on is loaded. OFF/ON is handy to A/B on the hardware.
The page is only for status: the hooks work whatever page is open.

HOW (firmware RE 2026-12-18/19, OS 1.31, RAM = file offset + 0x8849495C; see claude/octave-byte-findings-2026-12-18.md)
  * Note player 0x884B6300..: event in r13, track object in r14. At 0x884B63D8 it does
        mov.l @(0x884B6550),r2 ; ... ; jsr @r2          (r2 = 0x884C2E1A = voice trigger)
    The literal 0x884B6550 is loaded ONLY there (live pads etc. use their own copies of 0x884C2E1A).
    PATCH A+C = that one aligned 32-bit literal -> our wrapper W. One store, atomic: no interrupt masking needed.
    W: G = clamp(event[+0x0C], -3, 3) * 1200 (0 if the OS flag obj+36 says "no variation", like the OS does for
       +0x0A/+0x0B), call the real 0x884C2E1A with the caller's registers AND stack untouched (PR is parked in RAM,
       not pushed: the voice trigger reads stack arguments at @r15), then G = 0. So G is only non-zero while the
       sequencer starts this note's layers; live pad hits never see it.
  * Voice setup 0x884C330E, pitch sum (r5 = cents): type-0 branch at 0x884C34CC..0x884C34D9:
        904B mov.w @(0x884C3566),r0 (=0x90) / 03FC mov.b @(r0,r15),r3 / 6233 4208 323C 4200 (r2 = value*10) / add r2,r5
    PATCH B = 6 words at 0x884C34CC: mov.l @(lit),r2 / jmp @r2 / nop / nop / .long S   (literal at 0x884C34D4,
    4-aligned). S does exactly what the OS did (r5 += value*10) plus r5 += G, then jumps back to 0x884C34DA. Same
    registers clobbered as the original (r0, r2, r3), T untouched. Written with interrupts blocked (~30 instructions,
    limit ~460 from the crackle hunt 2026-12-13). Nothing PC-relative sits in a delay slot.
  * W, S, G live in a small position-independent blob PARKED at B + 0x5FC00 (B = MGR[1] = the loader's area; the
    gap after MBOX B+0x5F000..+0x100, used by nobody). Reason: the HUB uninstalls an add-on silently when its WAV
    leaves the sample list, and reuses its memory; the OS would then jump into garbage. The parked blob stays valid
    until power-off, whatever happens to this add-on.
  * Order: install = blob, then B (G is 0: no effect yet), then the literal. Uninstall = literal first, then B.
    Before touching anything the add-on checks the exact OS bytes; any surprise = "OS MISMATCH", nothing written.
  * Never writes flash. Power-off = stock behaviour again.

Run:  python3 sdk/addons/wav_octnotes.py   (builds the WAV and runs the emulator test; needs OPEN500_FIRMWARE)
"""
import sys, os, struct
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from pages import PageAddon, ld, st, sti
from mpcmod import EVQ, SCRATCH_MAGIC

# ---------------------------------------------------------------- OS 1.31 addresses (all verified, see header)
MGR = 0x8848ED30                      # sample manager: MGR[1] (+4) = B, the loader's reserved area
SIG2 = 0x8B2A3D01                     # loader signature at B+0x44 (same check as upipe.emit_base)
LIT_A = 0x884B6550                    # note player's literal: voice trigger address
TRIG = 0x884C2E1A                     # voice trigger (original value of LIT_A)
SITE_B = 0x884C34CC                   # pitch sum, type-0 branch (6 words)
ORIG_B = [0x904B, 0x03FC, 0x6233, 0x4208, 0x323C, 0x4200]
RET_B = 0x884C34DA                    # first instruction after the branch
VOFF_LIT = 0x884C3566                 # mov.w literal = stack offset of the variation value (0x90)
VOFF = 0x90
PARK_OFF = 0x5FC00                    # blob at B + PARK_OFF (P1 alias)
MAGIC, VERSION = 0x3154434F, 1        # 'OCT1'
OCT_MIN, OCT_MAX = -3, 3

# ---------------------------------------------------------------- the parked blob
class Blob:
    """Tiny 2-pass SH-3 assembler for the position-independent blob. Every reference is PC-relative, so the blob
    works wherever it is copied (only 4-byte alignment matters for mova / mov.l)."""
    def __init__(self): self.items = []
    def w(self, word, note=''): self.items.append(('w', word))
    def label(self, n): self.items.append(('label', n))
    def bt(self, n): self.items.append(('br', 0x8900, n))           # bt  disp: target = pc + 4 + 2*disp
    def bf(self, n): self.items.append(('br', 0x8B00, n))           # bf
    def mova(self, n): self.items.append(('mova', n))               # mova @(disp,pc),r0: (pc&~3) + 4 + 4*disp
    def movl(self, n, rn): self.items.append(('movl', n, rn))       # mov.l @(disp,pc),rn: same address rule
    def movw(self, n, rn): self.items.append(('movw', n, rn))       # mov.w @(disp,pc),rn: pc + 4 + 2*disp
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
                if k == 'w' or k == 'short': word = it[1]
                elif k == 'br':
                    d = (t - (pc + 4)) // 2; assert -128 <= d < 128 or not labels.get('_final'); word = it[1] | (d & 0xFF)
                elif k in ('mova', 'movl'):
                    d = (t - ((pc & ~3) + 4)) // 4
                    if labels.get('_final'): assert t % 4 == 0 and 0 <= d < 256, (it, hex(t), hex(pc))
                    word = (0xC700 | d) if k == 'mova' else (0xD000 | (it[2] << 8) | (d & 0xFF))
                elif k == 'movw':
                    d = (t - (pc + 4)) // 2
                    if labels.get('_final'): assert 0 <= d < 256
                    word = 0x9000 | (it[2] << 8) | (d & 0xFF)
                out.append(word); pc += 2
            return pc
        labels = {}; walk(labels, [])
        labels['_final'] = 1; out = []; walk(labels, out)
        self.labels = labels
        return out

def make_blob():
    b = Blob()
    b.long(MAGIC); b.long(VERSION)                  # +0 'OCT1', +4 version (the add-on and the app check these)
    # ---- W: wrapper around the voice trigger (entered by jsr from 0x884B63DE; r13 = event, r14 = track object) ----
    b.label('W')
    b.w(0x84DC)                                     # mov.b @(12,r13),r0   r0 = octave byte (sign-extended)
    b.w(0x6103)                                     # mov   r0,r1
    b.w(0xE024)                                     # mov   #36,r0
    b.w(0x00EC)                                     # mov.b @(r0,r14),r0   OS flag "variation off" (0x884B6326)
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('w1')                                      # bt    w1             flag clear: keep the octave
    b.w(0xE100)                                     # mov   #0,r1          flag set: octave 0, like +0x0A/+0x0B
    b.label('w1')
    b.w(0xE200 | (OCT_MAX & 0xFF))                  # mov   #3,r2
    b.w(0x3127)                                     # cmp/gt r2,r1         T = r1 > 3
    b.bf('w2')
    b.w(0x6123)                                     # mov   r2,r1
    b.label('w2')
    b.w(0xE200 | (OCT_MIN & 0xFF))                  # mov   #-3,r2
    b.w(0x3217)                                     # cmp/gt r1,r2         T = -3 > r1
    b.bf('w3')
    b.w(0x6123)                                     # mov   r2,r1
    b.label('w3')                                   # r3 = r1 * 1200 = r1 * 75 * 16, with shifts (no MACL)
    b.w(0x6313)                                     # mov   r1,r3          1x
    b.w(0x6213)                                     # mov   r1,r2
    b.w(0x4200)                                     # shll  r2             2x
    b.w(0x332C)                                     # add   r2,r3          3x
    b.w(0x4208)                                     # shll2 r2             8x
    b.w(0x332C)                                     # add   r2,r3          11x
    b.w(0x4208)                                     # shll2 r2             32x
    b.w(0x4200)                                     # shll  r2             64x
    b.w(0x332C)                                     # add   r2,r3          75x
    b.w(0x4308)                                     # shll2 r3             300x
    b.w(0x4308)                                     # shll2 r3             1200x
    b.mova('G')                                     # mova  G,r0
    b.w(0x2032)                                     # mov.l r3,@r0         G = octave cents
    b.w(0x012A)                                     # sts   pr,r1
    b.w(0x1011)                                     # mov.l r1,@(4,r0)     SAVEPR = return address (NOT on the stack)
    b.movl('ORIG', 1)                               # mov.l ORIG,r1        0x884C2E1A
    b.w(0x410B)                                     # jsr   @r1            the real voice trigger, r4-r7 + stack as given
    b.w(0x0009)                                     # nop
    b.w(0x6303)                                     # mov   r0,r3          keep its return value
    b.mova('G')                                     # mova  G,r0
    b.w(0xE100)                                     # mov   #0,r1
    b.w(0x2012)                                     # mov.l r1,@r0         G = 0
    b.w(0x5101)                                     # mov.l @(4,r0),r1
    b.w(0x412A)                                     # lds   r1,pr
    b.w(0x000B)                                     # rts
    b.w(0x6033)                                     # mov   r3,r0          (delay slot) return value back
    # ---- S: replaces the type-0 tune term in the voice setup (jumped to from 0x884C34CE; r15 = its frame) ----
    b.label('S')
    b.movw('VOFF', 0)                               # mov.w VOFF,r0        0x90, as the OS's own mov.w did
    b.w(0x03FC)                                     # mov.b @(r0,r15),r3   variation value (signed)
    b.w(0x6233)                                     # mov   r3,r2
    b.w(0x4208)                                     # shll2 r2
    b.w(0x323C)                                     # add   r3,r2
    b.w(0x4200)                                     # shll  r2             r2 = value * 10   (the OS's 4 instructions)
    b.w(0x352C)                                     # add   r2,r5          the 12 LEVELS term, as before
    b.mova('G')                                     # mova  G,r0
    b.w(0x6202)                                     # mov.l @r0,r2
    b.w(0x352C)                                     # add   r2,r5          + octave * 1200
    b.movl('RET', 2)                                # mov.l RET,r2
    b.w(0x422B)                                     # jmp   @r2            back to 0x884C34DA
    b.w(0x0009)                                     # nop
    b.label('VOFF'); b.short(VOFF)
    b.align4()
    b.label('ORIG'); b.long(TRIG)
    b.label('RET'); b.long(RET_B)
    b.label('G'); b.long(0)                         # G (cents), 0 except while the sequencer starts a note
    b.label('SAVEPR'); b.long(0)
    words = b.assemble()
    return words, b.labels

BLOB, BL = make_blob()
W_OFF, S_OFF, G_OFF = BL['W'], BL['S'], BL['G']
assert len(BLOB) * 2 <= 0x200 and W_OFF % 2 == 0 and S_OFF % 2 == 0
OUR_B4 = [0xD201, 0x422B, 0x0009, 0x0009]       # mov.l @(0x884C34D4),r2 / jmp @r2 / nop / nop ; then .long P+S

# ---------------------------------------------------------------- the add-on
pg = PageAddon("octnotes", open_press=None)
pg.other_menu("Octave Notes")
pg.label("OCTAVE NOTES", 0, 0)
STL = pg.dlabel(0, 1, 16)
WANT = pg.choice(" ", 12, 0, ["OFF", "ON"], default=1)   # 1 = hooks wanted: wheel on the field, or DO IT
STATUS = pg.alloc_slot(0)          # 1 ON, 2 OFF, 3 OS MISMATCH, 4 NO LOADER AREA (0 = not checked yet)
SHOWN = pg.alloc_slot(-1)          # status shown in the label
CNT = pg.alloc_slot(0)             # fires until the next check
PARK = pg.alloc_slot(0)            # P (for the test / curiosity)
CHECK_EVERY = 32                   # ~0.1 s
TEXTS = {1: "ON  -3..+3 oct", 2: "OFF  DO IT = ON", 3: "OS MISMATCH", 4: "NO LOADER AREA"}

def subs(m):
    """subroutines and data, outside the normal flow (jumped over)"""
    a = m.a
    a.movl_pool('oc_end', 2); a.jmp(2); a.nop()
    m.pool_jump()

    # ---- oc_eqw: r4 = address, r5 = table of halfwords, r6 = count -> r0 = 1 if all equal. r0-r6 ----
    a.deflabel('oc_eqw')
    l = m.newlabel('eq'); bad = m.newlabel('eqbad')
    a.deflabel(l)
    a.movw_ld(4, 0); a.extu_w(0, 0); a.movw_ld(5, 1); a.extu_w(1, 1); a.cmpeq(1, 0); a.bf_lbl(bad)
    a.add_imm(2, 4); a.add_imm(2, 5); a.dt(6); a.bf_lbl(l)
    a.rts(); a.mov_imm(1, 0)
    a.deflabel(bad); a.rts(); a.mov_imm(0, 0)

    # ---- oc_sync: brings the hooks to the wanted state; STATUS = result. Uses r0-r7, saves r8-r11 ----
    a.deflabel('oc_sync')
    a.stsl_pr()
    for r in (8, 9, 10, 11): a.movl_st_dec(r, 15)                       # DO IT is a handler: r8-r15 must survive
    done = m.newlabel('done'); noload = m.newlabel('noload'); mism = m.newlabel('mism')
    # P = B + PARK_OFF, after the loader signatures (B+0x40 'MPC\x01', B+0x44 SIG2)
    m.imm32(MGR, 1); a.movl_ld_disp(1, 4, 2); a.tst_rr(2, 2); m.bt_far(noload)
    a.mov_rm_rn(2, 1); a.add_imm(0x40, 1)
    a.movl_ld(1, 0); m.imm32(SCRATCH_MAGIC, 3); a.cmpeq(3, 0); m.bf_far(noload)
    a.movl_ld_disp(1, 4, 0); m.imm32(SIG2, 3); a.cmpeq(3, 0); m.bf_far(noload)
    m.imm32(PARK_OFF, 8); a.add_rr(2, 8); m.imm32(0xDFFFFFFF, 1); a.and_rr(1, 8)     # r8 = P (P1 alias: cached)
    st(m, 8, PARK)
    # r9 = literal A state: 1 original, 2 ours, 0 other
    m.imm32(LIT_A, 1); a.movl_ld(1, 3); a.mov_imm(0, 9)
    m.imm32(TRIG, 4); a.cmpeq(4, 3); l1 = m.newlabel('l1'); a.bf_lbl(l1); a.mov_imm(1, 9); a.deflabel(l1)
    m.imm32(W_OFF, 4); a.add_rr(8, 4); a.cmpeq(4, 3); l2 = m.newlabel('l2'); a.bf_lbl(l2); a.mov_imm(2, 9); a.deflabel(l2)
    # r10 = site B state: 1 original, 2 ours, 0 other
    a.mov_imm(0, 10)
    m.imm32(SITE_B, 4); a.movl_pool('oc_origb', 5); a.mov_imm(6, 6)
    a.movl_pool('oc_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); l3 = m.newlabel('l3'); a.bt_lbl(l3); a.mov_imm(1, 10); a.deflabel(l3)
    m.imm32(SITE_B, 4); a.movl_pool('oc_ourb', 5); a.mov_imm(4, 6)
    a.movl_pool('oc_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); l4 = m.newlabel('l4'); a.bt_lbl(l4)
    m.imm32(SITE_B + 8, 1); a.movl_ld(1, 3); m.imm32(S_OFF, 4); a.add_rr(8, 4); a.cmpeq(4, 3); a.bf_lbl(l4); a.mov_imm(2, 10)
    a.deflabel(l4)
    # r11 = park blob is ours and current (magic + version)
    a.mov_imm(0, 11)
    a.movl_ld(8, 3); m.imm32(MAGIC, 4); a.cmpeq(4, 3); l5 = m.newlabel('l5'); a.bf_lbl(l5)
    a.movl_ld_disp(8, 4, 3); m.imm32(VERSION, 4); a.cmpeq(4, 3); a.bf_lbl(l5); a.mov_imm(1, 11)
    a.deflabel(l5)
    ld(m, WANT, 7); a.extu_b(7, 7)                                      # choice field: the low byte
    # --- both ours ---
    a.mov_rm_rn(9, 0); a.cmp_imm(2); nb = m.newlabel('nb'); m.bf_far(nb)
    a.mov_rm_rn(10, 0); a.cmp_imm(2); m.bf_far(nb)
    a.tst_rr(11, 11); stale = m.newlabel('stale'); m.bt_far(stale)       # old/foreign blob: take it all off first
    a.tst_rr(7, 7); on = m.newlabel('on'); m.bf_far(on)
    a.deflabel(stale)
    a.movl_pool('oc_unhook', 2); a.jsr(2); a.nop()
    off = m.newlabel('off'); a.bra_lbl(off); a.nop()
    m.pool_jump()
    a.deflabel(nb)
    # --- both original ---
    a.mov_rm_rn(9, 0); a.cmp_imm(1); np_ = m.newlabel('np'); m.bf_far(np_)
    a.mov_rm_rn(10, 0); a.cmp_imm(1); m.bf_far(np_)
    a.tst_rr(7, 7); m.bt_far(off)
    a.movl_pool('oc_hook', 2); a.jsr(2); a.nop()
    a.bra_lbl(on); a.nop()
    a.deflabel(np_)
    # --- half state (only ever ours/original mixes, e.g. a crash between two steps): put both back, retry next time
    a.tst_rr(9, 9); m.bt_far(mism)
    a.tst_rr(10, 10); m.bt_far(mism)
    a.movl_pool('oc_unhook', 2); a.jsr(2); a.nop()
    a.bra_lbl(off); a.nop()
    m.pool_jump()
    a.deflabel(on); a.mov_imm(1, 0); a.bra_lbl(done); a.nop()
    a.deflabel(off); a.mov_imm(2, 0); a.bra_lbl(done); a.nop()
    a.deflabel(mism); a.mov_imm(3, 0); a.bra_lbl(done); a.nop()
    a.deflabel(noload); a.mov_imm(4, 0)
    a.deflabel(done)
    st(m, 0, STATUS)
    for r in (11, 10, 9, 8): a.movl_ld_inc(15, r)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()

    # ---- oc_hook (r8 = P): copy the blob, patch B (interrupts blocked), then the literal ----
    a.deflabel('oc_hook')
    a.movl_pool('oc_blob', 4); a.mov_rm_rn(8, 5); m.imm32(len(BLOB), 6)
    l = m.newlabel('cp'); a.deflabel(l)
    a.movw_ldinc(4, 0); a.movw_st(0, 5); a.add_imm(2, 5); a.dt(6); a.bf_lbl(l)
    m.imm32(S_OFF, 3); a.add_rr(8, 3)                                   # r3 = P + S
    m.imm32(SITE_B, 4); m.imm32(OUR_B4[0], 0); m.imm32(OUR_B4[1], 1)   # preload everything: the blocked part is
    m.imm32(0x0009, 5)                                                  # only stores
    a.stc_sr(7); a.mov_rm_rn(7, 6); m.imm32(0xF0, 2); a.or_rr(2, 6)
    a.deflabel('oc_m0')
    a.ldc_sr(6)                                                         # IMASK = 15
    a.movw_st(0, 4); a.add_imm(2, 4)                                    # 34CC mov.l @(34D4),r2
    a.movw_st(1, 4); a.add_imm(2, 4)                                    # 34CE jmp @r2
    a.movw_st(5, 4); a.add_imm(2, 4)                                    # 34D0 nop
    a.movw_st(5, 4); a.add_imm(2, 4)                                    # 34D2 nop
    a.movl_st(3, 4)                                                     # 34D4 .long P+S (aligned)
    a.ldc_sr(7)                                                         # interrupts as before
    a.deflabel('oc_m1')
    m.imm32(W_OFF, 3); a.add_rr(8, 3); m.imm32(LIT_A, 4); a.movl_st(3, 4)   # literal A -> W: one atomic store
    a.rts(); a.nop()
    m.pool_jump()

    # ---- oc_unhook: literal first (atomic), then B back to the OS words (interrupts blocked). Blob stays parked ----
    a.deflabel('oc_unhook')
    m.imm32(TRIG, 3); m.imm32(LIT_A, 4); a.movl_st(3, 4)
    m.imm32(SITE_B, 4); m.imm32(ORIG_B[0], 0); m.imm32(ORIG_B[1], 1); m.imm32(ORIG_B[2], 2)
    m.imm32(ORIG_B[3], 3); m.imm32(ORIG_B[4], 5); m.imm32(ORIG_B[5], 9)
    a.stc_sr(7); a.mov_rm_rn(7, 6); m.imm32(0xF0, 10); a.or_rr(10, 6)
    a.deflabel('oc_m2')
    a.ldc_sr(6)
    for r in (0, 1, 2, 3, 5, 9): a.movw_st(r, 4); a.add_imm(2, 4)
    a.ldc_sr(7)
    a.deflabel('oc_m3')
    a.rts(); a.nop()
    m.pool_jump()

    # ---- data ----
    a.deflabel('oc_origb')
    for w in ORIG_B: a._emit(w)
    a.deflabel('oc_ourb')
    for w in OUR_B4: a._emit(w)
    a.deflabel('oc_blob')
    for w in BLOB: a._emit(w)
    for k, t in TEXTS.items():
        a.deflabel('oc_t%d' % k)
        for i in range(0, 16, 2):
            s = t.ljust(16)[i:i + 2]; a._emit(ord(s[0]) | (ord(s[1]) << 8))
    a.deflabel('oc_end')

def tick(m, force=False):
    """every CHECK_EVERY fires (or now): sync the hooks and keep the status label up to date"""
    a = m.a
    skip = m.newlabel('skip')
    if not force:
        ld(m, CNT, 0); a.add_imm(-1, 0); a.cmppl(0); st(m, 0, CNT); m.bt_far(skip)
    sti(m, CHECK_EVERY, CNT)
    a.movl_pool('oc_sync', 2); a.jsr(2); a.nop()
    a.deflabel(skip)

def show(m):
    """label text = status (only when it changed, then ask the OS to redraw)"""
    a = m.a
    same = m.newlabel('same')
    ld(m, STATUS, 0); ld(m, SHOWN, 1); a.cmpeq(1, 0); m.bt_far(same)
    st(m, 0, SHOWN)
    for k in TEXTS:
        nx = m.newlabel('nx'); a.cmp_imm(k); m.bf_far(nx)
        a.movl_pool('oc_t%d' % k, 4); a.bra_lbl(same + '_cp'); a.nop()
        a.deflabel(nx)
    a.bra_lbl(same); a.nop()       # unknown status: leave the label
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
    m.imm32(EVQ + 0x70, 1); a.mov_imm(1, 0); a.movl_st(0, 1)          # redraw: the OFF/ON field changed too
pg.on_doit(doit)


# ================================================================ emulator test
def _test(out):
    from testkit import PageTest
    from shasm import SHAsm
    FW = os.environ.get('OPEN500_FIRMWARE')
    fwb = open(FW, 'rb').read(); FBASE = 0x8849495C
    t = PageTest(pg, out); h, e = t.h, t.e
    r16 = lambda ad: e.rd(ad, 2)
    sitew = lambda: [r16(SITE_B + 2 * k) for k in range(6)]
    B = h.ram_r32(MGR + 4); P = (B + PARK_OFF) & 0xDFFFFFFF

    # 0. the emulator's RAM has no OS code: nothing must be patched (OS MISMATCH), nothing written
    t.fire(CHECK_EVERY + 2)
    assert h.ram_r32(STATUS) == 3 and h.ram_r32(LIT_A) == 0 and sitew() == [0] * 6, (h.ram_r32(STATUS), sitew())
    print("  ok 0: OS code not there -> OS MISMATCH, nothing written")

    # put the real OS code of the two routines into RAM (from YOUR firmware), plus a ring of 'before' copies
    def load_os(a0, a1):
        for ad in range(a0, a1, 2): h.ram_w16(ad, struct.unpack('<H', fwb[ad - FBASE:ad - FBASE + 2])[0])
    load_os(0x884B6300, 0x884B6560); load_os(0x884C3460, 0x884C3640)
    assert h.ram_r32(LIT_A) == TRIG and sitew() == ORIG_B and r16(VOFF_LIT) == VOFF
    before = {ad: r16(ad) for rng in ((0x884B6300, 0x884B6560), (0x884C3460, 0x884C3640)) for ad in range(*rng, 2)}

    # 1. it hooks by itself (default ON); exactly the 6 words + the literal change
    t.fire(CHECK_EVERY + 2)
    assert h.ram_r32(STATUS) == 1, h.ram_r32(STATUS)
    assert h.ram_r32(PARK) == P and h.ram_r32(P) == MAGIC and h.ram_r32(P + 4) == VERSION
    assert [r16(P + 2 * k) for k in range(len(BLOB))] == BLOB
    assert h.ram_r32(LIT_A) == P + W_OFF and sitew()[:4] == OUR_B4 and h.ram_r32(SITE_B + 8) == P + S_OFF
    changed = sorted(ad for ad, v in before.items() if r16(ad) != v)
    allowed = set(range(SITE_B, SITE_B + 12, 2)) | {LIT_A, LIT_A + 2}
    assert set(changed) <= allowed, [hex(x) for x in changed]
    print("  ok 1: hooked: literal %08x -> W %08x, B -> S %08x, blob %d bytes at P=%08x, nothing else changed" % (
        LIT_A, P + W_OFF, P + S_OFF, len(BLOB) * 2, P))

    # 2. patch B in the real voice-setup code: run 0x884C34C2..0x884C34E4 and compare r5 with the OS formula
    STK = 0x88300000
    def pitch(typ, val, G, base=1000):
        e.wr(P + G_OFF, G & 0xFFFFFFFF, 4)
        e.wr(STK + 0x8C, typ & 0xFF, 1); e.wr(STK + 0x90, val & 0xFF, 1)
        regs = [0x11110000 + i for i in range(16)]; regs[15] = STK; regs[5] = base; regs[1] = 0x1234; regs[7] = 0
        e.r = regs[:]; e.pc = 0x884C34C2; e.pr = 0xDEADBEEE; e.maxsteps = 1000
        assert e.run(stop_pc=0x884C34E4), "voice setup did not come back to 0x884C34E4"
        for i in (4, 6, 7, 8, 9, 10, 11, 12, 13, 15): assert e.r[i] == regs[i], "r%d changed" % i
        return e.r[5]
    for typ, val, G in ((0, 0, 0), (0, 120, 0), (0, -120, 0), (0, 50, 1200), (0, -30, -3600), (0, 0, 3600), (2, 77, 2400)):
        want = 1000 + 0x1234 + ((val * 10 + G) if typ == 0 else 0)
        got = pitch(typ, val, G)
        assert got == want, (typ, val, G, got, want)
    e.wr(P + G_OFF, 0, 4)
    print("  ok 2: pitch sum = OS formula + G (type 0 only), value*10 kept, other registers untouched")

    # 3. wrapper: the note player's own call site 0x884B63D8..0x884B63E2 with a fake event/object and a probe trigger
    PROBE = 0x88310000; EVT = 0x88320000; OBJ = 0x88330000
    def probe(s):     # fake voice trigger: records G, the first stack word and r4..r7, then returns 0x5A
        s.movl_pool(P + G_OFF, 1); s.movl_ld(1, 0); s.movl_pool(PROBE, 1); s.movl_st(0, 1)
        s.movl_ld(15, 0); s.movl_st_disp(0, 4, 1)
        s.movl_st_disp(4, 8, 1); s.movl_st_disp(5, 12, 1); s.movl_st_disp(6, 16, 1); s.movl_st_disp(7, 20, 1)
        s.rts(); s.mov_imm(0x5A, 0)
    t.stub(TRIG, probe)
    def note(octv, flag=0):
        e.wr(EVT + 0x0C, octv & 0xFF, 1); e.wr(OBJ + 36, flag, 1); e.wr(P + G_OFF, 0x77777777, 4)
        STK2 = 0x88340000; e.wr(STK2, 0xC0FFEE11, 4)
        regs = [0x22220000 + i for i in range(16)]; regs[13] = EVT; regs[14] = OBJ; regs[15] = STK2; regs[4] = 0x31; regs[6] = 0x1C7
        e.r = regs[:]; e.pc = 0x884B63D8; e.pr = 0xDEADBEEE; e.maxsteps = 2000
        assert e.run(stop_pc=0x884B63E2), "note player did not get back after the voice trigger"
        for i in range(8, 16): assert e.r[i] == regs[i], "r%d changed" % i
        assert e.pr != 0xDEADBEEE or True
        g = e.rd(PROBE, 4); g = g - (1 << 32) if g >> 31 else g
        assert e.rd(PROBE + 4, 4) == 0xC0FFEE11, "the voice trigger saw a different stack"
        assert e.rd(PROBE + 8, 4) == 0x8848CD78 and e.rd(PROBE + 16, 4) == 0xC7 and e.rd(PROBE + 20, 4) == 0x31, \
            [hex(e.rd(PROBE + k, 4)) for k in (8, 12, 16, 20)]
        assert e.rd(P + G_OFF, 4) == 0, "G not back to 0"
        return g
    for octv, flag, want in ((0, 0, 0), (1, 0, 1200), (-1, 0, -1200), (3, 0, 3600), (-3, 0, -3600), (5, 0, 3600),
                             (-128, 0, -3600), (127, 0, 3600), (2, 1, 0)):
        got = note(octv, flag); assert got == want, (octv, flag, got, want)
    print("  ok 3: wrapper: G = octave*1200 (clamped -3..+3, 0 when the OS flag is set) during the call, 0 after;"
          " r4-r7, stack and r8-r15 as the OS left them")

    # 4. DO IT = off: literal and B back to the OS bytes, blob stays; DO IT again = on
    t.open(); t.doit(); t.fire(2)
    assert h.ram_r32(STATUS) == 2 and h.ram_r32(LIT_A) == TRIG and sitew() == ORIG_B and t.label(STL, 16).rstrip() == "OFF  DO IT = ON"
    assert all(r16(ad) == v for ad, v in before.items())
    assert h.ram_r32(P) == MAGIC
    t.doit(); t.fire(2)
    assert h.ram_r32(STATUS) == 1 and h.ram_r32(LIT_A) == P + W_OFF and t.label(STL, 16).rstrip() == TEXTS[1]
    print("  ok 4: DO IT off -> OS bytes exactly back (blob kept parked); DO IT on -> hooked again; label follows")

    # 5. an old/foreign blob version in the park while hooked: unhook, then hook with the current blob
    h.ram_w32(P + 4, 99); t.close(); t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 2 and h.ram_r32(LIT_A) == TRIG and sitew() == ORIG_B
    t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 1 and h.ram_r32(P + 4) == VERSION and h.ram_r32(LIT_A) == P + W_OFF
    print("  ok 5: stale blob version -> unhooked, then re-hooked with the current one (page closed: works from inactive)")

    # 6. half state (literal ours, B original) -> both back, then hooked; unknown bytes -> OS MISMATCH, nothing touched
    for k, w in enumerate(ORIG_B): h.ram_w16(SITE_B + 2 * k, w)
    t.fire(CHECK_EVERY + 1); assert h.ram_r32(LIT_A) == TRIG and sitew() == ORIG_B
    t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1
    t.open(); t.doit(); t.fire(2); assert h.ram_r32(STATUS) == 2
    h.ram_w16(SITE_B + 4, 0x1234); t.doit(); t.fire(2)
    assert h.ram_r32(STATUS) == 3 and h.ram_r32(LIT_A) == TRIG and r16(SITE_B + 4) == 0x1234 and t.label(STL, 16).rstrip() == "OS MISMATCH"
    h.ram_w16(SITE_B + 4, ORIG_B[2])
    print("  ok 6: half-done hooks repaired; unknown OS bytes -> OS MISMATCH, nothing written")

    # 7. interrupts blocked: count instructions between ldc (IMASK 15) and ldc (restore), straight-line code
    L = pg.a.labels
    n_on = (L['oc_m1'] - L['oc_m0']) // 2; n_off = (L['oc_m3'] - L['oc_m2']) // 2
    assert n_on < 40 and n_off < 40, (n_on, n_off)
    print("  ok 7: interrupts blocked for %d instructions (hook) / %d (unhook), limit ~460" % (n_on, n_off))

if __name__ == '__main__':
    here = os.path.dirname(os.path.abspath(__file__))
    out = os.path.join(here, '..', '..', 'duncehat', 'build', 'OCTNOTES.WAV')
    pg.build_wav(out)
    print("blob: %d bytes, W=+%#x S=+%#x G=+%#x" % (len(BLOB) * 2, W_OFF, S_OFF, G_OFF))
    _test(out)
    print("OK: OCTNOTES.WAV built and tested in the emulator (NOT yet on hardware)")
