#!/usr/bin/env python3
"""shdis - small SH-3 (little-endian) disassembler for MPC500 firmware research, no packages needed.

    python3 sdk/research/trackbar/shdis.py 0x884B05CC [n]        # n instructions from a RAM address (OS 1.31, RAM = file + 0x8849495C)
    python3 sdk/research/trackbar/shdis.py --refs 0x884B0754     # every literal-pool word = that value, and the code loading it
    python3 sdk/research/trackbar/shdis.py --start 0x884B0780    # the function start (first push), see find_start()

Literal loads (mov.l/mov.w @(disp,pc)) show the value, and for a mov.l the string it points at when it is ASCII.
Used by sdk/research/trackbar/osemu.py / track_bar_ops.py (2026-12-23, task I). Checked once against capstone 5 (not needed
to run this) on every halfword of OS 1.31: same instruction and operands for every opcode this decodes; the opcodes
an SH-3 doesn't have (SH-2A / SH-4 / DSP) are printed as '.word'.
"""
import os, sys, struct

HERE = os.path.dirname(os.path.abspath(__file__))
FW = os.environ.get('MPC500_STOCK', os.path.join(HERE, '..', '..', '..', 'firmware', 'mpc500.bin'))
RAMB = 0x8849495C                 # OS 1.31: RAM address = file offset + RAMB (the boot code copies the OS there)

class Img:
    def __init__(self, path=FW, base=RAMB):
        self.d = open(path, 'rb').read(); self.base = base
    def ok(self, a): return 0 <= a - self.base < len(self.d)
    def u16(self, a): o = a - self.base; return struct.unpack_from('<H', self.d, o)[0]
    def u32(self, a): o = a - self.base; return struct.unpack_from('<I', self.d, o)[0]
    def u8(self, a): return self.d[a - self.base]
    def cstr(self, a, mx=40):
        if not self.ok(a): return None
        o = a - self.base; e = self.d.find(b'\0', o, o + mx)
        s = self.d[o:e if e >= 0 else o + mx]
        return s.decode('latin-1') if len(s) >= 2 and all(32 <= c < 127 for c in s) else None

def s8(v): return v - 0x100 if v & 0x80 else v
def s12(v): return v - 0x1000 if v & 0x800 else v

def dis1(w, pc):
    """(text, literal address or None, literal size, branch target or None, kind) for the opcode w at pc.
    kind: 'call' (jsr/bsr/bsrf), 'jump' (bra/jmp/braf), 'cond', 'ret' (rts/rte) or ''."""
    n = (w >> 8) & 15; m = (w >> 4) & 15; d = w & 0xFF; d4 = w & 15; hi = w >> 12
    R = lambda x: 'r%d' % x
    if hi == 0xE: return 'mov #%d,%s' % (s8(d), R(n)), None, 0, None, ''
    if hi == 0x9: a = pc + 4 + d * 2; return 'mov.w @(0x%08X),%s' % (a, R(n)), a, 2, None, ''
    if hi == 0xD: a = ((pc & ~3) + 4 + d * 4); return 'mov.l @(0x%08X),%s' % (a, R(n)), a, 4, None, ''
    if hi == 0x7: return 'add #%d,%s' % (s8(d), R(n)), None, 0, None, ''
    if hi == 0xA: t = pc + 4 + s12(w & 0xFFF) * 2; return 'bra 0x%08X' % t, None, 0, t, 'jump'
    if hi == 0xB: t = pc + 4 + s12(w & 0xFFF) * 2; return 'bsr 0x%08X' % t, None, 0, t, 'call'
    if hi == 0x1: return 'mov.l %s,@(%d,%s)' % (R(m), d4 * 4, R(n)), None, 0, None, ''
    if hi == 0x5: return 'mov.l @(%d,%s),%s' % (d4 * 4, R(m), R(n)), None, 0, None, ''
    if hi == 0x6:
        ops = ['mov.b @%s,%s', 'mov.w @%s,%s', 'mov.l @%s,%s', 'mov %s,%s', 'mov.b @%s+,%s', 'mov.w @%s+,%s',
               'mov.l @%s+,%s', 'not %s,%s', 'swap.b %s,%s', 'swap.w %s,%s', 'negc %s,%s', 'neg %s,%s',
               'extu.b %s,%s', 'extu.w %s,%s', 'exts.b %s,%s', 'exts.w %s,%s']
        return ops[d4] % (R(m), R(n)), None, 0, None, ''
    if hi == 0x2:
        ops = {0: 'mov.b %s,@%s', 1: 'mov.w %s,@%s', 2: 'mov.l %s,@%s', 4: 'mov.b %s,@-%s', 5: 'mov.w %s,@-%s',
               6: 'mov.l %s,@-%s', 7: 'div0s %s,%s', 8: 'tst %s,%s', 9: 'and %s,%s', 0xA: 'xor %s,%s', 0xB: 'or %s,%s',
               0xC: 'cmp/str %s,%s', 0xD: 'xtrct %s,%s', 0xE: 'mulu.w %s,%s', 0xF: 'muls.w %s,%s'}
        if d4 in ops: return ops[d4] % (R(m), R(n)), None, 0, None, ''
    if hi == 0x3:
        ops = {0: 'cmp/eq', 2: 'cmp/hs', 3: 'cmp/ge', 4: 'div1', 5: 'dmulu.l', 6: 'cmp/hi', 7: 'cmp/gt', 8: 'sub',
               0xA: 'subc', 0xB: 'subv', 0xC: 'add', 0xD: 'dmuls.l', 0xE: 'addc', 0xF: 'addv'}
        if d4 in ops: return '%s %s,%s' % (ops[d4], R(m), R(n)), None, 0, None, ''
    if hi == 0x8:
        if n == 0: return 'mov.b r0,@(%d,%s)' % (d4, R(m)), None, 0, None, ''
        if n == 1: return 'mov.w r0,@(%d,%s)' % (d4 * 2, R(m)), None, 0, None, ''
        if n == 4: return 'mov.b @(%d,%s),r0' % (d4, R(m)), None, 0, None, ''
        if n == 5: return 'mov.w @(%d,%s),r0' % (d4 * 2, R(m)), None, 0, None, ''
        if n == 8: return 'cmp/eq #%d,r0' % s8(d), None, 0, None, ''
        if n in (9, 0xB, 0xD, 0xF):
            t = pc + 4 + s8(d) * 2; nm = {9: 'bt', 0xB: 'bf', 0xD: 'bt/s', 0xF: 'bf/s'}[n]
            return '%s 0x%08X' % (nm, t), None, 0, t, 'cond'
    if hi == 0xC:
        if n == 7: a = (pc & ~3) + 4 + d * 4; return 'mova @(0x%08X),r0' % a, None, 0, None, ''
        nm = {0: 'mov.b r0,@(%d,gbr)', 1: 'mov.w r0,@(%d,gbr)', 2: 'mov.l r0,@(%d,gbr)', 3: 'trapa #%d',
              4: 'mov.b @(%d,gbr),r0', 5: 'mov.w @(%d,gbr),r0', 6: 'mov.l @(%d,gbr),r0', 8: 'tst #%d,r0',
              9: 'and #%d,r0', 0xA: 'xor #%d,r0', 0xB: 'or #%d,r0', 0xC: 'tst.b #%d,@(r0,gbr)',
              0xD: 'and.b #%d,@(r0,gbr)', 0xE: 'xor.b #%d,@(r0,gbr)', 0xF: 'or.b #%d,@(r0,gbr)'}[n]
        sc = {1: 2, 2: 4, 5: 2, 6: 4}.get(n, 1)
        return nm % (d * sc), None, 0, None, ''
    if hi == 0x0:
        fixed = {0x0008: 'clrt', 0x0018: 'sett', 0x0009: 'nop', 0x000B: 'rts', 0x002B: 'rte', 0x0028: 'clrmac',
                 0x0019: 'div0u', 0x001B: 'sleep', 0x0038: 'ldtlb', 0x0048: 'clrs', 0x0058: 'sets'}
        if w in fixed: return fixed[w], None, 0, None, ('ret' if w in (0x000B, 0x002B) else '')
        if d4 == 3 and m == 0: return 'bsrf %s' % R(n), None, 0, None, 'call'
        if d4 == 3 and m == 2: return 'braf %s' % R(n), None, 0, None, 'jump'
        if d4 == 3 and m == 8: return 'pref @%s' % R(n), None, 0, None, ''
        if d4 == 4: return 'mov.b %s,@(r0,%s)' % (R(m), R(n)), None, 0, None, ''
        if d4 == 5: return 'mov.w %s,@(r0,%s)' % (R(m), R(n)), None, 0, None, ''
        if d4 == 6: return 'mov.l %s,@(r0,%s)' % (R(m), R(n)), None, 0, None, ''
        if d4 == 7: return 'mul.l %s,%s' % (R(m), R(n)), None, 0, None, ''
        if d4 == 0xC: return 'mov.b @(r0,%s),%s' % (R(m), R(n)), None, 0, None, ''
        if d4 == 0xD: return 'mov.w @(r0,%s),%s' % (R(m), R(n)), None, 0, None, ''
        if d4 == 0xE: return 'mov.l @(r0,%s),%s' % (R(m), R(n)), None, 0, None, ''
        if d4 == 2: return 'stc %s,%s' % (['sr', 'gbr', 'vbr', 'ssr', 'spc'][m] if m < 5 else 'r%d_bank' % (m & 7), R(n)), None, 0, None, ''
        if d4 == 0xA and m < 3: return 'sts %s,%s' % (['mach', 'macl', 'pr'][m], R(n)), None, 0, None, ''
        if d4 == 9 and m == 2: return 'movt %s' % R(n), None, 0, None, ''
    if hi == 0x4:
        k = (m << 4) | d4
        one = {0x00: 'shll', 0x01: 'shlr', 0x04: 'rotl', 0x05: 'rotr', 0x08: 'shll2', 0x09: 'shlr2', 0x10: 'dt',
               0x11: 'cmp/pz', 0x15: 'cmp/pl', 0x18: 'shll8', 0x19: 'shlr8', 0x20: 'shal', 0x21: 'shar', 0x24: 'rotcl',
               0x25: 'rotcr', 0x28: 'shll16', 0x29: 'shlr16', 0x1B: 'tas.b'}
        if k in one: return ('%s @%s' if k == 0x1B else '%s %s') % (one[k], R(n)), None, 0, None, ''
        if k == 0x0B: return 'jsr @%s' % R(n), None, 0, None, 'call'
        if k == 0x2B: return 'jmp @%s' % R(n), None, 0, None, 'jump'
        if d4 == 0xC: return 'shad %s,%s' % (R(m), R(n)), None, 0, None, ''
        if d4 == 0xD: return 'shld %s,%s' % (R(m), R(n)), None, 0, None, ''
        if d4 == 0xF: return 'mac.w @%s+,@%s+' % (R(m), R(n)), None, 0, None, ''
        sr = ['mach', 'macl', 'pr']
        if d4 == 0x2 and m < 3: return 'sts.l %s,@-%s' % (sr[m], R(n)), None, 0, None, ''
        if d4 == 0x6 and m < 3: return 'lds.l @%s+,%s' % (R(n), sr[m]), None, 0, None, ''
        if d4 == 0xA and m < 3: return 'lds %s,%s' % (R(n), sr[m]), None, 0, None, ''
        cr = ['sr', 'gbr', 'vbr', 'ssr', 'spc']
        if d4 == 0xE and m < 5: return 'ldc %s,%s' % (R(n), cr[m]), None, 0, None, ''
        if d4 == 0x7 and m < 5: return 'ldc.l @%s+,%s' % (R(n), cr[m]), None, 0, None, ''
        if d4 == 0x3 and m < 5: return 'stc.l %s,@-%s' % (cr[m], R(n)), None, 0, None, ''
    return '.word 0x%04X' % w, None, 0, None, ''

def line(img, pc):
    w = img.u16(pc); t, la, ls, tg, kind = dis1(w, pc); c = ''
    if la is not None and img.ok(la):
        v = img.u32(la) if ls == 4 else s8(0) + struct.unpack('<h', struct.pack('<H', img.u16(la)))[0]
        c = '  ; = 0x%08X' % (v & 0xFFFFFFFF)
        s = img.cstr(v) if ls == 4 else None
        if s: c += ' "%s"' % s
    return '%08X  %04X  %-34s%s' % (pc, w, t, c), kind

def listing(img, a, n=40, stop_at_rts=False):
    out = []; pc = a; left = None
    for _ in range(n):
        s, kind = line(img, pc); out.append(s); pc += 2
        if left is not None:
            left -= 1
            if left == 0: break
        if stop_at_rts and kind == 'ret': left = 1
    return '\n'.join(out)

def is_push(w): return (w & 0xFF0F) == 0x2F06 or w in (0x4F22, 0x4F12, 0x4F02)   # mov.l rN,@-r15 / sts.l pr|macl|mach

def find_start(img, a, back=0x2000):
    """function start for an address inside it (heuristic, check the listing): the nearest 'rts' before a, then the
    first push after its delay slot (skipping a literal pool). The answer is the FIRST push of the run - the old
    finder could return the 2nd or 3rd push. Returns None if a is not after such a push."""
    pc = (a & ~1) - 2
    while pc > a - back:
        if img.u16(pc) == 0x000B:
            q = pc + 4
            while q <= a and not is_push(img.u16(q)): q += 2
            return q if q <= a else None
        pc -= 2
    return None

def refs(img, val, code_back=0x400):
    """literal-pool words equal to val (4-aligned), and the mov.l @(disp,pc) instructions that load each one"""
    out = []
    d = img.d; b = struct.pack('<I', val & 0xFFFFFFFF); i = d.find(b)
    while i >= 0:
        if i % 4 == 0:
            la = img.base + i; users = []
            for pc in range(max(img.base, la - code_back), la, 2):
                w = img.u16(pc)
                if w >> 12 == 0xD and ((pc & ~3) + 4 + (w & 0xFF) * 4) == la: users.append(pc)
            out.append((la, users))
        i = d.find(b, i + 1)
    return out

if __name__ == '__main__':
    img = Img(); args = sys.argv[1:]
    if args and args[0] == '--refs':
        for la, us in refs(img, int(args[1], 0)):
            print('pool %08X  used by %s' % (la, ' '.join('%08X' % u for u in us) or '-'))
    elif args and args[0] == '--start':
        s = find_start(img, int(args[1], 0))
        if s is None: print('not found')
        else: print('start %08X  (before it: %s | %s)' % (s, dis1(img.u16(s - 4), s - 4)[0], dis1(img.u16(s - 2), s - 2)[0]))
    else:
        a = int(args[0], 0); n = int(args[1], 0) if len(args) > 1 else 40
        print(listing(img, a, n))
