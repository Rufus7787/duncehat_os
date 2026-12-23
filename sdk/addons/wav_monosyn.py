#!/usr/bin/env python3
# MONO SYNTH for the MPC500 by grandsgarconsmusic-tech (Open500 issue #35, 2026-12-04), GPL-3.0 like Open500.
# https://github.com/M45K/open500/issues/35 . The synth itself (voice, page, audio hook) is the author's work, unchanged.
#
# duncehatOS changes (2026-12-21, marked "duncehat:" below):
#  1. Add-on area read at run time (B = MGR[1], pages at B+0x18000..B+0x58000) instead of the emulator's fixed addresses
#     (M45K's review point 1: on a real MPC the synth never handed the audio back).
#  2. It hands the audio over only to add-ons that may need it (Master FX, unknown ones). Pages of add-ons that never touch
#     the audio path (NO_AUDIO list: MIDI Screen, Octave Notes, 48 Levels, Grid Seq...) leave the synth playing.
#  3. App block (SYN1) next to the 8 parameters: the parameters also work with the page closed, 8-word command queue (notes,
#     panic, switch on without opening the page) and a status word. The app finds it through the HUB's own table (name monosynd).
#  4. MIDI OUT queue: MIDI Screen writes its SysEx in the same 128-byte queue. A full queue is not "bytes lost" as long as
#     the MPC still has to send those bytes; the original cut the notes at 112 unread bytes.
#  5. Changing the MIDI channel lets go of the MIDI notes that were held on the old one (they stayed stuck).
#  v2 (2026-12-21, after the first test on the MPC500):
#  6. Clicks: a new note while the old one still rang started from silence (a jump in the sound). Now the attack starts from
#     the level that is still there and the oscillator runs on; velocity and volume glide (~6 / 12 ms).
#  7. Hanging notes: the OS puts a note in the MIDI OUT queue byte by byte; a MIDI Screen packet in between made the synth
#     forget the rest of the message. The status is now kept across a SysEx.
#  8. Safety net: sequencer stops -> MIDI notes off; channel OFF -> all notes off. Status word also tells the held note.
#
# Build + emulator test:  OPEN500_FIRMWARE=firmware/open500/MPC500.bin python3 sdk/addons/wav_monosyn.py [out.WAV]
# Standalone source bundle: DSP core + add-on implementation in this file.
# Build with the Open500 SDK; requires the SDK modules `pages` and `mpcmod`.

#!/usr/bin/env python3
"""MONO SYNTH v2 - coeur de voix : modele ENTIER bit-exact + generateur SH-3 + tests d'emulateur (sans firmware).

  python3 synth_core2.py test     scenarios + fuzz + mutations : l'asm SH-3 (shemu) == le modele, echantillon par echantillon
  python3 synth_core2.py render X rend une demo avec le modele (X.wav)

Nouveautes par rapport a synth_core.py : forme d'onde (SAW / SQR / TRI), attaque reglable, volume + velocite, filtre
passe-bas a echelle 24 dB (4 poles, resonance, saturation douce dans la boucle de contre-reaction).
Etat de la voix = 20 mots de 32 bits (offsets OFF). r8 = champs 0..15, r9 = r8 + 64 = champs 16..19 (limite de mov.l @(disp,Rm)).
"""
import math, struct, sys, wave, os

FS = 44100
M32 = 0xFFFFFFFF
# ---------------- tables (calculees au build, embarquees dans le WAV de l'add-on) ----------------
def cut_g(v):                    # CUTOFF 0..99 -> g de chaque pole, Q15, 50 Hz .. 6 kHz exponentiel
    fc = 50.0 * (6000.0 / 50.0) ** (v / 99.0)
    return int(round((1 - math.exp(-2 * math.pi * fc / FS)) * 32768))
def release_k(v):                # RELEASE 0..99 -> coef Q16 par echantillon, temps a -60 dB de 8 ms a 4 s
    t = 0.008 * (4.0 / 0.008) ** (v / 99.0)
    return int(round(math.exp(math.log(0.001) / (t * FS)) * 65536))
def attack_step(v):              # ATTACK 0..99 -> pas Q24 par echantillon, de 0,5 ms a 2 s
    t = 0.0005 * (2.0 / 0.0005) ** (v / 99.0)
    return int(round((1 << 24) / (t * FS)))
def vol_g(v): return int(round((v / 99.0) ** 2 * 32768))                     # VOLUME 0..99 -> gain Q15 (loi quadratique)
def vel_g(vel): return 8192 + (vel * vel * 24576) // (127 * 127)            # velocite 0..127 -> gain Q15 : 0.25 .. 1.0
CUT_TAB = [cut_g(v) for v in range(100)]
REL_TAB = [release_k(v) for v in range(100)]
ATK_TAB = [attack_step(v) for v in range(100)]
VOL_TAB = [vol_g(v) for v in range(100)]
VEL_TAB = [vel_g(v) for v in range(128)]
NOTE12 = [int(round(440.0 * 2 ** ((n - 9) / 12) / 32 / FS * 2 ** 32)) for n in range(12)]
def inc_for(note): return NOTE12[note % 12] << (note // 12)        # MIDI 60 = C4 ; C1 = 24 = 32,7 Hz
def invd_for(inc): return (1 << 40) // max(1, inc >> 8)
RES_MUL = 161                    # RESONANCE 0..99 -> k Q12 = v * 161 (max 15939 = 3.89 : sous le seuil d'auto-oscillation 4.08)
def res_k(v): return v * RES_MUL

# ---------------- constantes fixes ----------------
FENV_AMT = 9000                  # bump de cutoff (unites de g, Q15) ajoute au debut de note
FENV_K = int(round(math.exp(math.log(0.001) / (0.2 * FS)) * 65536))        # decroit en 200 ms
G_MAX = CUT_TAB[99]              # plafond de g (= cutoff 6 kHz)
ATK_ONE = 1 << 24
SMOOTH = 6
MIX_OSC, MIX_SUB = 10000, 6000
SQ_AMP = 23170                   # carre : +-0.707 pleine echelle (meme energie que la saw)
SAT_DIV3 = 10923                 # 1/3 en Q15

# ---------------- etat ----------------
FIELDS = ['PH', 'INC', 'INVD', 'SUB', 'ATK', 'ENV', 'FENV', 'S1', 'S2', 'S3', 'S4', 'FCUR', 'GATE', 'CBASE', 'RELK', 'ASTEP',
          'RESK', 'WAVE', 'VOLG', 'VELG']
OFF = {n: 4 * i for i, n in enumerate(FIELDS)}
INIT = dict(PH=0, INC=0, INVD=0, SUB=1, ATK=ATK_ONE, ENV=0, FENV=0, S1=0, S2=0, S3=0, S4=0, FCUR=CUT_TAB[50], GATE=0,
            CBASE=CUT_TAB[50], RELK=REL_TAB[40], ASTEP=ATK_TAB[5], RESK=res_k(20), WAVE=0, VOLG=VOL_TAB[80], VELG=VEL_TAB[100])

def clamp(x, lo, hi): return lo if x < lo else hi if x > hi else x
def ok_u32(x): assert 0 <= x <= M32, x; return x
def ok_s32(x): assert -(1 << 31) <= x < (1 << 31), x; return x

def blep_c(pp, d, invd):
    """correction PolyBLEP (c = polyblep * 32768) pour une discontinuite a la phase pp (u32), pas d"""
    if pp < d:
        u = min(65535, ((pp >> 8) * invd) >> 24)                 # dmulu.l : 64 bits non signe
        uu = ok_u32(u * u) >> 16
        return (((u << 1) - uu) - 65536) >> 1
    q = (-pp) & M32
    if d > q:
        u = min(65535, ((q >> 8) * invd) >> 24)
        uu = ok_u32(u * u) >> 16
        return ((uu - (u << 1)) + 65536) >> 1
    return 0

def tick(s):
    """un echantillon. Chaque produit est verifie : ce que fait mul.l sur 32 bits = le produit exact."""
    d = s['INC']
    p = (s['PH'] + d) & M32
    s['PH'] = p
    if p < d: s['SUB'] = -s['SUB']
    w = s['WAVE']
    if w == 0:                                                    # SAW
        osc = ((p >> 16) - 32768) - blep_c(p, d, s['INVD'])
    elif w == 1:                                                  # SQR (PolyBLEP sur les deux fronts)
        sq = SQ_AMP if p < 0x80000000 else -SQ_AMP
        c1 = blep_c(p, d, s['INVD']); c2 = blep_c((p + 0x80000000) & M32, d, s['INVD'])
        osc = sq + (ok_s32(c1 * SQ_AMP) >> 15) - (ok_s32(c2 * SQ_AMP) >> 15)      # front montant : +blep ; front descendant : -blep
    else:                                                         # TRI (naive)
        t = p >> 16
        if t >= 32768: t = 65535 - t
        osc = (t << 1) - 32768
    assert -32768 <= osc <= 32767, (w, osc)
    x = ((osc * MIX_OSC) >> 15) + ok_s32(s['SUB'] * MIX_SUB)
    atk = min(ATK_ONE, s['ATK'] + s['ASTEP']); s['ATK'] = atk
    if s['GATE'] == 0: s['ENV'] = ok_u32(s['ENV'] * s['RELK']) >> 16
    vca = ok_u32(min(65535, atk >> 8) * min(65535, s['ENV'])) >> 16
    s['FENV'] = ok_u32(s['FENV'] * FENV_K) >> 16
    target = min(G_MAX, s['CBASE'] + (ok_u32(s['FENV'] * FENV_AMT) >> 16))
    s['FCUR'] = s['FCUR'] + ((target - s['FCUR']) >> SMOOTH)
    g = s['FCUR']
    k = s['RESK']
    xin = x + (ok_s32(k * x) >> 13)                               # compensation de la perte de gain due a la resonance
    v = clamp(xin - (ok_s32(k * s['S4']) >> 12), -32767, 32767)   # contre-reaction du 4e pole
    c3 = ok_s32(((ok_s32(v * v) >> 15) * v)) >> 15
    v = v - (ok_s32(c3 * SAT_DIV3) >> 15)                         # saturation douce x - x^3/3 (pente 1 : seuil d'auto-oscillation = 4)
    s1 = s['S1'] + (ok_s32((v - s['S1']) * g) >> 15)
    s2 = s['S2'] + (ok_s32((s1 - s['S2']) * g) >> 15)
    s3 = s['S3'] + (ok_s32((s2 - s['S3']) * g) >> 15)
    s4 = s['S4'] + (ok_s32((s3 - s['S4']) * g) >> 15)
    s['S1'], s['S2'], s['S3'], s['S4'] = s1, s2, s3, s4
    y = ok_s32(clamp(s4, -32768, 32767) * vca) >> 16
    gain = ok_s32(s['VOLG'] * s['VELG']) >> 15
    y = ok_s32(y * gain) >> 15
    y3 = ok_s32(((ok_s32(y * y) >> 15) * y)) >> 15
    return clamp(((3 * y) >> 1) - (y3 >> 1), -32767, 32767)

# ---------------- controle (boucle principale / ISR, non temps reel) ----------------
class Ctl:
    def __init__(self, s): self.s = s; self.stack = []
    def params(self, cut, rel, res=20, atk=5, vol=80, wave=0):
        s = self.s
        s['CBASE'] = CUT_TAB[cut]; s['RELK'] = REL_TAB[rel]; s['RESK'] = res_k(res)
        s['ASTEP'] = ATK_TAB[atk]; s['VOLG'] = VOL_TAB[vol]; s['WAVE'] = wave
    def _tune(self, note): self.s['INC'] = inc_for(note); self.s['INVD'] = invd_for(self.s['INC'])
    def note_on(self, note, vel=100):
        legato = self.s['GATE'] != 0
        self.stack.append(note); self._tune(note); self.s['GATE'] = 1; self.s['VELG'] = VEL_TAB[vel]
        if not legato: self.s.update(ATK=0, ENV=65536, FENV=65536, PH=0)
    def note_off(self, note):
        if note in self.stack: self.stack.remove(note)
        if self.stack: self._tune(self.stack[-1])
        else: self.s['GATE'] = 0

# ---------------- generateur SH-3 ----------------
class Gen:
    def __init__(self, a, p=''): self.a = a; self.n = 0; self.p = p      # p = prefixe de labels (add-on)
    def L(self): self.n += 1; return '%sg%d' % (self.p, self.n)
    def LD(self, off, r):
        o = OFF[off]
        if o < 64: self.a.movl_ld_disp(8, o, r)
        else: self.a.movl_ld_disp(9, o - 64, r)
    def ST(self, r, off):
        o = OFF[off]
        if o < 64: self.a.movl_st_disp(r, o, 8)
        else: self.a.movl_st_disp(r, o - 64, 9)
    def C(self, v, r): self.a.movl_pool(v, r)
    def MINR(self, r, c):                         # if r > c: r = c   (signe)
        l = self.L(); a = self.a; a.cmpgt(c, r); a.bf_lbl(l); a.mov_rm_rn(c, r); a.deflabel(l)
    def MAXR(self, r, c):                         # if r < c: r = c
        l = self.L(); a = self.a; a.cmpgt(r, c); a.bf_lbl(l); a.mov_rm_rn(c, r); a.deflabel(l)
    def SAR(self, r, n):                          # decalage arithmetique (r6 clobbere !) -> utiliser SARt pour choisir le temp
        self.a.mov_imm(-n, 6); self.a.shad(6, r)
    def SARt(self, r, n, t):
        self.a.mov_imm(-n, t); self.a.shad(t, r)

    def emit_blep_u(self):
        """r7 = distance a la discontinuite (>>8) -> r7 = u (Q16, <= 65535). Clobbere r3, r6."""
        a = self.a
        self.LD('INVD', 6); a.dmulu_l(6, 7)
        a.sts_macl(7); a.shlr8(7); a.shlr16(7); a.sts_mach(6); a.shll8(6); a.or_rr(6, 7)
        self.C(65535, 3); self.MINR(7, 3)

    def emit_blep_sub(self):
        """sous-routine 'blep' : r1 = phase pp, r2 = pas d -> r7 = c (signe). Clobbere r3, r6. Appel : bsr"""
        a = self.a; p = self.p
        a.deflabel(p + 'blep')
        a.cmphi(1, 2); a.bf_lbl(p + 'bpre')                           # T = d > pp : juste apres la discontinuite
        a.mov_rm_rn(1, 7); a.shlr8(7); self.emit_blep_u()
        a.mul_l(7, 7); a.sts_macl(6); a.shlr16(6)
        a.add_rr(7, 7); a.sub(6, 7); self.C(65536, 6); a.sub(6, 7); a.shar(7)
        a.rts(); a.nop()
        a.deflabel(p + 'bpre')
        a.neg(1, 7); a.cmphi(7, 2); a.bf_lbl(p + 'bzero')             # q = -pp ; T = d > q : juste avant
        a.shlr8(7); self.emit_blep_u()
        a.mul_l(7, 7); a.sts_macl(6); a.shlr16(6)
        a.add_rr(7, 7); a.sub(7, 6); self.C(65536, 7); a.add_rr(7, 6); a.shar(6); a.mov_rm_rn(6, 7)
        a.rts(); a.nop()
        a.deflabel(p + 'bzero')
        a.mov_imm(0, 7); a.rts(); a.nop()

    def emit_render(self):
        a = self.a; LD, ST, C, p = self.LD, self.ST, self.C, self.p
        for r in (8, 9, 10, 11, 12, 13, 14): a.movl_st_dec(r, 15)
        a.stsl_pr()
        a.mov_rm_rn(4, 8); a.mov_rm_rn(8, 9); a.add_imm(64, 9); a.mov_rm_rn(6, 14)       # r8/r9 = etat, r14 = n, r5 = sortie s16
        a.deflabel(p + 'loop')
        # ---- phase, sub ----
        LD('PH', 1); LD('INC', 2); a.add_rr(2, 1); ST(1, 'PH')
        a.cmphi(1, 2); a.bf_lbl(p + 'nowrap'); LD('SUB', 3); a.neg(3, 3); ST(3, 'SUB'); a.deflabel(p + 'nowrap')
        # ---- oscillateur selon WAVE : r10 = osc (s16) ----
        LD('WAVE', 0); a.tst_rr(0, 0); a.bt_lbl(p + 'wsaw')
        a.mov_imm(1, 3); a.cmpeq(3, 0); a.bt_lbl(p + 'wsqr')
        # TRI
        a.mov_rm_rn(1, 10); a.shlr16(10); C(32768, 3); a.cmphs(3, 10); a.bf_lbl(p + 'tri1')    # T = t >= 32768
        C(65535, 3); a.neg(10, 10); a.add_rr(3, 10)
        a.deflabel(p + 'tri1'); a.shll(10); C(32768, 3); a.sub(3, 10)
        a.bra_lbl(p + 'oscdone'); a.nop()
        # SAW
        a.deflabel(p + 'wsaw')
        a.mov_rm_rn(1, 10); a.shlr16(10); C(32768, 3); a.sub(3, 10)
        a.bsr_lbl(p + 'blep'); a.nop(); a.sub(7, 10)
        a.bra_lbl(p + 'oscdone'); a.nop()
        # SQR
        a.deflabel(p + 'wsqr')
        C(SQ_AMP, 11); a.mov_rm_rn(11, 10); a.cmppz(1); a.bt_lbl(p + 'sqp'); a.neg(10, 10)
        a.deflabel(p + 'sqp')
        a.mov_rm_rn(1, 12)                                                               # r12 = p (sauvegarde)
        a.bsr_lbl(p + 'blep'); a.nop(); a.mul_l(11, 7); a.sts_macl(7); self.SARt(7, 15, 13); a.add_rr(7, 10)
        a.mov_rm_rn(12, 1); C(0x80000000, 3); a.add_rr(3, 1)
        a.bsr_lbl(p + 'blep'); a.nop(); a.mul_l(11, 7); a.sts_macl(7); self.SARt(7, 15, 13); a.sub(7, 10)
        a.deflabel(p + 'oscdone')
        # ---- melange osc + sub : r10 = x ----
        C(MIX_OSC, 3); a.muls_w(3, 10); a.sts_macl(10); self.SARt(10, 15, 3)
        LD('SUB', 7); C(MIX_SUB, 3); a.mul_l(3, 7); a.sts_macl(7); a.add_rr(7, 10)
        # ---- enveloppes : r2 = vca ----
        LD('ATK', 1); LD('ASTEP', 2); a.add_rr(2, 1); C(ATK_ONE, 3); self.MINR(1, 3); ST(1, 'ATK')
        a.mov_rm_rn(1, 4); a.shlr8(4); C(65535, 3); self.MINR(4, 3)                      # r4 = min(65535, ATK >> 8)
        LD('ENV', 2); LD('GATE', 7); a.tst_rr(7, 7); a.bf_lbl(p + 'gated')
        LD('RELK', 7); a.mul_l(7, 2); a.sts_macl(2); a.shlr16(2); ST(2, 'ENV')
        a.deflabel(p + 'gated')
        C(65535, 3); self.MINR(2, 3); a.mul_l(4, 2); a.sts_macl(2); a.shlr16(2)
        # ---- enveloppe de cutoff : r11 = g ----
        LD('FENV', 4); C(FENV_K, 3); a.mul_l(3, 4); a.sts_macl(4); a.shlr16(4); ST(4, 'FENV')
        C(FENV_AMT, 3); a.mul_l(3, 4); a.sts_macl(4); a.shlr16(4)
        LD('CBASE', 3); a.add_rr(3, 4); C(G_MAX, 3); self.MINR(4, 3)
        LD('FCUR', 3); a.sub(3, 4); self.SARt(4, SMOOTH, 6); a.add_rr(4, 3); ST(3, 'FCUR'); a.mov_rm_rn(3, 11)
        # ---- filtre a echelle 24 dB ----
        LD('RESK', 12)
        a.mov_rm_rn(10, 4); a.mul_l(12, 4); a.sts_macl(4); self.SARt(4, 13, 6); a.add_rr(4, 10)           # xin = x + k*x/2^13
        LD('S4', 6); a.mul_l(12, 6); a.sts_macl(6); self.SARt(6, 12, 7); a.sub(6, 10)                    # xin - k*S4/2^12
        C(32767, 3); self.MINR(10, 3); a.neg(3, 3); self.MAXR(10, 3)
        a.mov_rm_rn(10, 4); a.mul_l(10, 4); a.sts_macl(4); self.SARt(4, 15, 6); a.mul_l(10, 4); a.sts_macl(4); self.SARt(4, 15, 6)
        C(SAT_DIV3, 3); a.mul_l(3, 4); a.sts_macl(4); self.SARt(4, 15, 6); a.sub(4, 10)                  # v = v - v^3/3
        prev = 10
        for nm in ('S1', 'S2', 'S3', 'S4'):
            LD(nm, 4); a.mov_rm_rn(prev, 6); a.sub(4, 6); a.mul_l(11, 6); a.sts_macl(6); self.SARt(6, 15, 7); a.add_rr(6, 4); ST(4, nm)
            prev = 4
            if nm != 'S4': a.mov_rm_rn(4, 13); prev = 13
        # r4 = S4 nouveau
        # ---- VCA, gain volume x velocite, soft clip cubique ----
        C(32767, 3); self.MINR(4, 3); a.not_rr(3, 3); self.MAXR(4, 3)
        a.mul_l(2, 4); a.sts_macl(4); self.SARt(4, 16, 6)
        LD('VOLG', 6); LD('VELG', 7); a.mul_l(6, 7); a.sts_macl(7); self.SARt(7, 15, 6)
        a.mul_l(7, 4); a.sts_macl(7); self.SARt(7, 15, 6)                                                 # r7 = y
        a.mov_rm_rn(7, 12); a.mul_l(7, 12); a.sts_macl(12); self.SARt(12, 15, 6)
        a.mul_l(7, 12); a.sts_macl(12); self.SARt(12, 15, 6)                                              # y3
        a.mov_rm_rn(7, 13); a.add_rr(7, 13); a.add_rr(7, 13); a.shar(13); a.shar(12); a.sub(12, 13)
        C(32767, 12); self.MINR(13, 12); a.neg(12, 12); self.MAXR(13, 12)
        a.movw_st(13, 5); a.add_imm(2, 5)
        a.dt(14); a.bt_lbl(p + 'done'); a.bra_lbl(p + 'loop'); a.nop()
        a.deflabel(p + 'done')
        a.ldsl_pr()
        for r in (14, 13, 12, 11, 10, 9, 8): a.movl_ld_inc(15, r)
        a.rts(); a.nop()
        self.emit_blep_sub()

# ---------------- test emulateur ----------------
CODE, STATE, OUT, STACK, RET = 0x88010000, 0x88001000, 0x88002000, 0x880F0000, 0x88FFFFFE

BLEP_WORD = [0]
def build_code():
    from shasm import SHAsm
    a = SHAsm(CODE); Gen(a).emit_render(); BLEP_WORD[0] = (a.labels['blep'] - CODE) // 2; return a.assemble()

class Machine:
    def __init__(self):
        import shemu
        self.e = shemu.SH(); self.e.map_ram(0x88000000, 0x1000000); self.e.maxsteps = 400_000_000
        self.code = build_code()
        for i in range(0, len(self.code), 2): self.e.wr(CODE + i, struct.unpack('<H', self.code[i:i+2])[0], 2)
    def put(self, s):
        for n in FIELDS: self.e.wr(STATE + OFF[n], s[n] & M32, 4)
    def get(self):
        sg = lambda v: v - (1 << 32) if v & 0x80000000 else v
        out = {}
        for n in FIELDS:
            v = self.e.rd(STATE + OFF[n], 4)
            out[n] = v if n in ('PH', 'INC', 'INVD') else sg(v)
        return out
    def render(self, s, n):
        self.put(s)
        e = self.e; e.r[4], e.r[5], e.r[6], e.r[15] = STATE, OUT, n, STACK; e.pr = RET; e.pc = CODE
        steps0 = e.steps
        assert e.run(stop_pc=RET), 'emulateur : fin non atteinte (steps=%d)' % e.steps
        sg = lambda v: v - 65536 if v & 0x8000 else v
        return [sg(e.rd(OUT + 2 * i, 2)) for i in range(n)], self.get(), e.steps

def scenario(seed, blocks=40, blk=32):
    import random; rnd = random.Random(seed); ev = []
    for b in range(blocks):
        acts = []
        r = rnd.random()
        if r < 0.25: acts.append(('on', rnd.choice([12, 24, 29, 36, 43, 48, 60, 71, 83]), rnd.choice([1, 40, 100, 127])))
        elif r < 0.45: acts.append(('off', None, None))
        if rnd.random() < 0.3: acts.append(('par', (rnd.randrange(100), rnd.randrange(100), rnd.randrange(100), rnd.randrange(100), rnd.randrange(100), rnd.randrange(3)), None))
        ev.append(acts)
    return ev

def apply(c, kind, arg, vel):
    if kind == 'on': c.note_on(arg, vel)
    elif kind == 'off' and c.stack: c.note_off(c.stack[-1])
    elif kind == 'par': c.params(*arg)

def run_test(seeds=(1, 2, 3, 4, 5, 6), blocks=40, blk=32):
    mc = Machine(); tot = 0; steps = 0; waves = set()
    print("code SH-3 : %d octets (%d mots)" % (len(mc.code), len(mc.code) // 2))
    for seed in seeds:
        s_model = dict(INIT); s_asm = dict(INIT); ctl_m = Ctl(s_model); ctl_a = Ctl(s_asm); peak = 0
        for b, acts in enumerate(scenario(seed, blocks, blk)):
            for kind, arg, vel in acts:
                for c in (ctl_m, ctl_a): apply(c, kind, arg, vel)
            waves.add(s_model['WAVE'])
            ref = [tick(s_model) for _ in range(blk)]
            out, s_asm, st = mc.render(s_asm, blk); steps += st
            assert out == ref, "seed %d bloc %d : sortie differente\n asm %s\n ref %s" % (seed, b, out[:12], ref[:12])
            assert s_asm == s_model, "seed %d bloc %d : etat different\n %s" % (seed, b, {k: (s_asm[k], s_model[k]) for k in FIELDS if s_asm[k] != s_model[k]})
            ctl_a.s = s_asm; peak = max(peak, max(abs(v) for v in ref)); tot += blk
        print("  seed %d : %d echantillons identiques, crete %d" % (seed, blocks * blk, peak))
    print("OK : %d echantillons (formes d'onde vues : %s), sortie ET etat bit-identiques asm = modele ; %d instr/echantillon" % (tot, sorted(waves), steps // tot))

# ---------------- fuzz : etats aleatoires extremes ----------------
def run_fuzz(trials=1500, blk=8, seed=7, mc=None, quiet=False):
    import random; rnd = random.Random(seed); mc = mc or Machine(); cnt = dict(soft=0, softneg=0, sat=0, gmax=0, trials=0, w=[0, 0, 0], blep=0)
    notes = [12, 13, 24, 36, 47, 59, 60, 71, 83, 95]
    for t in range(trials):
        inc = inc_for(rnd.choice(notes)); wv = rnd.randrange(3)
        big = lambda: rnd.choice([-32767, 32767, -32766, 32766, 0, rnd.randint(-32767, 32767)])
        near = rnd.randrange(1, 300); m256 = 256 * rnd.randrange(1, 60)
        ph = rnd.choice([0, 1, M32, M32 - 1, (-inc) & M32, inc - 1, (0x80000000 - inc) & M32, 0x7FFFFFFF, 0x80000000, rnd.getrandbits(32),
                         (M32 - inc - near) & M32, (0x7FFFFFFF - inc - near) & M32,           # juste avant un front (q < 300) : c = +32768 possible
                         (0x100000000 - m256 - inc) & M32, (0x80000000 - m256 - inc) & M32,   # q multiple de 256 (bornes du decalage >> 8)
                         (m256 - inc) & M32, (0x80000000 + m256 - inc) & M32]) & M32
        s = dict(PH=ph,
                 INC=inc, INVD=invd_for(inc), SUB=rnd.choice([-1, 1]), ATK=rnd.choice([0, ATK_ONE, ATK_ONE - 1, rnd.randint(0, ATK_ONE)]),
                 ENV=rnd.choice([0, 65536, rnd.randint(0, 65536)]), FENV=rnd.choice([0, 65536, rnd.randint(0, 65536)]),
                 S1=big(), S2=big(), S3=big(), S4=big(), FCUR=rnd.choice([0, G_MAX, rnd.randint(0, G_MAX)]), GATE=rnd.choice([0, 1]),
                 CBASE=rnd.choice(CUT_TAB), RELK=rnd.choice(REL_TAB), ASTEP=rnd.choice(ATK_TAB), RESK=rnd.choice([0, res_k(99), res_k(50), rnd.randrange(res_k(99) + 1)]),
                 WAVE=wv, VOLG=rnd.choice(VOL_TAB), VELG=rnd.choice(VEL_TAB))
        if t % 5 == 0:                                      # etat pince : tous les poles a +-32767, gain 1, g eleve -> sortie saturee
            sg = rnd.choice([-1, 1]); s.update(S1=sg * 32767, S2=sg * 32767, S3=sg * 32767, S4=sg * 32767, GATE=1, ENV=65536, ATK=ATK_ONE,
                                               VOLG=32768, VELG=32768, FCUR=rnd.choice([G_MAX, CUT_TAB[10]]), CBASE=G_MAX, RESK=rnd.choice([0, res_k(99)]))
        ref_s = dict(s); ref = [tick(ref_s) for _ in range(blk)]
        out, got, _ = mc.render(s, blk)
        assert out == ref and got == ref_s, "fuzz %d : difference\n etat init %s\n asm %s\n ref %s" % (t, s, out, ref)
        cnt['trials'] += 1; cnt['w'][wv] += 1
        if any(v == 32767 for v in ref): cnt['soft'] += 1
        if any(v == -32767 for v in ref): cnt['softneg'] += 1
        if ref_s['FCUR'] >= G_MAX - 64: cnt['gmax'] += 1
    if not quiet: print("OK fuzz : %(trials)d etats extremes bit-identiques (formes %(w)s ; soft-clip sortie +x%(soft)d / -x%(softneg)d ; cutoff au plafond x%(gmax)d)" % cnt)

def load(mc, code):
    mc.code = code
    for i in range(0, len(code), 2): mc.e.wr(CODE + i, struct.unpack('<H', code[i:i+2])[0], 2)

def survives(code, seeds=(1, 2, 3), fuzz=300):
    mc = Machine(); load(mc, code)
    try:
        for sd in seeds:
            s_m = dict(INIT); s_a = dict(INIT); cm = Ctl(s_m); ca = Ctl(s_a)
            for acts in scenario(sd, 25, 32):
                for kind, arg, vel in acts:
                    for c in (cm, ca): apply(c, kind, arg, vel)
                ref = [tick(s_m) for _ in range(32)]; out, s_a, _ = mc.render(s_a, 32); ca.s = s_a
                assert out == ref and s_a == s_m
        run_fuzz(trials=fuzz, mc=mc, quiet=True)
        return True
    except AssertionError:
        return False

# Mutants EQUIVALENTS reconnus (mot -> raison). Toute survivante hors de cette liste fait echouer le test.
EQUIV = {
    "shar->shlr @294": "PolyBLEP : l'ecart (2^31) est invisible : muls.w ne lit que 16 bits, et mul.l est exact modulo 2^32 (SQ_AMP est pair)",
    "shar->shlr @320": "PolyBLEP, branche 'avant le front' : l'operande est >= 0, decalage arithmetique = logique",
    "sub->add @37": "TRI : (t<<1) -/+ 32768 differe de 65536, invisible pour muls.w (16 bits)",
    "sub->add @43": "SAW : (p>>16) -/+ 32768 differe de 65536, invisible pour muls.w (16 bits)",
    "add->sub @64": "SQR : p + 0x80000000 == p - 0x80000000 modulo 2^32",
    "mul.l->muls.w @79": "SUB (+-1) * MIX_SUB : tient en 16 bits signes",
    "mul.l->muls.w @137": "k * x : k < 2^15 et |x| < 2^15",
    "mul.l->muls.w @143": "k * S4 : k < 2^15 et S4 en s16",
    "mul.l->muls.w @157": "v * v : v en s16",
    "mul.l->muls.w @161": "(v*v >> 15) * v : (v*v >> 15) <= 32767 et v en s16",
    "mul.l->muls.w @166": "c3 * SAT_DIV3 : c3 <= 32767 et SAT_DIV3 = 10923",
    "mul.l->muls.w @233": "y * y : y en s16",
    "mul.l->muls.w @237": "(y*y >> 15) * y : seule la valeur y = -32768 pourrait differer, inatteignable (S4 borne a +-21845 par la saturation)",
}

def mutants():
    """toutes les mutations : litteraux du pool, et chaque occurrence des opcodes arithmetiques / de comparaison"""
    base = build_code(); out = []
    def lit(v):
        b = struct.pack('<I', v & M32); return [i for i in range(0, len(base) - 3, 4) if base[i:i+4] == b]
    for name, v, nv in (("MIX_SUB +1", MIX_SUB, MIX_SUB + 1), ("MIX_OSC +1", MIX_OSC, MIX_OSC + 1), ("FENV_AMT +1", FENV_AMT, FENV_AMT + 1),
                        ("G_MAX -1", G_MAX, G_MAX - 1), ("FENV_K -1", FENV_K, FENV_K - 1), ("SQ_AMP +1", SQ_AMP, SQ_AMP + 1),
                        ("SAT_DIV3 +1", SAT_DIV3, SAT_DIV3 + 1), ("ATK_ONE -1", ATK_ONE, ATK_ONE - 1)):
        idx = lit(v); assert idx, name
        m = bytearray(base); m[idx[0]:idx[0] + 4] = struct.pack('<I', nv & M32); out.append((name, -1, bytes(m)))
    words = list(struct.unpack('<%dH' % (len(base) // 2), base))
    # (nom, masque, opcode, remplacement) ; cmp/gt->cmp/ge est EQUIVALENT dans MINR/MAXR (meme resultat si r == c) : non teste
    for name, mask, old, new in (("shar->shlr", 0xF0FF, 0x4021, 0x4001), ("shlr16->shlr8", 0xF0FF, 0x4029, 0x4019), ("shlr8->shlr", 0xF0FF, 0x4019, 0x4001),
                                 ("add->sub", 0xF00F, 0x300C, 0x3008), ("sub->add", 0xF00F, 0x3008, 0x300C), ("neg->not", 0xF00F, 0x600B, 0x6007),
                                 ("cmp/hi->cmp/hs", 0xF00F, 0x3006, 0x3002), ("cmp/hs->cmp/hi", 0xF00F, 0x3002, 0x3006), ("mul.l->muls.w", 0xF00F, 0x0007, 0x200F)):
        for j, w in enumerate(words):
            if (w & mask) == old:
                w2 = list(words); w2[j] = (w2[j] & ~mask & 0xFFFF) | new
                out.append(("%s @mot %d (r%d,r%d)" % (name, j, (w >> 8) & 15, (w >> 4) & 15), j, struct.pack('<%dH' % len(w2), *w2)))
    return out

def ekey(name, j): return name.split(' @')[0] + ' @' + str(j)

def run_mutations(expected=None):
    muts = mutants(); det = 0; surv = []
    for name, j, code in muts:
        if survives(code): surv.append((name, j))
        else: det += 1
    print("mutations detectees : %d / %d" % (det, len(muts)))
    for name, j in surv: print("  survivante (equivalente) : %-36s %s" % (name, EQUIV.get(ekey(name, j), '<-- NON JUSTIFIEE')))
    return det, len(muts), surv

# ---------------- rendu de demo (modele) ----------------
def render_demo(path):
    s = dict(INIT); c = Ctl(s); bpm = 100; step = int(FS * 60 / bpm / 4)
    seq = [(36,2,1),(36,1,1),(43,2,1),(36,1,1),(39,2,1),(41,2,1),(34,2,2),(36,2,1),(48,2,1),(43,2,2),(46,2,1),(41,2,1)]
    pos = 0; on = {}; off = {}
    for rep in range(4):
        for n, dur, gate in seq: on[pos * step] = n; off[(pos + gate) * step] = n; pos += dur
    N = (pos + 8) * step; out = []
    for i in range(N):
        if i % 32 == 0:
            prog = i / N; wv = min(2, int(prog * 3)); res = int(15 + 70 * ((prog * 3) % 1.0))
            c.params(int(15 + 70 * min(1.0, prog * 1.6)), 30, res, 8, 85, wv)
        if i in off: c.note_off(off[i])
        if i in on: c.note_on(on[i], 60 + (i // step) % 4 * 20)
        out.append(tick(s))
    with wave.open(path, 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(FS)
        w.writeframes(b''.join(struct.pack('<h', v) for v in out))
    pk = max(abs(v) for v in out); rms = math.sqrt(sum(v * v for v in out) / len(out))
    print("%s : %.1f s, crete %.1f dBFS, rms %.1f dBFS" % (path, N / FS, 20 * math.log10(pk / 32768), 20 * math.log10(rms / 32768)))


# ===== MONO SYNTH ADD-ON =====
#!/usr/bin/env python3
# MONO SYNTH (MODE -> OTHER -> "Mono Synth") -> MONOSYN.WAV : synthe monophonique virtual analog, UNE page.
#       SAW V80 C50 Q20      forme d'onde (SAW/SQR/TRI), volume, cutoff, resonance
#       A05 R40 O1  CH1      attaque, release, octave (0..5, defaut 1 = C1), canal MIDI (OFF/ALL/1..16)
#   Les fleches deplacent la SELECTION entre les 8 parametres (le curseur de l'OS la suit) ; le SLIDER regle le parametre
#   selectionne (la molette aussi, comme d'habitude) ; DO IT = PANIQUE (coupe toutes les notes, pads et MIDI).
#   Joue avec les 12 pads (avec velocite) ET se sequence depuis une piste MIDI interne de la MPC500 (aussi en arriere-plan,
#   add-on ferme, ex. ecran MAIN) : la voix lit la file MIDI OUT de l'OS (128 B 0x8848CB78.., ecriture [0x881C0674], comme
#   l'add-on USB MIDI) a chaque bloc audio de 32 frames. Regler la piste de la sequence sur le canal MIDI choisi (CH).
#   Securite notes : All Notes Off / All Sound Off (CC 123/120), Stop et Reset (FC/FF) coupent les notes MIDI ; un debordement
#   de la file (octets perdus) ou un recalage remet le parseur a zero (pas de running status perime = pas de notes fantomes).
#   Fork de wav_masterfx.py (GPL-3.0) : accrochage de l'ISR audio, garde de charge, regles de cache P1/CPOOL et lecture du
#   slider gardes ; l'effet par frame est remplace par la voix de synth_core2.py, AJOUTEE au mix de l'OS (-6 dB).
#   Pads 0..11 = demi-tons chromatiques a partir du C de l'octave (C1 = MIDI 24 = 32,7 Hz). Mono, derniere note
#   prioritaire, legato. Une seule pile de notes (pads + MIDI), possedee par l'ISR. Quitter l'add-on coupe les notes des
#   pads ; la voix continue de suivre la sequence tant que CH != OFF (l'accrochage reste installe, +1,45 ms de latence
#   fixe sur l'audio de l'OS). Ouvrir l'add-on UNE fois par mise sous tension pour installer l'accrochage.
#   Necessite synth_core2.py dans le meme dossier (DSP + generateur SH-3, verifie bit a bit contre un modele entier).

import sys, os, struct, math
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))      # duncehat: find the SDK from any folder
from pages import PageAddon
from pages import SET_FOCUS
import pages as _pages
# Variabili condivise con l'ISR: SEMPRE via alias P1 (cache), sia nell'ISR sia nel main loop (stesso alias = coerenza).
# HW v2.4: via P2 (non cache) ~1 us per accesso -> decine per interrupt da 90 us -> ISR in sovraccarico, MPC bloccata.
# ATTENZIONE rilocazione: m.imm32 trasla solo le costanti nella LOAD_SCRATCH (P2): l'alias P1 va calcolato DOPO la
# traslazione di build, altrimenti le due costruzioni sono uguali e pack_addon3 non lo riloca (bug trovato nel test slot 1).
CSET = set()
def _p1(m, slot):
    from mpcmod import SCRATCH
    v = slot
    if LOAD_SCRATCH <= v < LOAD_SCRATCH + 0x1000 and m.scratch != LOAD_SCRATCH and m.scratch != SCRATCH:
        v = m.scratch + (v - LOAD_SCRATCH)
    return v & 0xDFFFFFFF
def ld(m, slot, r):
    if slot in CSET: m.a.movl_pool(_p1(m, slot), 1); m.a.movl_ld(1, r)
    else: _pages.ld(m, slot, r)
def st(m, r, slot):
    if slot in CSET: m.a.movl_pool(_p1(m, slot), 1); m.a.movl_st(r, 1)
    else: _pages.st(m, r, slot)
def sti(m, val, slot):
    if slot in CSET: m.a.movl_pool(_p1(m, slot), 1); m.imm32(val, 0); m.a.movl_st(0, 1)
    else: _pages.sti(m, val, slot)
from mpcmod import EVQ, LOAD_SCRATCH, SLOT_CODE_MAX, RESERVE, FXBUF_OFF, FXBUF_SIZE, FXMARK_OFF, SCRATCH_MAGIC
RLIT, RENDER, ISR_EXIT = 0x884C10C8, 0xA50089B0, 0x884C0D50
OUT_RPTR, OUT_BASE, OUT_SIZE = 0x881C05F4, 0x884842A8, 0x4000
LEAD = 64                                  # long: il blocco scritto dal render e' a R0 + 64 long (= 32 frame)
LAT = 3                                    # latenza in blocchi (HW v3.3: con 2 i blocchi pesanti arrivavano tardi, M -> 999)
SH = 14                                    # HW PROBE5 2026-09-27: picchi ~0x06C2E000 (5% del fondo scala s32): campione = long >> SH
#                                            (prima >> 16 = solo ~11 bit utili -> filtri/riverbero/chorus metallici)
BLK, BSH = 32, 5                           # frame per blocco di elaborazione (frame = 2 long L, R s32, s16 nei bit alti)
GSTEP = 1024                               # rampa on/off: 4 blocchi = 128 frame (~3 ms)
# v3 (HW v2.6: per-chiamata TX = cache fredda 11000 volte/s -> quasi tutto in sovraccarico): ARCHITETTURA A 2 LIVELLI
#  - ISR TX (mf_tx, ~40 istruzioni): copia i 4 frame definitivi in IN[b%4] e spedisce i 4 frame di OUT[(b-2)%4] se quel
#    blocco e' stato elaborato (OUTID), altrimenti gli stessi 4 frame "a secco" da IN[(b-2)%4]: latenza fissa 2 blocchi
#    = 64 frame = 1.45 ms. b = contatore frame OS [0x881C05F0] >> 5, 4 frame per chiamata.
#  - l'uscita di OGNI ISR passa dal literal 0x884C10B4 (letto solo a 0x884C1086: jmp @r1 all'uscita 0x884C0D50, e PR del
#    render): lo puntiamo a mf_trig. mf_trig (poche istruzioni): se c'e' un blocco nuovo da elaborare e non siamo gia'
#    occupati lancia mf_proc con gli interrupt abilitati: dal contesto ISR (banco 1) come fa l'OS col render
#    (PR = uscita, SPC = mf_proc, rte); dal ritorno del render (banco 0) con un salto. Altrimenti jmp all'uscita.
#  - mf_proc elabora l'ultimo blocco completo (32 frame) con gli effetti, in cache calda, e scrive OUT.
EXITLIT, FRAMES = 0x884C10B4, 0x881C05F0
# AGGANCIO v2.4 (HW PROBE5: il render riscrive TUTTO il ring [R0, R0+256) a ogni giro -> i dati sono definitivi solo
# quando partono): l'ISR TX a 0x884C0E4A manda 8 long con 8 x (mov.l @r2+,r0; mov.l r0,@(0x60,gbr)). Lo sostituiamo
# (32 byte, interrupt bloccati, solo se i byte sono quelli originali) con: mov.l @(pc),r0; jsr @r0; nop; bra 0x884C0E6A;
# nop; .long mf_tx (P1); nop x9. mf_tx: r1 = 0x881C05F0, r2 = 4 frame, gbr = 0xA4000080 -> elabora, scrive la FIFO, r2 += 32.
TXPATCH = 0x884C0E4A
TXORIG = [0x6026, 0xC218] * 8
MGR, SIG2 = 0x8848ED30, 0x8B2A3D01
SLIDER = 0x8848C3E4                        # canale A/D B (HW 2026-09-27: cambia con lo slider; C3E0 no)
SL_LO0, SL_HI0 = 0x3FF, 0x000              # corsa appresa da zero (HW: 0x030..0x3D0 fisso non arrivava a 0/99): muovilo tutto una volta
SYS_PARAM, ID_TEMPO = 0x884E5CD0, 0x2000C
EV_PAD = 0x38
FS = 44100
ARR_OFF, SBUF_OFF = 0x800, 0x2800          # struttura per frame (2 KB) e buffer piccoli (8 KB) sotto la scratch dello slot
CODE_MAX = SLOT_CODE_MAX - SBUF_OFF        # il codice deve finire prima dei buffer
CACHE_SPAN = CODE_MAX
FW, FWR, FDL, FDR, FX0, FX1, FX2, FX3 = 0, 4, 8, 12, 16, 20, 24, 28
NST = 24
DLY_FR = 0x10000                           # frame (long) del buffer delay/looper/downer: 256 KB da BUF
REV_OFF = 0x40000                          # riverbero: da BUF + 0x40000
COMBS = [1116, 1188, 1277, 1356]          # v3: banco di comb MONO (prima 4 per canale) + 2 allpass in serie; R = 3o allpass
APS = [556, 441, 341]
AP_IO = [(20, 20), (20, 20), (20, 24)]     # (campo sorgente, campo destinazione) = X1 -> X1, X1 -> X1, X1 -> X2
# il 3o stadio (R) e' un RITARDO PURO di 341 campioni (Haas): l'allpass di Freeverb arriva a x2 -> R saturava
REV_ADDR = []
_o = REV_OFF
for n in COMBS + APS: REV_ADDR.append(_o); _o += 2 * n
REV_BYTES = _o - REV_OFF
assert _o <= FXBUF_SIZE
CH_FR = 1024                               # chorus: SBUF + 0 (4 KB); wow: SBUF + 0x1000 (L), + 0x1200 (R); IN +0x1400, OUT +0x1800 (1 KB)
IN_OFF, OUT_OFF = 0x1400, 0x1800
WOW_OFF = 0x1000
CH_BASE8 = 529 * 256
WOWINC = 53564
VK1, VK2, VSEED0, VSEEDC = 0x9E3779B1, 0x85EBCA6B, 0x2545F491, 0x6D2B79F5
SIN = [int(round(16384 * math.sin(2 * math.pi * i / 256))) for i in range(256)]
M32 = 0xFFFFFFFF

# ---------------- pagina ----------------
NOTE0, NNOTES = 12, 72                       # tabella note: MIDI 12 (C0) .. 83 (B5), le altre si piegano per ottave
TXQ, TXQ_END, TXWR = 0x8848CB78, 0x8848CBF7, 0x881C0674     # coda MIDI OUT dell'OS (come wav_usbmidi.py)
SL_EDGE = 24                                 # come Master FX: entro 24 punti dagli estremi appresi del slider = 0 / 99
CH_NAMES = ["OFF", "ALL"] + [str(c) for c in range(1, 17)]
CUT_OFF, REL_OFF, VOL_OFF, ATK_OFF, VEL_OFF, NOTE_OFF = 0, 200, 400, 600, 1000, 1256      # offset nelle tabelle (sy_tabs)
pg = PageAddon("monosynd", open_press=None)               # duncehat: own name, so the app knows it is this build
pg.reserve = SLOT_CODE_MAX
pg.other_menu("Mono Synth")
pg.far_hend = True
EV_KEY = 2
# duncehat: offsets from B = MGR[1] (read at run time) of the add-on area, and of the HUB's tables (sdk/hub.py, class Lay)
AREA_OFF, AREA_LEN = 0x18000, 0x40000
HUB_INST, HUB_BASE, HUB_LEN, HUB_NAME = 0x100 + 0x44, 0x100 + 0x144, 0x100 + 0x184, 0x100 + 0x1C4
NO_AUDIO = [b"midiscr1", b"octnotes", b"level48", b"grid1", b"padmute1", b"ptools1", b"scalpad1", b"seqtool1", b"usbmidi1", b"noterpt1"]
TXRD = 0x881C0678                                             # the OS's read pointer in the MIDI OUT queue
pg.message()                                                   # riga di messaggio (~2 s) : "AUDIO BUSY"
K_DOWN, K_LEFT, K_RIGHT, K_UP = 0x01, 0x02, 0x03, 0x04          # codici evento tasti (come wav_grid.py)
# UNA pagina, 8 parametri (il cursore dell'OS segue la selezione, lo slider regola il parametro selezionato) :
#   SAW V80 C50 Q20        forma, volume, cutoff, risonanza (Q)
#   A05 R40 O1  CH1        attacco, release, ottava, canale MIDI
WAVS = pg.choice("", 0, 0, ["SAW", "SQR", "TRI"], default=0)
pg.label("V", 4, 0); VOLS = pg.value("", 5, 0, fmt=" 0", lo=0, hi=99, default=80)
pg.label("C", 8, 0); CUTS = pg.value("", 9, 0, fmt=" 0", lo=0, hi=99, default=50)
pg.label("Q", 12, 0); RESS = pg.value("", 13, 0, fmt=" 0", lo=0, hi=99, default=20)
pg.label("A", 0, 1); ATKS = pg.value("", 1, 1, fmt=" 0", lo=0, hi=99, default=5)
pg.label("R", 4, 1); RELS = pg.value("", 5, 1, fmt=" 0", lo=0, hi=99, default=40)
pg.label("O", 8, 1); OCTS = pg.value("", 9, 1, fmt="0", lo=0, hi=5, default=1)
pg.label("CH", 11, 1); CHS = pg.choice("", 13, 1, CH_NAMES, default=2)         # indici: 0 OFF, 1 ALL, 2 = canale 1, 3 = canale 2 ...
PRM = [WAVS, VOLS, CUTS, RESS, ATKS, RELS, OCTS, CHS]                          # i parametri, in ordine di selezione (SELP)
PMAX = [2, 99, 99, 99, 99, 99, 5, 17]                                          # valore massimo di ognuno (scala dello slider)
assert all(PRM[k + 1] == PRM[k] + 4 for k in range(7)), PRM                    # slot consecutivi: indirizzo = PRM[0] + 4 * SELP
# duncehat: the app block, right after the 8 parameters (P2 slots, main loop only; the app uses PEEK / POKE on them)
APP_SIG = 0x314E5953                                          # 'SYN1'
APPSIG = pg.alloc_slot(default=APP_SIG)
APPST = pg.alloc_slot()                                       # bits: 0 hooked, 1 overload stop, 2 armed, 3 page open, 4 switched on; bits 8-15 = load %, 16-23 = notes held, 24-31 = the one that sounds (bit 7: pad / app, else MIDI)
APPQ = [pg.alloc_slot() for _ in range(8)]                    # commands: (vel << 16) | 0x100 | note = on, note = off, CMD_*; 0 = free
APPRD = pg.alloc_slot()
CMD_PANIC, CMD_ON = 0x8001, 0x8002
EV_MIDIOFF = 0x8003                                           # event queue only: let go of the MIDI notes
SEQ_STATE = 0x8847CB90                                        # the OS's sequencer state: 1 / 2 = playing / recording
STOPPED = pg.alloc_slot(default=1)
assert APPSIG == PRM[0] + 32 and APPQ[0] == APPSIG + 8
assert (PRM[0] - LOAD_SCRATCH, APPSIG - LOAD_SCRATCH, APPQ[0] - LOAD_SCRATCH) == (0x44, 0x64, 0x6C), "duncehat/app/synth.py uses these offsets"
CPOOL = LOAD_SCRATCH + 0x800
_cp = [CPOOL]
def cs(n=None):
    if n is None: s_ = _cp[0]; _cp[0] += 4; CSET.add(s_); return s_
    return [cs() for _ in range(n)]
HOOKED = pg.alloc_slot()
LASTS = pg.alloc_slot(default=-1)
SLO, SHI = pg.alloc_slot(default=0x3FF), pg.alloc_slot(default=0x000)
SF, SLACT = pg.alloc_slot(), pg.alloc_slot()
ACT, G, ARM, PGON = cs(4)        # ACT = voce in nota (reattivita' slider) ; G = ISR attiva ; ARM = resta agganciato ; PGON = add-on aperto
ARRP, SBUFP, INP, OUTP, LASTJ = cs(5)
OUTID = cs(4)
BUSY2, MISS = cs(2)
TENT, DSUM, NCALL, TWT, TWC, LOADP, KILL, TTK = cs(8)
SY = cs(20)                      # stato della voce (synth_core2.FIELDS), letto/scritto dall'ISR
SYINIT, CUTV, RELV, CHSV, WAVV, VOLV, RESV, ATKV, LEFTC, SELP, OPENED = cs(11)      # OPENED : l'add-on a ete ouvert au moins une fois depuis la mise sous tension (condition du raccrochage automatique)
EWR, ERD = cs(2)                 # coda eventi pad (main -> ISR): 16 parole (vel << 16 | on << 8 | nota)
EVR = cs(16)
PADN = cs(3)                     # nota suonata da ciascun pad (12 byte), memorizzata alla PRESSIONE : il rilascio spegne QUELLA nota
PSTK = cs(4); PCNT = cs()        # pila note (byte: bit 7 = pad, 0..6 = nota), POSSEDUTA dall'ISR
SVST, SVMD, VELT = cs(3)         # duncehat: MIDI parser state kept during a SysEx; velocity gain we glide to
LCH = cs()                       # duncehat: MIDI channel setting of the previous block
MRD, MST, MD1 = cs(3)            # lettore MIDI OUT: puntatore, running status, primo dato
CPOOL_END = (_cp[0] + 15) & ~15
assert pg.next_slot <= CPOOL and CPOOL_END <= LOAD_SCRATCH + 0x1000

def cp_init(m):
    """una volta, a scratch appena azzerata: (1) se l'ISR dell'OS ha ancora l'aggancio di un Master FX precedente (HUB
    ricaricato o add-on reinstallato con un effetto attivo: HOOKED qui e' 0) lo stacca (SOLO se e' di questo stesso add-on: stessa finestra di slot) PRIMA di azzerare le variabili che
    quell'ISR usa; (2) invalida (con riscrittura) le righe P1 di CPOOL rimaste in cache da chi occupava prima queste
    pagine, poi azzera CPOOL via P1. Gira da P2."""
    a = m.a
    m.imm32(TXPATCH, 1); a.movw_ld(1, 0); a.extu_w(0, 0); m.imm32(0xD002, 2); a.cmpeq(2, 0); nsh = m.newlabel('nsh'); a.bf_lbl(nsh)
    a.add_imm(2, 1); a.movw_ld(1, 0); a.extu_w(0, 0); m.imm32(0x400B, 2); a.cmpeq(2, 0); a.bf_lbl(nsh)
    m.imm32(TXPATCH + 10, 1); a.movl_ld(1, 3); m.imm32(0x1FFF8000, 5); a.and_rr(5, 3)      # letterale = mf_tx di CHI ha agganciato
    a.movl_pool('mf_tx', 4); a.and_rr(5, 4); a.cmpeq(4, 3); a.bf_lbl(nsh)                  # finestra di slot diversa = aggancio di un ALTRO add-on : non si tocca
    a.movl_pool('mf_txoff', 2); a.jsr(2); a.nop()                                        # aggancio rimasto di questo stesso add-on: via
    a.deflabel(nsh)
    m.imm32(_p1(m, CPOOL), 4); m.imm32((CPOOL_END - CPOOL) // 16, 5); m.imm32(0xF0000008, 6); m.imm32(0x1FFFFC00, 7); m.imm32(0xFF0, 3)
    l = m.newlabel('cpi'); a.deflabel(l)
    a.mov_rm_rn(4, 0); a.and_rr(3, 0); a.or_rr(6, 0); a.mov_rm_rn(4, 1); a.and_rr(7, 1); a.movl_st(1, 0)
    a.add_imm(16, 4); a.dt(5); a.bf_lbl(l)
    m.imm32(_p1(m, CPOOL), 1); m.imm32((CPOOL_END - CPOOL) // 4, 2); a.mov_imm(0, 0)
    l = m.newlabel('cpz'); a.deflabel(l); a.movl_st(0, 1); a.add_imm(4, 1); a.dt(2); a.bf_lbl(l)
pg.init_fn = cp_init
TCOR1, TCNT1, TICKS = 0xFFFFFEA0, 0xFFFFFEA4, 0x881C05C8
# v2.6: la v2.5 confrontava ogni chiamata col periodo dall'ultima -> l'interrupt TX arriva a raffiche -> OVERLOAD sempre.
# Ora: carico = somma delle durate / tempo trascorso (tick OS * (TCOR1+1) + TCNT) su NWIN chiamate; > LOADMAX% -> KILL.
NWIN, LOADMAX = 32, 60                       # finestra = 32 blocchi elaborati (~23 ms)
def hook_on(m):  pass

def udiv_call(m):
    m.a.movl_pool('__udiv', 2); m.a.jsr(2); m.a.nop()

def clip(m, r, kmax=14, tmp=1):
    """r in [-32768, 32767] (kmax = 32767)"""
    a = m.a; l1 = m.newlabel('k1'); l2 = m.newlabel('k2')
    a.cmpgt(kmax, r); a.bf_lbl(l1); a.mov_rm_rn(kmax, r); a.deflabel(l1)
    a.not_rr(kmax, tmp); a.cmpgt(r, tmp); a.bf_lbl(l2); a.mov_rm_rn(tmp, r); a.deflabel(l2)

KNEE = 24576
def softclip(m, r, tmp):
    """limitatore morbido: oltre +-KNEE pendenza 1/4, poi taglio a s16 (HW: il taglio netto gracchiava)"""
    a = m.a; l1 = m.newlabel('s1'); l2 = m.newlabel('s2')
    m.imm32(KNEE, tmp); a.cmpgt(tmp, r); a.bf_lbl(l1); a.sub(tmp, r); a.shar(r); a.shar(r); a.add_rr(tmp, r); a.deflabel(l1)
    m.imm32(-KNEE, tmp); a.cmpgt(r, tmp); a.bf_lbl(l2); a.sub(tmp, r); a.shar(r); a.shar(r); a.add_rr(tmp, r); a.deflabel(l2)
    m.imm32(32767, tmp); l3 = m.newlabel('s3'); a.cmpgt(tmp, r); a.bf_lbl(l3); a.mov_rm_rn(tmp, r); a.deflabel(l3)
    a.not_rr(tmp, tmp); l4 = m.newlabel('s4'); a.cmpgt(r, tmp); a.bf_lbl(l4); a.mov_rm_rn(tmp, r); a.deflabel(l4)

def sar(m, r, n, tmp):
    m.a.mov_imm(-n, tmp); m.a.shad(tmp, r)

def ldS(m, k, r): ld(m, S[k], r)
def jt_abs(m, lbl):
    """se T: salto assoluto a lbl (r2 clobberato)"""
    a = m.a; sk = m.newlabel('ja'); a.bf_lbl(sk); a.movl_pool('P1:' + lbl, 2); a.jmp(2); a.nop(); a.deflabel(sk)
def jf_abs(m, lbl):
    a = m.a; sk = m.newlabel('jb'); a.bt_lbl(sk); a.movl_pool('P1:' + lbl, 2); a.jmp(2); a.nop(); a.deflabel(sk)
# ATTENZIONE (HW v3.4, cache ACCESA CCR=5): nel codice dell'ISR ogni salto assoluto deve usare l'alias P1 ('P1:lbl'):
# un literal P2 portava tutto l'effetto nella SDRAM senza cache (~5-8x piu' lento -> blocchi persi, M -> 999)
def stS(m, r, k): st(m, r, S[k])

# ================= main loop =================
def gjsr(m, label):
    """chiama una routine GLOBALE anche dal codice di una sotto-pagina (i label con nome ricevono il prefisso della pagina)"""
    a = m.a; ns = a.ns; a.ns = ''; a.movl_pool(label, 2); a.ns = ns; a.jsr(2); a.nop()

def stf(m, reg, fld, tmp=3):
    """scrive un campo dello stato della voce (r8 = &SY) : i campi oltre 60 byte passano da r8 + 64 (limite di mov.l @(disp,Rn))"""
    a = m.a; o = OFF[fld]
    if o < 64: a.movl_st_disp(reg, o, 8)
    else: a.mov_rm_rn(8, tmp); a.add_imm(64, tmp); a.movl_st_disp(reg, o - 64, tmp)

def maint(m):
    """a ogni fire : puntatori P1 dei buffer (sotto la scratch dello slot)"""
    a = m.a
    a.deflabel('mf_maint'); a.stsl_pr()
    m.imm32(LOAD_SCRATCH, 0); m.imm32(ARR_OFF, 1); a.sub(1, 0); m.imm32(0xDFFFFFFF, 1); a.and_rr(1, 0); st(m, 0, ARRP)
    m.imm32(LOAD_SCRATCH, 0); m.imm32(SBUF_OFF, 1); a.sub(1, 0); m.imm32(0xDFFFFFFF, 1); a.and_rr(1, 0); st(m, 0, SBUFP)
    ld(m, SBUFP, 0); m.imm32(IN_OFF, 1); a.add_rr(1, 0); st(m, 0, INP)
    ld(m, SBUFP, 0); m.imm32(OUT_OFF, 1); a.add_rr(1, 0); st(m, 0, OUTP)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()

def ui(m):
    """pagina attiva (1 o 2) : slider -> CUTOFF ; copia i valori delle DUE pagine nel CPOOL (letto dall'ISR)"""
    a = m.a
    # slider (A/D rumoroso, HW): media IIR 1/8 (x16), auto-calibrazione sul filtrato; prende il controllo solo se si
    # sposta di >= 16 da fermo (>= 6 mentre lo stai muovendo, per 200 fire): altrimenti la rotella resta libera
    m.imm32(SLIDER, 1); a.movl_ld(1, 2); m.imm32(0x3FF, 1); a.and_rr(1, 2)
    ld(m, LASTS, 3); a.cmppz(3); fs_ = m.newlabel('fs'); a.bt_lbl(fs_)
    st(m, 2, LASTS); a.mov_rm_rn(2, 0); a.shll2(0); a.shll2(0); st(m, 0, SF); a.bra_lbl('mf_uix'); a.nop()
    a.deflabel(fs_)
    # pad premuto (effetto in uso): filtro 1/2 e soglia 3 = reattivo per la performance (HW: troppo "pesante"); altrimenti 1/16
    # pad premuto: NESSUN filtro (HW: con l'effetto attivo i fire sono radi e il filtro restava indietro: 85/95)
    ld(m, SF, 0); a.shll2(2); a.shll2(2)
    ld(m, ACT, 7); a.tst_rr(7, 7); fa = m.newlabel('fa'); fd = m.newlabel('fd'); a.bt_lbl(fa); a.mov_rm_rn(2, 0); a.bra_lbl(fd); a.nop()
    a.deflabel(fa); a.sub(0, 2); a.shar(2); a.shar(2); a.shar(2); a.shar(2); a.add_rr(2, 0)
    a.deflabel(fd); st(m, 0, SF)
    a.mov_rm_rn(0, 2); a.shar(2); a.shar(2); a.shar(2); a.shar(2)                       # r2 = filtrato
    ld(m, SLO, 0); c1 = m.newlabel('c1'); a.cmpgt(2, 0); a.bf_lbl(c1); st(m, 2, SLO); a.deflabel(c1)
    ld(m, SHI, 0); c2 = m.newlabel('c2'); a.cmpgt(0, 2); a.bf_lbl(c2); st(m, 2, SHI); a.deflabel(c2)
    ld(m, SLACT, 0); a.mov_imm(16, 5); a.tst_rr(0, 0); sa = m.newlabel('sa'); a.bt_lbl(sa); a.add_imm(-1, 0); st(m, 0, SLACT); a.mov_imm(8, 5); a.deflabel(sa)
    a.tst_rr(7, 7); fb_ = m.newlabel('fb'); a.bt_lbl(fb_); a.mov_imm(3, 5); a.deflabel(fb_)                   # pad premuto: soglia 3
    # vicino agli estremi (HW: a volte non arrivava a 0/99) e corsa gia' calibrata: soglia 4 invece di 16/8
    ed = m.newlabel('ed'); ld(m, SHI, 0); ld(m, SLO, 3); a.sub(3, 0); m.imm32(256, 1); a.cmpge(1, 0); a.bf_lbl(ed)
    ld(m, SHI, 0); a.sub(2, 0); m.imm32(SL_EDGE, 1); e4 = m.newlabel('e4'); a.cmpge(1, 0); a.bf_lbl(e4)
    a.mov_rm_rn(2, 0); a.sub(3, 0); a.cmpge(1, 0); a.bt_lbl(ed)
    a.deflabel(e4); a.mov_imm(4, 5)
    a.deflabel(ed)
    ld(m, LASTS, 3); a.mov_rm_rn(2, 0); a.sub(3, 0); a.cmppz(0); ab = m.newlabel('ab'); a.bt_lbl(ab); a.neg(0, 0); a.deflabel(ab)
    a.cmpge(5, 0); m.bf_far('mf_uix')
    st(m, 2, LASTS)
    a.mov_imm(16, 1); ra = m.newlabel('ra'); a.cmpge(1, 0); a.bf_lbl(ra); sti(m, 200, SLACT); a.deflabel(ra)   # solo i movimenti grandi (>=16) tengono 'in movimento'
    ld(m, SLO, 0); a.mov_rm_rn(2, 4); a.sub(0, 4); a.mov_imm(100, 1); a.mul_l(1, 4); a.sts_macl(4)
    ld(m, SHI, 5); a.sub(0, 5); a.add_imm(1, 5); udiv_call(m); a.mov_rm_rn(0, 2)
    a.mov_imm(99, 0); c3 = m.newlabel('c3'); a.cmpgt(0, 2); a.bf_lbl(c3); a.mov_rm_rn(0, 2); a.deflabel(c3)
    ld(m, SHI, 0); ld(m, SLO, 3); a.sub(3, 0); m.imm32(256, 1); sn = m.newlabel('sn'); a.cmpge(1, 0); a.bf_lbl(sn)   # calibrato?
    ld(m, LASTS, 3); ld(m, SHI, 0); a.sub(3, 0); m.imm32(SL_EDGE, 1); e9 = m.newlabel('e9'); a.cmpge(1, 0); a.bt_lbl(e9); a.mov_imm(99, 2); a.deflabel(e9)
    ld(m, SLO, 0); a.sub(0, 3); m.imm32(SL_EDGE, 1); e0 = m.newlabel('e0'); a.cmpge(1, 3); a.bt_lbl(e0); a.mov_imm(0, 2); a.deflabel(e0)
    a.deflabel(sn)
    # r2 = 0..99 dal slider -> parametro SELEZIONATO (SELP), in scala col suo massimo : v = (r2 * (max + 1) * 656) >> 16, <= max
    ld(m, SELP, 3); a.movl_pool('P1:sy_pmax', 4); a.add_rr(3, 4); a.movb_ld(4, 4); a.extu_b(4, 4)               # r4 = max del parametro
    a.mov_rm_rn(4, 5); a.add_imm(1, 5); a.mul_l(2, 5); a.sts_macl(5); m.imm32(656, 6); a.mul_l(6, 5); a.sts_macl(5); a.shlr16(5)
    smx = m.newlabel('smx'); a.cmpgt(4, 5); a.bf_lbl(smx); a.mov_rm_rn(4, 5); a.deflabel(smx)
    m.imm32(PRM[0], 6); a.shll2(3); a.add_rr(3, 6); a.movl_st(5, 6)
    m.imm32(EVQ + 0x70, 1); a.mov_imm(1, 0); a.movl_st(0, 1)
    a.deflabel('mf_uix')
    for slot, var in ((CUTS, CUTV), (VOLS, VOLV), (RESS, RESV), (ATKS, ATKV), (RELS, RELV)): ld(m, slot, 0); st(m, 0, var)
    ld(m, WAVS, 0); a.extu_b(0, 0); st(m, 0, WAVV); ld(m, CHS, 0); a.extu_b(0, 0); st(m, 0, CHSV)

def sy_mine(m):
    """r0 = 1 se l'aggancio presente nell'OS e' il NOSTRO (pattern + letterale di mf_tx + uscita mf_trig), altrimenti 0 (OS originale
    o aggancio di un altro add-on, es. Master FX). Clobbera r1-r5."""
    a = m.a
    no = m.newlabel('no')
    a.deflabel('sy_mine')
    m.imm32(TXPATCH, 1); a.movw_ld(1, 0); a.extu_w(0, 0); m.imm32(0xD002, 2); a.cmpeq(2, 0); a.bf_lbl(no)
    m.imm32(TXPATCH + 10, 1); a.movl_ld(1, 3); a.movl_pool('mf_tx', 4); m.imm32(0xDFFFFFFF, 5); a.and_rr(5, 4); a.cmpeq(4, 3); a.bf_lbl(no)
    m.imm32(EXITLIT, 1); a.movl_ld(1, 3); a.movl_pool('mf_trig', 4); a.and_rr(5, 4); a.cmpeq(4, 3); a.bf_lbl(no)
    a.rts(); a.mov_imm(1, 0)
    a.deflabel(no); a.rts(); a.mov_imm(0, 0)
    m.pool_jump()

def sy_hookon(m):
    """prova ad agganciare l'ISR TX dell'OS (mf_maint gia' chiamato). r0 = 1 agganciato ; 0 = impossibile : i byte dell'OS non sono
    gli originali = c'e' gia' l'aggancio di un altro add-on (Master FX...) : NON lo si tocca."""
    a = m.a
    fail = m.newlabel('hkf')
    a.deflabel('sy_hookon'); a.stsl_pr()
    a.movl_pool('mf_txchk', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); m.bt_far(fail)
    a.movl_pool('mf_icinv', 2); a.jsr(2); a.nop()
    sti(m, 0, ACT); sti(m, 0, G); sti(m, 0, KILL); sti(m, 0, MST); sti(m, 0, SVST); sti(m, 0, MRD); sti(m, 0x80, MD1)
    for k in range(4): sti(m, -1, OUTID[k])
    ld(m, INP, 1); m.imm32(0x800 // 4, 2); a.mov_imm(0, 3)                          # IN + OUT (contigui) = 0
    zi = m.newlabel('zi'); a.deflabel(zi); a.movl_st(3, 1); a.add_imm(4, 1); a.dt(2); a.bf_lbl(zi)
    sti(m, -1, LASTJ); sti(m, 0, BUSY2); sti(m, 0, NCALL)
    a.movl_pool('mf_txon', 2); a.jsr(2); a.nop()
    sti(m, 1, HOOKED)
    a.mov_imm(1, 0); a.ldsl_pr(); a.rts(); a.nop()
    a.deflabel(fail); a.mov_imm(0, 0); a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()

def sy_fire(m):
    """routine globale chiamata dal fire (pagina corrente = la nostra)"""
    a = m.a
    a.deflabel('sy_fire'); a.stsl_pr()
    ui(m)
    a.movl_pool('sy_app', 2); a.jsr(2); a.nop()                                          # duncehat: app commands + status
    a.movl_pool('mf_maint', 2); a.jsr(2); a.nop()
    # integrita' : HOOKED a 1 ma l'OS non ha il NOSTRO aggancio (staccato da un altro add-on) -> HOOKED = 0
    ih = m.newlabel('ih'); ld(m, HOOKED, 0); a.tst_rr(0, 0); a.bt_lbl(ih)
    a.movl_pool('sy_mine', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); a.bf_lbl(ih); sti(m, 0, HOOKED)
    a.deflabel(ih)
    hk = m.newlabel('hk'); ld(m, HOOKED, 0); a.tst_rr(0, 0); m.bf_far(hk)
    a.movl_pool('sy_hookon', 2); a.jsr(2); a.nop()                                     # (rifiuta se l'OS ha l'aggancio di un altro add-on)
    a.deflabel(hk)
    ld(m, PGON, 0); a.tst_rr(0, 0); skf = m.newlabel('skf'); m.bf_far(skf)             # appena aperto: la selezione parte da CUT ; KILL riarmata
    sti(m, 0, KILL); sti(m, 2, SELP); m.imm32(pg.addr['values'][3], 5); m.imm32(pg.addr['page'], 4); m.imm32(SET_FOCUS, 2); a.jsr(2); a.nop()
    ld(m, HOOKED, 0); a.tst_rr(0, 0); m.bf_far(skf)                                     # non agganciato: l'audio e' di un altro add-on
    pg.emit_message(m, "AUDIO BUSY")
    a.deflabel(skf)
    sti(m, 1, PGON); sti(m, 1, ARM); sti(m, 1, OPENED); sti(m, 0, LEFTC); ld(m, HOOKED, 0); a.tst_rr(0, 0); hg = m.newlabel('hg'); a.bt_lbl(hg); sti(m, 1, G)
    a.deflabel(hg)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()

def enqueue(m, entry_reg):
    """accoda un evento pad (parola in entry_reg, r4-r7 usati; entry_reg != r0/r1/r4-r7) per l'ISR"""
    a = m.a
    ld(m, EWR, 4); ld(m, ERD, 5); a.mov_rm_rn(4, 6); a.add_imm(1, 6); a.mov_rm_rn(6, 0); a.and_imm(15); a.mov_rm_rn(0, 6)   # r6 = (EWR+1)&15
    a.cmpeq(5, 6); fl = m.newlabel('fl'); a.bt_lbl(fl)                                                                       # piena: scarta
    a.movl_pool(_p1(m, EVR[0]), 1); a.mov_rm_rn(4, 0); a.shll2(0); a.add_rr(1, 0); a.movl_st(entry_reg, 0)
    st(m, 6, EWR)
    a.deflabel(fl)

def sy_app(m):
    """duncehat: every fire, page open or not: parameters -> CPOOL, the app's commands -> event queue, status word."""
    a = m.a
    a.deflabel('sy_app'); a.stsl_pr()
    for slot, var in ((CUTS, CUTV), (VOLS, VOLV), (RESS, RESV), (ATKS, ATKV), (RELS, RELV)): ld(m, slot, 0); st(m, 0, var)
    ld(m, WAVS, 0); a.extu_b(0, 0); st(m, 0, WAVV)
    # r10 = APPQ, r11 = position, r12 = count, r13 = position after the last command taken, r9 = command
    m.imm32(APPQ[0], 10); ld(m, APPRD, 11); a.mov_imm(7, 0); a.and_rr(0, 11); a.mov_rm_rn(11, 13); a.mov_imm(8, 12)
    ql = m.newlabel('ql'); qn = m.newlabel('qn'); qe = m.newlabel('qe')
    a.deflabel(ql)
    a.mov_rm_rn(11, 1); a.shll2(1); a.add_rr(10, 1); a.movl_ld(1, 9); a.tst_rr(9, 9); m.bt_far(qn)
    a.mov_imm(0, 0); a.movl_st(0, 1)
    a.mov_rm_rn(11, 0); a.add_imm(1, 0); a.and_imm(7); a.mov_rm_rn(0, 13)
    m.imm32(CMD_ON, 0); a.cmpeq(0, 9); a.bf_lbl(qe)
    sti(m, 1, OPENED); sti(m, 0, KILL); a.bra_lbl(qn); a.nop()
    a.deflabel(qe)
    ld(m, HOOKED, 0); a.tst_rr(0, 0); m.bt_far(qn)                                        # not running: a note would come out much later
    enqueue(m, 9)
    a.deflabel(qn)
    a.mov_rm_rn(11, 0); a.add_imm(1, 0); a.and_imm(7); a.mov_rm_rn(0, 11)
    a.dt(12); m.bf_far(ql)
    st(m, 13, APPRD)
    m.pool_jump()
    a.mov_imm(0, 9)
    for bit, var in enumerate((HOOKED, KILL, ARM, PGON, OPENED)):
        nb = m.newlabel('nb'); ld(m, var, 0); a.tst_rr(0, 0); a.bt_lbl(nb); a.add_imm(1 << bit, 9); a.deflabel(nb)
    ld(m, LOADP, 0); a.extu_b(0, 0); a.shll8(0); a.or_rr(0, 9)
    ld(m, PCNT, 2); a.tst_rr(2, 2); nh = m.newlabel('nh'); a.bt_lbl(nh)
    a.mov_rm_rn(2, 0); a.shll16(0); a.or_rr(0, 9)
    a.movl_pool(_p1(m, PSTK[0]), 1); a.add_rr(2, 1); a.add_imm(-1, 1); a.movb_ld(1, 0); a.shll16(0); a.shll8(0); a.or_rr(0, 9)
    a.deflabel(nh); st(m, 9, APPST)
    # the sequencer stopped: let go of the MIDI notes
    m.imm32(SEQ_STATE, 1); a.movl_ld(1, 0); a.add_imm(-1, 0); a.mov_imm(2, 1); a.cmphs(1, 0); a.movt(2)      # r2 = 1: not playing
    ld(m, STOPPED, 3); st(m, 2, STOPPED); ns = m.newlabel('ns')
    a.tst_rr(2, 2); a.bt_lbl(ns); a.tst_rr(3, 3); m.bf_far(ns)
    m.imm32(EV_MIDIOFF, 9); enqueue(m, 9)
    a.deflabel(ns)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()

def sy_foreign(m):
    """duncehat: r0 = 1 if the page in front belongs to another add-on that may need the audio path. r0-r7, r9-r13."""
    a = m.a
    a.deflabel('sy_foreign')
    no = m.newlabel('fno'); yes = m.newlabel('fye'); fl = m.newlabel('ffl'); fn = m.newlabel('ffn'); hl = m.newlabel('fhl'); hn = m.newlabel('fhn')
    m.imm32(0x1FFFFFFF, 7)
    m.imm32(EVQ + 0x68, 1); a.movl_ld(1, 9); a.and_rr(7, 9)                               # r9 = page in front (physical)
    m.imm32(MGR, 1); a.movl_ld_disp(1, 4, 10)                                             # r10 = B
    a.mov_rm_rn(10, 2); a.and_rr(7, 2); m.imm32(AREA_OFF, 3); a.add_rr(3, 2)
    a.mov_rm_rn(9, 3); a.sub(2, 3); m.imm32(AREA_LEN, 2); a.cmphs(2, 3); m.bt_far(no)      # outside the add-on area: an OS page
    a.mov_imm(0, 11)                                                                     # r11 = slot of the HUB
    a.deflabel(fl)
    a.mov_rm_rn(11, 6); a.shll2(6); a.add_rr(10, 6)                                        # r6 = B + 4k
    m.imm32(HUB_INST, 0); a.add_rr(6, 0); a.movl_ld(0, 0); a.tst_rr(0, 0); m.bt_far(fn)
    m.imm32(HUB_BASE, 0); a.add_rr(6, 0); a.movl_ld(0, 1); a.and_rr(7, 1)
    a.mov_rm_rn(9, 3); a.sub(1, 3)                                                        # r3 = page - base (unsigned)
    m.imm32(HUB_LEN, 0); a.add_rr(6, 0); a.movl_ld(0, 2); a.cmphs(2, 3); m.bt_far(fn)
    a.mov_rm_rn(11, 6); a.shll2(6); a.shll(6); a.add_rr(10, 6); m.imm32(HUB_NAME, 0); a.add_rr(0, 6)
    a.movl_ld(6, 1); a.movl_ld_disp(6, 4, 2)                                              # r1 r2 = its name
    a.movl_pool('P1:sy_noaud', 5); a.mov_imm(len(NO_AUDIO), 4)
    a.deflabel(hl)
    a.movl_ld_inc(5, 0); a.movl_ld_inc(5, 3); a.cmpeq(0, 1); a.bf_lbl(hn); a.cmpeq(3, 2); m.bt_far(no)
    a.deflabel(hn); a.dt(4); a.bf_lbl(hl)
    a.bra_lbl(yes); a.nop()
    a.deflabel(fn); a.add_imm(1, 11); a.mov_imm(16, 0); a.cmphs(0, 11); m.bf_far(fl)
    a.deflabel(yes); a.rts(); a.mov_imm(1, 0)
    a.deflabel(no); a.rts(); a.mov_imm(0, 0)
    m.pool_jump()

def sy_inact(m):
    """routine globale chiamata dall'inactive : agisce solo se si e' USCITI dall'add-on, dopo 3 fire consecutivi (anti-rimbalzo).
    COESISTENZA con gli altri add-on che toccano l'audio (Master FX...) : (1) se HOOKED e' vero ma l'OS non ha il nostro aggancio lo
    si corregge ; (2) se la pagina di UN ALTRO add-on e' davanti, si CEDE l'audio (sgancio + note spente) cosi' puo' agganciarsi lui ;
    (3) quando nessun altro add-on e' davanti e siamo armati, ci si riaggancia da soli (se l'audio e' libero)."""
    a = m.a
    a.deflabel('sy_inact'); a.stsl_pr()
    a.movl_pool('sy_app', 2); a.jsr(2); a.nop()                                          # duncehat: parameters + app commands with the page closed
    dn = m.newlabel('dn'); ours = m.newlabel('ours'); nfo = m.newlabel('nfo'); i1 = m.newlabel('i1'); hkd = m.newlabel('hkd')
    m.imm32(EVQ + 0x68, 1); a.movl_ld(1, 2)
    m.imm32(pg.addr['page'], 3); a.cmpeq(3, 2); m.bt_far(ours)
    ld(m, LEFTC, 0); a.add_imm(1, 0); st(m, 0, LEFTC); a.mov_imm(3, 1); a.cmpge(1, 0); m.bf_far(dn)
    ld(m, CHS, 0); a.extu_b(0, 0); st(m, 0, CHSV)
    ld(m, PGON, 0); a.tst_rr(0, 0); np_ = m.newlabel('np'); a.bt_lbl(np_)
    sti(m, 0, PGON); m.imm32(0x8000, 9); enqueue(m, 9)                                    # PADSOFF
    a.deflabel(np_)
    sti(m, 0, ARM)
    ld(m, CHSV, 0); a.tst_rr(0, 0); nz = m.newlabel('nz'); a.bt_lbl(nz); sti(m, 1, ARM); a.deflabel(nz)
    ld(m, HOOKED, 0); a.tst_rr(0, 0); m.bt_far(i1)                                        # (1) integrita'
    a.movl_pool('sy_mine', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); m.bf_far(i1); sti(m, 0, HOOKED)
    a.deflabel(i1)
    a.movl_pool('sy_foreign', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); m.bt_far(nfo)         # (2) duncehat: another add-on that may need the audio in front?
    ld(m, HOOKED, 0); a.tst_rr(0, 0); m.bt_far(dn)                                        #     nulla da cedere
    ld(m, BUSY2, 0); a.tst_rr(0, 0); m.bf_far(dn)                                         #     ISR in corso: si riprova al prossimo fire
    a.movl_pool('mf_txoff', 2); a.jsr(2); a.nop(); sti(m, 0, HOOKED)                       #     CEDE: l'audio torna all'OS (e a lui)
    sti(m, 0, PCNT); sti(m, 0, SY[12])                                                    #     note spente (GATE = 0) : l'ISR non gira piu'
    a.bra_lbl(dn); a.nop()
    a.deflabel(nfo)
    ld(m, HOOKED, 0); a.tst_rr(0, 0); m.bf_far(hkd)                                       # (3) non agganciati : se armati, riprova
    ld(m, OPENED, 0); a.tst_rr(0, 0); m.bt_far(dn)                                        #     mai aperto dall'accensione: niente aggancio da soli
    ld(m, ARM, 0); a.tst_rr(0, 0); m.bt_far(dn)
    a.movl_pool('mf_maint', 2); a.jsr(2); a.nop(); a.movl_pool('sy_hookon', 2); a.jsr(2); a.nop()
    a.bra_lbl(dn); a.nop()
    a.deflabel(hkd)
    ld(m, ARM, 0); a.tst_rr(0, 0); sg_ = m.newlabel('sg2'); a.bt_lbl(sg_); sti(m, 1, G); a.deflabel(sg_)
    ld(m, G, 0); a.tst_rr(0, 0); m.bf_far(dn)
    ld(m, BUSY2, 0); a.tst_rr(0, 0); m.bf_far(dn)
    a.movl_pool('mf_txoff', 2); a.jsr(2); a.nop(); sti(m, 0, HOOKED)
    a.bra_lbl(dn); a.nop()
    a.deflabel(ours); sti(m, 0, LEFTC)
    a.deflabel(dn)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()

def bulk(m):
    """DO IT = PANICO : spegne tutte le note (pad e MIDI). Poi il codice grande (main loop + ISR + voce), saltato da DO IT"""
    a = m.a
    m.imm32(0x8001, 9); enqueue(m, 9)
    a.movl_pool('mf_dx', 2); a.jmp(2); a.nop()
    m.pool_jump()
    maint(m)
    sy_mine(m)
    sy_hookon(m)
    sy_fire(m)
    sy_app(m)
    sy_foreign(m)
    sy_inact(m)
    isr_code(m)
    a.deflabel('mf_dx')
pg.on_doit(bulk)

def fire_stub(m): gjsr(m, 'sy_fire')
def inact_stub(m): gjsr(m, 'sy_inact')
pg.on_fire(fire_stub); pg.on_inactive(inact_stub)

def ev_pad(m, hret0, hret1):
    """pad 0..11 : pressione = NOTE ON (con velocita'), rilascio = NOTE OFF -> coda eventi per l'ISR (che possiede la pila).
    La nota suonata e' memorizzata PER PAD alla pressione : il rilascio spegne quella, anche se l'ottava e' cambiata nel frattempo
    (altrimenti il note-off mira a un'altra nota e la prima resta BLOCCATA). Consumati : non suonano i sample."""
    a = m.a
    a.mov_rm_rn(8, 1); a.add_imm(2, 1); a.movw_ld(1, 9); a.extu_w(9, 9)                 # r9 = pad
    a.mov_imm(12, 0); a.cmphs(0, 9); pz = m.newlabel('pz'); a.bf_lbl(pz)
    a.movl_pool(hret0, 2); a.jmp(2); a.nop()
    a.deflabel(pz)
    a.movl_ld_disp(8, 4, 13)                                                            # r13 = velocita' (0 = rilascio)
    a.movl_pool(_p1(m, PADN[0]), 10); a.add_rr(9, 10)                                   # r10 = &PADN[pad]
    off = m.newlabel('off'); cv = m.newlabel('cv'); calc = m.newlabel('calc'); enq = m.newlabel('enq')
    a.tst_rr(13, 13); a.bt_lbl(off)
    a.deflabel(calc)
    ld(m, OCTS, 1); a.extu_b(1, 1); a.mov_imm(12, 2); a.mul_l(2, 1); a.sts_macl(1); a.add_imm(12, 1); a.add_rr(9, 1)   # nota = 12 + 12*oct + pad
    a.mov_rm_rn(1, 9)
    a.tst_rr(13, 13); a.bt_lbl(enq)                                                     # rilascio senza memoria: nota calcolata, niente da memorizzare
    a.movb_st(9, 10)                                                                    # PADN[pad] = nota
    a.mov_imm(127, 0); a.cmpgt(0, 13); a.bf_lbl(cv); a.mov_rm_rn(0, 13); a.deflabel(cv)  # velocita' <= 127
    m.imm32(0x100, 0); a.or_rr(0, 9); a.shll16(13); a.or_rr(13, 9)                      # on | (vel << 16)
    a.bra_lbl(enq); a.nop()
    a.deflabel(off)
    a.movb_ld(10, 9); a.extu_b(9, 9); a.tst_rr(9, 9)                                    # r9 = nota memorizzata alla pressione (0 = nessuna)
    a.bt_lbl(calc2 := m.newlabel('calc2'))
    a.mov_imm(0, 0); a.movb_st(0, 10); a.bra_lbl(enq); a.nop()                          # cancella la memoria e spegni QUELLA nota
    a.deflabel(calc2)
    a.mov_rm_rn(10, 1); a.movl_pool(_p1(m, PADN[0]), 10); a.sub(10, 1)                   # (r1 = indirizzo del pad ; ricava di nuovo l'indice del pad)
    a.mov_rm_rn(1, 9); a.bra_lbl(calc); a.nop()
    a.deflabel(enq)
    enqueue(m, 9)
    a.movl_pool(hret1, 2); a.jmp(2); a.nop()
    m.pool_jump()
pg.on_event(EV_PAD, ev_pad)

def ev_key(m, hret0, hret1):
    """frecce = sposta la SELEZIONE tra gli 8 parametri (il cursore dell'OS la segue : SET_FOCUS) ; lo slider regola il
    parametro selezionato. Gli ALTRI tasti (DO IT, CANCEL, QLINK...) NON si diramano : si prosegue (fall-through) e il framework
    li tratta dopo di noi. ATTENZIONE : r8 (evento) e r9 (tipo evento) devono restare intatti per il codice che segue."""
    a = m.a
    objs = [pg.addr['values'][k] for k in range(1, 9)]                                  # oggetti dei campi, in ordine di selezione
    a.mov_rm_rn(8, 1); a.add_imm(2, 1); a.movw_ld(1, 10); a.extu_w(10, 10)              # r10 = codice tasto
    kl = m.newlabel('kl'); kr = m.newlabel('kr'); ku = m.newlabel('ku'); kd = m.newlabel('kd'); kn = m.newlabel('kn'); kx = m.newlabel('kx'); kend = m.newlabel('kend')
    ld(m, SELP, 11)
    a.mov_imm(K_LEFT, 0); a.cmpeq(0, 10); a.bt_lbl(kl)
    a.mov_imm(K_RIGHT, 0); a.cmpeq(0, 10); a.bt_lbl(kr)
    a.mov_imm(K_UP, 0); a.cmpeq(0, 10); a.bt_lbl(ku)
    a.mov_imm(K_DOWN, 0); a.cmpeq(0, 10); a.bt_lbl(kd)
    a.bra_lbl(kx); a.nop()
    a.deflabel(kl); a.add_imm(-1, 11); a.bra_lbl(kn); a.nop()
    a.deflabel(kr); a.add_imm(1, 11); a.bra_lbl(kn); a.nop()
    a.deflabel(ku); a.mov_imm(4, 0); a.cmpge(0, 11); a.bf_lbl(kn); a.add_imm(-4, 11); a.bra_lbl(kn); a.nop()
    a.deflabel(kd); a.mov_imm(4, 0); a.cmpge(0, 11); a.bt_lbl(kn); a.add_imm(4, 11)
    a.deflabel(kn)
    a.mov_imm(7, 0); a.and_rr(0, 11); st(m, 11, SELP)
    m.imm32(SLACT, 1); a.mov_imm(0, 0); a.movl_st(0, 1)                                 # lo slider deve muoversi di nuovo prima di riprendere il controllo
    m.imm32(objs[0], 5)
    for k in range(1, 8):
        skp = m.newlabel('sk'); a.mov_imm(k, 0); a.cmpeq(0, 11); a.bf_lbl(skp); m.imm32(objs[k], 5); a.deflabel(skp)
    m.imm32(pg.addr['page'], 4); m.imm32(SET_FOCUS, 2); a.jsr(2); a.nop()
    a.movl_pool(hret1, 2); a.jmp(2); a.nop()                                            # frecce: consumate
    a.deflabel(kx); a.bra_lbl(kend); a.nop()                                            # altri tasti: si prosegue verso il framework
    m.pool_jump()
    a.deflabel(kend)
pg.on_event(EV_KEY, ev_key)


# ================= ISR (alias P1) =================

def isr_code(m):
    a = m.a
    # ---- mf_icinv ----
    a.deflabel('mf_icinv')
    a.movl_pool('__cstart', 4); m.imm32(0xFFFFFFF0, 1); a.and_rr(1, 4)
    m.imm32(CACHE_SPAN // 16 + 1, 5); m.imm32(0xF0000008, 6); m.imm32(0x1FFFFC00, 7); m.imm32(0xFF0, 3)
    icl = m.newlabel('icl'); a.deflabel(icl)
    a.mov_rm_rn(4, 0); a.and_rr(3, 0); a.or_rr(6, 0)
    a.mov_rm_rn(4, 1); a.and_rr(7, 1); a.movl_st(1, 0)
    a.add_imm(16, 4); a.dt(5); a.bf_lbl(icl)
    a.rts(); a.nop()
    m.pool_jump()
    # ---- patch: mf_txchk (r0 = 1 se TX e literal d'uscita sono gli originali), mf_txon / mf_txoff (interrupt bloccati) ----
    a.deflabel('mf_txchk')
    m.imm32(EXITLIT, 1); a.movl_ld(1, 3); m.imm32(ISR_EXIT, 4); a.cmpeq(4, 3); bad = m.newlabel('bad'); a.bf_lbl(bad)
    m.imm32(TXPATCH, 1); a.mov_imm(8, 2); a.mov_imm(1, 0)
    ck = m.newlabel('ck'); a.deflabel(ck)
    a.movw_ld(1, 3); a.extu_w(3, 3); m.imm32(0x6026, 4); a.cmpeq(4, 3); a.bf_lbl(bad); a.add_imm(2, 1)
    a.movw_ld(1, 3); a.extu_w(3, 3); m.imm32(0xC218, 4); a.cmpeq(4, 3); a.bf_lbl(bad); a.add_imm(2, 1)
    a.dt(2); a.bf_lbl(ck); a.rts(); a.nop()
    a.deflabel(bad); a.rts(); a.mov_imm(0, 0)
    m.pool_jump()
    def words(ws, lit, exitval):
        a.stc_sr(7); a.mov_rm_rn(7, 0); a.or_imm(0xF0); a.ldc_sr(0)                   # IMASK = 15
        m.imm32(TXPATCH, 1)
        for w in ws:
            if w == 'LO': a.mov_rm_rn(lit, 0)
            elif w == 'HI': a.mov_rm_rn(lit, 0); a.shlr16(0)
            else: m.imm32(w, 0)
            a.movw_st(0, 1); a.add_imm(2, 1)
        exitval(); m.imm32(EXITLIT, 1); a.movl_st(0, 1)
        a.ldc_sr(7); a.rts(); a.nop()
        m.pool_jump()
    a.deflabel('mf_txon')
    a.movl_pool('mf_tx', 6); m.imm32(0xDFFFFFFF, 1); a.and_rr(1, 6)
    words([0xD002, 0x400B, 0x0009, 0xA00B, 0x0009, 'LO', 'HI'] + [0x0009] * 9, 6,
          lambda: (a.movl_pool('mf_trig', 0), m.imm32(0xDFFFFFFF, 1), a.and_rr(1, 0)))
    a.deflabel('mf_txoff')
    words(TXORIG, 6, lambda: m.imm32(ISR_EXIT, 0))
    a.deflabel('__cstart')
    # ---- mf_tx (ISR TX, al posto dell'invio di 8 long): r1 = 0x881C05F0, r2 = 4 frame, gbr = FIFO; r2 += 32 ----
    a.deflabel('mf_tx')
    for r in (3, 4, 5, 6, 7): a.movl_st_dec(r, 15)
    a.movl_ld(1, 3)                                                                     # F = frame OS
    a.mov_rm_rn(3, 0); a.shlr2(0); a.and_imm(7); a.shll2(0); a.shll2(0); a.shll(0); a.mov_rm_rn(0, 5)   # r5 = s*32
    a.shlr2(3); a.shlr2(3); a.shlr(3)                                                   # r3 = b
    a.mov_rm_rn(3, 0); a.and_imm(3); a.shll8(0); m.a.movl_pool(_p1(m, INP), 4); a.movl_ld(4, 4); a.add_rr(0, 4); a.add_rr(5, 4)   # r4 = &IN[b%4][s] (r1 dell'OS intatto)
    for _ in range(8): a.movl_ld(2, 0); a.add_imm(4, 2); a.movl_st(0, 4); a.add_imm(4, 4)
    a.add_imm(-LAT, 3); a.mov_rm_rn(3, 0); a.and_imm(3); a.mov_rm_rn(0, 6)               # r3 = b-LAT, r6 = (b-LAT)%4
    a.shll2(0); m.a.movl_pool(_p1(m, OUTID[0]), 7); a.add_rr(0, 7); a.movl_ld(7, 7)      # OUTID[(b-2)%4]
    a.shll8(6); a.add_rr(5, 6)
    m.a.movl_pool(_p1(m, INP), 4); a.cmpeq(3, 7); dry = m.newlabel('dry'); a.bf_lbl(dry); m.a.movl_pool(_p1(m, OUTP), 4); a.deflabel(dry)
    a.movl_ld(4, 4)
    a.add_rr(6, 4)
    for _ in range(8): a.movl_ld(4, 0); a.add_imm(4, 4); a.movl_st_gbr(0x60)
    # diagnosi: blocco b-2 non pronto mentre b-3 lo era -> MISS++ (solo al primo slot del blocco)
    mx = m.newlabel('mx'); a.tst_rr(5, 5); a.bf_lbl(mx)
    m.a.movl_pool(_p1(m, OUTID[0]), 7)
    a.mov_rm_rn(3, 0); a.and_imm(3); a.shll2(0); a.add_rr(7, 0); a.movl_ld(0, 6); a.cmpeq(3, 6); a.bt_lbl(mx)
    a.mov_rm_rn(3, 4); a.add_imm(-1, 4); a.mov_rm_rn(4, 0); a.and_imm(3); a.shll2(0); a.add_rr(7, 0); a.movl_ld(0, 6)
    a.cmpeq(4, 6); a.bf_lbl(mx)
    m.a.movl_pool(_p1(m, MISS), 6); a.movl_ld(6, 0); a.add_imm(1, 0); a.movl_st(0, 6)
    a.deflabel(mx)
    for r in (7, 6, 5, 4, 3): a.movl_ld_inc(15, r)
    a.rts(); a.nop()
    m.pool_jump()
    # ---- mf_trig (uscita di ogni ISR / ritorno del render): lancia mf_proc se c'e' un blocco nuovo ----
    a.deflabel('mf_trig')
    ld(m, BUSY2, 0); a.tst_rr(0, 0); tx = m.newlabel('tx'); a.bf_lbl(tx)
    ld(m, ACT, 0); ld(m, G, 1); a.or_rr(1, 0); a.tst_rr(0, 0); a.bt_lbl(tx)              # niente effetto: niente lavoro
    m.imm32(FRAMES, 1); a.movl_ld(1, 3); a.shlr2(3); a.shlr2(3); a.shlr(3); a.add_imm(-1, 3)   # j = F/32 - 1
    ld(m, LASTJ, 0); a.cmpeq(3, 0); a.bt_lbl(tx)
    st(m, 3, LASTJ); sti(m, 1, BUSY2)
    m.imm32(ISR_EXIT, 1); a.lds_pr(1)
    a.movl_pool('mf_proc', 3); m.imm32(0xDFFFFFFF, 1); a.and_rr(1, 3)
    a.stc_sr(0); m.imm32(0x20000000, 1); a.tst_rr(1, 0); rb0 = m.newlabel('rb0'); a.bt_lbl(rb0)
    a.ldc_spc(3); a.rte(); a.nop()                                                      # contesto ISR: come l'OS col render
    a.deflabel(rb0); a.jmp(3); a.nop()                                                   # ritorno del render: salto
    a.deflabel(tx); m.imm32(ISR_EXIT, 1); a.jmp(1); a.nop()
    m.pool_jump()
    # ---- mf_proc: elabora il blocco LASTJ (IN -> OUT), interrupt abilitati; torna con rts a PR = uscita ISR ----
    a.deflabel('mf_proc')
    a.stsl_pr()
    for r in range(8, 15): a.movl_st_dec(r, 15)
    m.imm32(TCNT1, 1); a.movl_ld(1, 3); st(m, 3, TENT); m.imm32(TICKS, 1); a.movl_ld(1, 3); st(m, 3, TTK)
    ld(m, KILL, 0); a.tst_rr(0, 0); nkl = m.newlabel('nkl'); a.bt_lbl(nkl); sti(m, 0, G)
    a.movl_pool('P1:mf_pdone', 2); a.jmp(2); a.nop()
    a.deflabel(nkl)
    # ---- voce : controllo (eventi pad, MIDI OUT, parametri) ; se muta niente render (dry passa da solo) ----
    a.bsr_lbl('sy_ctl'); a.nop()
    a.movl_pool(_p1(m, SY[0]), 8); a.movl_ld_disp(8, OFF['GATE'], 0); a.tst_rr(0, 0); busy = m.newlabel('busy'); a.bf_lbl(busy)
    a.movl_ld_disp(8, OFF['ENV'], 1); a.mov_imm(64, 2); a.cmpgt(2, 1); a.bt_lbl(busy)
    ld(m, ARM, 0); st(m, 0, G); sti(m, 0, ACT)
    a.movl_pool('P1:mf_pdone', 2); a.jmp(2); a.nop()
    m.pool_jump()
    a.deflabel(busy)
    # ---- render di 32 campioni in ARRP, poi somma al dry con -6 dB ----
    a.movl_pool(_p1(m, SY[0]), 4); ld(m, ARRP, 5); a.mov_imm(BLK, 6)
    a.bsr_lbl('sy_render'); a.nop()
    ld(m, LASTJ, 0); a.and_imm(3); a.shll8(0); ld(m, INP, 3); a.add_rr(0, 3)               # r3 = IN[j%4]
    ld(m, LASTJ, 0); a.and_imm(3); a.shll8(0); ld(m, OUTP, 11); a.add_rr(0, 11)            # r11 = OUT[j%4]
    ld(m, ARRP, 12)                                                                        # r12 = campioni della voce (s16)
    a.mov_imm(SH, 5); a.mov_imm(-SH, 7); m.imm32((1 << SH) - 1, 13); m.imm32(32767, 14); a.mov_imm(BLK, 4)
    sl = m.newlabel('sl'); a.deflabel(sl)
    a.movw_ldinc(12, 2); a.shar(2)                                                         # r2 = voce >> 1 (-6 dB)
    for lo in (0, 4):
        a.movl_ld_disp(3, lo, 0); a.mov_rm_rn(0, 1); a.and_rr(13, 1)                       # r1 = bit bassi originali
        a.shad(7, 0); a.add_rr(2, 0); clip(m, 0, 14, 6)                                    # dry + voce, limitato a s16
        a.shad(5, 0); a.or_rr(1, 0); a.movl_st_disp(0, lo, 11)
    a.add_imm(8, 3); a.add_imm(8, 11); a.dt(4); m.bf_far(sl)
    # ACT = nota tenuta ; G = nota tenuta | coda di release > -60 dB | ARM (mf_trig lancia mf_proc finche' G o ACT)
    a.movl_pool(_p1(m, SY[0]), 8); a.movl_ld_disp(8, OFF['GATE'], 3); a.movl_ld_disp(8, OFF['ENV'], 4); ld(m, ARM, 6)
    a.mov_imm(0, 5); l1 = m.newlabel('l1'); a.tst_rr(3, 3); a.bt_lbl(l1); a.mov_imm(1, 5); a.deflabel(l1)
    a.mov_rm_rn(5, 7); l2 = m.newlabel('l2'); a.tst_rr(6, 6); a.bt_lbl(l2); a.mov_imm(1, 7); a.deflabel(l2)
    a.mov_imm(64, 0); l3 = m.newlabel('l3'); a.cmpgt(0, 4); a.bf_lbl(l3); a.mov_imm(1, 7); a.deflabel(l3)
    st(m, 7, G); st(m, 5, ACT)
    a.deflabel('mf_mixd')
    ld(m, LASTJ, 0); a.mov_rm_rn(0, 3); a.and_imm(3); a.shll2(0); m.a.movl_pool(_p1(m, OUTID[0]), 1); a.add_rr(0, 1); a.movl_st(3, 1)   # OUTID
    # carico: durata in DSUM; ogni NWIN blocchi LOADP = DSUM*100 / trascorso; > LOADMAX -> KILL
    m.imm32(TCOR1, 1); a.movl_ld(1, 8); a.add_imm(1, 8)
    m.imm32(TCNT1, 1); a.movl_ld(1, 9); m.imm32(TICKS, 1); a.movl_ld(1, 10)
    ld(m, TTK, 0); a.mov_rm_rn(10, 2); a.sub(0, 2); a.mul_l(8, 2); a.sts_macl(2)           # (tick ora - tick inizio) * periodo
    ld(m, TENT, 0); a.sub(9, 0); a.add_rr(2, 0)                                          # + (TCNT inizio - TCNT ora)
    ld(m, DSUM, 2); a.add_rr(0, 2); st(m, 2, DSUM)
    ld(m, NCALL, 0); a.tst_rr(0, 0); w0 = m.newlabel('w0'); a.bf_lbl(w0)
    st(m, 10, TWT); ld(m, TENT, 2); st(m, 2, TWC)
    sti(m, 0, DSUM); a.deflabel(w0)
    a.add_imm(1, 0); st(m, 0, NCALL); m.imm32(NWIN, 1); a.cmpge(1, 0); dn_ = m.newlabel('dn'); m.bf_far(dn_)
    ld(m, TWT, 0); a.sub(0, 10); a.mul_l(8, 10); a.sts_macl(5)
    ld(m, TWC, 0); a.sub(9, 0); a.add_rr(0, 5)
    ld(m, DSUM, 4); a.mov_imm(100, 0); a.mul_l(0, 4); a.sts_macl(4)
    a.bsr_lbl('mf_udiv'); a.nop(); st(m, 0, LOADP)
    a.mov_rm_rn(0, 3); sti(m, 0, NCALL); a.mov_imm(LOADMAX, 1); a.cmpgt(1, 3); m.bf_far(dn_); sti(m, 1, KILL)   # (sti usa r0)
    a.deflabel(dn_)
    a.deflabel('mf_pdone')
    sti(m, 0, BUSY2)
    for r in range(14, 7, -1): a.movl_ld_inc(15, r)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()
    # ---- divisione senza segno (copia nel codice in cache): r0 = r4 / r5, r1 = resto ----
    a.deflabel('mf_udiv'); a.mov_imm(0, 0); a.mov_imm(0, 1); a.tst_rr(5, 5); dz = m.newlabel('dz'); a.bt_lbl(dz); a.mov_imm(32, 2)
    dl = m.newlabel('dl'); a.deflabel(dl); a.shll(4); a.rotcl(1); a.cmphs(5, 1); ds = m.newlabel('ds'); a.bf_lbl(ds); a.sub(5, 1); a.sett(); a.deflabel(ds); a.rotcl(0); a.dt(2); a.bf_lbl(dl)
    a.deflabel(dz); a.rts(); a.nop()
    m.pool_jump()
    # ---- sy_apply : pila -> voce (r8 = &SY). Cima della pila -> INC/INVD ; vuota -> NOTE OFF ----
    a.deflabel('sy_apply')
    ld(m, PCNT, 3); a.movl_pool(_p1(m, PSTK[0]), 10)
    a.tst_rr(3, 3); ha = m.newlabel('ha'); a.bf_lbl(ha)
    a.mov_imm(0, 0); a.movl_st_disp(0, OFF['GATE'], 8); a.rts(); a.nop()
    a.deflabel(ha)
    a.mov_rm_rn(10, 6); a.add_rr(3, 6); a.add_imm(-1, 6); a.movb_ld(6, 0); a.mov_imm(0x7F, 1); a.and_rr(1, 0)    # r0 = nota
    f1 = m.newlabel('f1'); f1x = m.newlabel('f1x'); a.deflabel(f1); a.mov_imm(NOTE0, 1); a.cmpge(1, 0); a.bt_lbl(f1x); a.add_imm(12, 0); a.bra_lbl(f1); a.nop(); a.deflabel(f1x)
    f2 = m.newlabel('f2'); f2x = m.newlabel('f2x'); a.deflabel(f2); a.mov_imm(NOTE0 + NNOTES - 1, 1); a.cmpgt(1, 0); a.bf_lbl(f2x); a.add_imm(-12, 0); a.bra_lbl(f2); a.nop(); a.deflabel(f2x)
    a.add_imm(-NOTE0, 0); a.shll2(0); a.shll(0)                                                            # indice * 8
    a.movl_pool('P1:sy_tabs', 1); m.imm32(NOTE_OFF, 2); a.add_rr(2, 1); a.add_rr(0, 1)
    a.movl_ld(1, 2); a.movl_st_disp(2, OFF['INC'], 8); a.movl_ld_disp(1, 4, 2); a.movl_st_disp(2, OFF['INVD'], 8)
    a.movl_ld_disp(8, OFF['GATE'], 3); a.mov_imm(1, 0); a.movl_st_disp(0, OFF['GATE'], 8)
    dn = m.newlabel('dn'); a.tst_rr(3, 3); m.bf_far(dn)                                                    # gia' tenuta: legato
    # duncehat: attack from the level that still sounds (attack x envelope); below 1/128 = silence: start clean
    a.movl_ld_disp(8, OFF['ATK'], 0); a.shlr8(0); m.imm32(65535, 1); a.cmpgt(1, 0); ak = m.newlabel('ak'); a.bf_lbl(ak); a.mov_rm_rn(1, 0); a.deflabel(ak)
    a.movl_ld_disp(8, OFF['ENV'], 2); a.mul_l(2, 0); a.sts_macl(0); a.shlr16(0)
    m.imm32(512, 1); a.cmpge(1, 0); rg = m.newlabel('rg'); a.bt_lbl(rg)
    ld(m, VELT, 2); stf(m, 2, 'VELG'); a.mov_imm(0, 0); a.movl_st_disp(0, OFF['PH'], 8)
    a.deflabel(rg); a.shll8(0); a.movl_st_disp(0, OFF['ATK'], 8)
    m.imm32(65536, 0); a.movl_st_disp(0, OFF['ENV'], 8); a.movl_st_disp(0, OFF['FENV'], 8)
    a.deflabel(dn); a.rts(); a.nop()
    m.pool_jump()
    # ---- sy_purge : r5 = 0x80 (toglie le note dei PAD) oppure 0 (toglie le note MIDI) dalla pila ; poi riapplica (r8 = &SY) ----
    a.deflabel('sy_purge')
    a.movl_pool(_p1(m, PSTK[0]), 10); ld(m, PCNT, 11)
    a.mov_rm_rn(10, 6); a.mov_rm_rn(10, 7); a.mov_rm_rn(11, 2); a.mov_imm(0, 3)
    pu0 = m.newlabel('pu0'); pul = m.newlabel('pul'); pus = m.newlabel('pus')
    a.tst_rr(2, 2); a.bt_lbl(pu0)
    a.deflabel(pul)
    a.movb_ldinc(6, 4); a.extu_b(4, 4); a.mov_rm_rn(4, 0); a.and_imm(0x80); a.cmpeq(5, 0); a.bt_lbl(pus)
    a.movb_st(4, 7); a.add_imm(1, 7); a.add_imm(1, 3)
    a.deflabel(pus); a.dt(2); a.bf_lbl(pul)
    a.deflabel(pu0); st(m, 3, PCNT); a.bra_lbl('sy_apply'); a.nop()
    m.pool_jump()
    # ---- sy_note : r4 = on (0/1), r5 = byte (bit 7 = pad, 0..6 = nota), r2 = velocita' (solo NOTE ON). Pila di 16, ultima nota prioritaria ----
    a.deflabel('sy_note')
    nov = m.newlabel('nov'); cvv = m.newlabel('cvv'); a.tst_rr(4, 4); a.bt_lbl(nov)                        # NOTE ON : VELG = VEL_TAB[vel]
    a.mov_rm_rn(2, 0); a.mov_imm(127, 1); a.cmpgt(1, 0); a.bf_lbl(cvv); a.mov_rm_rn(1, 0); a.deflabel(cvv)
    a.shll(0); a.movl_pool('P1:sy_tabs', 1); m.imm32(VEL_OFF, 3); a.add_rr(3, 1); a.add_rr(0, 1); a.movw_ld(1, 3); a.extu_w(3, 3)
    st(m, 3, VELT)                                                                         # duncehat: VELG glides to it (sy_ctl)
    a.deflabel(nov)
    a.movl_pool(_p1(m, PSTK[0]), 10); ld(m, PCNT, 11)
    a.mov_rm_rn(10, 6); a.mov_rm_rn(10, 7); a.mov_rm_rn(11, 2); a.mov_imm(0, 3)
    rd = m.newlabel('rd'); a.tst_rr(2, 2); a.bt_lbl(rd)
    rl = m.newlabel('rl'); sk = m.newlabel('sk'); a.deflabel(rl)
    a.movb_ldinc(6, 0); a.extu_b(0, 0); a.cmpeq(5, 0); a.bt_lbl(sk)
    a.movb_st(0, 7); a.add_imm(1, 7); a.add_imm(1, 3)
    a.deflabel(sk); a.dt(2); a.bf_lbl(rl)
    a.deflabel(rd)
    na = m.newlabel('na'); a.tst_rr(4, 4); a.bt_lbl(na)
    a.mov_imm(16, 0); a.cmpge(0, 3); a.bt_lbl(na)
    a.movb_st(5, 7); a.add_imm(1, 3)
    a.deflabel(na); st(m, 3, PCNT)
    a.bra_lbl('sy_apply'); a.nop()
    m.pool_jump()
    # ---- sy_mbyte : r4 = byte MIDI OUT, r12 = CHSV (1 = ALL, 2..17 = canale 1..16). Running status, SysEx e messaggi comuni ignorati ;
    #      tempo reale ignorato TRANNE Stop (FC) e Reset (FF) ; Stop, Reset e CC 123/120 (All Notes/Sound Off) spengono le note MIDI ----
    a.deflabel('sy_mbyte'); a.stsl_pr()
    mo = m.newlabel('mo'); stt = m.newlabel('stt'); fst = m.newlabel('fst'); pas = m.newlabel('pas'); so = m.newlabel('so'); sy2 = m.newlabel('sy2')
    notrt = m.newlabel('notrt'); rtoff = m.newlabel('rtoff'); tok = m.newlabel('tok'); ccp = m.newlabel('ccp'); ccoff = m.newlabel('ccoff')
    m.imm32(0xF8, 1); a.cmphs(1, 4); a.bf_lbl(notrt)
    m.imm32(0xFC, 1); a.cmpeq(1, 4); a.bt_lbl(rtoff)
    m.imm32(0xFF, 1); a.cmpeq(1, 4); m.bf_far(mo)
    a.deflabel(rtoff); a.mov_imm(0, 5); a.bsr_lbl('sy_purge'); a.nop(); a.bra_lbl(mo); a.nop()
    a.deflabel(notrt)
    m.imm32(0x80, 1); a.cmphs(1, 4); m.bt_far(stt)
    ld(m, MST, 5); a.tst_rr(5, 5); m.bt_far(mo)
    a.mov_rm_rn(5, 0); a.and_imm(0xF0); a.mov_rm_rn(0, 7)                                  # r7 = tipo del messaggio
    m.imm32(0xB0, 1); a.cmpeq(1, 7); a.bt_lbl(tok)
    m.imm32(0x90, 1); a.cmpeq(1, 7); a.bt_lbl(tok)
    m.imm32(0x80, 1); a.cmpeq(1, 7); m.bf_far(mo)
    a.deflabel(tok)
    ld(m, MD1, 6); m.imm32(0x80, 1); a.cmpeq(1, 6); m.bt_far(fst)
    sti(m, 0x80, MD1)
    a.mov_imm(1, 0); a.cmpeq(0, 12); a.bt_lbl(pas)
    a.mov_rm_rn(5, 0); a.and_imm(0x0F); a.add_imm(2, 0); a.cmpeq(0, 12); m.bf_far(mo)
    a.deflabel(pas)
    a.mov_rm_rn(5, 0); a.and_imm(0xF0); m.imm32(0xB0, 1); a.cmpeq(1, 0); a.bt_lbl(ccp)      # controller ?
    a.mov_rm_rn(4, 2)                                                                      # r2 = velocita' (secondo byte dati)
    a.mov_imm(0, 7); a.mov_rm_rn(5, 0); a.and_imm(0xF0); m.imm32(0x90, 1); a.cmpeq(1, 0); a.bf_lbl(so)
    a.tst_rr(4, 4); a.bt_lbl(so); a.mov_imm(1, 7)
    a.deflabel(so)
    a.mov_rm_rn(7, 4); a.mov_rm_rn(6, 5); a.bsr_lbl('sy_note'); a.nop(); a.bra_lbl(mo); a.nop()
    a.deflabel(ccp)
    m.imm32(123, 1); a.cmpeq(1, 6); a.bt_lbl(ccoff)
    m.imm32(120, 1); a.cmpeq(1, 6); m.bf_far(mo)
    a.deflabel(ccoff); a.mov_imm(0, 5); a.bsr_lbl('sy_purge'); a.nop(); a.bra_lbl(mo); a.nop()
    a.deflabel(fst); st(m, 4, MD1); a.bra_lbl(mo); a.nop()
    a.deflabel(stt)
    m.imm32(0xF0, 1); a.cmphs(1, 4); m.bf_far(sy2)
    sxe = m.newlabel('sxe'); sxn = m.newlabel('sxn'); sx0 = m.newlabel('sx0')               # duncehat: F0 = park the status, F7 = take it back
    a.cmpeq(1, 4); a.bf_lbl(sxe)
    ld(m, MST, 5); a.tst_rr(5, 5); a.bt_lbl(sx0); ld(m, MD1, 6); st(m, 5, SVST); st(m, 6, SVMD); a.deflabel(sx0)
    sti(m, 0, MST); sti(m, 0x80, MD1); a.bra_lbl(mo); a.nop()
    a.deflabel(sxe); m.imm32(0xF7, 1); a.cmpeq(1, 4); a.bf_lbl(sxn)
    ld(m, SVST, 5); a.tst_rr(5, 5); a.bt_lbl(sxn); ld(m, SVMD, 6); st(m, 5, MST); st(m, 6, MD1); sti(m, 0, SVST); a.bra_lbl(mo); a.nop()
    a.deflabel(sxn); sti(m, 0, MST); sti(m, 0x80, MD1); a.bra_lbl(mo); a.nop()
    a.deflabel(sy2); st(m, 4, MST); sti(m, 0x80, MD1); sti(m, 0, SVST)
    a.deflabel(mo); a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()
    # ---- sy_midi : legge i byte nuovi della coda MIDI OUT dell'OS (max 64 per blocco), mai oltre la scrittura dell'OS ----
    a.deflabel('sy_midi'); a.stsl_pr()
    for r in (9, 12, 13, 14): a.movl_st_dec(r, 15)
    mx = m.newlabel('mx'); md_ = m.newlabel('md'); mg = m.newlabel('mg'); mfix = m.newlabel('mfix'); mgo = m.newlabel('mgo')
    ld(m, CHSV, 12); a.tst_rr(12, 12); m.bt_far(mx)                                        # CH = OFF
    m.imm32(TXWR, 1); a.movl_ld(1, 9)                                                      # r9 = scrittura dell'OS
    m.imm32(TXQ, 1); a.cmphs(1, 9); m.bf_far(mx); m.imm32(TXQ_END, 1); a.cmphi(1, 9); m.bt_far(mx)
    ld(m, MRD, 13); a.tst_rr(13, 13); a.bf_lbl(mg); st(m, 9, MRD); a.bra_lbl(mx); a.nop()  # primo giro: parti da qui
    a.deflabel(mg)
    m.imm32(TXQ, 1); a.cmphs(1, 13); m.bf_far(mfix); m.imm32(TXQ_END, 1); a.cmphi(1, 13); m.bt_far(mfix); a.bra_lbl(mgo); a.nop()
    a.deflabel(mfix); a.mov_rm_rn(9, 13); sti(m, 0, MST); sti(m, 0, SVST); sti(m, 0x80, MD1); a.bra_lbl(md_); a.nop()      # indice fuori coda: da qui, parser azzerato (niente running status vecchio)
    a.deflabel(mgo)
    a.mov_rm_rn(9, 0); a.sub(13, 0); a.cmppz(0); dok = m.newlabel('dok'); a.bt_lbl(dok); m.imm32(128, 1); a.add_rr(1, 0); a.deflabel(dok)   # r0 = byte non letti
    # duncehat: everything between the OS's read and write pointer is still intact (the OS and MIDI Screen never write over it):
    # unread <= queued (+ 8: the read pointer moves on while we look) = a full queue, not lost bytes
    nov2 = m.newlabel('nov2'); m.imm32(TXRD, 1); a.movl_ld(1, 2); a.mov_rm_rn(9, 3); a.sub(2, 3); a.mov_imm(127, 1); a.and_rr(1, 3)
    a.add_imm(8, 3); a.cmpge(0, 3); a.bt_lbl(nov2)
    m.imm32(112, 1); a.cmpge(1, 0); a.bf_lbl(nov2)                                   # >= 112 su 128: coda quasi giro = byte persi
    a.mov_rm_rn(9, 13); sti(m, 0, MST); sti(m, 0, SVST); sti(m, 0x80, MD1); a.mov_imm(0, 5); a.bsr_lbl('sy_purge'); a.nop(); a.bra_lbl(md_); a.nop()   # riallinea, azzera il parser, spegne le note MIDI
    a.deflabel(nov2); a.mov_imm(64, 14)
    ml = m.newlabel('ml'); mw = m.newlabel('mw'); mw2 = m.newlabel('mw2'); a.deflabel(ml)
    a.cmpeq(9, 13); m.bt_far(md_)
    a.movb_ld(13, 4); a.extu_b(4, 4)
    m.imm32(TXQ_END, 1); a.cmpeq(1, 13); a.bf_lbl(mw); m.imm32(TXQ, 13); a.bra_lbl(mw2); a.nop()
    a.deflabel(mw); a.add_imm(1, 13); a.deflabel(mw2)
    a.bsr_lbl('sy_mbyte'); a.nop()
    a.dt(14); m.bf_far(ml)
    a.deflabel(md_); st(m, 13, MRD)
    a.deflabel(mx)
    for r in (14, 13, 12, 9): a.movl_ld_inc(15, r)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()
    # ---- sy_ctl : init, parametri, eventi pad, MIDI OUT (r8 = &SY) ----
    a.deflabel('sy_ctl'); a.stsl_pr()
    a.movl_pool(_p1(m, SY[0]), 8)
    ld(m, SYINIT, 0); a.tst_rr(0, 0); ni = m.newlabel('ni'); a.bf_lbl(ni)
    a.mov_imm(1, 0); a.movl_st_disp(0, OFF['SUB'], 8)
    m.imm32(ATK_ONE, 0); a.movl_st_disp(0, OFF['ATK'], 8)
    m.imm32(INIT['FCUR'], 0); a.movl_st_disp(0, OFF['FCUR'], 8)
    m.imm32(INIT['VELG'], 0); stf(m, 0, 'VELG'); st(m, 0, VELT)
    m.imm32(INIT['VOLG'], 0); stf(m, 0, 'VOLG')
    sti(m, 1, SYINIT)
    a.deflabel(ni)
    def clamp99(var):                                                                      # r0 = var limitato a 0..99
        ld(m, var, 0); m.imm32(99, 2); a.cmpgt(2, 0); c1 = m.newlabel('c1'); a.bf_lbl(c1); a.mov_rm_rn(2, 0); a.deflabel(c1)
        a.cmppz(0); c2 = m.newlabel('c2'); a.bt_lbl(c2); a.mov_imm(0, 0); a.deflabel(c2)
    for var, tab_off, fld, size in ((CUTV, CUT_OFF, 'CBASE', 2), (RELV, REL_OFF, 'RELK', 2), (ATKV, ATK_OFF, 'ASTEP', 4)):
        clamp99(var)
        a.shll(0) if size == 2 else a.shll2(0)
        a.movl_pool('P1:sy_tabs', 1); m.imm32(tab_off, 3); a.add_rr(3, 1); a.add_rr(1, 0)
        if size == 2: a.movw_ld(0, 2); a.extu_w(2, 2)
        else: a.movl_ld(0, 2)
        stf(m, 2, fld)
    clamp99(RESV); m.imm32(RES_MUL, 1); a.mul_l(1, 0); a.sts_macl(0); stf(m, 0, 'RESK')   # k = RESV * 161 (Q12)
    ld(m, WAVV, 0); a.mov_imm(2, 2); a.cmpgt(2, 0); c5 = m.newlabel('c5'); a.bf_lbl(c5); a.mov_rm_rn(2, 0); a.deflabel(c5); stf(m, 0, 'WAVE')   # forma d'onda 0..2
    el = m.newlabel('el'); ed = m.newlabel('ed'); pn = m.newlabel('pn'); pr0 = m.newlabel('pr0'); pl = m.newlabel('pl'); skp = m.newlabel('skp')
    a.deflabel(el)
    ld(m, EWR, 2); ld(m, ERD, 3); a.cmpeq(2, 3); m.bt_far(ed)
    a.movl_pool(_p1(m, EVR[0]), 1); a.mov_rm_rn(3, 0); a.shll2(0); a.add_rr(0, 1); a.movl_ld(1, 5)         # r5 = voce (u32)
    a.add_imm(1, 3); a.mov_rm_rn(3, 0); a.and_imm(15); st(m, 0, ERD)
    n1 = m.newlabel('n1')
    m.imm32(0x8000, 1); a.cmpeq(1, 5); a.bf_lbl(n1)
    m.imm32(0x80, 5); a.bsr_lbl('sy_purge'); a.nop(); a.bra_lbl(el); a.nop()                 # PADSOFF: via le note dei pad
    a.deflabel(n1)
    n3 = m.newlabel('n3'); m.imm32(EV_MIDIOFF, 1); a.cmpeq(1, 5); a.bf_lbl(n3)
    a.mov_imm(0, 5); a.bsr_lbl('sy_purge'); a.nop(); a.bra_lbl(el); a.nop()                  # duncehat: the sequencer stopped
    a.deflabel(n3)
    m.imm32(0x8001, 1); a.cmpeq(1, 5); a.bf_lbl(pn)
    sti(m, 0, PCNT); a.bsr_lbl('sy_apply'); a.nop(); a.bra_lbl(el); a.nop()                  # PANICO (DO IT): via TUTTE le note
    a.deflabel(pn)
    a.mov_rm_rn(5, 4); a.shlr8(4); a.mov_imm(1, 0); a.and_rr(0, 4)                          # r4 = on (bit 8)
    a.mov_rm_rn(5, 2); a.shlr16(2)                                                         # r2 = velocita' (bit 16..)
    a.mov_rm_rn(5, 0); a.and_imm(0x7F); a.or_imm(0x80); a.mov_rm_rn(0, 5)                   # r5 = nota | 0x80 (pad)
    a.bsr_lbl('sy_note'); a.nop(); a.bra_lbl(el); a.nop()
    a.deflabel(ed)
    ld(m, CHSV, 0); ld(m, LCH, 2); a.cmpeq(2, 0); lch = m.newlabel('lch'); m.bt_far(lch)      # duncehat: other channel -> let go of the MIDI notes
    st(m, 0, LCH); a.mov_rm_rn(0, 7); sti(m, 0, MST); sti(m, 0, SVST); sti(m, 0x80, MD1)
    lcn = m.newlabel('lcn'); a.tst_rr(7, 7); a.bf_lbl(lcn)
    sti(m, 0, PCNT); a.bsr_lbl('sy_apply'); a.nop(); a.bra_lbl(lch); a.nop()                 # OFF: every note
    a.deflabel(lcn); a.mov_imm(0, 5); a.bsr_lbl('sy_purge'); a.nop()
    a.deflabel(lch)
    a.bsr_lbl('sy_midi'); a.nop()
    def glide(fld, sh):                                                                    # duncehat: field += (r2 - field) >> sh per block
        a.mov_rm_rn(8, 6); a.add_imm(64, 6); a.movl_ld_disp(6, OFF[fld] - 64, 3); a.mov_rm_rn(2, 0); a.sub(3, 0)
        for _ in range(sh): a.shar(0)
        a.add_rr(0, 3); a.tst_rr(0, 0); gl = m.newlabel('gl'); a.bf_lbl(gl); a.mov_rm_rn(2, 3); a.deflabel(gl)
        a.movl_st_disp(3, OFF[fld] - 64, 6)
    clamp99(VOLV); a.shll(0); a.movl_pool('P1:sy_tabs', 1); m.imm32(VOL_OFF, 3); a.add_rr(3, 1); a.add_rr(1, 0); a.movw_ld(0, 2); a.extu_w(2, 2)
    glide('VOLG', 4)
    ld(m, VELT, 2); glide('VELG', 3)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()
    # ---- voce : render (synth_core2.Gen) : r4 = stato, r5 = uscita s16, r6 = n ----
    a.deflabel('sy_render')
    Gen(a, 'sy_').emit_render()
    m.pool_jump()
    # ---- tabelle : CUT/REL/VOL u16 x100, ATK u32 x100, VEL u16 x128, note (INC, INVD) u32 x72 ----
    while (len(a.words) * 2 + a.base) & 3: a._emit(0x0009)
    a.deflabel('sy_tabs')
    blob = (struct.pack('<100H', *CUT_TAB) + struct.pack('<100H', *REL_TAB) + struct.pack('<100H', *VOL_TAB)
            + struct.pack('<100I', *ATK_TAB) + struct.pack('<128H', *VEL_TAB))
    assert len(blob) == NOTE_OFF, len(blob)
    for n in range(NNOTES):
        inc = inc_for(NOTE0 + n); blob += struct.pack('<II', inc, invd_for(inc))
    for i in range(0, len(blob), 2): a._emit(struct.unpack('<H', blob[i:i+2])[0])
    a.deflabel('sy_noaud')                                                               # duncehat: 8 bytes per name
    for nm in NO_AUDIO:
        for w in struct.unpack('<4H', nm.ljust(8, b' ')): a._emit(w)
    a.deflabel('sy_pmax')
    pm = bytes(PMAX)
    for i in range(0, len(pm), 2): a._emit(struct.unpack('<H', pm[i:i+2])[0])
    a.deflabel('mf_end')




# ================= duncehat: build + emulator test =================
def _test(out, firmware):
    """The add-on next to the real HUB, OCTNOTES, MASTER FX and MIDI Screen, at two different memory bases (the second one is
    not the emulator's default, like on a real MPC). Voice output compared with the author's integer model (tick)."""
    import tempfile
    from validate import Harness
    from shasm import SHAsm
    from mpcmod import RESERVE as RSV, OS_PUSH_PAGE
    here = os.path.dirname(os.path.abspath(__file__)); root = os.path.join(here, '..', '..')
    M = lambda v: v - (1 << 32) if v & 0x80000000 else v
    OSPAGE = 0x88123456

    class Rig:
        def __init__(self, limit=None, others=()):
            self.h = h = Harness(firmware, limit=limit); self.e = e = h.emu; h.fill_scratch()
            for ad in (OS_PUSH_PAGE, SET_FOCUS):
                s = SHAsm(ad); s.rts(); s.nop(); b = s.assemble()
                for i in range(0, len(b), 2): e.wr(ad + i, struct.unpack('<H', b[i:i + 2])[0], 2)
            for k, w in enumerate(TXORIG): h.ram_w16(TXPATCH + 2 * k, w)
            h.ram_w32(EXITLIT, ISR_EXIT); h.ram_w32(SLIDER, 512)
            self.tc = 0x7FFFFF
            def tcnt(_): self.tc -= 10; return self.tc & 0xFFFFFF
            e.mmio_r[TCNT1] = tcnt; e.mmio_r[TCOR1] = lambda _: 0xFFFFFF
            h.ram_w32(TXWR, TXQ); h.ram_w32(TXRD, TXQ); h.ram_w32(EVQ + 0x68, OSPAGE)
            h.load_hub()
            for w in others: h.load_wav(w); h.fire(4)
            h.load_wav(out); h.fire(10)
            self.F = 0x7C0 * 32; h.ram_w32(FRAMES, self.F); self.samples = []
            # find ourselves like the app does: B, HUB name table, scratch address
            self.B = h.ram_r32(MGR + 4)
            self.k = self.find(b'monosynd'); assert self.k is not None, "not in the HUB table"
            self.S = h.ram_r32(self.B + 0x100 + 0x384 + 4 * self.k)
            assert self.rd(APPSIG) == APP_SIG, hex(self.rd(APPSIG))
        def find(self, name):
            for k in range(16):
                o = self.B + 0x100
                if self.h.ram_r32(o + 0x44 + 4 * k) and bytes(self.e.rd(o + 0x1C4 + 8 * k + i, 1) for i in range(8)) == name.ljust(8): return k
        def page_of(self, name): return self.h.ram_r32(self.B + 0x100 + 0xC4 + 4 * self.find(name))
        def at(self, slot): return self.S + (slot - LOAD_SCRATCH)
        def rd(self, slot): return self.h.ram_r32(self.at(slot))
        def wr(self, slot, v): self.h.ram_w32(self.at(slot), v)
        def front(self, page, fires=6): self.h.ram_w32(EVQ + 0x68, page); self.h.fire(fires)
        def open(self): self.front(self.page_of(b'monosynd'), 4)
        def st(self): return self.rd(APPST)
        def hooked(self): return self.h.ram_r32(EXITLIT) != ISR_EXIT and self.e.rd(TXPATCH, 2) == 0xD002
        def blocks(self, n):
            """n audio blocks of 32 frames of silence through the hook; the voice (what the synth added) goes to .samples"""
            h, e = self.h, self.e; e.logrange = (0xA40000E0, 0xA40000E4)
            for _ in range(8 * n):
                p = OUT_BASE + (self.F * 8) % OUT_SIZE
                for k in range(8): h.ram_w32(p + 4 * k, 0)
                e.r = [0x33330000 + i for i in range(16)]; e.r[15] = 0x88400000 - 256; e.r[1] = FRAMES; e.r[2] = p
                e.wlog = []; e.gbr = 0xA4000080; e.maxsteps = 200000; e.pc = TXPATCH; e.pr = 0x12345678
                assert e.run(stop_pc=TXPATCH + 0x20), "TX interrupt did not return"
                self.samples += [M(v) >> SH for pc, a, v, sz in e.wlog if a == 0xA40000E0][::2]; e.wlog = []
                self.F += 4; h.ram_w32(FRAMES, self.F)
                x = h.ram_r32(EXITLIT)
                if x != ISR_EXIT:
                    e.r = [0x44440000 + i for i in range(16)]; e.r[15] = 0x88400000 - 256; e.srv = 0; e.maxsteps = 3000000
                    e.pc = x; e.pr = 0x12345678; assert e.run(stop_pc=ISR_EXIT), "exit hook did not return"
        def os_midi(self, bs, sent=True):
            """bytes into the MIDI OUT queue (OS or MIDI Screen); sent=False: still waiting for the slow MIDI line"""
            w = self.h.ram_r32(TXWR)
            for b in bs: self.h.ram_w8(w, b); w = TXQ if w == TXQ_END else w + 1
            self.h.ram_w32(TXWR, w)
            if sent: self.h.ram_w32(TXRD, w)
        def loud(self, n=12): self.samples = []; self.blocks(n); return max(map(abs, self.samples[-64:]))

    def expected(note, vel, n, **par):
        s = dict(INIT); p = dict(CUT=50, REL=40, VOL=80, ATK=5, RES=20, WAVE=0); p.update(par)
        s.update(CBASE=CUT_TAB[p['CUT']], RELK=REL_TAB[p['REL']], VOLG=VOL_TAB[p['VOL']], ASTEP=ATK_TAB[p['ATK']], RESK=res_k(p['RES']), WAVE=p['WAVE'],
                 VELG=VEL_TAB[vel], INC=inc_for(note), INVD=invd_for(inc_for(note)), GATE=1, ATK=0, PH=0, ENV=65536, FENV=65536)
        return [tick(s) >> 1 for _ in range(n)]
    def same(got, exp):
        """exp appears bit for bit in got (it starts at a block border)"""
        return any(got[i:i + len(exp)] == exp for i in range(0, len(got) - len(exp) + 1, 32))

    A = lambda n: os.path.join(root, 'docs', 'addons', n)
    build = os.path.join(root, 'duncehat', 'build')
    mine = [p for p in (os.path.join(build, n) for n in ('OCTNOTES.WAV', 'MIDISCR.WAV', 'LEVEL48.WAV')) if os.path.exists(p)]
    for title, limit in (("emulator base", None), ("other base (like a real MPC)", 0x88F00000 + RSV - 0x90000)):
        print("---", title)
        r = Rig(limit, others=mine + [A('MASTERFX.WAV')]); h = r.h
        assert (r.B == 0x88F00000) == (limit is None), hex(r.B)
        r.front(OSPAGE); assert not r.hooked() and r.st() & 0x13 == 0
        # 1. switched on by the app, page never opened
        r.wr(APPQ[3], CMD_ON); h.fire(6)
        assert r.hooked() and r.st() & 0x1F == 0x15, hex(r.st())
        assert r.rd(APPQ[3]) == 0
        r.blocks(6)
        print("  ok found through the HUB table (slot %d, B = %08x), switched on by the app without opening its page" % (r.k, r.B))
        # 2. notes and parameters from the app, page closed
        r.wr(APPQ[4], (100 << 16) | 0x100 | 36); h.fire(1); r.samples = []; r.blocks(30)
        assert same(r.samples, expected(36, 100, 800)), "app note: not the model's samples"
        r.wr(APPQ[5], 36); h.fire(1); r.blocks(400); assert r.loud() == 0, "note off from the app"
        for s, v in ((WAVS, 1), (CUTS, 90), (RESS, 70), (ATKS, 0), (VOLS, 60), (RELS, 10)): r.wr(s, v)
        r.wr(APPQ[6], (127 << 16) | 0x100 | 48); r.wr(APPQ[7], (127 << 16) | 0x100 | 55); h.fire(1)
        r.blocks(30); assert r.loud() > 0
        r.wr(APPQ[0], 55); r.wr(APPQ[1], CMD_PANIC); h.fire(1); r.blocks(100); assert r.loud() == 0, "panic"
        # the filter glides to a new cutoff, so compare from its settled state: just check it is louder / brighter than closed
        r.wr(APPQ[2], (100 << 16) | 0x100 | 48); h.fire(1); r.blocks(60); hi = r.loud(); r.wr(CUTS, 0); h.fire(1); r.blocks(200); lo = r.loud()
        assert hi > 4 * max(lo, 1), (hi, lo)
        r.wr(APPQ[3], 48); h.fire(1); r.wr(CUTS, 50); r.blocks(100)
        print("  ok notes, panic and parameters from the app with the page closed (note bit-identical to the model, cutoff 90 -> 0: %d -> %d)" % (hi, lo))
        # 3. MIDI track; channel change lets go
        r.os_midi([0x90, 40, 100]); r.blocks(20); assert r.loud() > 0
        r.wr(CHS, 5); h.fire(6); r.blocks(120); assert r.loud() == 0, "held MIDI note must stop when the channel changes"
        r.os_midi([0x90, 40, 100]); r.blocks(20); assert r.loud() == 0
        r.wr(CHS, 2); h.fire(6); r.blocks(4)
        # 4. MIDI Screen fills the queue while a note is held
        r.os_midi([0x90, 40, 100]); r.blocks(20); assert r.loud() > 0
        r.os_midi([0xF0, 0x7D] + [5] * 121 + [0xF7], sent=False); r.blocks(20); assert r.loud() > 0, "a full queue must not cut the note"
        h.ram_w32(TXRD, h.ram_r32(TXWR))
        r.os_midi([0x80, 40, 0]); r.blocks(120); assert r.loud() == 0
        r.os_midi([0x90, 40, 100]); r.blocks(20); r.os_midi([0xF8] * 120, sent=True); r.blocks(120); assert r.loud() == 0, "bytes really lost: stop"
        print("  ok MIDI track notes; channel change lets go; 124 waiting SysEx bytes don't cut a note, really lost bytes still do")
        # 4b. hanging notes: a packet between the bytes of a note-off, at every position; sequencer stop; channel OFF
        pk = [0xF0, 0x7D, 0x14, 5, 0xF7]
        for cut in (0, 1, 2, 3):
            off = [0x80, 40, 0]
            r.os_midi([0x90, 40, 100]); r.blocks(20); assert r.loud() > 0
            r.os_midi(off[:cut] + pk + off[cut:]); r.blocks(120); assert r.loud() == 0, "packet after %d bytes of the note-off" % cut
            on = [0x90, 43, 100]
            r.os_midi(on[:cut] + pk + pk + on[cut:]); r.blocks(20); h.fire(1); assert r.loud() > 0 and r.st() >> 24 == 43, "packet after %d bytes of the note-on" % cut
            r.os_midi([0x80, 43, 0]); r.blocks(120); assert r.loud() == 0
        h.ram_w32(SEQ_STATE, 1); h.fire(3); r.os_midi([0x90, 40, 100]); r.blocks(20); h.fire(2)
        assert r.loud() > 0 and r.st() >> 16 == 0x2801, hex(r.st())
        h.ram_w32(SEQ_STATE, 0); h.fire(3); r.blocks(120); assert r.loud() == 0, "sequencer stop"
        r.wr(APPQ[4], (100 << 16) | 0x100 | 40); h.fire(1); r.blocks(20); h.fire(1); assert r.st() >> 16 == 0xA801, hex(r.st())
        r.wr(CHS, 0); h.fire(6); r.blocks(150); assert r.loud() == 0, "channel OFF must stop an app / pad note too"
        r.wr(CHS, 2); h.fire(8); r.blocks(6)
        # 4c. clicks: notes played fast while the last one still rings
        for s, v in ((WAVS, 0), (CUTS, 50), (RESS, 20), (ATKS, 5), (VOLS, 80), (RELS, 60)): r.wr(s, v)
        h.fire(1); r.blocks(300); r.samples = []; q = 5
        def key(w):
            nonlocal q
            r.wr(APPQ[q], w); q = (q + 1) % 8; h.fire(1)
        key((100 << 16) | 0x100 | 36); r.blocks(60)
        step = lambda x: max(abs(a - b) for a, b in zip(x, x[1:]))
        base = step(r.samples[-1500:]); r.samples = []; prev = 36
        for i, nt in enumerate((43, 36, 48, 41, 36, 46, 38, 50)):
            key(prev); r.blocks(4 + i); key(((40 + 12 * i) << 16) | 0x100 | nt); r.blocks(14 + i); prev = nt
        fast = step(r.samples); key(prev); r.blocks(200)
        assert fast < 2.2 * base, "clicks: step %d, a held note has %d" % (fast, base)
        print("  ok no hanging notes (packet inside a message, sequencer stop, channel OFF); fast notes: biggest step %d, held note %d" % (fast, base))
        # 5. other pages in front
        for nm in (b'octnotes', b'midiscr1', b'level48'):
            if r.find(nm) is None: continue
            r.front(r.page_of(nm)); assert r.hooked(), "%s must not take the audio" % nm
        r.front(r.page_of(b'mstfx2'), 8)
        assert h.ram_r32(EXITLIT) == ISR_EXIT or r.st() & 1 == 0, "Master FX in front: hand over"
        assert r.st() & 1 == 0
        r.front(OSPAGE, 12); r.blocks(4)
        h.fire(12); assert r.st() & 1 and r.hooked(), "back after Master FX"
        r.os_midi([0x90, 45, 100]); r.blocks(20); assert r.loud() > 0; r.os_midi([0x80, 45, 0]); r.blocks(100)
        print("  ok Octave Notes / MIDI Screen / 48 Levels pages leave it playing; Master FX gets the audio, afterwards it comes back")
        # 6. its own page, then away again
        r.open(); assert r.st() & 0x9 == 0x9; r.front(OSPAGE); assert r.st() & 0x9 == 0x1
        r.wr(CHS, 0); h.fire(8); r.blocks(200); h.fire(8); assert not r.hooked() and [r.e.rd(TXPATCH + 2 * k, 2) for k in range(16)] == TXORIG
        print("  ok page open / close; CH OFF: the OS's own audio code is back byte for byte")
    print("VALIDATED: Mono Synth (duncehat build)")

if __name__ == '__main__':
    out_ = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'duncehat', 'build', 'MONOSYN.WAV')
    pg.build_wav(out_)
    run_test(); run_fuzz(400)
    FW_ = os.environ.get('OPEN500_FIRMWARE')
    if FW_: _test(out_, FW_)
    else: print("OPEN500_FIRMWARE not set: built, add-on not tested")
