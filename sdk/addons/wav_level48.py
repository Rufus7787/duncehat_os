#!/usr/bin/env python3
"""48 LEVELS (duncehatOS add-on) -> duncehat/build/LEVEL48.WAV

12 LEVELS, but over all four pad banks: A01..D12 = 48 levels of the assigned pad.
    Velo: velocity = 127 * (k+1) / 48,  k = bank * 12 + pad = 0..47  (A01 = 2 ... D12 = 127; stock: 12 steps per bank)
    Tune: semitone s = k - (assigned pad % 12) + T, so bank A = stock and B / C / D continue 1 / 2 / 3 octaves up.
          The note gets s like the duncehatOS app writes it: |s| <= 12 -> tune byte +0x0B = s*10, octave +0x0C = 0;
          beyond -> octave = whole 12s, tune byte = the rest. Playing it back needs OCTNOTES (wav_octnotes.py) ON.
          Live, the octave is heard through OCTNOTES' pitch hook too (its G, set around the live voice trigger).
    Note On play mode (Open500 issue #17): stock 12 LEVELS stops EVERY held level of the pad when you let go of one;
          here each level stops only the voices it started, so held chords / legato lines work (Velo and Tune).
With 12 LEVELS off nothing changes at all.

MODE -> OTHER -> "48 Levels":
    row 0  "48 LEVELS     ON"   (OFF / ON field: the wheel, or DO IT, switches the hooks)
    row 1  status: "ON  Velo+Tune 48" / "ON  no OCTNOTES" (Tune-48 live octave and playback need it) /
                   "OFF  DO IT = ON" / "OS MISMATCH" / "NO LOADER AREA"
The page is only for status: the hooks work whatever page is open. Default ON as soon as the add-on is loaded.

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
  * Parked at B + 0x5F800 (v1/v2: B+0x5FE00; MBOX ends at B+0x5F100, OCTNOTES sits at B+0x5FC00): survives the HUB
    uninstalling this add-on when its WAV leaves the sample list. Before touching anything the add-on checks the
    translator's first 18 OS words, the literals and the recorder words; any surprise = "OS MISMATCH", nothing written.
  * v2 adds (Tune-48):
    - V: the live press path's voice-trigger literal 0x884B7C88 (loaded only at 0x884B7B5E) -> wrapper: OCTNOTES' G =
      clamp(L, -3, 3) * 1200 during the call (PR parked in RAM, stack untouched), then 0. GADDR = 0 (no OCTNOTES v1
      blob + patch B found) -> plain tail-jump.
    - R: recorder 0x884B9E42..0x884B9E4B ('mov #0,r0' + 4 x 'mov.b r0,@(12..15,r13)', the new event in r13) ->
      'mov.l @(0x884B9E48),r2 / jmp @r2 / nop / .long P+R'. R writes +0x0C = L when T48 left a pending octave for this
      note (D: L, LN, F; F consumed), else 0, and +0x0D..+0x0F = 0 like the OS. Clobbers r0/r2 like the OS code.
    - Not wrapped yet: the note repeat voice triggers (0x884B75B0, 0x884B7928): with note repeat the recorded notes get
      their octave, the live sound does not.
  * v3 adds (#17): the release paths' stop literal 0x884B7C68 (loaded at 0x884B7932 / 0x884B79E6) -> SR. V notes the
    voices a 12 LEVELS press starts: voice setup gives every new voice a serial (obj+0x1FA0 counter -> voice +8,
    0x884C3434..0x884C3444), so the range before/after the trigger call = this level's voices -> TC/TN[pad48]. T48
    marks the release (REL = pad48); SR then stops only voices with that pad, tag, state 1 AND serial in the range,
    with the OS loop's own stores (status +20, voice +20 / +89 / +46) inside the OS busy counter (0x884C44E0/EE).
    No REL or nothing captured -> the OS stop 0x884C3140 (stock). Park moved to B+0x5F800 (1 KB): the v1/v2 hooks
    at B+0x5FE00 are recognised and taken off first.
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
PARK_OFF, PARK_SIZE = 0x5F800, 0x400  # v3: 1 KB at B+0x5F800 (MBOX ends at B+0x5F100, OCTNOTES at B+0x5FC00)
OLD_PARK = 0x5FE00                    # v1/v2 lived at B+0x5FE00: their hooks are recognised and taken off
OLD_OFFS = {'T': 0x8, 'V': 0xBE, 'R': 0x114}   # v2 blob offsets (v1 only had T at +8)
MAGIC, VERSION = 0x3134384C, 3        # 'L481' v3 = Velo + Tune + per-level Note On release (#17)
VOICE_OBJ = 0x8848CD78                # voice object (arg r4 of the trigger and of the stop)
VARRAY, VSERIAL = 0x1290, 0x1FA0      # obj + 0x1290 = 32 voice records x 92 B (+1 pad, +2 tag, +3 state, +8 serial);
                                      # obj + 0x1FA0 = serial counter (voice setup 0x884C3434..0x884C3444)
VSTAT = 0x881C0694                    # 32 status records x 140 B (+20 gate word, +24 active word)
VLOCK, VUNLOCK = 0x884C44E0, 0x884C44EE   # busy counter obj+0x1FB4 ++ / --
VSTOP = 0x884C3140                    # OS: stop all held voices of (pad, tag)
LIT_SR = 0x884B7C68                   # its literal in the pad release paths (loaded at 0x884B7932 and 0x884B79E6)
TRIG = 0x884C2E1A                     # voice trigger
LIT_V = 0x884B7C88                    # live press path's voice-trigger literal (loaded only at 0x884B7B5E)
R_SITE = 0x884B9E42                   # recorder: 'mov #0,r0 / mov.b r0,@(12..15,r13)' (5 words, 0x884B9E48 aligned)
ORIG_R = [0xE000, 0x80DC, 0x80DD, 0x80DE, 0x80DF]
OCT_PARK, OCT_MAGIC, OCT_VER, OCT_G, OCT_S = 0x5FC00, 0x3154434F, 1, 0x80, 0x5A   # OCTNOTES v1 blob (wav_octnotes.py)
OCT_SITE = 0x884C34CC                 # OCTNOTES patch B: D201 422B 0009 0009 .long Poct+S
NLEV = 48
VTAB = [127 * (k + 1) // NLEV for k in range(NLEV)]

class Blob:
    """2-pass SH-3 assembler for the position-independent blob (same as OCTNOTES)."""
    def __init__(self): self.items = []
    def w(self, word): self.items.append(('w', word))
    def label(self, n): self.items.append(('label', n))
    def bt(self, n): self.items.append(('br', 0x8900, n))
    def bf(self, n): self.items.append(('br', 0x8B00, n))
    def bra(self, n): self.items.append(('bra', 0xA000, n))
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
                t = labels.get(it[-1] if k in ('br', 'bra', 'mova') else it[1], 0)
                fin = labels.get('_final')
                if k in ('w', 'short'): word = it[1]
                elif k == 'br':
                    d = (t - (pc + 4)) // 2; assert -128 <= d < 128 or not fin; word = it[1] | (d & 0xFF)
                elif k == 'bra':
                    d = (t - (pc + 4)) // 2; assert -2048 <= d < 2048; word = 0xA000 | (d & 0xFFF)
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
    b.bt('tail')                                    # off: let the OS do (nothing)
    b.w(0x5014)                                     # mov.l @(16,r1),r0  type
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('common')                                  # Velo
    b.w(0x8801)                                     # cmp/eq #1,r0       Tune?
    b.bf('tail')                                    # something else: stock
    b.label('common')
    b.w(0x6250)                                     # mov.b @r5,r2       k = pad48
    b.w(0x622C)                                     # extu.b r2,r2
    b.w(0xE300 | (NLEV - 1))                        # mov   #47,r3
    b.w(0x3236)                                     # cmp/hi r3,r2       T = k > 47
    b.bf('k_ok')
    b.w(0x6233)                                     # mov   r3,r2
    b.label('k_ok')
    b.w(0x841C)                                     # mov.b @(12,r1),r0  assigned pad
    b.w(0x6303)                                     # mov   r0,r3
    b.w(0x633C)                                     # extu.b r3,r3
    b.w(0x2530)                                     # mov.b r3,@r5       *pad = assigned pad
    b.movl('POFF', 0)                               # mov.w POFF,r0      0xAF0
    b.w(0x044E)                                     # mov.l @(r0,r4),r4  r4 = current program (seq not needed after)
    b.movl('NOFF', 0)                               # mov.w NOFF,r0      0x1ED8
    b.w(0x303C)                                     # add   r3,r0
    b.w(0x004C)                                     # mov.b @(r0,r4),r0  note of the assigned pad
    b.w(0x2700)                                     # mov.b r0,@r7       *note
    b.mova('D')                                     # mova  D,r0
    b.w(0x6403)                                     # mov   r0,r4        r4 = &D (L, LN, F)
    b.w(0xE000)                                     # mov   #0,r0
    b.w(0x8040)                                     # mov.b r0,@(0,r4)   L = 0
    b.w(0x8042)                                     # mov.b r0,@(2,r4)   F = 0
    b.w(0x6060)                                     # mov.b @r6,r0       velocity
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('rel')                                     # release: the OS returns here too (after REL below)
    b.w(0x6023)                                     # mov   r2,r0
    b.w(0x7001)                                     # add   #1,r0
    b.w(0x8045)                                     # mov.b r0,@(5,r4)   PV = pad48+1 (V captures its voices)
    b.w(0x5014)                                     # mov.l @(16,r1),r0  type again
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('velo')
    # ---- Tune: s = k48 - pad%12 + T (bank A = stock), split like the app: |s| <= 12 -> octave 0 ----
    b.w(0x6033)                                     # mov   r3,r0        assigned pad
    b.w(0xE30C)                                     # mov   #12,r3
    b.label('m12')
    b.w(0x3032)                                     # cmp/hs r3,r0       T = r0 >= 12
    b.bf('m12d')
    b.bra('m12')
    b.w(0x3038)                                     # sub   r3,r0        (delay slot)
    b.label('m12d')
    b.w(0x3208)                                     # sub   r0,r2        r2 = k48 - pad%12
    b.w(0xE014)                                     # mov   #20,r0
    b.w(0x001C)                                     # mov.b @(r0,r1),r0  T (signed; mov.b @(disp) only reaches 15)
    b.w(0x320C)                                     # add   r0,r2        r2 = s
    b.w(0xE100)                                     # mov   #0,r1        octave
    b.w(0x3237)                                     # cmp/gt r3,r2       T = s > 12
    b.bf('neg')
    b.label('pl')
    b.w(0x3233)                                     # cmp/ge r3,r2       T = s >= 12
    b.bf('split')
    b.w(0x72F4)                                     # add   #-12,r2
    b.bra('pl')
    b.w(0x7101)                                     # add   #1,r1        (delay slot)
    b.label('neg')
    b.w(0xE3F4)                                     # mov   #-12,r3
    b.w(0x3327)                                     # cmp/gt r2,r3       T = -12 > s
    b.bf('split')
    b.label('nl')
    b.w(0x3323)                                     # cmp/ge r2,r3       T = -12 >= s
    b.bf('split')
    b.w(0x720C)                                     # add   #12,r2
    b.bra('nl')
    b.w(0x71FF)                                     # add   #-1,r1       (delay slot)
    b.label('split')
    b.w(0x6023)                                     # mov   r2,r0
    b.w(0x4008)                                     # shll2 r0
    b.w(0x302C)                                     # add   r2,r0
    b.w(0x4000)                                     # shll  r0           r0 = rest * 10
    b.w(0x53F1)                                     # mov.l @(4,r15),r3  &value
    b.w(0x2300)                                     # mov.b r0,@r3
    b.w(0x63F2)                                     # mov.l @r15,r3      &type
    b.w(0xE000)                                     # mov   #0,r0
    b.w(0x2300)                                     # mov.b r0,@r3       type = 0 (tune), like the OS
    b.w(0x6013)                                     # mov   r1,r0
    b.w(0x8040)                                     # mov.b r0,@(0,r4)   L = octave
    b.w(0x6070)                                     # mov.b @r7,r0
    b.w(0x8041)                                     # mov.b r0,@(1,r4)   LN = note
    b.w(0xE001)                                     # mov   #1,r0
    b.w(0x8042)                                     # mov.b r0,@(2,r4)   F = 1 (pending for the recorder)
    b.w(0x000B); b.w(0x0009)                        # rts / nop
    b.label('velo')
    b.w(0x60F2)                                     # mov.l @r15,r0      &type
    b.w(0xE300)                                     # mov   #0,r3
    b.w(0x2030)                                     # mov.b r3,@r0
    b.w(0x50F1)                                     # mov.l @(4,r15),r0  &value
    b.w(0x2030)                                     # mov.b r3,@r0
    b.mova('VT')                                    # mova  VT,r0
    b.w(0x032C)                                     # mov.b @(r0,r2),r3  VT[k]
    b.w(0x2630)                                     # mov.b r3,@r6       *vel
    b.label('done')
    b.w(0x000B); b.w(0x0009)                        # rts / nop
    b.label('rel')
    b.w(0x6023)                                     # mov   r2,r0
    b.w(0x7001)                                     # add   #1,r0
    b.w(0x000B)                                     # rts
    b.w(0x8044)                                     # mov.b r0,@(4,r4)   REL = pad48+1 (SR stops only its voices)
    b.label('tail')
    b.movl('ORIG', 1)                               # mov.l ORIG,r1
    b.w(0x412B); b.w(0x0009)                        # jmp @r1 / nop
    # ---- V: live press voice trigger (literal 0x884B7C88, jsr at 0x884B7B60). OCTNOTES' G = L*1200 during the call;
    #      the voices this press starts (serials C0 .. C1-1 from the voice object's counter +0x1FA0) -> TC/TN[pad48]
    b.label('V')
    b.mova('D')
    b.w(0x6303)                                     # mov   r0,r3        r3 = &D
    b.w(0x8435)                                     # mov.b @(5,r3),r0   PV
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('v_nc')
    b.movl('C1FA0', 0)
    b.w(0x014E)                                     # mov.l @(r0,r4),r1  C0 = voice serial counter (r4 = voice obj)
    b.mova('C0V')
    b.w(0x2012)                                     # mov.l r1,@r0
    b.label('v_nc')
    b.movl('GADDR', 2)                              # mov.l GADDR,r2     OCTNOTES' G (0 = not there)
    b.w(0x2228)                                     # tst   r2,r2
    b.bt('v_ng')
    b.mova('D')
    b.w(0x6100)                                     # mov.b @r0,r1       L
    b.w(0xE303)                                     # mov   #3,r3
    b.w(0x3137)                                     # cmp/gt r3,r1
    b.bf('v1')
    b.w(0x6133)                                     # mov   r3,r1
    b.label('v1')
    b.w(0xE3FD)                                     # mov   #-3,r3
    b.w(0x3317)                                     # cmp/gt r1,r3
    b.bf('v2')
    b.w(0x6133)                                     # mov   r3,r1
    b.label('v2')                                   # r3 = r1 * 1200
    b.w(0x6313); b.w(0x6013)
    b.w(0x4000); b.w(0x330C)
    b.w(0x4008); b.w(0x330C)
    b.w(0x4008); b.w(0x4000); b.w(0x330C)
    b.w(0x4308); b.w(0x4308)
    b.w(0x2232)                                     # mov.l r3,@r2       G = octave cents
    b.label('v_ng')
    b.mova('SAVEPR')
    b.w(0x012A)                                     # sts   pr,r1
    b.w(0x2012)                                     # mov.l r1,@r0
    b.movl('TRIGA', 1)
    b.w(0x410B); b.w(0x0009)                        # jsr @r1 / nop     r4-r7 + stack as the OS gave them
    b.w(0x6703)                                     # mov   r0,r7        keep the return value
    b.movl('GADDR', 2)
    b.w(0x2228)                                     # tst   r2,r2
    b.bt('v_g0')
    b.w(0xE100)                                     # mov   #0,r1
    b.w(0x2212)                                     # mov.l r1,@r2       G = 0
    b.label('v_g0')
    b.mova('D')
    b.w(0x6603)                                     # mov   r0,r6        r6 = &D
    b.w(0x8465)                                     # mov.b @(5,r6),r0   PV
    b.w(0x600C)                                     # extu.b r0,r0
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('v_ret')
    b.w(0x70FF)                                     # add   #-1,r0
    b.w(0x6503)                                     # mov   r0,r5        p = pad48
    b.w(0xE000)                                     # mov   #0,r0
    b.w(0x8065)                                     # mov.b r0,@(5,r6)   PV consumed
    b.movl('VOBJ', 2)
    b.movl('C1FA0', 0)
    b.w(0x022E)                                     # mov.l @(r0,r2),r2  C1
    b.mova('C0V')
    b.w(0x6102)                                     # mov.l @r0,r1       C0
    b.w(0x3218)                                     # sub   r1,r2        n = voices started
    b.mova('TC')
    b.w(0x6453)                                     # mov   r5,r4
    b.w(0x4408)                                     # shll2 r4
    b.w(0x304C)                                     # add   r4,r0
    b.w(0x2012)                                     # mov.l r1,@r0       TC[p] = C0
    b.mova('TN')
    b.w(0x305C)                                     # add   r5,r0
    b.w(0x2020)                                     # mov.b r2,@r0       TN[p] = n
    b.label('v_ret')
    b.mova('SAVEPR')
    b.w(0x6102)                                     # mov.l @r0,r1
    b.w(0x412A)                                     # lds   r1,pr
    b.w(0x000B)                                     # rts
    b.w(0x6073)                                     # mov   r7,r0        (delay slot)
    # ---- SR: Note On release stop (literal 0x884B7C68: 0x884C3140(r4 voice obj, r5 tag, r6 pad)). With a REL from
    #      T48 and voices captured for that pad48: stop ONLY those (same checks + stores as the OS loop), else the OS
    b.label('SR')
    b.mova('D')
    b.w(0x6303)                                     # mov   r0,r3
    b.w(0x8434)                                     # mov.b @(4,r3),r0   REL
    b.w(0x600C)                                     # extu.b r0,r0
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('sr_os')
    b.w(0x70FF)                                     # add   #-1,r0
    b.w(0x6103)                                     # mov   r0,r1        p
    b.w(0xE000)                                     # mov   #0,r0
    b.w(0x8034)                                     # mov.b r0,@(4,r3)   REL consumed
    b.mova('TN')
    b.w(0x301C)                                     # add   r1,r0
    b.w(0x6200)                                     # mov.b @r0,r2       n
    b.w(0x622C)                                     # extu.b r2,r2
    b.w(0x2228)                                     # tst   r2,r2
    b.bt('sr_os')                                   # nothing captured: let the OS decide
    b.w(0xE300)                                     # mov   #0,r3
    b.w(0x2030)                                     # mov.b r3,@r0       TN[p] = 0
    b.mova('TC')
    b.w(0x6313)                                     # mov   r1,r3
    b.w(0x4308)                                     # shll2 r3
    b.w(0x303C)                                     # add   r3,r0
    b.w(0x6302)                                     # mov.l @r0,r3       C0
    b.w(0x4F22)                                     # sts.l pr,@-r15
    for r in range(8, 15): b.w(0x2F06 | (r << 4))   # mov.l r8..r14,@-r15
    b.w(0x6E43)                                     # mov   r4,r14       voice obj
    b.w(0x6D53)                                     # mov   r5,r13       tag
    b.w(0x6C63)                                     # mov   r6,r12       pad
    b.w(0x6B33)                                     # mov   r3,r11       C0
    b.w(0x6A23)                                     # mov   r2,r10       n
    b.movl('LOCK', 1)
    b.w(0x410B); b.w(0x64E3)                        # jsr @r1 / mov r14,r4    busy++ like the OS
    b.w(0xE900)                                     # mov   #0,r9        v
    b.movl('V1290', 0)
    b.w(0x68E3)                                     # mov   r14,r8
    b.w(0x380C)                                     # add   r0,r8        r8 = voice record v
    b.movl('STAT', 7)                               # r7 = status record v
    b.label('sr_lp')
    b.w(0x857C)                                     # mov.w @(24,r7),r0  active?
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('sr_nx')
    b.w(0x8481); b.w(0x600C)                        # mov.b @(1,r8),r0 / extu.b   pad
    b.w(0x30C0)                                     # cmp/eq r12,r0
    b.bf('sr_nx')
    b.w(0x8482); b.w(0x600C)                        # mov.b @(2,r8),r0 / extu.b   tag
    b.w(0x30D0)                                     # cmp/eq r13,r0
    b.bf('sr_nx')
    b.w(0x8483)                                     # mov.b @(3,r8),r0   state
    b.w(0x8801)                                     # cmp/eq #1,r0
    b.bf('sr_nx')
    b.w(0x5082)                                     # mov.l @(8,r8),r0   serial
    b.w(0x30B8)                                     # sub   r11,r0
    b.w(0x30A2)                                     # cmp/hs r10,r0      T = serial - C0 >= n
    b.bt('sr_nx')
    b.w(0xE000)                                     # mov   #0,r0
    b.w(0x817A)                                     # mov.w r0,@(20,r7)
    b.w(0x1805)                                     # mov.l r0,@(20,r8)
    b.w(0x6103)                                     # mov   r0,r1
    b.w(0xE059)                                     # mov   #89,r0
    b.w(0x0814)                                     # mov.b r1,@(r0,r8)
    b.w(0xE02E)                                     # mov   #46,r0
    b.w(0x0815)                                     # mov.w r1,@(r0,r8)
    b.label('sr_nx')
    b.w(0x7901)                                     # add   #1,r9
    b.movl('W140', 2)
    b.w(0x372C)                                     # add   r2,r7
    b.w(0x785C)                                     # add   #92,r8
    b.w(0x6093)                                     # mov   r9,r0
    b.w(0x8820)                                     # cmp/eq #32,r0
    b.bf('sr_lp')
    b.movl('UNLOCK', 1)
    b.w(0x410B); b.w(0x64E3)                        # jsr @r1 / mov r14,r4    busy--
    for r in range(14, 7, -1): b.w(0x60F6 | (r << 8))   # mov.l @r15+,r14..r8
    b.w(0x4F26)                                     # lds.l @r15+,pr
    b.w(0x000B); b.w(0x0009)                        # rts / nop
    b.label('sr_os')
    b.movl('ORIGSR', 1)
    b.w(0x412B); b.w(0x0009)                        # jmp @r1 / nop
    # ---- R: recorder 0x884B9E42 (r13 = new event): +0x0C = L if pending for this note, +0x0D..+0x0F = 0 ----
    b.label('R')
    b.w(0x2F16)                                     # mov.l r1,@-r15
    b.mova('D')
    b.w(0x6203)                                     # mov   r0,r2        r2 = &D
    b.w(0xE100)                                     # mov   #0,r1        value for +0x0C
    b.w(0x8422)                                     # mov.b @(2,r2),r0   F
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('rw')
    b.w(0x84D6)                                     # mov.b @(6,r13),r0  event note
    b.w(0x600C)                                     # extu.b r0,r0
    b.w(0x6103)                                     # mov   r0,r1
    b.w(0x8421)                                     # mov.b @(1,r2),r0   LN
    b.w(0x600C)                                     # extu.b r0,r0
    b.w(0x3010)                                     # cmp/eq r1,r0
    b.bf('rz')
    b.w(0x8420)                                     # mov.b @(0,r2),r0   L
    b.w(0x6103)                                     # mov   r0,r1
    b.w(0xE000)                                     # mov   #0,r0
    b.w(0x8022)                                     # mov.b r0,@(2,r2)   F = 0 (used)
    b.bra('rw')
    b.w(0x0009)
    b.label('rz')
    b.w(0xE100)                                     # mov   #0,r1
    b.label('rw')
    b.w(0x6013)                                     # mov   r1,r0
    b.w(0x80DC)                                     # mov.b r0,@(12,r13)
    b.w(0xE000)                                     # mov   #0,r0
    b.w(0x80DD); b.w(0x80DE); b.w(0x80DF)           # +13..+15 = 0, as the OS
    b.w(0x61F6)                                     # mov.l @r15+,r1
    b.movl('RETR', 2)
    b.w(0x422B); b.w(0x0009)                        # jmp @r2 / nop     back to 0x884B9E4C
    b.align4()
    b.label('POFF'); b.long(SEQ_PROG)
    b.label('NOFF'); b.long(PAD2NOTE)
    b.label('C1FA0'); b.long(VSERIAL)
    b.label('V1290'); b.long(VARRAY)
    b.label('W140'); b.long(140)
    b.label('SADDR'); b.long(S_OBJ)
    b.label('ORIG'); b.long(TRANS)
    b.label('TRIGA'); b.long(TRIG)
    b.label('RETR'); b.long(R_SITE + 10)
    b.label('GADDR'); b.long(0)                     # set by the add-on: OCTNOTES' G, or 0
    b.label('SAVEPR'); b.long(0)
    b.label('VOBJ'); b.long(VOICE_OBJ)
    b.label('STAT'); b.long(VSTAT)
    b.label('LOCK'); b.long(VLOCK)
    b.label('UNLOCK'); b.long(VUNLOCK)
    b.label('ORIGSR'); b.long(VSTOP)
    b.label('C0V'); b.long(0)
    b.label('D'); b.long(0); b.long(0)              # +0 L (octave), +1 LN (note), +2 F (pending), +4 REL, +5 PV
    b.label('TC')
    for _ in range(NLEV): b.long(0)                 # first voice serial started by each level
    b.label('TN')
    for _ in range(NLEV // 2): b.short(0)           # how many voices it started
    b.label('VT')
    for i in range(0, NLEV, 2): b.short(VTAB[i] | (VTAB[i + 1] << 8))
    words = b.assemble()
    return words, b.labels

BLOB, BL = make_blob()
T_OFF, V_OFF, R_OFF, SR_OFF, GADDR_OFF, D_OFF = BL['T'], BL['V'], BL['R'], BL['SR'], BL['GADDR'], BL['D']
TC_OFF, TN_OFF = BL['TC'], BL['TN']
assert len(BLOB) * 2 <= PARK_SIZE, len(BLOB) * 2

# OS signature: the translator's first 18 words (prologue, S lookup, k = pad % 12, S+12 / program note lookup)
FW_FILE = os.environ.get('OPEN500_FIRMWARE')
SIGW = [0x2F86, 0x2F96, 0x2FA6, 0x2FB6, 0x2FC6, 0x2FD6, 0x2FE6, 0x4F22, 0x4F12, 0x4F02, 0x7FFC, 0xDAA6,
        0x6C73, 0x6B63, 0x6E53, 0x4A0B, 0x6D43, 0x5602]

SIGW2 = [0x2F86, 0x2F96, 0x2FA6, 0x2FB6, 0x2FC6, 0x2FD6, 0x2FE6, 0x4F22, 0x4F12, 0x7FFC, 0xD85C, 0x6A43,
         0xD25C, 0x6B53, 0x6C63, 0x420B, 0x6483, 0xE400, 0x2F82, 0xE313]       # 0x884C3140 (stop of pad, tag)
SIGW3 = [0xE020, 0x4018, 0x70A0, 0x068E, 0x6263, 0x7201, 0x0826, 0x6093, 0x1B62]  # 0x884C3434: serial counter

# ---------------------------------------------------------------- the add-on
pg = PageAddon("level48", open_press=None)
pg.other_menu("48 Levels")
pg.label("48 LEVELS", 0, 0)
STL = pg.dlabel(0, 1, 16)
WANT = pg.choice(" ", 12, 0, ["OFF", "ON"], default=1)
STATUS = pg.alloc_slot(0)          # 1 ON, 2 OFF, 3 OS MISMATCH, 4 NO LOADER AREA, 5 ON without OCTNOTES
SHOWN = pg.alloc_slot(-1)
CNT = pg.alloc_slot(0)
PARK = pg.alloc_slot(0)
CHECK_EVERY = 32
TEXTS = {1: "ON  Velo+Tune 48", 2: "OFF  DO IT = ON", 3: "OS MISMATCH", 4: "NO LOADER AREA", 5: "ON  no OCTNOTES"}

UNITS = [(x, TRANS, T_OFF, OLD_OFFS['T']) for x in LITS] + [(LIT_V, TRIG, V_OFF, OLD_OFFS['V']),
         (LIT_SR, VSTOP, SR_OFF, 0x7FFFFF00)]                       # literal, OS value, our offset, v2 offset
OUR_R3 = [0xD201, 0x422B, 0x0009]                                   # mov.l @(0x884B9E48),r2 / jmp @r2 / nop ; .long P+R

def subs(m):
    a = m.a
    a.movl_pool('lv_end', 2); a.jmp(2); a.nop()
    m.pool_jump()

    # ---- lv_eqw: r4 = address, r5 = halfword table, r6 = count -> r0 = 1 if all equal. r0-r6 ----
    a.deflabel('lv_eqw')
    l = m.newlabel('eq'); bad = m.newlabel('eqbad')
    a.deflabel(l)
    a.movw_ld(4, 0); a.extu_w(0, 0); a.movw_ld(5, 1); a.extu_w(1, 1); a.cmpeq(1, 0); a.bf_lbl(bad)
    a.add_imm(2, 4); a.add_imm(2, 5); a.dt(6); a.bf_lbl(l)
    a.rts(); a.mov_imm(1, 0)
    a.deflabel(bad); a.rts(); a.mov_imm(0, 0)

    # ---- lv_sync: hooks to the wanted state; STATUS = result. Uses r0-r7, saves r8-r11 ----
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
    # OS signature: the translator's first words
    m.imm32(TRANS, 4); a.movl_pool('lv_sig', 5); a.mov_imm(len(SIGW), 6)
    a.movl_pool('lv_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); m.bt_far(mism)
    for site, lbl, cnt in ((VSTOP, 'lv_sig2', len(SIGW2)), (0x884C3434, 'lv_sig3', len(SIGW3))):
        m.imm32(site, 4); a.movl_pool(lbl, 5); a.mov_imm(cnt, 6)
        a.movl_pool('lv_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); m.bt_far(mism)
    # literals: r9 = original, r10 = ours, r11 = ours from the v1/v2 park (B+0x5FE00)
    a.mov_imm(0, 9); a.mov_imm(0, 10); a.mov_imm(0, 11)
    a.movl_pool('lv_units', 5); a.mov_imm(len(UNITS), 6)
    l = m.newlabel('cl'); a.deflabel(l)
    a.movl_ld(5, 1); a.movl_ld(1, 3)                                    # r3 = literal now
    a.movl_ld_disp(5, 4, 4); a.cmpeq(4, 3); n1 = m.newlabel('n1'); a.bf_lbl(n1); a.add_imm(1, 9); a.deflabel(n1)
    a.movl_ld_disp(5, 8, 4); a.add_rr(8, 4); a.cmpeq(4, 3); n2 = m.newlabel('n2'); a.bf_lbl(n2); a.add_imm(1, 10); a.deflabel(n2)
    a.movl_ld_disp(5, 12, 4); a.add_rr(8, 4); m.imm32(OLD_PARK - PARK_OFF, 0); a.add_rr(0, 4)
    a.cmpeq(4, 3); n2b = m.newlabel('n2b'); a.bf_lbl(n2b); a.add_imm(1, 11); a.deflabel(n2b)
    a.add_imm(16, 5); a.dt(6); a.bf_lbl(l)
    # recorder site
    m.imm32(R_SITE, 4); a.movl_pool('lv_origr', 5); a.mov_imm(5, 6)
    a.movl_pool('lv_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); n3 = m.newlabel('n3'); a.bt_lbl(n3); a.add_imm(1, 9)
    a.deflabel(n3)
    m.imm32(R_SITE, 4); a.movl_pool('lv_ourr', 5); a.mov_imm(3, 6)
    a.movl_pool('lv_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); n4 = m.newlabel('n4'); a.bt_lbl(n4)
    m.imm32(R_SITE + 6, 1); a.movl_ld(1, 3); m.imm32(R_OFF, 4); a.add_rr(8, 4); a.cmpeq(4, 3); n5 = m.newlabel('n5')
    a.bf_lbl(n5); a.add_imm(1, 10); a.bra_lbl(n4); a.nop()
    a.deflabel(n5)
    m.imm32(OLD_PARK - PARK_OFF + OLD_OFFS['R'], 4); a.add_rr(8, 4); a.cmpeq(4, 3); a.bf_lbl(n4); a.add_imm(1, 11)
    a.deflabel(n4)
    a.mov_rm_rn(9, 0); a.add_rr(10, 0); a.add_rr(11, 0); a.cmp_imm(len(UNITS) + 1); m.bf_far(mism)   # unknown bytes
    # blob current?
    a.mov_imm(0, 7)
    a.movl_ld(8, 3); m.imm32(MAGIC, 4); a.cmpeq(4, 3); l5 = m.newlabel('l5'); a.bf_lbl(l5)
    a.movl_ld_disp(8, 4, 3); m.imm32(VERSION, 4); a.cmpeq(4, 3); a.bf_lbl(l5); a.mov_imm(1, 7)
    a.deflabel(l5)
    a.add_rr(11, 10)                                                    # old hooks count as ours: they get unhooked
    noold = m.newlabel('noold')
    a.tst_rr(11, 11); a.bt_lbl(noold)
    a.mov_imm(0, 7)                                                     # old hooks in: never "current"
    a.deflabel(noold)
    ld(m, WANT, 0); a.extu_b(0, 0)
    a.tst_rr(10, 10); allorig = m.newlabel('allorig'); m.bt_far(allorig)
    a.tst_rr(0, 0); unh = m.newlabel('unh'); m.bt_far(unh)
    a.tst_rr(7, 7); m.bt_far(unh)
    a.mov_rm_rn(10, 0); a.cmp_imm(len(UNITS) + 1); m.bf_far(unh)
    a.bra_lbl(on); a.nop()
    a.deflabel(unh)
    a.movl_pool('lv_unhook', 2); a.jsr(2); a.nop()
    a.bra_lbl(off); a.nop()
    m.pool_jump()
    a.deflabel(allorig)
    a.tst_rr(0, 0); m.bt_far(off)
    a.movl_pool('lv_hook', 2); a.jsr(2); a.nop()
    a.deflabel(on)
    # ON: GADDR = OCTNOTES' G if its blob v1 + patch B are in, else 0 (live octave not possible) -> status 1 / 5
    a.mov_rm_rn(8, 9); m.imm32(OCT_PARK - PARK_OFF, 1); a.add_rr(1, 9)  # r9 = Poct
    a.mov_imm(0, 10)
    nog = m.newlabel('nog')
    a.movl_ld(9, 3); m.imm32(OCT_MAGIC, 4); a.cmpeq(4, 3); m.bf_far(nog)
    a.movl_ld_disp(9, 4, 3); a.mov_imm(OCT_VER, 4); a.cmpeq(4, 3); m.bf_far(nog)
    m.imm32(OCT_SITE, 1); a.movw_ld(1, 3); a.extu_w(3, 3); m.imm32(0xD201, 4); a.cmpeq(4, 3); m.bf_far(nog)
    a.movl_ld_disp(1, 8, 3); m.imm32(OCT_S, 4); a.add_rr(9, 4); a.cmpeq(4, 3); m.bf_far(nog)
    m.imm32(OCT_G, 10); a.add_rr(9, 10)
    a.deflabel(nog)
    m.imm32(GADDR_OFF, 1); a.add_rr(8, 1); a.movl_st(10, 1)
    a.tst_rr(10, 10); a.mov_imm(1, 0); ok1 = m.newlabel('ok1'); a.bf_lbl(ok1); a.mov_imm(5, 0); a.deflabel(ok1)
    a.bra_lbl(done); a.nop()
    a.deflabel(off); a.mov_imm(2, 0); a.bra_lbl(done); a.nop()
    a.deflabel(mism); a.mov_imm(3, 0); a.bra_lbl(done); a.nop()
    a.deflabel(noload); a.mov_imm(4, 0)
    a.deflabel(done)
    st(m, 0, STATUS)
    for r in (11, 10, 9, 8): a.movl_ld_inc(15, r)
    a.ldsl_pr(); a.rts(); a.nop()
    m.pool_jump()

    # ---- lv_hook (r8 = P): blob, then the recorder site (interrupts blocked), then the literals (atomic stores) ----
    a.deflabel('lv_hook')
    a.movl_pool('lv_blob', 4); a.mov_rm_rn(8, 5); m.imm32(len(BLOB), 6)
    l = m.newlabel('cp'); a.deflabel(l)
    a.movw_ldinc(4, 0); a.movw_st(0, 5); a.add_imm(2, 5); a.dt(6); a.bf_lbl(l)
    m.imm32(R_OFF, 3); a.add_rr(8, 3)                                   # r3 = P + R
    m.imm32(R_SITE, 4); m.imm32(OUR_R3[0], 0); m.imm32(OUR_R3[1], 1); m.imm32(OUR_R3[2], 5)
    a.stc_sr(7); a.mov_rm_rn(7, 6); m.imm32(0xF0, 2); a.or_rr(2, 6)
    a.deflabel('lv_m0')
    a.ldc_sr(6)
    a.movw_st(0, 4); a.add_imm(2, 4)                                    # 9E42 mov.l @(9E48),r2
    a.movw_st(1, 4); a.add_imm(2, 4)                                    # 9E44 jmp @r2
    a.movw_st(5, 4); a.add_imm(2, 4)                                    # 9E46 nop
    a.movl_st(3, 4)                                                     # 9E48 .long P+R
    a.ldc_sr(7)
    a.deflabel('lv_m1')
    a.movl_pool('lv_units', 5); a.mov_imm(len(UNITS), 6)
    l = m.newlabel('hl'); a.deflabel(l)
    a.movl_ld(5, 1); a.movl_ld_disp(5, 8, 3); a.add_rr(8, 3); a.movl_st(3, 1); a.add_imm(16, 5); a.dt(6); a.bf_lbl(l)
    a.rts(); a.nop()
    m.pool_jump()

    # ---- lv_unhook: literals back first (atomic), then the recorder words (interrupts blocked). Blob stays ----
    a.deflabel('lv_unhook')
    a.movl_pool('lv_units', 5); a.mov_imm(len(UNITS), 6)
    l = m.newlabel('ul'); a.deflabel(l)
    a.movl_ld(5, 1); a.movl_ld_disp(5, 4, 3); a.movl_st(3, 1); a.add_imm(16, 5); a.dt(6); a.bf_lbl(l)
    m.imm32(R_SITE, 4); m.imm32(ORIG_R[0], 0); m.imm32(ORIG_R[1], 1); m.imm32(ORIG_R[2], 2)
    m.imm32(ORIG_R[3], 3); m.imm32(ORIG_R[4], 5)
    a.stc_sr(7); a.mov_rm_rn(7, 6); m.imm32(0xF0, 9); a.or_rr(9, 6)
    a.deflabel('lv_m2')
    a.ldc_sr(6)
    for r in (0, 1, 2, 3, 5): a.movw_st(r, 4); a.add_imm(2, 4)
    a.ldc_sr(7)
    a.deflabel('lv_m3')
    a.rts(); a.nop()
    m.pool_jump()

    # ---- data ----
    a.deflabel('lv_units')
    for ad, ov, of, oo in UNITS:
        for v in (ad, ov, of, oo): a._emit(v & 0xFFFF); a._emit(v >> 16)
    a.deflabel('lv_sig')
    for w in SIGW: a._emit(w)
    a.deflabel('lv_sig2')
    for w in SIGW2: a._emit(w)
    a.deflabel('lv_sig3')
    for w in SIGW3: a._emit(w)
    a.deflabel('lv_origr')
    for w in ORIG_R: a._emit(w)
    a.deflabel('lv_ourr')
    for w in OUR_R3: a._emit(w)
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
def split(s):
    """the app's rule: |s| <= 12 -> octave 0; beyond: octave = whole 12s (toward 0), tune = the rest"""
    if -12 <= s <= 12: return 0, s
    o = int(s / 12); return o, s - 12 * o

def _test(out):
    from testkit import PageTest
    fwb = open(FW_FILE, 'rb').read(); FBASE = 0x8849495C
    t = PageTest(pg, out); h, e = t.h, t.e
    r16 = lambda ad: e.rd(ad, 2)
    lits = lambda: [h.ram_r32(x) for x in LITS]
    rsite = lambda: [r16(R_SITE + 2 * k) for k in range(5)]
    B = h.ram_r32(MGR + 4); P = (B + PARK_OFF) & 0xDFFFFFFF; POCT = (B + OCT_PARK) & 0xDFFFFFFF
    sgn = lambda v, bits=8: v - (1 << bits) if v >> (bits - 1) else v

    # 0. no OS code in the emulator's RAM: OS MISMATCH, nothing written
    t.fire(CHECK_EVERY + 2)
    assert h.ram_r32(STATUS) == 3 and lits() == [0] * 4 and rsite() == [0] * 5, (h.ram_r32(STATUS), lits())
    print("  ok 0: OS code not there -> OS MISMATCH, nothing written")

    def load_os(a0, a1):
        for ad in range(a0, a1, 2): h.ram_w16(ad, struct.unpack('<H', fwb[ad - FBASE:ad - FBASE + 2])[0])
    RANGES = ((0x884B81B0, 0x884B8470), (0x884E56B8, 0x884E56BE), (0x884E58D0, 0x884E58D4),
              (0x884B7AB0, 0x884B7AC0), (0x884B7B50, 0x884B7B70), (0x884B9E30, 0x884B9E60), (LIT_V, LIT_V + 4),
              (LIT_SR, LIT_SR + 4), (0x884B79E0, 0x884B79F0), (VSTOP, 0x884C32D0), (0x884C3434, 0x884C3446),
              (VLOCK, 0x884C4500)) + \
             tuple((x, x + 4) for x in LITS)
    for r in RANGES: load_os(*r)
    assert lits() == [TRANS] * 4 and h.ram_r32(LIT_V) == TRIG and rsite() == ORIG_R
    before = {ad: r16(ad) for r in RANGES for ad in range(*r, 2)}

    # 1. hooks by itself (default ON); OCTNOTES not there -> "ON  no OCTNOTES", GADDR = 0
    t.fire(CHECK_EVERY + 2)
    assert h.ram_r32(STATUS) == 5, h.ram_r32(STATUS)
    assert h.ram_r32(PARK) == P and h.ram_r32(P) == MAGIC and h.ram_r32(P + 4) == VERSION
    assert lits() == [P + T_OFF] * 4 and h.ram_r32(LIT_V) == P + V_OFF and h.ram_r32(LIT_SR) == P + SR_OFF
    assert rsite()[:3] == OUR_R3 and h.ram_r32(R_SITE + 6) == P + R_OFF and h.ram_r32(P + GADDR_OFF) == 0
    changed = {ad for ad, v in before.items() if r16(ad) != v}
    allowed = {x + d for x in LITS + [LIT_V, LIT_SR] for d in (0, 2)} | set(range(R_SITE, R_SITE + 10, 2))
    assert changed <= allowed, [hex(x) for x in sorted(changed)]
    # fake OCTNOTES v1 (blob header + its patch B) -> status 1, GADDR = its G
    h.ram_w32(POCT, OCT_MAGIC); h.ram_w32(POCT + 4, OCT_VER)
    for k, w in enumerate([0xD201, 0x422B, 0x0009, 0x0009]): h.ram_w16(OCT_SITE + 2 * k, w)
    h.ram_w32(OCT_SITE + 8, POCT + OCT_S)
    t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 1 and h.ram_r32(P + GADDR_OFF) == POCT + OCT_G
    print("  ok 1: hooked: 4 translator literals -> T48, voice literal -> V, recorder site -> R (blob %d bytes);"
          " without OCTNOTES 'ON  no OCTNOTES', with it GADDR = its G" % (len(BLOB) * 2))

    # 2. the live press/release call site with the real OS translator vs T48
    SEQ, PROG, FR = 0x88350000, 0x88360000, 0x88370000
    h.ram_w32(SEQ + SEQ_PROG, PROG)
    for i in range(48): e.wr(PROG + PAD2NOTE + i, 35 + i, 1)
    D = P + D_OFF
    def call(lit_val, on, apad, typ, T, pad48, vel):
        h.ram_w32(0x884B7C6C, lit_val)
        e.wr(S_OBJ + 8, on, 4); e.wr(S_OBJ + 12, apad, 1); e.wr(S_OBJ + 16, typ, 4); e.wr(S_OBJ + 20, T & 0xFF, 1)
        e.wr(FR + 24, pad48, 1); e.wr(FR + 28, vel, 1); e.wr(FR + 32, 0xEE, 1); e.wr(FR + 36, 0xAA, 1); e.wr(FR + 40, 0xBB, 1)
        e.wr(FR, FR + 36, 4); e.wr(FR + 4, FR + 40, 4); e.wr(D, 0x0000EE01, 4)
        regs = [0x33330000 + i for i in range(16)]
        regs[4] = SEQ; regs[5] = FR + 24; regs[6] = FR; regs[7] = FR + 32; regs[15] = FR
        e.r = regs[:]; e.pc = 0x884B7AB6; e.pr = 0xDEADBEEE; e.maxsteps = 5000
        assert e.run(stop_pc=0x884B7ABC), "call site did not come back"
        for i in range(8, 16): assert e.r[i] == regs[i], "r%d changed" % i
        return tuple(e.rd(FR + o, 1) for o in (24, 28, 32, 36, 40)), tuple(e.rd(D + k, 1) for k in range(3))
    OURS = P + T_OFF
    n = 0
    for on in (0, 1):
        for typ in (0, 1):
            for apad in (0, 5, 13, 47):
                for T in (-12, -3, 0, 7, 12):
                    for pad48 in range(48):
                        for vel in (0, 100):
                            os_r, _ = call(TRANS, on, apad, typ, T, pad48, vel)
                            our, d = call(OURS, on, apad, typ, T, pad48, vel)
                            if not on:
                                assert our == os_r and d == (1, 0xEE, 0), (our, os_r, d)
                            elif not vel:
                                assert our == (apad, 0, 35 + apad, 0xAA, 0xBB) == os_r and d == (0, 0xEE, 0), (our, os_r, d)
                            elif typ == 0:
                                assert our == (apad, VTAB[pad48], 35 + apad, 0, 0) and d == (0, 0xEE, 0), (our, d)
                            else:
                                s = pad48 - apad % 12 + T; o, rest = split(s)
                                assert our == (apad, vel, 35 + apad, 0, (rest * 10) & 0xFF), (apad, T, pad48, our, s)
                                assert d == (o & 0xFF, 35 + apad, 1), (apad, T, pad48, d, s)
                                if pad48 < 12 and -12 <= s <= 12: assert our == os_r      # bank A, in range = stock
                            n += 1
    h.ram_w32(0x884B7C6C, OURS)
    print("  ok 2: %d calls through the real call site: Velo 48 steps; Tune s = k48 - pad%%12 + T split into tune byte"
          " + octave (bank A in range = stock bytes), pending for the recorder; off / release as the OS" % n)

    # 3. recorder: run the real 0x884B9E3A..0x884B9E4C with the R patch
    EV = 0x88380000; ST = 0x88390000
    def rec(note, F, L, LN):
        for k in range(16): e.wr(EV + k, 0x77, 1)
        e.wr(EV + 6, note, 1); e.wr(ST + 44, 0x33, 1); e.wr(D, (L & 0xFF) | (LN << 8) | (F << 16), 4)
        regs = [0x44440000 + i for i in range(16)]; regs[13] = EV; regs[15] = ST
        e.r = regs[:]; e.pc = 0x884B9E3A; e.pr = 0xDEADBEEE; e.maxsteps = 500
        assert e.run(stop_pc=0x884B9E4C), "recorder did not come back"
        for i in (1, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14, 15): assert e.r[i] == regs[i], "r%d changed" % i
        assert e.rd(EV + 11, 1) == 0x33 and [e.rd(EV + k, 1) for k in (13, 14, 15)] == [0, 0, 0]
        return sgn(e.rd(EV + 12, 1)), e.rd(D + 2, 1)
    assert rec(40, 1, 2, 40) == (2, 0) and rec(40, 1, -3, 40) == (-3, 0)
    assert rec(40, 0, 2, 40) == (0, 0) and rec(41, 1, 2, 40) == (0, 1)
    print("  ok 3: recorder: +0x0C = octave only for the pending note (then consumed), else 0; +0x0B as the OS, "
          "registers except r0/r2 untouched")

    # 4. live voice trigger: run 0x884B7B5E..0x884B7B64 with a probe trigger that records G and its stack/args
    PROBE = 0x88310000; G = POCT + OCT_G
    def probe(s):
        s.movl_pool(VOICE_OBJ + VSERIAL, 1); s.movl_ld(1, 0); s.add_imm(2, 0); s.movl_st(0, 1)   # 2 layers started
        s.movl_pool(G, 1); s.movl_ld(1, 0); s.movl_pool(PROBE, 1); s.movl_st(0, 1)
        s.movl_ld(15, 0); s.movl_st_disp(0, 4, 1)
        s.movl_st_disp(4, 8, 1); s.movl_st_disp(5, 12, 1); s.movl_st_disp(6, 16, 1); s.movl_st_disp(7, 20, 1)
        s.rts(); s.mov_imm(0x5A, 0)
    t.stub(TRIG, probe)
    def live(L, gaddr=G, pv=0):
        h.ram_w32(P + GADDR_OFF, gaddr); e.wr(D, L & 0xFF, 1); e.wr(D + 5, pv, 1); e.wr(G, 0x77777777, 4)
        STK = 0x88340000; e.wr(STK, 0xC0FFEE11, 4)
        regs = [0x55550000 + i for i in range(16)]; regs[15] = STK; regs[4] = 0x8848CD78; regs[1] = 0x12
        e.r = regs[:]; e.pc = 0x884B7B5E; e.pr = 0xDEADBEEE; e.maxsteps = 2000
        assert e.run(stop_pc=0x884B7B64), "live press did not get back after the voice trigger"
        for i in range(8, 16): assert e.r[i] == regs[i], "r%d changed" % i
        assert e.r[0] == 0x5A and e.rd(PROBE + 4, 4) == 0xC0FFEE11 and e.rd(PROBE + 20, 4) == 0x12
        assert e.rd(PROBE + 8, 4) == 0x8848CD78
        return sgn(e.rd(PROBE, 4), 32), e.rd(G, 4)
    for L, want in ((0, 0), (1, 1200), (2, 2400), (-1, -1200), (3, 3600), (4, 3600), (-5, -3600)):
        g, after = live(L); assert g == want and (gaddr_after := after) in (0,), (L, g, after)
    g, after = live(2, 0); assert g == 0x77777777 - (1 << 32) or g == 0x77777777, g      # no OCTNOTES: G untouched
    h.ram_w32(VOICE_OBJ + VSERIAL, 1000); live(1, pv=7)                   # pad48 6 starts serials 1000, 1001
    assert h.ram_r32(P + TC_OFF + 4 * 6) == 1000 and e.rd(P + TN_OFF + 6, 1) == 2 and e.rd(D + 5, 1) == 0
    h.ram_w32(P + GADDR_OFF, G)
    print("  ok 4: live voice trigger: OCTNOTES' G = octave*1200 (clamped -3..+3) during the call, 0 after; stack,"
          " r4-r7 and r8-r15 as the OS left them; without OCTNOTES G is left alone")

    # 4b. Note On release (#17): two levels of the same pad held, releasing one stops only its own voices
    VA = VOICE_OBJ + VARRAY
    t.stub(VLOCK, lambda s: (s.rts(), s.nop())); t.stub(VUNLOCK, lambda s: (s.rts(), s.nop()))
    load_os(VSTOP, 0x884C32D0)
    def voices(spec):                     # spec: list of (pad, tag, state, serial, active)
        for v in range(32):
            pad, tag, stt, ser, act = spec[v] if v < len(spec) else (0, 0, 0, 0, 0)
            e.wr(VA + 92 * v + 1, pad, 1); e.wr(VA + 92 * v + 2, tag, 1); e.wr(VA + 92 * v + 3, stt, 1)
            e.wr(VA + 92 * v + 8, ser, 4); e.wr(VA + 92 * v + 20, 0x1111, 4); e.wr(VA + 92 * v + 46, 0x2222, 2)
            e.wr(VA + 92 * v + 89, 0x33, 1)
            e.wr(VSTAT + 140 * v + 24, act, 2); e.wr(VSTAT + 140 * v + 20, 0x4444, 2)
    stopped = lambda: [v for v in range(32) if e.rd(VSTAT + 140 * v + 20, 2) == 0]
    def release(rel, tag=3, pad=5):
        e.wr(D + 4, rel, 1)
        regs = [0x66660000 + i for i in range(16)]; regs[4] = VOICE_OBJ; regs[5] = tag; regs[6] = pad; regs[15] = 0x88341000
        e.r = regs[:]; e.pc = 0x884B79E6; e.pr = 0xDEADBEEE; e.maxsteps = 20000
        assert e.run(stop_pc=0x884B79EC), "release did not come back"
        for i in range(8, 16): assert e.r[i] == regs[i], "r%d changed" % i
        return stopped()
    spec = [(5, 3, 1, 1000, 1), (5, 3, 1, 1001, 1),        # level A (pad48 6): serials 1000, 1001
            (5, 3, 1, 1002, 1), (5, 3, 1, 1003, 1),        # level B (pad48 20): 1002, 1003
            (5, 3, 1, 999, 1), (6, 3, 1, 1000, 1), (5, 4, 1, 1000, 1), (5, 3, 0, 1000, 1), (5, 3, 1, 1000, 0)]
    voices(spec); h.ram_w32(P + TC_OFF + 4 * 6, 1000); e.wr(P + TN_OFF + 6, 2, 1)
    assert release(7) == [0, 1] and e.rd(D + 4, 1) == 0 and e.rd(P + TN_OFF + 6, 1) == 0
    assert [e.rd(VA + 92 * v + 20, 4) for v in (0, 1, 2)] == [0, 0, 0x1111] and e.rd(VA + 89, 1) == 0 and e.rd(VA + 46, 2) == 0
    voices(spec); assert release(0) == [0, 1, 2, 3, 4], release(0)        # no REL: the OS stops every held one
    voices(spec); assert release(21) == [0, 1, 2, 3, 4]                    # nothing captured for pad48 20: OS
    load_os(VLOCK, 0x884C4500)                                          # stubs off again (for the byte compare)
    print("  ok 4b: Note On release: only the voices this level started stop (pad, tag, state, serial range);"
          " without a capture the OS's own stop runs (all held voices of the pad, as stock)")

    # 5. DO IT = off: everything back to the OS bytes, blob stays; DO IT again = on
    t.open(); t.doit(); t.fire(2)
    assert h.ram_r32(STATUS) == 2 and lits() == [TRANS] * 4 and h.ram_r32(LIT_V) == TRIG and rsite() == ORIG_R
    assert h.ram_r32(LIT_SR) == VSTOP and t.label(STL, 16).rstrip() == TEXTS[2] and all(r16(ad) == v for ad, v in before.items())
    t.doit(); t.fire(2)
    assert h.ram_r32(STATUS) == 1 and lits() == [OURS] * 4 and t.label(STL, 16).rstrip() == TEXTS[1]
    print("  ok 5: DO IT off -> OS bytes exactly back (blob kept); DO IT on -> hooked again; label follows")

    # 6. hooks of the v2 add-on (park at B+0x5FE00) -> unhooked, then hooked with v3 here
    t.close()
    PO = (B + OLD_PARK) & 0xDFFFFFFF
    for x in LITS: h.ram_w32(x, PO + OLD_OFFS['T'])
    h.ram_w32(LIT_V, PO + OLD_OFFS['V']); h.ram_w32(LIT_SR, VSTOP)
    for k, w in enumerate(OUR_R3): h.ram_w16(R_SITE + 2 * k, w)
    h.ram_w32(R_SITE + 6, PO + OLD_OFFS['R'])
    t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 2 and lits() == [TRANS] * 4 and h.ram_r32(LIT_V) == TRIG and rsite() == ORIG_R
    t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 1 and lits() == [OURS] * 4 and h.ram_r32(LIT_SR) == P + SR_OFF
    h.ram_w32(P + 4, 2); t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 2
    t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1 and h.ram_r32(P + 4) == VERSION
    print("  ok 6: v2 hooks (old park) -> unhooked, then hooked with v3; stale blob version -> same")

    # 7. half states and unknown bytes
    h.ram_w32(LIT_V, TRIG); t.fire(CHECK_EVERY + 1); assert lits() == [TRANS] * 4 and rsite() == ORIG_R
    t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1
    h.ram_w32(LITS[1], 0x12345678); t.fire(CHECK_EVERY + 1)
    assert h.ram_r32(STATUS) == 3 and h.ram_r32(LITS[1]) == 0x12345678 and h.ram_r32(LITS[0]) == OURS
    h.ram_w32(LITS[1], OURS); t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1
    t.open(); t.doit(); t.fire(2); assert h.ram_r32(STATUS) == 2
    h.ram_w16(R_SITE + 4, 0x1234); t.doit(); t.fire(2)
    assert h.ram_r32(STATUS) == 3 and lits() == [TRANS] * 4 and r16(R_SITE + 4) == 0x1234
    h.ram_w16(R_SITE + 4, ORIG_R[2]); t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1
    print("  ok 7: half-done hooks repaired; unknown literal or OS words -> OS MISMATCH, nothing written")

    L = pg.a.labels
    n_on = (L['lv_m1'] - L['lv_m0']) // 2; n_off = (L['lv_m3'] - L['lv_m2']) // 2
    assert n_on < 40 and n_off < 40, (n_on, n_off)
    print("  ok 8: interrupts blocked for %d instructions (hook) / %d (unhook)" % (n_on, n_off))

if __name__ == '__main__':
    here = os.path.dirname(os.path.abspath(__file__))
    out = os.path.join(here, '..', '..', 'duncehat', 'build', 'LEVEL48.WAV')
    pg.build_wav(out)
    print("blob: %d bytes, T48=+%#x" % (len(BLOB) * 2, T_OFF))
    _test(out)
    print("OK: LEVEL48.WAV built and tested in the emulator (NOT yet on hardware)")
