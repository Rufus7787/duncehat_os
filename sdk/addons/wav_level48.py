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
    Note On + Voice overlap MONO: like a mono synth with last-note priority. A new level cuts the old one (OS), and
          letting go of it brings back the newest level you are still holding (live only; not recorded).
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
  * Parked at B + 0x5F100 (v1/v2: B+0x5FE00, v3: B+0x5F800; MBOX ends at B+0x5F0F4, OCTNOTES at B+0x5FC00): survives the HUB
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
  * v4 adds the Mono retrigger: V also keeps the trigger's arguments (r5-r7 + 6 stack words) of each 12 LEVELS press
    in a held list (8 x 48 B at B+0x5F800). After SR stopped a released level, if the pad's voice overlap (pad +0x62)
    is Mono, the newest list entry that is still pressed (S +42 + pad != 0 and S +30 + pad == its bank, same pad and
    tag) is started again with those arguments (OCTNOTES' G set for its octave, its new voice serials captured).
    Blob 1536 B at B+0x5F100..0x5F800, SR after the first literal pool reaches the shared data through a base
    register. v2 (B+0x5FE00) and v3 (B+0x5F800) hooks are recognised and taken off first.
  * v5: Mono only brings an older level back when the released level was the newest one (the one sounding).
  * v6 adds PLAYBACK (firmware RE 2026-12-22): the sequencer keeps a note-off ring in the sequencer object
    (obj + 8*i, i 0..255; read index obj+0xB54, write index obj+0xB58). Entry: +0 u16 ticks left, +2 tag (= program
    slot), +3 pad, +4..+6 OS bytes, +7 never written by the OS but copied along every tick = our note id.
    Add 0x884B5B7E (literals 0x884B6558 note player, 0x884B9834, 0x884B9B54), tick 0x884B5BF2 decrements and calls
    the stop 0x884C3140 through literal 0x884B5E04 (r13 = obj, entry = obj + 8*read), then a MIDI note-off.
    - PB: literal 0x884B654C (0x884B8ABA, called only just before the note player's voice trigger) -> C0 = serial.
    - PA: the 3 add literals -> if PB ran and voices started: a slot in a 32 x 20 B table at B+0x5F980 gets tag,
      pad, the trigger's r5 + 6 stack bytes (rebuilt from the event in r13 and the note player's frame), octave
      (event +0x0C, 0 if the track says no variation), voice range, order; its id goes to entry +7. Ring empty =
      table cleared (notes flushed without a note-off).
    - PSR: id in the entry -> stop only that note's voices (fixes #17 in playback: overlapping notes of one pad no
      longer cut each other). Mono pad (program slot, pad +0x62) and it was the newest of that pad's notes still
      running: start the newest older one again with its own arguments + octave (OCTNOTES' G). No id -> OS stop.
    Blob 2 at B+0x5FC90 (after OCTNOTES' 136 B blob).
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
SEQ_OBJ = 0x8847C10C                  # the sequencer object every pad command goes to (r13 of 0x884B6AD4)
SEQ_PROG = 0xAF0                      # seq + 0xAF0 = current program pointer (translator 0x884B8206..0x884B8214)
PAD2NOTE = 0x1ED8                     # program + 0x1ED8 + pad = MIDI note
PARK_OFF, PARK_SIZE = 0x5F100, 0x700  # v4: B+0x5F100..0x5F800 (MBOX ends at B+0x5F0F4, OCTNOTES at B+0x5FC00)
HELD_OFF, HELD_N, HELD_SZ = 0x5F800, 8, 48   # held-level list for Mono retrigger: B+0x5F800..0x5F980 (where v3's
                                      # blob was: only written by the hook, i.e. after the v3 hooks are off)
OLD_PARKS = [(0x5FE00, {'T': 0x8, 'V': 0xBE, 'R': 0x114}),                 # v1/v2 (v1 only had T)
             (0x5F800, {'T': 0x8, 'V': 0xCE, 'R': 0x21E, 'SR': 0x164})]    # v3
NONE_REL = 0x7FFFFFF0                 # "no old offset"
MAGIC, VERSION = 0x3134384C, 6        # 'L481' v6 = v5 + playback: per-note stop + Mono retrigger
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
    def bt_far(self, n):
        k = '_f%d' % len(self.items); self.bf(k); self.bra(n); self.w(0x0009); self.label(k)
    def bf_far(self, n):
        k = '_f%d' % len(self.items); self.bt(k); self.bra(n); self.w(0x0009); self.label(k)
    def mova(self, n): self.items.append(('mova', n))
    def movl(self, n, rn): self.items.append(('movl', n, rn))
    def movw(self, n, rn): self.items.append(('movw', n, rn))
    def align4(self): self.items.append(('align',))
    def long(self, v): self.items.append(('long', v))
    def ldiff(self, a, b): self.items.append(('ldiff', a, b))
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
                if k == 'ldiff':
                    v = (labels.get(it[1], 0) - labels.get(it[2], 0)) & 0xFFFFFFFF
                    out += [v & 0xFFFF, v >> 16]; pc += 4; continue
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
    b.mova('ARGS')                                  # the trigger's arguments, for a Mono retrigger later
    b.w(0x6203)                                     # mov   r0,r2
    b.w(0x1250); b.w(0x1261); b.w(0x1272)           # mov.l r5/r6/r7,@(0/4/8,r2)
    for k in range(6):
        b.w(0x51F0 | k)                             # mov.l @(4k,r15),r1   stack argument k
        b.w(0x1210 | (3 + k))                       # mov.l r1,@(12+4k,r2)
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
    # held list: the slot of this pad48, else the oldest / a free one (8 x 48 B: +0 valid, +1 pad48, +2 L, +3 pad,
    # +4 bank, +8 order, +12 r5, +16 r6, +20 r7, +24 six stack words)
    b.movl('HADDR', 1)
    b.w(0x2118)                                     # tst   r1,r1
    b.bt('v_ret')
    b.w(0x6613)                                     # mov   r1,r6        cur
    b.w(0xE408)                                     # mov   #8,r4
    b.w(0x6213)                                     # mov   r1,r2        pick
    b.w(0xE3FF)                                     # mov   #-1,r3       its order
    b.label('hs_lp')
    b.w(0x8460)                                     # mov.b @(0,r6),r0   valid
    b.w(0x2008)                                     # tst   r0,r0
    b.bt('hs_free')
    b.w(0x8461); b.w(0x600C)                        # mov.b @(1,r6),r0 / extu.b   pad48
    b.w(0x3050)                                     # cmp/eq r5,r0
    b.bt('hs_hit')
    b.w(0x5062)                                     # mov.l @(8,r6),r0   order
    b.bra('hs_cmp'); b.w(0x0009)
    b.label('hs_free')
    b.w(0xE000)                                     # mov   #0,r0        free = order 0
    b.label('hs_cmp')
    b.w(0x3032)                                     # cmp/hs r3,r0       T = order >= pick's
    b.bt('hs_nx')
    b.w(0x6303)                                     # mov   r0,r3
    b.w(0x6263)                                     # mov   r6,r2
    b.label('hs_nx')
    b.w(0x7630)                                     # add   #48,r6
    b.w(0x4410)                                     # dt    r4
    b.bf('hs_lp')
    b.bra('hs_fill'); b.w(0x0009)
    b.label('hs_hit')
    b.w(0x6263)                                     # mov   r6,r2
    b.label('hs_fill')
    b.w(0xE001); b.w(0x8020)                        # valid = 1
    b.w(0x6053); b.w(0x8021)                        # pad48
    b.mova('D'); b.w(0x6000); b.w(0x8022)           # L
    b.w(0x6053); b.w(0xE100); b.w(0xE30C)           # mov r5,r0 / mov #0,r1 / mov #12,r3
    b.label('hs_d12')
    b.w(0x3032)                                     # cmp/hs r3,r0
    b.bf('hs_d12d')
    b.w(0x3038)                                     # sub   r3,r0
    b.bra('hs_d12'); b.w(0x7101)                    # (delay) add #1,r1
    b.label('hs_d12d')
    b.w(0x8023)                                     # mov.b r0,@(3,r2)   physical pad
    b.w(0x6013); b.w(0x8024)                        # bank
    b.mova('ORD'); b.w(0x6102); b.w(0x7101); b.w(0x2012)   # ORD += 1
    b.w(0x1212)                                     # mov.l r1,@(8,r2)   order
    b.mova('ARGS'); b.w(0x6103)                     # mov r0,r1
    for k in range(9):
        b.w(0x5010 | k)                             # mov.l @(4k,r1),r0
        b.w(0x1200 | (3 + k))                       # mov.l r0,@(12+4k,r2)
    b.label('v_ret')
    b.mova('SAVEPR')
    b.w(0x6102)                                     # mov.l @r0,r1
    b.w(0x412A)                                     # lds   r1,pr
    b.w(0x000B)                                     # rts
    b.w(0x6073)                                     # mov   r7,r0        (delay slot)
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
    # ================= pool A (T, V, R) + shared data =================
    b.label('POFF'); b.long(SEQ_PROG)
    b.label('NOFF'); b.long(PAD2NOTE)
    b.label('C1FA0'); b.long(VSERIAL)
    b.label('SADDR'); b.long(S_OBJ)
    b.label('ORIG'); b.long(TRANS)
    b.label('TRIGA'); b.long(TRIG)
    b.label('RETR'); b.long(R_SITE + 10)
    b.label('SAVEPR'); b.long(0)
    b.label('VOBJ'); b.long(VOICE_OBJ)
    b.label('C0V'); b.long(0)
    b.label('ORD'); b.long(0)
    b.label('VT')
    for i in range(0, NLEV, 2): b.short(VTAB[i] | (VTAB[i + 1] << 8))
    b.label('ARGS')
    for _ in range(9): b.long(0)
    # shared struct at D (SR reaches it through a base register: +0 L, +1 LN, +2 F, +4 REL, +5 PV, +8 GADDR,
    # +12 HADDR, +16 RELP, +20 TC[48], +212 TN[48])
    b.label('D'); b.long(0); b.long(0)
    b.label('GADDR'); b.long(0)                     # set by the add-on: OCTNOTES' G, or 0
    b.label('HADDR'); b.long(0)                     # set by the add-on: the held list (B + HELD_OFF)
    b.label('RELP'); b.long(0)
    b.label('TC')
    for _ in range(NLEV): b.long(0)                 # first voice serial started by each level
    b.label('TN')
    for _ in range(NLEV // 2): b.short(0)           # how many voices it started
    b.align4()
    # ================= SR + Mono retrigger (pool B below) =================
    # SR: Note On release stop (literal 0x884B7C68: 0x884C3140(r4 voice obj, r5 tag, r6 pad)). With a REL from T48
    # and voices captured for that pad48: stop ONLY those (same checks + stores as the OS loop), else the OS stop.
    def base(rn):                                   # rn = &D (SR sits after pool A: no forward PC-relative reach)
        b.mova('SRB'); b.w(0x6003 | (rn << 8))      # mov r0,rn
        b.movl('OFFD', 0); b.w(0x300C | (rn << 8))  # add r0,rn
    b.label('SR')
    base(3)
    b.w(0x8434); b.w(0x600C); b.w(0x2008)           # REL?
    b.bt_far('sr_os')
    b.w(0x70FF); b.w(0x6103)                        # p = REL - 1 -> r1
    b.w(0xE000); b.w(0x8034)                        # REL consumed
    b.w(0x6013); b.w(0x1304)                        # RELP = p
    b.w(0x6233); b.w(0x727F); b.w(0x7255); b.w(0x321C)   # r2 = &TN[p] = base + 212 + p
    b.w(0x6020); b.w(0x600C); b.w(0x2008)           # n = TN[p]
    b.bt_far('sr_os')                                   # nothing captured: the OS decides
    b.w(0x4F22)                                     # sts.l pr,@-r15
    for r in range(8, 15): b.w(0x2F06 | (r << 4))   # mov.l r8..r14,@-r15
    b.w(0x6A03)                                     # mov   r0,r10       n
    b.w(0xE000); b.w(0x2200)                        # TN[p] = 0
    b.w(0x6213); b.w(0x4208); b.w(0x323C); b.w(0x7214); b.w(0x6B22)   # r11 = TC[p] (C0)
    b.w(0x6E43); b.w(0x6D53); b.w(0x6C63)           # r14 obj, r13 tag, r12 pad
    b.movl('LOCK', 1)
    b.w(0x410B); b.w(0x64E3)                        # jsr @r1 / mov r14,r4    busy++ like the OS
    b.w(0xE900)                                     # mov   #0,r9        v
    b.movl('V1290', 0)
    b.w(0x68E3); b.w(0x380C)                        # r8 = voice record v
    b.movl('STAT', 7)                               # r7 = status record v
    b.label('sr_lp')
    b.w(0x857C); b.w(0x2008)                        # active?
    b.bt('sr_nx')
    b.w(0x8481); b.w(0x600C); b.w(0x30C0)           # pad
    b.bf('sr_nx')
    b.w(0x8482); b.w(0x600C); b.w(0x30D0)           # tag
    b.bf('sr_nx')
    b.w(0x8483); b.w(0x8801)                        # state 1 (held)
    b.bf('sr_nx')
    b.w(0x5082); b.w(0x30B8); b.w(0x30A2)           # serial - C0 >= n ?
    b.bt('sr_nx')
    b.w(0xE000); b.w(0x817A); b.w(0x1805)           # status +20 = 0, voice +20 = 0
    b.w(0x6103); b.w(0xE059); b.w(0x0814)           # voice +89 = 0
    b.w(0xE02E); b.w(0x0815)                        # voice +46 = 0
    b.label('sr_nx')
    b.w(0x7901)
    b.movl('W140', 2)
    b.w(0x372C); b.w(0x785C)
    b.w(0x6093); b.w(0x8820)
    b.bf('sr_lp')
    b.movl('UNLOCK', 1)
    b.w(0x410B); b.w(0x64E3)                        # busy--
    # ---- Mono (voice overlap) pad: start the most recent level that is still held again (last-note priority) ----
    b.movl('PROGP', 0)
    b.w(0x6102)                                     # mov.l @r0,r1       current program
    b.w(0x62C3); b.w(0x4208)                        # r2 = pad*4
    b.w(0x63C3); b.w(0x4308); b.w(0x4308); b.w(0x4300); b.w(0x323C)   # + pad*32
    b.w(0x63C3); b.w(0x4318); b.w(0x4301); b.w(0x323C)                 # + pad*128
    b.w(0x312C)                                     # add   r2,r1
    b.w(0xE07A); b.w(0x001C)                        # voice overlap (pad +0x18 +0x62)
    b.w(0x8801)                                     # Mono?
    b.bf_far('sr_end')
    base(5)                                         # r5 = &D
    b.w(0x5853)                                     # mov.l @(12,r5),r8   HADDR
    b.w(0x2888)
    b.bt_far('sr_end')
    b.w(0x5754)                                     # mov.l @(16,r5),r7   released pad48
    b.movl('SADDR_B', 6)                            # r6 = S
    b.w(0xE908); b.w(0xEA00); b.w(0xEB00)           # 8 slots, best = 0, its order = 0
    b.w(0xE400)                                     # mov   #0,r4        order of the released level (0 = not found)
    b.label('mr_lp')
    b.w(0x8480); b.w(0x2008)
    b.bt('mr_nx')
    b.w(0x8481); b.w(0x600C); b.w(0x3070)           # not the released one
    b.bt('mr_rel')
    b.w(0x5084); b.w(0x30D0)                        # same tag
    b.bf('mr_nx')
    b.w(0x5085); b.w(0x30C0)                        # same pad
    b.bf('mr_nx')
    b.w(0x8483); b.w(0x600C); b.w(0x6103)           # r1 = physical pad
    b.w(0x702A); b.w(0x006C); b.w(0x2008)           # still pressed? (S +42 + pad)
    b.bt('mr_nx')
    b.w(0x6013); b.w(0x701E); b.w(0x026C)           # r2 = bank it is held in (S +30 + pad)
    b.w(0x8484); b.w(0x3020)                        # same bank as this entry?
    b.bf('mr_nx')
    b.w(0x5082); b.w(0x30B2)                        # newest so far?
    b.bf('mr_nx')
    b.w(0x6B03); b.w(0x6A83)
    b.bra('mr_nx'); b.w(0x0009)
    b.label('mr_rel')                               # v5: remember the released level's own order
    b.w(0x5082); b.w(0x6403)                        # mov.l @(8,r8),r0 / mov r0,r4
    b.label('mr_nx')
    b.w(0x7830); b.w(0x4910)
    b.bf('mr_lp')
    b.w(0x2AA8)
    b.bt_far('sr_end')
    b.w(0x34B6)                                     # v5: cmp/hi r11,r4  released level newer than the one found?
    b.bf_far('sr_end')                              # no: it was not the one sounding (Mono), nothing restarts
    b.w(0x5252)                                     # mov.l @(8,r5),r2   GADDR
    b.w(0x2228)
    b.bt('mr_ng')
    b.w(0x84A2); b.w(0x6103)                        # L
    b.w(0xE303); b.w(0x3137)
    b.bf('mr_c1'); b.w(0x6133)
    b.label('mr_c1')
    b.w(0xE3FD); b.w(0x3317)
    b.bf('mr_c2'); b.w(0x6133)
    b.label('mr_c2')
    b.w(0x6313); b.w(0x6013)
    b.w(0x4000); b.w(0x330C)
    b.w(0x4008); b.w(0x330C)
    b.w(0x4008); b.w(0x4000); b.w(0x330C)
    b.w(0x4308); b.w(0x4308)
    b.w(0x2232)                                     # G = octave cents
    b.label('mr_ng')
    b.movl('VOBJ_B', 2); b.movl('C1FA0_B', 0)
    b.w(0x0B2E)                                     # r11 = C0
    b.w(0x7FE8)                                     # add #-24,r15
    for k in range(6):
        b.w(0x50A6 + k); b.w(0x1F00 | k)            # stack args as on the press
    b.w(0x55A3); b.w(0x56A4); b.w(0x57A5)           # r5/r6/r7 as on the press
    b.w(0x64E3)                                     # r4 = voice obj
    b.movl('TRIGA_B', 1)
    b.w(0x410B); b.w(0x0009)                        # start it again
    b.w(0x7F18)                                     # add #24,r15
    base(3)
    b.w(0x5232); b.w(0x2228)                        # GADDR
    b.bt('mr_g0')
    b.w(0xE100); b.w(0x2212)                        # G = 0
    b.label('mr_g0')
    b.movl('VOBJ_B', 2); b.movl('C1FA0_B', 0)
    b.w(0x022E); b.w(0x32B8)                        # n = C1 - C0
    b.w(0x84A1); b.w(0x600C); b.w(0x6103)           # r1 = its pad48
    b.w(0x6013); b.w(0x4008); b.w(0x303C); b.w(0x7014); b.w(0x20B2)   # TC[p] = C0  (base + 20 + 4p)
    b.w(0x6033); b.w(0x707F); b.w(0x7055); b.w(0x301C); b.w(0x2020)   # TN[p] = n   (base + 212 + p)
    b.label('sr_end')
    for r in range(14, 7, -1): b.w(0x60F6 | (r << 8))   # mov.l @r15+,r14..r8
    b.w(0x4F26)                                     # lds.l @r15+,pr
    b.w(0x000B); b.w(0x0009)
    b.label('sr_os')
    b.movl('ORIGSR', 1)
    b.w(0x412B); b.w(0x0009)
    # ================= pool B =================
    b.align4()
    b.label('SRB'); b.long(0)                       # (only its address matters)
    b.label('OFFD'); b.ldiff('D', 'SRB')
    b.label('V1290'); b.long(VARRAY)
    b.label('W140'); b.long(140)
    b.label('STAT'); b.long(VSTAT)
    b.label('LOCK'); b.long(VLOCK)
    b.label('UNLOCK'); b.long(VUNLOCK)
    b.label('ORIGSR'); b.long(VSTOP)
    b.label('PROGP'); b.long(SEQ_OBJ + SEQ_PROG)
    b.label('SADDR_B'); b.long(S_OBJ)
    b.label('VOBJ_B'); b.long(VOICE_OBJ)
    b.label('C1FA0_B'); b.long(VSERIAL)
    b.label('TRIGA_B'); b.long(TRIG)
    words = b.assemble()
    return words, b.labels

P2_OFF, P2_SIZE = 0x5FC90, 0x60000 - 0x5FC90   # v6 playback blob (OCTNOTES' blob: B+0x5FC00, 136 B)
TAB_OFF, TAB_N, TAB_SZ = 0x5F980, 32, 20     # playback note table B+0x5F980..0x5FC00
P2_REL, TAB_REL = P2_OFF - PARK_OFF, TAB_OFF - PARK_OFF
PROGS, PROG_SZ = 0x8837B5AC, 0x1F98          # program slots (voice trigger 0x884C2E6E..0x884C2E90)
PB_LIT, PB_FN = 0x884B654C, 0x884B8ABA       # note player: called just before its voice trigger (only load 0x884B6380)
ADD_LITS, ADD_FN = [0x884B6558, 0x884B9834, 0x884B9B54], 0x884B5B7E   # note-off ring add
PSR_LIT = 0x884B5E04                         # tick's stop literal (only load 0x884B5CCC)

def make_blob2():
    """v6 playback hooks PB / PA / PSR (position independent, data X at the end)."""
    b = Blob(); W = b.w
    def MOV(m, n): W(0x6003 | n << 8 | m << 4)
    def LDL(m, n): W(0x6002 | n << 8 | m << 4)          # mov.l @Rm,Rn
    def STL(m, n): W(0x2002 | n << 8 | m << 4)          # mov.l Rm,@Rn
    def LDB(m, n): W(0x6000 | n << 8 | m << 4)          # mov.b @Rm,Rn
    def STB(m, n): W(0x2000 | n << 8 | m << 4)          # mov.b Rm,@Rn
    def LDLD(d, m, n): assert d % 4 == 0 and d < 64; W(0x5000 | n << 8 | m << 4 | d // 4)
    def STLD(m, d, n): assert d % 4 == 0 and d < 64; W(0x1000 | n << 8 | m << 4 | d // 4)
    def LDBD(d, m): assert d < 16; W(0x8400 | m << 4 | d)   # mov.b @(d,Rm),R0
    def STBD(d, n): assert d < 16; W(0x8000 | n << 4 | d)   # mov.b R0,@(d,Rn)
    def LDLX(m, n): W(0x000E | n << 8 | m << 4)         # mov.l @(R0,Rm),Rn
    def LDBX(m, n): W(0x000C | n << 8 | m << 4)         # mov.b @(R0,Rm),Rn
    def IMM(i, n): W(0xE000 | n << 8 | (i & 0xFF))
    def ADDI(i, n): W(0x7000 | n << 8 | (i & 0xFF))
    def ADD(m, n): W(0x300C | n << 8 | m << 4)
    def SUB(m, n): W(0x3008 | n << 8 | m << 4)
    def CMPEQ(m, n): W(0x3000 | n << 8 | m << 4)
    def CMPHS(m, n): W(0x3002 | n << 8 | m << 4)        # T = Rn >= Rm unsigned
    def CMPHI(m, n): W(0x3006 | n << 8 | m << 4)        # T = Rn > Rm unsigned
    def CMPGT(m, n): W(0x3007 | n << 8 | m << 4)        # T = Rn > Rm signed
    def TST(m, n): W(0x2008 | n << 8 | m << 4)
    def EXTUB(m, n): W(0x600C | n << 8 | m << 4)
    def EXTSB(m, n): W(0x600E | n << 8 | m << 4)
    def SHLL(n): W(0x4000 | n << 8)
    def SHLL2(n): W(0x4008 | n << 8)
    def DT(n): W(0x4010 | n << 8)
    def JSR(n): W(0x400B | n << 8)
    def JMP(n): W(0x402B | n << 8)
    def PUSH(n): W(0x2F06 | n << 4)
    def POP(n): W(0x60F6 | n << 8)
    def NOP(): W(0x0009)
    def SLOT(src, dst, tmp):                            # dst = (src) * 20   (src = id - 1)
        MOV(src, dst); SHLL2(dst); MOV(dst, tmp); SHLL2(dst); ADD(tmp, dst)
    b.long(MAGIC); b.long(VERSION)
    # ---- PB: just before the note player's voice trigger: C0 = voice serial counter, F = 1 (r4-r7 untouched) ----
    b.label('PB')
    b.movl('K_VOBJ', 1); b.movl('K_1FA0', 0); LDLX(1, 2)
    b.mova('X'); STL(2, 0); IMM(1, 2); STLD(2, 4, 0)
    b.movl('K_PBFN', 1); JMP(1); NOP()
    # ---- PA: note-off ring add (r4 obj, r5 ticks, r6 tag, r7 pad, stack @0..@8; note player: r13 event, r14 track,
    #      r15 its frame). Writes entry[write].7 = id (or 0), then tail-jumps to the OS add (+7 is never touched there)
    b.label('PA')
    b.mova('X'); MOV(0, 3)
    LDLD(4, 3, 0); TST(0, 0); b.bt_far('pa_none')        # PB did not run: not a note player note
    IMM(0, 0); STLD(0, 4, 3)                            # F = 0
    b.movl('K_VOBJ', 1); b.movl('K_1FA0', 0); LDLX(1, 1)
    LDL(3, 2); SUB(2, 1)                                # r1 = voices this note started
    TST(1, 1); b.bt_far('pa_none')
    for r in (8, 9, 10, 11): PUSH(r)
    MOV(1, 8); LDLD(12, 3, 9); MOV(15, 11); ADDI(16, 11)    # r8 n, r9 table, r11 = the note player's frame
    b.movl('K_B54', 0); LDLX(4, 2); ADDI(4, 0); LDLX(4, 0)  # r2 read, r0 write
    CMPEQ(2, 0); b.bf('pa_al')
    MOV(9, 2); IMM(TAB_N, 10); IMM(0, 0)                # ring empty: forget every slot
    b.label('pa_clr'); STB(0, 2); ADDI(TAB_SZ, 2); DT(10); b.bf('pa_clr')
    b.label('pa_al')
    MOV(9, 2); IMM(1, 10)
    b.label('pa_fs'); LDB(2, 0); TST(0, 0); b.bt('pa_got')
    ADDI(TAB_SZ, 2); ADDI(1, 10); MOV(10, 0); W(0x8800 | (TAB_N + 1)); b.bf('pa_fs')
    b.bra('pa_full'); NOP()
    b.label('pa_got')
    IMM(1, 0); STB(0, 2)                                # +0 valid
    MOV(6, 0); STBD(1, 2); MOV(7, 0); STBD(2, 2)        # +1 tag, +2 pad
    LDBD(4, 13); ADDI(-1, 0); STBD(3, 2)                # +3 r5 = event[4] - 1
    LDBD(7, 13); STBD(4, 2)                             # +4 s0 = event[7]
    for k, fo in enumerate((48, 80, 12, 16, 20)):       # +5..+9 s1..s5 from the frame
        IMM(fo, 0); LDBX(11, 0); STBD(5 + k, 2)
    IMM(36, 0); LDBX(14, 0); TST(0, 0); IMM(0, 0); b.bf('pa_o')
    LDBD(12, 13)                                        # octave = event +0x0C (track allows variation)
    b.label('pa_o'); STBD(10, 2)
    MOV(8, 0); STBD(11, 2)                              # +11 n
    LDL(3, 0); STLD(0, 12, 2)                           # +12 C0
    LDLD(8, 3, 0); ADDI(1, 0); STLD(0, 8, 3); STLD(0, 16, 2)   # +16 order
    b.bra('pa_wr'); MOV(10, 2)
    b.label('pa_full'); IMM(0, 2)
    b.label('pa_wr')
    for r in (11, 10, 9, 8): POP(r)
    b.bra('pa_w7'); NOP()
    b.label('pa_none'); IMM(0, 2)
    b.label('pa_w7')
    b.movl('K_B58', 0); LDLX(4, 1); SHLL2(1); SHLL(1); ADD(4, 1); MOV(2, 0); STBD(7, 1)
    b.movl('K_ADDFN', 1); JMP(1); NOP()
    # ---- PSR: the tick's stop (r4 voice obj, r5 tag, r6 pad; r13 = ring obj, entry = obj + 8*read) ----
    b.label('PSR')
    b.movl('K_B54', 0); LDLX(13, 1); SHLL2(1); SHLL(1); ADD(13, 1)
    LDBD(7, 1); EXTUB(0, 0); TST(0, 0); b.bt('ps_os')
    ADDI(-1, 0); IMM(TAB_N, 2); CMPHS(2, 0); b.bt('ps_os')
    SLOT(0, 2, 1)
    b.mova('X'); MOV(0, 3); LDLD(12, 3, 0); ADD(0, 2)   # r2 = slot
    LDB(2, 0); TST(0, 0); b.bt('ps_os')
    LDBD(1, 2); EXTUB(0, 0); CMPEQ(5, 0); b.bf('ps_os')
    LDBD(2, 2); EXTUB(0, 0); CMPEQ(6, 0); b.bt('ps_go')
    b.label('ps_os')
    b.movl('K_STOP', 1); JMP(1); NOP()
    b.label('ps_go')
    W(0x4F22)
    for r in range(8, 15): PUSH(r)
    W(0x4F12)                                           # sts.l macl,@-r15 (we multiply below)
    ADDI(-12, 15)                                       # @0 slot, @4 &X, @8 its order; ring obj (r13) at @20
    STLD(2, 0, 15); STLD(3, 4, 15); LDLD(16, 2, 0); STLD(0, 8, 15)
    IMM(0, 0); STB(0, 2)                                # slot free
    MOV(4, 14); MOV(5, 13); MOV(6, 12)
    LDBD(11, 2); EXTUB(0, 10); LDLD(12, 2, 11)          # r10 n, r11 C0
    b.movl('K_LOCK', 1); JSR(1); MOV(14, 4)
    IMM(0, 9); b.movl('K_V1290', 0); MOV(14, 8); ADD(0, 8); b.movl('K_STAT', 7)
    b.label('ps_lp')                                    # the OS stop loop, plus: serial in [C0, C0 + n)
    W(0x857C); W(0x2008); b.bt('ps_nx')
    W(0x8481); W(0x600C); W(0x30C0); b.bf('ps_nx')
    W(0x8482); W(0x600C); W(0x30D0); b.bf('ps_nx')
    W(0x8483); W(0x8801); b.bf('ps_nx')
    W(0x5082); W(0x30B8); W(0x30A2); b.bt('ps_nx')
    W(0xE000); W(0x817A); W(0x1805); W(0x6103); W(0xE059); W(0x0814); W(0xE02E); W(0x0815)
    b.label('ps_nx')
    W(0x7901); b.movl('K_W140', 2); W(0x372C); W(0x785C); W(0x6093); W(0x8820); b.bf('ps_lp')
    b.movl('K_UNLOCK', 1); JSR(1); MOV(14, 4)
    # Mono? program slot r13, pad r12: PROGS + slot*0x1F98 + 24 + pad*0xA4, +0x62
    MOV(13, 1); b.movl('K_1F98', 2); W(0x0127); W(0x011A)
    b.movl('K_PBASE', 2); ADD(2, 1)
    MOV(12, 2); b.movl('K_A4', 0); W(0x0207); W(0x021A); ADD(2, 1)
    IMM(0x62, 0); LDBX(1, 0); W(0x8801); b.bf_far('ps_end')
    # newest other running note of this pad (ticks > 1, own slot); any newer than the one ending -> nothing
    LDLD(20, 15, 8)                                     # r8 ring obj
    b.movl('K_B54', 0); LDLX(8, 9); ADDI(4, 0); LDLX(8, 7)  # r9 = read, r7 = write
    IMM(0, 10); LDLD(8, 15, 11); IMM(0, 6)              # r10 best slot, r11 ending note's order, r6 best order
    LDLD(4, 15, 0); LDLD(12, 0, 5)                      # r5 table
    b.label('sc_lp')
    ADDI(1, 9); EXTUB(9, 9); CMPEQ(7, 9); b.bt('sc_done')
    MOV(9, 1); SHLL2(1); SHLL(1); ADD(8, 1)
    LDBD(2, 1); EXTUB(0, 0); CMPEQ(13, 0); b.bf('sc_lp')
    LDBD(3, 1); EXTUB(0, 0); CMPEQ(12, 0); b.bf('sc_lp')
    W(0x8510); IMM(1, 2); CMPGT(2, 0); b.bf('sc_lp')    # mov.w @r1,r0: ticks left > 1
    LDBD(7, 1); EXTUB(0, 0); TST(0, 0); b.bt('sc_lp')
    ADDI(-1, 0); IMM(TAB_N, 2); CMPHS(2, 0); b.bt('sc_lp')
    SLOT(0, 2, 4); ADD(5, 2)
    LDB(2, 0); TST(0, 0); b.bt('sc_lp')
    LDBD(1, 2); EXTUB(0, 0); CMPEQ(13, 0); b.bf('sc_lp')
    LDBD(2, 2); EXTUB(0, 0); CMPEQ(12, 0); b.bf('sc_lp')
    LDLD(16, 2, 0)
    CMPHI(11, 0); b.bt('sc_abort')                      # newer than the ending note: it was not the one sounding
    CMPHI(6, 0); b.bf('sc_lp')
    MOV(0, 6); b.bra('sc_lp'); MOV(2, 10)
    b.label('sc_abort'); IMM(0, 10)
    b.label('sc_done')
    TST(10, 10); b.bt('ps_end')
    # start it again: G = its octave (OCTNOTES), C0', the OS trigger with its own arguments, G = 0, voice range
    LDLD(4, 15, 0); LDLD(16, 0, 1); LDL(1, 2); TST(2, 2); b.bt('rt_ng')
    LDBD(10, 10); EXTSB(0, 1)
    W(0xE303); W(0x3137); b.bf('rt1'); W(0x6133)
    b.label('rt1'); W(0xE3FD); W(0x3317); b.bf('rt2'); W(0x6133)
    b.label('rt2')
    W(0x6313); W(0x6013); W(0x4000); W(0x330C); W(0x4008); W(0x330C); W(0x4008); W(0x4000); W(0x330C)
    W(0x4308); W(0x4308)
    STL(3, 2)
    b.label('rt_ng')
    b.movl('K_VOBJ', 4); b.movl('K_1FA0', 0); LDLX(4, 11)
    ADDI(-24, 15)
    for k in range(6): LDBD(4 + k, 10); STLD(0, 4 * k, 15)
    LDBD(3, 10); EXTUB(0, 5); MOV(13, 6); MOV(12, 7)
    b.movl('K_TRIG', 1); JSR(1); NOP()
    ADDI(24, 15)
    LDLD(4, 15, 0); LDLD(16, 0, 1); LDL(1, 2); TST(2, 2); b.bt('rt_g0'); IMM(0, 1); STL(1, 2)
    b.label('rt_g0')
    b.movl('K_VOBJ', 1); b.movl('K_1FA0', 0); LDLX(1, 1); SUB(11, 1)
    MOV(1, 0); STBD(11, 10); STLD(11, 12, 10)
    b.label('ps_end')
    ADDI(12, 15); W(0x4F16)
    for r in range(14, 7, -1): POP(r)
    W(0x4F26); W(0x000B); NOP()
    # ---- constants + data ----
    b.align4()
    for name, v in (('K_VOBJ', VOICE_OBJ), ('K_1FA0', VSERIAL), ('K_PBFN', PB_FN), ('K_ADDFN', ADD_FN),
                    ('K_STOP', VSTOP), ('K_B54', 0xB54), ('K_B58', 0xB58), ('K_LOCK', VLOCK), ('K_UNLOCK', VUNLOCK),
                    ('K_V1290', VARRAY), ('K_STAT', VSTAT), ('K_W140', 140), ('K_1F98', PROG_SZ),
                    ('K_PBASE', PROGS + 24), ('K_A4', 0xA4), ('K_TRIG', TRIG)):
        b.label(name); b.long(v)
    b.label('X')                                        # +0 C0, +4 F, +8 order, +12 table, +16 &GADDR
    for _ in range(5): b.long(0)
    return b.assemble(), b.labels

BLOB, BL = make_blob()
T_OFF, V_OFF, R_OFF, SR_OFF, GADDR_OFF, D_OFF = BL['T'], BL['V'], BL['R'], BL['SR'], BL['GADDR'], BL['D']
TC_OFF, TN_OFF, HADDR_OFF = BL['TC'], BL['TN'], BL['HADDR']
assert len(BLOB) * 2 <= PARK_SIZE, len(BLOB) * 2
BLOB2, BL2 = make_blob2()
assert len(BLOB2) * 2 <= P2_SIZE, len(BLOB2) * 2
X_OFF = BL2['X']

# OS signature: the translator's first 18 words (prologue, S lookup, k = pad % 12, S+12 / program note lookup)
FW_FILE = os.environ.get('OPEN500_FIRMWARE')
SIGW = [0x2F86, 0x2F96, 0x2FA6, 0x2FB6, 0x2FC6, 0x2FD6, 0x2FE6, 0x4F22, 0x4F12, 0x4F02, 0x7FFC, 0xDAA6,
        0x6C73, 0x6B63, 0x6E53, 0x4A0B, 0x6D43, 0x5602]

SIGW2 = [0x2F86, 0x2F96, 0x2FA6, 0x2FB6, 0x2FC6, 0x2FD6, 0x2FE6, 0x4F22, 0x4F12, 0x7FFC, 0xD85C, 0x6A43,
         0xD25C, 0x6B53, 0x6C63, 0x420B, 0x6483, 0xE400, 0x2F82, 0xE313]       # 0x884C3140 (stop of pad, tag)
SIGW3 = [0xE020, 0x4018, 0x70A0, 0x068E, 0x6263, 0x7201, 0x0826, 0x6093, 0x1B62]  # 0x884C3434: serial counter
SIGW4 = [0x2FD6, 0x2FE6, 0x6E73, 0xE70B, 0x4718, 0x5DF2, 0x7758, 0x51F3, 0x53F4, 0x6073, 0x024E, 0x4208,
         0x4200, 0x324C, 0x2251, 0x024E]                                  # 0x884B5B7E: note-off ring add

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

def _old(key): return [(pk - PARK_OFF + offs[key]) if key in offs else NONE_REL for pk, offs in OLD_PARKS]
UNITS = [(x, TRANS, T_OFF, *_old('T')) for x in LITS] + [(LIT_V, TRIG, V_OFF, *_old('V')),
         (LIT_SR, VSTOP, SR_OFF, *_old('SR'))] + \
        [(PB_LIT, PB_FN, P2_REL + BL2['PB'], *_old('-'))] + [(x, ADD_FN, P2_REL + BL2['PA'], *_old('-')) for x in ADD_LITS] + \
        [(PSR_LIT, VSTOP, P2_REL + BL2['PSR'], *_old('-'))]           # literal, OS value, our offset, old (rel. to P)
USTRIDE = 4 * len(UNITS[0])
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
    for site, lbl, cnt in ((VSTOP, 'lv_sig2', len(SIGW2)), (0x884C3434, 'lv_sig3', len(SIGW3)),
                           (ADD_FN, 'lv_sig4', len(SIGW4))):
        m.imm32(site, 4); a.movl_pool(lbl, 5); a.mov_imm(cnt, 6)
        a.movl_pool('lv_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); m.bt_far(mism)
    # literals: r9 = original, r10 = ours, r11 = ours from the v1/v2 park (B+0x5FE00)
    a.mov_imm(0, 9); a.mov_imm(0, 10); a.mov_imm(0, 11)
    a.movl_pool('lv_units', 5); a.mov_imm(len(UNITS), 6)
    l = m.newlabel('cl'); a.deflabel(l)
    a.movl_ld(5, 1); a.movl_ld(1, 3)                                    # r3 = literal now
    a.movl_ld_disp(5, 4, 4); a.cmpeq(4, 3); n1 = m.newlabel('n1'); a.bf_lbl(n1); a.add_imm(1, 9); a.deflabel(n1)
    a.movl_ld_disp(5, 8, 4); a.add_rr(8, 4); a.cmpeq(4, 3); n2 = m.newlabel('n2'); a.bf_lbl(n2); a.add_imm(1, 10); a.deflabel(n2)
    for k in range(len(OLD_PARKS)):
        a.movl_ld_disp(5, 12 + 4 * k, 4); a.add_rr(8, 4)
        a.cmpeq(4, 3); n2b = m.newlabel('n2b'); a.bf_lbl(n2b); a.add_imm(1, 11); a.deflabel(n2b)
    a.add_imm(USTRIDE, 5); a.dt(6); a.bf_lbl(l)
    # recorder site
    m.imm32(R_SITE, 4); a.movl_pool('lv_origr', 5); a.mov_imm(5, 6)
    a.movl_pool('lv_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); n3 = m.newlabel('n3'); a.bt_lbl(n3); a.add_imm(1, 9)
    a.deflabel(n3)
    m.imm32(R_SITE, 4); a.movl_pool('lv_ourr', 5); a.mov_imm(3, 6)
    a.movl_pool('lv_eqw', 2); a.jsr(2); a.nop(); a.tst_rr(0, 0); n4 = m.newlabel('n4'); a.bt_lbl(n4)
    m.imm32(R_SITE + 6, 1); a.movl_ld(1, 3); m.imm32(R_OFF, 4); a.add_rr(8, 4); a.cmpeq(4, 3); n5 = m.newlabel('n5')
    a.bf_lbl(n5); a.add_imm(1, 10); a.bra_lbl(n4); a.nop()
    a.deflabel(n5)
    for pk, offs in OLD_PARKS:
        n6 = m.newlabel('n6')
        m.imm32(pk - PARK_OFF + offs['R'], 4); a.add_rr(8, 4); a.cmpeq(4, 3); a.bf_lbl(n6); a.add_imm(1, 11)
        a.deflabel(n6)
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
    m.imm32(HELD_OFF - PARK_OFF, 4); a.add_rr(8, 4)                     # held list: zero, address into the blob
    m.imm32(HADDR_OFF, 1); a.add_rr(8, 1); a.movl_st(4, 1)
    a.mov_imm(0, 0); m.imm32(HELD_N * HELD_SZ // 4, 6)
    l = m.newlabel('hz'); a.deflabel(l)
    a.movl_st(0, 4); a.add_imm(4, 4); a.dt(6); a.bf_lbl(l)
    # v6: playback blob at P + P2_REL, X.TAB / X.GP, its note table zeroed
    a.movl_pool('lv_blob2', 4); m.imm32(P2_REL, 5); a.add_rr(8, 5); m.imm32(len(BLOB2), 6)
    l = m.newlabel('cp2'); a.deflabel(l)
    a.movw_ldinc(4, 0); a.movw_st(0, 5); a.add_imm(2, 5); a.dt(6); a.bf_lbl(l)
    m.imm32(TAB_REL, 4); a.add_rr(8, 4)
    m.imm32(P2_REL + X_OFF + 12, 1); a.add_rr(8, 1); a.movl_st(4, 1)
    m.imm32(GADDR_OFF, 3); a.add_rr(8, 3); a.movl_st_disp(3, 4, 1)
    a.mov_imm(0, 0); m.imm32(TAB_N * TAB_SZ // 4, 6)
    l = m.newlabel('tz'); a.deflabel(l)
    a.movl_st(0, 4); a.add_imm(4, 4); a.dt(6); a.bf_lbl(l)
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
    a.movl_ld(5, 1); a.movl_ld_disp(5, 8, 3); a.add_rr(8, 3); a.movl_st(3, 1); a.add_imm(USTRIDE, 5); a.dt(6); a.bf_lbl(l)
    a.rts(); a.nop()
    m.pool_jump()

    # ---- lv_unhook: literals back first (atomic), then the recorder words (interrupts blocked). Blob stays ----
    a.deflabel('lv_unhook')
    a.movl_pool('lv_units', 5); a.mov_imm(len(UNITS), 6)
    l = m.newlabel('ul'); a.deflabel(l)
    a.movl_ld(5, 1); a.movl_ld_disp(5, 4, 3); a.movl_st(3, 1); a.add_imm(USTRIDE, 5); a.dt(6); a.bf_lbl(l)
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
    for u in UNITS:
        for v in u: a._emit(v & 0xFFFF); a._emit((v >> 16) & 0xFFFF)
    a.deflabel('lv_sig')
    for w in SIGW: a._emit(w)
    a.deflabel('lv_sig2')
    for w in SIGW2: a._emit(w)
    a.deflabel('lv_sig3')
    for w in SIGW3: a._emit(w)
    a.deflabel('lv_sig4')
    for w in SIGW4: a._emit(w)
    a.deflabel('lv_origr')
    for w in ORIG_R: a._emit(w)
    a.deflabel('lv_ourr')
    for w in OUR_R3: a._emit(w)
    a.deflabel('lv_blob')
    for w in BLOB: a._emit(w)
    a.deflabel('lv_blob2')
    for w in BLOB2: a._emit(w)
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
              (VLOCK, 0x884C4500), (ADD_FN, ADD_FN + 0x74)) + \
             tuple((x, x + 4) for x in LITS + [PB_LIT, PSR_LIT] + ADD_LITS)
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
    allowed = {x + d for x in LITS + [LIT_V, LIT_SR, PB_LIT, PSR_LIT] + ADD_LITS for d in (0, 2)} | \
        set(range(R_SITE, R_SITE + 10, 2))
    P2 = P + P2_REL
    assert h.ram_r32(PB_LIT) == P2 + BL2['PB'] and h.ram_r32(PSR_LIT) == P2 + BL2['PSR']
    assert [h.ram_r32(x) for x in ADD_LITS] == [P2 + BL2['PA']] * 3 and h.ram_r32(P2) == MAGIC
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
    # 4c. Mono pad: release the newest level while an older one is still held -> the older one starts again
    PADREC = PROG + 0x18 + 5 * 0xA4 + 0x62
    h.ram_w32(SEQ_OBJ + SEQ_PROG, PROG); e.wr(PADREC, 1, 1)
    HB = h.ram_r32(P + HADDR_OFF); assert HB == (B + HELD_OFF) & 0xDFFFFFFF, hex(HB)
    for k in range(HELD_N * HELD_SZ): e.wr(HB + k, 0, 1)
    def press(p48, L, tagv=3, padv=5):
        e.wr(D + 5, p48 + 1, 1); e.wr(D, L & 0xFF, 1); e.wr(G, 0, 4)
        STK = 0x88340000
        for k in range(6): e.wr(STK + 4 * k, 0xA0 + 16 * p48 + k, 4)
        regs = [0x55550000 + i for i in range(16)]; regs[15] = STK; regs[4] = VOICE_OBJ; regs[1] = padv
        regs[5] = 0x17; regs[6] = tagv
        e.r = regs[:]; e.pc = 0x884B7B5E; e.pr = 0xDEADBEEE; e.maxsteps = 4000
        assert e.run(stop_pc=0x884B7B64), "press did not come back"
    h.ram_w32(VOICE_OBJ + VSERIAL, 2000)
    press(6, 1); press(20, 2)
    ent = lambda i: dict(valid=e.rd(HB + 48 * i, 1), p=e.rd(HB + 48 * i + 1, 1), L=e.rd(HB + 48 * i + 2, 1),
                         pad=e.rd(HB + 48 * i + 3, 1), bank=e.rd(HB + 48 * i + 4, 1), order=e.rd(HB + 48 * i + 8, 4),
                         regs=[e.rd(HB + 48 * i + 12 + 4 * k, 4) for k in range(3)],
                         stk=[e.rd(HB + 48 * i + 24 + 4 * k, 4) for k in range(6)])
    e0, e1 = ent(0), ent(1)
    o0 = e0['order']
    assert (e0['valid'], e0['p'], e0['L'], e0['pad'], e0['bank']) == (1, 6, 1, 6, 0), e0
    assert (e1['valid'], e1['p'], e1['L'], e1['pad'], e1['bank'], e1['order']) == (1, 20, 2, 8, 1, o0 + 1), e1
    assert e0['regs'] == [0x17, 3, 5] and e0['stk'] == [0xA0 + 96 + k for k in range(6)], e0
    press(6, 1); assert ent(0)['order'] == o0 + 2 and ent(2)['valid'] == 0      # same level again: same slot
    h.ram_w32(VOICE_OBJ + VSERIAL, 3000); press(6, 1); press(20, 2)         # 6 -> 3000/3001, 20 -> 3002/3003
    e.wr(S_OBJ + 42 + 6, 100, 1); e.wr(S_OBJ + 30 + 6, 0, 1)                # A07 still held (bank A)
    e.wr(S_OBJ + 42 + 8, 0, 1); e.wr(S_OBJ + 30 + 8, 1, 1)                  # B09 just released
    spec = [(5, 3, 1, 3000, 0), (5, 3, 1, 3001, 0), (5, 3, 1, 3002, 1), (5, 3, 1, 3003, 1)]   # Mono cut A07's
    voices(spec); e.wr(PROBE, 0x99, 4); e.wr(PROBE + 4, 0, 4)
    assert release(21) == [2, 3]
    assert e.rd(PROBE + 4, 4) == 0xA0 + 96 and e.rd(PROBE + 16, 4) == 3 and e.rd(PROBE + 20, 4) == 5 and \
        e.rd(PROBE + 12, 4) == 0x17 and e.rd(PROBE + 8, 4) == VOICE_OBJ, [hex(e.rd(PROBE + k, 4)) for k in range(0, 24, 4)]
    assert e.rd(PROBE, 4) == 1200 and e.rd(G, 4) == 0                       # its octave during the retrigger
    assert h.ram_r32(P + TC_OFF + 4 * 6) == 3004 and e.rd(P + TN_OFF + 6, 1) == 2
    # not retriggered: Poly pad / the older level not held any more / held in another bank
    for setup in (lambda: e.wr(PADREC, 0, 1), lambda: e.wr(S_OBJ + 42 + 6, 0, 1), lambda: e.wr(S_OBJ + 30 + 6, 2, 1)):
        e.wr(PADREC, 1, 1); e.wr(S_OBJ + 42 + 6, 100, 1); e.wr(S_OBJ + 30 + 6, 0, 1); setup()
        h.ram_w32(VOICE_OBJ + VSERIAL, 3000); press(6, 1); press(20, 2)
        voices(spec); e.wr(PROBE + 4, 0, 4)
        assert release(21) == [2, 3] and e.rd(PROBE + 4, 4) == 0
    # v5 (HW 2026-12-22 test 3): the OLDER level released while the newer one still sounds -> nothing restarts
    e.wr(PADREC, 1, 1); h.ram_w32(VOICE_OBJ + VSERIAL, 3000); press(6, 1); press(20, 2)
    e.wr(S_OBJ + 42 + 6, 0, 1); e.wr(S_OBJ + 30 + 6, 0, 1)                  # A07 just released
    e.wr(S_OBJ + 42 + 8, 100, 1); e.wr(S_OBJ + 30 + 8, 1, 1)                # B09 still held (and sounding)
    voices(spec); e.wr(PROBE + 4, 0, 4)
    release(7); assert e.rd(PROBE + 4, 4) == 0, "older level released: the newer one must not restart"
    print("  ok 4c: Mono pad: releasing the newest level starts the newest level still held again (its own args,"
          " octave and voice capture); Poly / not held / other bank / older level released -> no retrigger")

    # 9. v6 playback: PB / PA tag the note-off entry, PSR stops only that note's voices, Mono restarts the older one
    XA = P2 + X_OFF; TABA = h.ram_r32(XA + 12)
    assert TABA == P + TAB_REL and h.ram_r32(XA + 16) == P + GADDR_OFF, (hex(TABA), hex(h.ram_r32(XA + 16)))
    t.stub(PB_FN, lambda s: (s.rts(), s.nop()))
    RING, EV, TRK, FR2, STOPA = 0x88330000, 0x88331000, 0x88332000, 0x88333000, 0x88334000
    def call(pc, regs):
        e.r = regs[:]; e.pc = pc; e.pr = STOPA; e.maxsteps = 60000
        assert e.run(stop_pc=STOPA), hex(pc)
        for i in range(8, 16): assert e.r[i] == regs[i], "r%d changed" % i
    def ring_reset():
        for k in range(0, 256 * 8, 4): e.wr(RING + k, 0xEEEEEEEE, 4)     # stale bytes everywhere, +7 included
        e.wr(RING + 0xB54, 0, 4); e.wr(RING + 0xB58, 0, 4)
    def note(ticks, tag, pad, ser, nv, trk=4, s0=0x21, octv=0, novar=0, pb=True):
        e.wr(EV + 4, trk, 1); e.wr(EV + 7, s0, 1); e.wr(EV + 12, octv & 0xFF, 1); e.wr(TRK + 36, novar, 1)
        for fo, v in ((48, 0x31), (80, 0x32), (12, 0x33), (16, 0x34), (20, 0x35)): e.wr(FR2 + fo, v, 1)
        e.wr(FR2 + 0, 0x41, 4); e.wr(FR2 + 4, 0x42, 4); e.wr(FR2 + 8, 0x43, 4)   # the add's own stack arguments
        regs = [0x77770000 + i for i in range(16)]; regs[4] = RING; regs[15] = FR2; regs[13] = EV; regs[14] = TRK
        h.ram_w32(VOICE_OBJ + VSERIAL, ser)
        if pb: call(h.ram_r32(PB_LIT), regs)
        h.ram_w32(VOICE_OBJ + VSERIAL, ser + nv)                          # the voice trigger started nv voices
        regs[5], regs[6], regs[7] = ticks, tag, pad
        w = e.rd(RING + 0xB58, 4); call(h.ram_r32(ADD_LITS[0]), regs)
        assert e.rd(RING + 0xB58, 4) == (w + 1) & 0xFF
        ent = [e.rd(RING + 8 * w + k, 1) for k in range(8)]
        assert (ent[0] | ent[1] << 8) == ticks and ent[2:7] == [tag, pad, 0x41, 0x42, 0x43], ent
        return w, ent[7]
    def slot(i):
        a = TABA + TAB_SZ * (i - 1)
        return dict(v=e.rd(a, 1), tag=e.rd(a + 1, 1), pad=e.rd(a + 2, 1), r5=e.rd(a + 3, 1),
                    s=[e.rd(a + 4 + k, 1) for k in range(6)], oct=sgn(e.rd(a + 10, 1)), n=e.rd(a + 11, 1),
                    c0=e.rd(a + 12, 4), order=e.rd(a + 16, 4))
    ring_reset()
    w1, id1 = note(50, 3, 5, 1000, 2, s0=0x21, octv=1)
    s1 = slot(1)
    assert id1 == 1 and s1 == dict(v=1, tag=3, pad=5, r5=3, s=[0x21, 0x31, 0x32, 0x33, 0x34, 0x35], oct=1, n=2,
                                   c0=1000, order=s1['order']), s1
    w2, id2 = note(20, 3, 5, 1002, 2, s0=0x22, octv=-1)
    assert id2 == 2 and slot(2)['order'] == s1['order'] + 1 and slot(2)['oct'] == -1 and slot(2)['s'][0] == 0x22
    w3, id3 = note(20, 3, 5, 1004, 2, pb=False); assert id3 == 0               # not via the note player
    w4, id4 = note(20, 3, 5, 1004, 0); assert id4 == 0                         # no voice started
    w5, id5 = note(20, 3, 6, 1004, 1, octv=2, novar=1); assert id5 == 3 and slot(3)['oct'] == 0
    print("  ok 9a: PB + PA: note player notes get an id in entry +7 and a slot (tag, pad, r5, 6 stack bytes, octave,"
          " voice range, order); other adds / no voices -> 0; the OS add writes the rest as before")
    PREC = PROGS + 3 * PROG_SZ + 24 + 5 * 0xA4 + 0x62
    def expire(read, tag=3, pad=5):
        e.wr(RING + 0xB54, read, 4); e.wr(PROBE + 4, 0, 4); e.wr(G, 0x12345, 4)
        regs = [0x88880000 + i for i in range(16)]; regs[4] = VOICE_OBJ; regs[5] = tag; regs[6] = pad
        regs[13] = RING; regs[15] = 0x88342000
        call(h.ram_r32(PSR_LIT), regs)
        return stopped()
    PSPEC = [(5, 3, 1, 1000, 1), (5, 3, 1, 1001, 1), (5, 3, 1, 1002, 1), (5, 3, 1, 1003, 1), (5, 3, 1, 999, 1)]
    e.wr(PREC, 0, 1); voices(PSPEC)
    assert expire(w1) == [0, 1] and e.rd(PROBE + 4, 4) == 0 and slot(1)['v'] == 0     # Poly: only its own voices
    voices(PSPEC); assert expire(w3) == [0, 1, 2, 3, 4]                            # no id: the OS stop (stock)
    # Mono: the newest note ends while an older one still runs -> its voices stop, the older one starts again
    def mono_pair(t1=50):
        ring_reset()
        a, _ = note(50, 3, 5, 1000, 2, s0=0x21, octv=1); b_, _ = note(20, 3, 5, 1002, 2, s0=0x22, octv=-1)
        for k in range(8): e.wr(RING + 16 + k, e.rd(RING + k, 1), 1)        # tick: note 1 survived -> index 2
        e.wr(RING + 16, t1, 2); e.wr(RING + 0xB58, 3, 4)
        return a, b_
    e.wr(PREC, 1, 1)
    mono_pair(); voices([(5, 3, 1, 1000, 0), (5, 3, 1, 1001, 0), (5, 3, 1, 1002, 1), (5, 3, 1, 1003, 1)])
    h.ram_w32(VOICE_OBJ + VSERIAL, 1004)
    assert expire(1) == [2, 3]
    pr = [e.rd(PROBE + k, 4) for k in range(0, 24, 4)]
    assert pr[0] == 1200 and pr[1] & 0xFF == 0x21 and pr[2] == VOICE_OBJ and pr[3:] == [3, 3, 5], [hex(x) for x in pr]
    assert e.rd(G, 4) == 0 and slot(1)['c0'] == 1004 and slot(1)['n'] == 2 and slot(1)['v'] == 1 and slot(2)['v'] == 0
    # Mono: the OLDER note ends first while the newer one sounds -> only its voices, nothing restarts
    ring_reset()
    a, _ = note(20, 3, 5, 1000, 2); b_, _ = note(50, 3, 5, 1002, 2)
    voices(PSPEC[:4]); assert expire(a) == [0, 1] and e.rd(PROBE + 4, 4) == 0 and slot(2)['v'] == 1
    # Mono: the older note has only 1 tick left -> not restarted; another pad's note is never picked
    mono_pair(t1=1); voices(PSPEC[:4]); assert expire(1) == [2, 3] and e.rd(PROBE + 4, 4) == 0
    ring_reset()
    note(50, 3, 6, 1000, 2); note(20, 3, 5, 1002, 2)
    voices(PSPEC[:4]); assert expire(1) == [2, 3] and e.rd(PROBE + 4, 4) == 0
    print("  ok 9b: PSR: a note's end stops only its own voices (Poly: #17 in playback); no id -> OS stop; Mono:"
          " the newest note ending restarts the newest older running note of that pad (its args, octave, new voice"
          " range); older note ending / 1 tick left / other pad -> no restart")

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

    # 6. hooks of the v2 add-on (park B+0x5FE00) and of v3 (B+0x5F800) -> unhooked, then hooked with v4 here
    t.close()
    for pk, offs in OLD_PARKS:
        PO = (B + pk) & 0xDFFFFFFF
        for x in LITS: h.ram_w32(x, PO + offs['T'])
        h.ram_w32(LIT_V, PO + offs['V']); h.ram_w32(LIT_SR, PO + offs['SR'] if 'SR' in offs else VSTOP)
        for k, w in enumerate(OUR_R3): h.ram_w16(R_SITE + 2 * k, w)
        h.ram_w32(R_SITE + 6, PO + offs['R'])
        t.fire(CHECK_EVERY + 1)
        assert h.ram_r32(STATUS) == 2 and lits() == [TRANS] * 4 and h.ram_r32(LIT_V) == TRIG and rsite() == ORIG_R
        assert h.ram_r32(LIT_SR) == VSTOP
        t.fire(CHECK_EVERY + 1)
        assert h.ram_r32(STATUS) == 1 and lits() == [OURS] * 4 and h.ram_r32(LIT_SR) == P + SR_OFF
    h.ram_w32(P + 4, 3); t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 2
    t.fire(CHECK_EVERY + 1); assert h.ram_r32(STATUS) == 1 and h.ram_r32(P + 4) == VERSION
    print("  ok 6: v2 and v3 hooks (old parks) -> unhooked, then hooked with v4; stale blob version -> same")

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
