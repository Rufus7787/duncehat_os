#!/usr/bin/env python3
# shdis.py - small SH-2/SH-3 disassembler for the MPC500 OS image (research helper, duncehat 2026-12-23).
# The image is LITTLE-endian 16-bit code (as shemu.py / shasm.py), RAM address = file offset + BASE.
#   python3 shdis.py dis 0x884D4074 [n]        disassemble n instructions (literals resolved, strings shown)
#   python3 shdis.py func 0x884D4074           disassemble from the function start to its last rts (heuristic)
#   python3 shdis.py xref 0x881C3F5C           every mov.l/mov.w @(disp,PC) that loads this constant
#   python3 shdis.py calls 0x884D3E6E          every jsr through a literal = target, and every bsr to it
#   python3 shdis.py str "Load:"               strings in the image (file offset + RAM address) and their xrefs
#   python3 shdis.py start 0x884D40A0          function start search (first mov.l rN,@-r15 / sts.l pr after the previous rts)
# Options: --fw <file> --base <hex>  (mpc1kv2.bin: 0x884F8240, mpc1000_jv316.bin: 0x8842B644)
import sys, struct, re

BASE = 0x8849495C
FW = None

def load(path=None, base=None):
    global FW, BASE
    import os
    if path is None:
        path = os.path.join(os.path.dirname(__file__), '..', '..', 'firmware', 'mpc500.bin')
    FW = open(path, 'rb').read()
    if base is not None: BASE = base
    return FW

def u16(a):
    o = a - BASE
    return struct.unpack_from('<H', FW, o)[0] if 0 <= o < len(FW) - 1 else None
def u32(a):
    o = a - BASE
    return struct.unpack_from('<I', FW, o)[0] if 0 <= o < len(FW) - 3 else None
def inimg(a): return 0 <= a - BASE < len(FW)

def cstr(a, mx=40):
    """printable C string at RAM address a (in the image), or None"""
    o = a - BASE
    if not (0 <= o < len(FW)): return None
    s = b''
    while o < len(FW) and len(s) < mx:
        c = FW[o]
        if c == 0: break
        if c == 0x0a: s += b'\\n'; o += 1; continue        # two-line OS messages ("Insufficient\nMemory !!")
        if c < 0x20 or c > 0x7e: return None
        s += bytes([c]); o += 1
    return s.decode() if len(s) >= 2 else None

def s8(v): return v - 0x100 if v & 0x80 else v
def s12(v): return v - 0x1000 if v & 0x800 else v

CTRL = {0: 'sr', 1: 'gbr', 2: 'vbr', 3: 'ssr', 4: 'spc'}
SYS = {0: 'mach', 1: 'macl', 2: 'pr'}

def dis1(pc):
    """-> (text, info) ; info = dict(lit=, target=, kind=)"""
    w = u16(pc)
    if w is None: return '??', {}
    n = (w >> 8) & 15; m = (w >> 4) & 15; d = w & 0xff; d4 = w & 15; hi = w >> 12
    R = lambda i: 'r%d' % i
    info = {}
    if hi == 0xE: return 'mov #%d,%s' % (s8(d), R(n)), info
    if hi == 0x9:
        a = pc + 4 + d * 2; v = u16(a)
        if v is not None:
            sv = v - 0x10000 if v & 0x8000 else v
            info['lit'] = sv; info['lita'] = a
            return 'mov.w @(0x%X),%s  ; =0x%X (%d)' % (a, R(n), v, sv), info
        return 'mov.w @(0x%X),%s' % (a, R(n)), info
    if hi == 0xD:
        a = (pc & ~3) + 4 + d * 4; v = u32(a)
        info['lit'] = v; info['lita'] = a
        return 'mov.l @(0x%X),%s  ; =0x%08X' % (a, R(n), v if v is not None else 0), info
    if hi == 0x7: return 'add #%d,%s' % (s8(d), R(n)), info
    if hi == 0x6:
        t = ['mov.b @%s,%s', 'mov.w @%s,%s', 'mov.l @%s,%s', 'mov %s,%s', 'mov.b @%s+,%s', 'mov.w @%s+,%s', 'mov.l @%s+,%s',
             'not %s,%s', 'swap.b %s,%s', 'swap.w %s,%s', 'negc %s,%s', 'neg %s,%s', 'extu.b %s,%s', 'extu.w %s,%s',
             'exts.b %s,%s', 'exts.w %s,%s'][d4]
        return t % (R(m), R(n)), info
    if hi == 0x2:
        t = {0: 'mov.b %s,@%s', 1: 'mov.w %s,@%s', 2: 'mov.l %s,@%s', 4: 'mov.b %s,@-%s', 5: 'mov.w %s,@-%s', 6: 'mov.l %s,@-%s',
             7: 'div0s %s,%s', 8: 'tst %s,%s', 9: 'and %s,%s', 0xa: 'xor %s,%s', 0xb: 'or %s,%s', 0xc: 'cmp/str %s,%s',
             0xd: 'xtrct %s,%s', 0xe: 'mulu.w %s,%s', 0xf: 'muls.w %s,%s'}.get(d4)
        if t: return t % (R(m), R(n)), info
    if hi == 0x3:
        t = {0: 'cmp/eq', 2: 'cmp/hs', 3: 'cmp/ge', 4: 'div1', 5: 'dmulu.l', 6: 'cmp/hi', 7: 'cmp/gt', 8: 'sub', 0xa: 'subc',
             0xb: 'subv', 0xc: 'add', 0xd: 'dmuls.l', 0xe: 'addc', 0xf: 'addv'}.get(d4)
        if t: return '%s %s,%s' % (t, R(m), R(n)), info
    if hi == 0x1: return 'mov.l %s,@(%d,%s)' % (R(m), d4 * 4, R(n)), info
    if hi == 0x5: return 'mov.l @(%d,%s),%s' % (d4 * 4, R(m), R(n)), info
    if hi == 0x8:
        if n == 0: return 'mov.b r0,@(%d,%s)' % (d4, R(m)), info
        if n == 1: return 'mov.w r0,@(%d,%s)' % (d4 * 2, R(m)), info
        if n == 4: return 'mov.b @(%d,%s),r0' % (d4, R(m)), info
        if n == 5: return 'mov.w @(%d,%s),r0' % (d4 * 2, R(m)), info
        if n == 8: return 'cmp/eq #%d,r0' % s8(d), info
        if n in (9, 0xb, 0xd, 0xf):
            t = pc + 4 + s8(d) * 2; info['target'] = t; info['kind'] = 'cond'
            return '%s 0x%08X' % ({9: 'bt', 0xb: 'bf', 0xd: 'bt/s', 0xf: 'bf/s'}[n], t), info
    if hi == 0xA:
        t = pc + 4 + s12(w & 0xfff) * 2; info['target'] = t; info['kind'] = 'bra'; return 'bra 0x%08X' % t, info
    if hi == 0xB:
        t = pc + 4 + s12(w & 0xfff) * 2; info['target'] = t; info['kind'] = 'call'; return 'bsr 0x%08X' % t, info
    if hi == 0xC:
        if n == 7:
            a = (pc & ~3) + 4 + d * 4; info['lit'] = a; return 'mova @(0x%X),r0' % a, info
        t = {0: 'mov.b r0,@(%d,gbr)' % d, 1: 'mov.w r0,@(%d,gbr)' % (d * 2), 2: 'mov.l r0,@(%d,gbr)' % (d * 4), 3: 'trapa #%d' % d,
             4: 'mov.b @(%d,gbr),r0' % d, 5: 'mov.w @(%d,gbr),r0' % (d * 2), 6: 'mov.l @(%d,gbr),r0' % (d * 4),
             8: 'tst #0x%X,r0' % d, 9: 'and #0x%X,r0' % d, 0xa: 'xor #0x%X,r0' % d, 0xb: 'or #0x%X,r0' % d,
             0xc: 'tst.b #0x%X,@(r0,gbr)' % d, 0xd: 'and.b #0x%X,@(r0,gbr)' % d, 0xe: 'xor.b #0x%X,@(r0,gbr)' % d,
             0xf: 'or.b #0x%X,@(r0,gbr)' % d}.get(n)
        if t: return t, info
    if hi == 0x0:
        fixed = {0x0008: 'clrt', 0x0018: 'sett', 0x0009: 'nop', 0x000b: 'rts', 0x002b: 'rte', 0x0028: 'clrmac',
                 0x0019: 'div0u', 0x001b: 'sleep', 0x0038: 'ldtlb', 0x0048: 'clrs', 0x0058: 'sets'}
        if w in fixed:
            if w == 0x000b: info['kind'] = 'ret'
            return fixed[w], info
        if d4 == 3 and m == 0: info['kind'] = 'callr'; return 'bsrf %s' % R(n), info
        if d4 == 3 and m == 2: info['kind'] = 'braf'; return 'braf %s' % R(n), info
        if d4 == 0xc: return 'mov.b @(r0,%s),%s' % (R(m), R(n)), info
        if d4 == 0xd: return 'mov.w @(r0,%s),%s' % (R(m), R(n)), info
        if d4 == 0xe: return 'mov.l @(r0,%s),%s' % (R(m), R(n)), info
        if d4 == 4: return 'mov.b %s,@(r0,%s)' % (R(m), R(n)), info
        if d4 == 5: return 'mov.w %s,@(r0,%s)' % (R(m), R(n)), info
        if d4 == 6: return 'mov.l %s,@(r0,%s)' % (R(m), R(n)), info
        if d4 == 7: return 'mul.l %s,%s' % (R(m), R(n)), info
        if d4 == 0xf: return 'mac.l @%s+,@%s+' % (R(m), R(n)), info
        if d4 == 0xa and m in SYS: return 'sts %s,%s' % (SYS[m], R(n)), info
        if d4 == 2 and m in CTRL: return 'stc %s,%s' % (CTRL[m], R(n)), info
        if d4 == 9 and m == 2: return 'movt %s' % R(n), info
    if hi == 0x4:
        key = (m << 4) | d4
        t = {0x00: 'shll', 0x01: 'shlr', 0x04: 'rotl', 0x05: 'rotr', 0x24: 'rotcl', 0x25: 'rotcr', 0x20: 'shal', 0x21: 'shar',
             0x08: 'shll2', 0x09: 'shlr2', 0x18: 'shll8', 0x19: 'shlr8', 0x28: 'shll16', 0x29: 'shlr16', 0x10: 'dt',
             0x11: 'cmp/pz', 0x15: 'cmp/pl', 0x1b: 'tas.b @'}.get(key)
        if t: return '%s%s' % (t + ('' if t.endswith('@') else ' '), R(n)), info
        if key == 0x0b: info['kind'] = 'callr'; return 'jsr @%s' % R(n), info
        if key == 0x2b: info['kind'] = 'jmp'; return 'jmp @%s' % R(n), info
        if d4 == 0xc: return 'shad %s,%s' % (R(m), R(n)), info
        if d4 == 0xd: return 'shld %s,%s' % (R(m), R(n)), info
        if d4 == 0xf: return 'mac.w @%s+,@%s+' % (R(m), R(n)), info
        if d4 == 0xa and m in SYS: return 'lds %s,%s' % (R(n), SYS[m]), info
        if d4 == 2 and m in SYS: return 'sts.l %s,@-%s' % (SYS[m], R(n)), info
        if d4 == 6 and m in SYS: return 'lds.l @%s+,%s' % (R(n), SYS[m]), info
        if d4 == 0xe and m in CTRL: return 'ldc %s,%s' % (R(n), CTRL[m]), info
        if d4 == 7 and m in CTRL: return 'ldc.l @%s+,%s' % (R(n), CTRL[m]), info
        if d4 == 3 and m in CTRL: return 'stc.l %s,@-%s' % (CTRL[m], R(n)), info
    return '.word 0x%04X' % w, info

NAMES = {}      # RAM address -> name (filled by the caller / research scripts)

def ann(v):
    if v is None: return ''
    s = []
    if v in NAMES: s.append(NAMES[v])
    st = cstr(v) if inimg(v) else None
    if st: s.append('"%s"' % st)
    return ('  <' + ' | '.join(s) + '>') if s else ''

def dis(pc, n=40, out=None, regtrack=True):
    """disassemble n instructions from pc; jsr @rN shows the target when rN was loaded from a literal just before"""
    lines = []; last = {}
    for i in range(n):
        t, info = dis1(pc)
        extra = ''
        islit = 'lit' in info and info['lit'] is not None and t.startswith(('mov.l @(0x', 'mova', 'mov.w @(0x'))
        if islit:
            extra = ann(info['lit'])
            mm = re.search(r',r(\d+)', t)
            if mm: last[int(mm.group(1))] = info['lit']
        if 'target' in info: extra = ann(info['target'])
        elif not islit:
            # any other write to rN forgets its literal (so 'jsr @rN' is only annotated when rN surely holds it)
            mm = re.search(r',r(\d+)$', t.split('  ;')[0]) or re.search(r'@r(\d+)\+', t)
            if mm and not t.startswith(('mov.l r', 'mov.w r', 'mov.b r')): last.pop(int(mm.group(1)), None)
            if t.startswith(('jsr', 'bsr')):
                for k in range(8): last.pop(k, None) if k != int((re.findall(r'r(\d+)', t) or [99])[0]) else None
        mm = re.match(r'jsr @r(\d+)', t) or re.match(r'jmp @r(\d+)', t)
        if mm and int(mm.group(1)) in last:
            extra = '  -> 0x%08X%s' % (last[int(mm.group(1))], ann(last[int(mm.group(1))]))
        lines.append('%08X  %04X  %s%s' % (pc, u16(pc) or 0, t, extra))
        pc += 2
    s = '\n'.join(lines)
    if out is None: print(s)
    return s

def func_start(a, maxback=0x2000):
    """walk back to the previous rts (+ delay slot) / literal pool, then forward to the first push (mov.l rN,@-r15 or
    sts.l pr,@-r15). Heuristic: confirm by reading the code."""
    p = a
    while p > a - maxback:
        p -= 2
        if u16(p) == 0x000b:   # rts
            q = p + 4
            # skip padding / literal pool: go forward until a push
            while q <= a:
                w = u16(q)
                if (w & 0xF00F) == 0x2006 and (w & 0x0F00) == 0x0F00: return q   # mov.l rM,@-r15
                if w == 0x4F22: return q                                            # sts.l pr,@-r15
                q += 2
            return None
    return None

def func_end(start, maxlen=0x4000):
    """last rts reachable by straight scan with branch targets (very rough): scan until an rts that no earlier
    branch jumps past"""
    far = start; p = start
    while p < start + maxlen:
        t, info = dis1(p)
        if 'target' in info and info['target'] > far: far = info['target']
        if info.get('kind') == 'ret' and p >= far: return p + 4
        if info.get('kind') in ('bra', 'jmp', 'braf') and p >= far:
            # unconditional jump with nothing after reachable: maybe a tail jump; keep going only if next is code
            pass
        p += 2
    return p

def xref_lit(v):
    """addresses of PC-relative loads (mov.l) whose literal == v"""
    res = []
    for o in range(0, len(FW) - 1, 2):
        w = struct.unpack_from('<H', FW, o)[0]
        if w >> 12 == 0xD:
            pc = o + BASE; a = (pc & ~3) + 4 + (w & 0xff) * 4
            if u32(a) == v: res.append(pc)
        elif w >> 12 == 0x9 and v < 0x10000 or (w >> 12 == 0x9 and v >= 0xFFFF8000):
            pass
    return res

def calls_to(t):
    res = []
    for pc in xref_lit(t):
        # following jsr/jmp within 16 instructions using the same register
        w = u16(pc); rn = (w >> 8) & 15
        for k in range(1, 24):
            q = pc + 2 * k; ww = u16(q)
            if ww is None: break
            if ww == (0x400B | (rn << 8)): res.append((q, 'jsr', pc)); break
            if ww == (0x402B | (rn << 8)): res.append((q, 'jmp', pc)); break
            # register overwritten?
            if (ww >> 12) in (0xD, 0xE, 0x9) and ((ww >> 8) & 15) == rn: break
    for o in range(0, len(FW) - 1, 2):
        w = struct.unpack_from('<H', FW, o)[0]
        if w >> 12 in (0xA, 0xB):
            pc = o + BASE
            if pc + 4 + s12(w & 0xfff) * 2 == t: res.append((pc, 'bsr' if w >> 12 == 0xB else 'bra', None))
    return sorted(res)

def find_str(s):
    res = []; b = s.encode(); o = FW.find(b)
    while o >= 0:
        res.append(o); o = FW.find(b, o + 1)
    return res

def main(argv):
    path = None; base = None
    if '--fw' in argv:
        i = argv.index('--fw'); path = argv[i + 1]; del argv[i:i + 2]
    if '--base' in argv:
        i = argv.index('--base'); base = int(argv[i + 1], 16); del argv[i:i + 2]
    load(path, base)
    cmd = argv[1]
    if cmd == 'dis':
        dis(int(argv[2], 16), int(argv[3]) if len(argv) > 3 else 40)
    elif cmd == 'func':
        a = int(argv[2], 16); s = func_start(a + 2) if len(argv) <= 3 else a
        if s is None: s = a
        e = func_end(s); print('; function 0x%08X .. 0x%08X' % (s, e)); dis(s, (e - s) // 2)
    elif cmd == 'start':
        s = func_start(int(argv[2], 16)); print('0x%08X' % s if s else None)
    elif cmd == 'xref':
        for pc in xref_lit(int(argv[2], 16)):
            s = func_start(pc); print('0x%08X  (func ~0x%08X)' % (pc, s or 0))
    elif cmd == 'calls':
        for q, k, lit in calls_to(int(argv[2], 16)):
            s = func_start(q); print('0x%08X %s (func ~0x%08X)' % (q, k, s or 0))
    elif cmd == 'str':
        for o in find_str(argv[2]):
            # string start
            st = o
            while st > 0 and 0x20 <= FW[st - 1] <= 0x7e: st -= 1
            a = st + BASE; xs = xref_lit(a)
            print('file 0x%X ram 0x%08X "%s" xrefs: %s' % (st, a, cstr(a, 60), ' '.join('0x%08X' % x for x in xs)))

if __name__ == '__main__':
    main(sys.argv)
