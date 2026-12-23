#!/usr/bin/env python3
"""track_bar_ops - emulator probes of the MPC500 OS 1.31 routines behind the TRACK / SEQ EDIT / PARAMS DO IT
handlers (task I, 2026-12-23). Every routine is the stock OS code, run by sdk/research/trackbar/osemu.py on sequences made by
the OS's own initialiser; each probe prints before -> after and checks the result against a small Python model.

    python3 sdk/research/trackbar/track_bar_ops.py            # all probes (~1 min), ends with ALL OK
    python3 sdk/research/trackbar/track_bar_ops.py -v         # also print every sequence before / after

Findings + MIDI Screen proposal: /home/claude/patches/I-track-bar-ops-findings.md
"""
import sys, struct
from osemu import (OS, SQ, SQ_CURNUM, SQ_CURTRK, CURSEQ, PLAYPTR, CURTREC, PLAYSTATE, LOCKC, SQ_DUMMY, TRK_OFF,
                   TRK_SIZE, ARENA_LO, ARENA_SIZE, EV_OFF, events, bartable, summary)

V = '-v' in sys.argv
# core routines (all verified by disassembly: first instruction = first push; see the findings file)
DEL_BARS, INS_BARS, COPY_BARS, SEQ_LEN = 0x884B35E2, 0x884B33BC, 0x884B2ED6, 0x884B109A
COPY_TRK, DEL_TRK, MOVE_TRK, DEL_ALL_TRK = 0x884B0878, 0x884B1334, 0x884B2CEE, 0x884B1468
TS_FILL, TS_APPLY, TS_TABLE, TS_BAR = 0x884D7AB2, 0x884D7BD8, 0x88496EC8, 0x881C4610
OS_SELECT = 0x884B0710
E_MEM, E_UNUSED, E_BARS = 3, 26, 27

o = OS()

def ok(msg): print('ok  ' + msg)
def notes(b, trk=None): return [(x[0], x[1], x[3]) for x in events(b) if trk is None or x[1] == trk]
def rec(b, t): return b[TRK_OFF + TRK_SIZE * t:TRK_OFF + TRK_SIZE * (t + 1)]
def nums(): return [n for n, _, _ in o.blocks()]
SELB = [TRK_OFF + TRK_SIZE * t + k for t in range(49) for k in (0x22, 0x2B)]
def undo_of(u, b, selected=False):
    """u = b except its number (+0x15 = 100); selected: also except the 2 program bytes per track record that the OS
    select (0x884B0710 -> 0x884B86D6) sets when it makes b the current sequence (program looked up by name)"""
    u, b = bytearray(u), bytearray(b); u[0x15] = b[0x15]
    if selected:
        for k in SELB: u[k] = b[k] = 0
    return u == b

S1_NOTES = [(0, 1, 36), (96, 1, 38), (384, 1, 37), (400, 2, 41), (700, 2, 43), (768, 2, 40), (1152, 1, 42), (1200, 3, 60)]
S2_NOTES = [(0, 3, 50), (384, 3, 51)]

def fixture(cur=1, curtrk=1, extra=(), named=False):
    s1 = bytearray(o.seq(1, bars=4, notes=S1_NOTES))
    if named:                                    # distinct track records (name, +0x10, +0x21, +0x24.. ) to see them move
        for t in range(1, 49):
            r = TRK_OFF + TRK_SIZE * t
            s1[r:r + 16] = ('Name%02d' % t).encode().ljust(16, b'\0'); s1[r + 0x10] = 0x10 + t; s1[r + 0x21] = 0x40 + t
            for k in (0x24, 0x25, 0x26, 0x27, 0x28, 0x2A, 0x2C, 0x2D, 0x2E, 0x2F): s1[r + k] = (k * 7 + t) & 0x7F
    blocks = [bytes(s1), o.seq(2, bars=2, notes=S2_NOTES)] + list(extra)
    o.w16(SQ_CURTRK, curtrk); o.arena(blocks, cur)
    return {n: b for n, _, b in o.blocks()}

def run(name, addr, *regs, stack=()):
    before = {n: b for n, _, b in o.blocks()}
    r0 = o.call(addr, *regs, stack=stack)
    after = {n: b for n, _, b in o.blocks()}
    if V:
        print('-- %s: r0 = %d, %d instructions, GUI stubs %s' % (name, r0, o.steps, o.stub_hits))
        for n in sorted(after): print(summary(after[n], '   after '))
    assert o.r32(LOCKC) == 0, 'lock counter'
    assert not o.stub_hits, ('the core routine called the GUI', o.stub_hits)
    assert o.sr_writes == 0, 'the routine wrote SR (interrupt mask)'
    for n, b in after.items():
        tk = [x[0] for x in events(b)]; assert tk == sorted(tk), ('events out of tick order', n)
    return r0, before, after

def pointers_ok():
    cur = o.r16(SQ_CURNUM); p = o.addr(cur)
    assert o.r32(CURSEQ) == p, (hex(o.r32(CURSEQ)), hex(p))
    trk = o.r16(SQ_CURTRK); assert o.r32(CURTREC) == p + TRK_OFF + TRK_SIZE * trk, 'current track record pointer'

def shift(ns, at, by, cut=None):
    """model: notes with tick >= at move by 'by'; with cut = (lo, hi) the notes in [lo, hi) go away first"""
    out = []
    for t, tr, n in ns:
        if cut and cut[0] <= t < cut[1]: continue
        out.append((t + by if t >= at else t, tr, n))
    return sorted(out, key=lambda x: x[0])

# ---------------------------------------------------------------------------------------------------------------
# 1. DELETE BARS 0x884B35E2(r4 = SQ, r5 = seq, r6 = first bar, r7 = last bar), bars 1-based, inclusive
fixture()
r0, B, A = run('delete bars 2..3', DEL_BARS, SQ, 1, 2, 3)
assert r0 == 0 and nums() == [100, 2, 1], nums()
assert undo_of(A[100], B[1]), 'undo copy (#100) = the old sequence, byte for byte'
assert notes(A[1]) == shift(notes(B[1]), 1152, -768, cut=(384, 1152)), notes(A[1])
assert [x[1:] for x in bartable(A[1])] == [(4, 4), (4, 4)] and struct.unpack_from('<H', A[1], 0x1C)[0] == 2
assert A[2] == B[2] and o.r16(SQ_CURNUM) == 1; pointers_ok()
ok('DELETE BARS 2..3: bars 4 -> 2, notes of bars 2-3 gone, bar 4 moved to bar 2; old version kept as #100 (undo);')
ok('   seq 1 selected afterwards (current = the edited sequence), CURSEQ / track pointer follow the moved block')
fixture(); r0, B, A = run('delete bars 1..4 (all)', DEL_BARS, SQ, 1, 1, 4)
assert r0 == 0 and struct.unpack_from('<H', A[1], 0x1C)[0] == 1 and notes(A[1]) == [x for x in notes(B[1]) if x[0] < 384]
ok('DELETE BARS 1..4 (every bar): bar 1 is kept (first 1 + last >= bars -> first = 2), 1 bar left')
fixture(); r0, B, A = run('delete bars 3..2', DEL_BARS, SQ, 1, 3, 2)
ok('DELETE BARS 3..2 (first > last): r0 %d, bars %d, notes %d -> %d' % (
    r0, struct.unpack_from('<H', A[1], 0x1C)[0], len(notes(B[1])), len(notes(A[1]))))
fixture(); r0, B, A = run('delete bars 4..9', DEL_BARS, SQ, 1, 4, 9)
ok('DELETE BARS 4..9 (last > bars): r0 %d, bars %d, notes %d -> %d' % (
    r0, struct.unpack_from('<H', A[1], 0x1C)[0], len(notes(B[1])), len(notes(A[1]))))
fixture(); r0, B, A = run('delete bars 0..3', DEL_BARS, SQ, 1, 0, 3)
assert r0 == 0 and nums() == [2] and o.r16(SQ_CURNUM) == 1 and o.r32(CURSEQ) == SQ_DUMMY
ok('DELETE BARS first = 0, last = bars - 1: the WHOLE sequence is deleted (and the undo #100 too): first must be >= 1')
fixture(); r0, B, A = run('delete bars unused', DEL_BARS, SQ, 9, 1, 1)
ok('DELETE BARS on unused seq 9: r0 %d, blocks %s, current now %d (the OS selected it)' % (r0, nums(), o.r16(SQ_CURNUM)))

# 2. INSERT BARS 0x884B33BC(SQ, seq, after bar (0 = before bar 1), count, @r15 = num << 8 | den)
fixture()
r0, B, A = run('insert 2 x 3/4 after bar 1', INS_BARS, SQ, 1, 1, 2, stack=[(3 << 8) | 4])
assert r0 == 0 and [x[1:] for x in bartable(A[1])] == [(4, 4), (3, 4), (3, 4), (4, 4), (4, 4), (4, 4)]
assert notes(A[1]) == shift(notes(B[1]), 384, 576) and undo_of(A[100], B[1]); pointers_ok()
ok('INSERT BARS 2 x 3/4 after bar 1: bars 4 -> 6 [4/4 3/4 3/4 4/4 4/4 4/4], later notes +576 ticks, undo #100')
fixture(); r0, B, A = run('insert 1 x 7/8 after bar 0', INS_BARS, SQ, 2, 0, 1, stack=[(7 << 8) | 8])
assert r0 == 0 and [x[1:] for x in bartable(A[2])] == [(7, 8), (4, 4), (4, 4)] and notes(A[2]) == shift(notes(B[2]), 0, 336)
ok('INSERT BARS 1 x 7/8 after bar 0 (= before bar 1) in seq 2: notes +336 ticks, seq 2 becomes current')
fixture(); r0, B, A = run('insert 3 after last', INS_BARS, SQ, 1, 4, 3, stack=[(4 << 8) | 4])
assert r0 == 0 and struct.unpack_from('<H', A[1], 0x1C)[0] == 7 and notes(A[1]) == notes(B[1])
ok('INSERT BARS 3 after bar 4 (= append): bars 7, notes untouched')
fixture(); r0, B, A = run('insert 997 bars', INS_BARS, SQ, 1, 1, 997, stack=[(4 << 8) | 4])
assert r0 == 0 and struct.unpack_from('<H', A[1], 0x1C)[0] == 999
ok('INSERT BARS 997 into 4 bars: clamped, bars = 999, r0 0 (no "Too many bars" from the core routine)')
fixture(); r0, B, A = run('insert after 9', INS_BARS, SQ, 1, 9, 1, stack=[(4 << 8) | 4])
assert r0 == 0 and struct.unpack_from('<H', A[1], 0x1C)[0] == 5 and notes(A[1]) == notes(B[1])
ok('INSERT BARS after bar 9 of a 4-bar sequence: clamped to "after bar 4" (appended)')
fixture(); r0, B, A = run('insert into unused 7', INS_BARS, SQ, 7, 0, 3, stack=[(3 << 8) | 4])
assert r0 == 0 and [x[1:] for x in bartable(A[7])] == [(3, 4)] * 3 and 100 not in A
ok('INSERT BARS 3 x 3/4 into unused seq 7: a new sequence (user default) with exactly those 3 bars, no undo copy')

# 3. COPY BARS 0x884B2ED6(SQ, from seq, to seq, first, @r15 = last, @(4) = after, @(8) = copies)
fixture()
r0, B, A = run('copy bars 1:2..3 -> 2 after 2', COPY_BARS, SQ, 1, 2, 2, stack=[3, 2, 1])
assert r0 == 0 and A[1] == B[1] and undo_of(A[100], B[2], True)
want = sorted(notes(B[2]) + [(t + 768 - 384, tr, n) for t, tr, n in notes(B[1]) if 384 <= t < 1152], key=lambda x: x[0])
assert notes(A[2]) == want, (notes(A[2]), want); pointers_ok()
ok('COPY BARS seq 1 bars 2..3 -> seq 2 after bar 2, 1 copy: seq 2 4 bars, copied notes at bars 3-4, source untouched,')
ok('   undo = old seq 2 (#100), seq 2 (the target) becomes current')
fixture(); r0, B, A = run('copy bars 1:1 -> 2 after 1 x2', COPY_BARS, SQ, 1, 2, 1, stack=[1, 1, 2])
assert r0 == 0 and struct.unpack_from('<H', A[2], 0x1C)[0] == 4
assert notes(A[2]) == sorted([(0, 3, 50)] + [(t + 384 * k, tr, n) for k in (1, 2) for t, tr, n in notes(B[1]) if t < 384]
                             + [(1152, 3, 51)], key=lambda x: x[0])
ok('COPY BARS bar 1 -> seq 2 after bar 1, 2 copies: inserted twice, old bar 2 now bar 4')
fixture(); r0, B, A = run('copy bars 1:1 -> 1 after 4', COPY_BARS, SQ, 1, 1, 1, stack=[1, 4, 1])
assert r0 == 0 and notes(A[1]) == sorted(notes(B[1]) + [(t + 1536, tr, n) for t, tr, n in notes(B[1]) if t < 384], key=lambda x: x[0])
ok('COPY BARS inside one sequence (1 -> 1, bar 1 appended after bar 4): works')
fixture(); r0, B, A = run('copy bars from unused', COPY_BARS, SQ, 9, 2, 1, stack=[1, 0, 1])
assert r0 == E_UNUSED and A == B
ok('COPY BARS from an unused sequence: r0 26 ("Sequence is unused"), nothing changed')
fixture(); r0, B, A = run('copy bars -> unused 5', COPY_BARS, SQ, 1, 5, 1, stack=[2, 0, 1])
ok('COPY BARS seq 1 bars 1..2 -> unused seq 5 after 0: r0 %d, seq 5 made from the user default first: "%s", %d bars'
   % (r0, A[5][4:0x14].split(b'\0')[0].decode(), struct.unpack_from('<H', A[5], 0x1C)[0]))

s3 = o.seq(3, bars=2, notes=[(0, 1, 36)], tsig=[(3, 4), (7, 8)])
o.w16(SQ_CURTRK, 1); o.arena([o.seq(1, bars=4, notes=S1_NOTES), s3], 1)
r0, B, A = run('copy 3/4 + 7/8 bars', COPY_BARS, SQ, 3, 1, 1, stack=[2, 1, 1])
assert r0 == 0 and [x[1:] for x in bartable(A[1])] == [(4, 4), (3, 4), (7, 8), (4, 4), (4, 4), (4, 4)]
ok('COPY BARS carries the time signatures of the copied bars (3/4 + 7/8 inserted after bar 1)')
fixture(); r0, B, A = run('copy bars 300 copies', COPY_BARS, SQ, 1, 1, 1, stack=[4, 4, 300])
assert r0 == 0 and struct.unpack_from('<H', A[1], 0x1C)[0] == 996
ok('COPY BARS 4 bars x 300 copies: clamped to whole copies that fit in 999 bars (996), r0 0')

# 4. SEQUENCE LENGTH 0x884B109A(SQ, now = current bars, new bars): CURRENT sequence only
fixture()
r0, B, A = run('length 4 -> 6', SEQ_LEN, SQ, 4, 6)
assert struct.unpack_from('<H', A[1], 0x1C)[0] == 6 and notes(A[1]) == notes(B[1]) and undo_of(A[100], B[1])
fixture(); r0, B, A = run('length 4 -> 2', SEQ_LEN, SQ, 4, 2)
assert struct.unpack_from('<H', A[1], 0x1C)[0] == 2 and notes(A[1]) == [x for x in notes(B[1]) if x[0] < 768]
fixture(); r0, B, A = run('length 4 -> 4', SEQ_LEN, SQ, 4, 4); assert A == B
ok('SEQUENCE LENGTH (current seq): 4 -> 6 adds 4/4 bars, 4 -> 2 drops the notes from bar 3 on, now == new does nothing;')
ok('   undo #100 made (its result is NOT checked: the edit goes on even without room for the undo copy)')
fixture(); r0, B, A = run('length now wrong', SEQ_LEN, SQ, 2, 3)
ok('SEQUENCE LENGTH with a wrong "now" (2 for a 4-bar seq, new 3): bars stay %d (now < new only appends while bars <'
   % struct.unpack_from('<H', A[1], 0x1C)[0])
ok('   new): r5 must be the real bar count +0x1C')

# 5. TIME SIGNATURE (PARAMS page): fill the page table from the current seq (0x884D7AB2), change one bar, apply
#    0x884D7BD8(current seq): rewrites the bar table bar by bar, notes in a shortened bar's cut-off part are deleted
def tsig(bar, num, den):
    cur = o.r32(CURSEQ); o.call(TS_FILL, cur)
    tab = o.rd(TS_TABLE, 8); o.wr(TS_TABLE + 2 * (bar - 1), bytes([num, den])); o.w16(TS_BAR, bar)
    return tab
for bar, num, den, at, by, cut in ((2, 3, 4, 768, -96, (672, 768)), (2, 5, 4, 768, 96, None), (1, 7, 8, 384, -48, (336, 384))):
    fixture(); tab = tsig(bar, num, den)
    r0, B, A = run('tsig bar %d -> %d/%d' % (bar, num, den), TS_APPLY, o.r32(CURSEQ))
    sig = [x[1:] for x in bartable(A[1])]; want = [(4, 4)] * 4; want[bar - 1] = (num, den)
    assert tab == bytes([4, 4] * 4) and sig == want, (tab, sig)
    assert notes(A[1]) == shift(notes(B[1]), at, by, cut), (notes(A[1]), shift(notes(B[1]), at, by, cut))
    assert undo_of(A[100], B[1])
    start = bartable(A[1])[bar - 1][0]; ev = events(A[1]); i = 0
    while i < len(ev) and ev[i][0] < start: i += 1
    assert o.r32(PLAYPTR) == o.addr(1) + EV_OFF + 16 * i, 'play pointer = first event of the bar (locate 0x884B7D30)'
    ok('TIME SIGNATURE bar %d -> %d/%d: bar table %s, later notes %+d ticks%s, undo #100, play pointer at bar %d'
       % (bar, num, den, ' '.join('%d/%d' % x for x in sig), by, ', note in the cut beat deleted' if cut else '', bar))

# 6. COPY TRACK 0x884B0878(SQ, from track, to track): CURRENT sequence, tracks 1..48
fixture(named=True)
r0, B, A = run('copy track 1 -> 5', COPY_TRK, SQ, 1, 5)
assert r0 == 0 and notes(A[1], 5) == [(t, 5, n) for t, tr, n in notes(B[1], 1)] and notes(A[1], 1) == notes(B[1], 1)
assert rec(A[1], 5) == rec(B[1], 1) and rec(A[1], 1) == rec(B[1], 1) and undo_of(A[100], B[1])
ok('COPY TRACK 1 -> 5: notes copied (merged by tick), the whole 48-byte track record copied too (name, program, flags)')
fixture(); r0, B, A = run('copy track 2 -> 3', COPY_TRK, SQ, 2, 3)
assert notes(A[1], 3) == [(t, 3, n) for t, tr, n in notes(B[1], 2)]
ok('COPY TRACK 2 -> 3: the old notes of track 3 are replaced (not merged)')
fixture(); r0, B, A = run('copy track 7 (empty) -> 3', COPY_TRK, SQ, 7, 3)
assert notes(A[1], 3) == [] and rec(A[1], 3)[0x23] == 0
ok('COPY TRACK from an EMPTY track 7 -> 3: the core routine just wipes track 3 (the TRACK page checks +0x23 first)')
fixture(); r0, B, A = run('copy track 4 -> 4', COPY_TRK, SQ, 4, 4); assert r0 == 0 and A == B
ok('COPY TRACK onto itself: r0 0, nothing done')

# 7. DELETE TRACK 0x884B1334(SQ): the CURRENT track (u16 0x881D3B88)
fixture(curtrk=2, named=True)
r0, B, A = run('delete track 2', DEL_TRK, SQ)
assert notes(A[1], 2) == [] and notes(A[1], 1) == notes(B[1], 1) and rec(A[1], 2) == rec(o.rd(SQ_DUMMY, 0x1C20), 2)
assert all(rec(A[1], t) == rec(B[1], t) for t in range(1, 49) if t != 2) and rec(A[1], 2)[:8] == b'Track02\0'
ok('DELETE TRACK (current = 2): its notes gone, record reset to the "(unused)" block\'s default ("Track02", OFF)')
fixture(curtrk=1, named=True); o.w16(SQ_CURTRK, 3)
r0, B, A = run('delete track 3 via temp current', DEL_TRK, SQ)
o.w16(SQ_CURTRK, 1); o.call(OS_SELECT, SQ, 1); pointers_ok()
assert notes(A[1], 3) == [] and notes(A[1], 2) == notes(B[1], 2)
ok('DELETE TRACK 3 while the MPC is on track 1: write u16 0x881D3B88 = 3, call, put 1 back, OS select -> pointers right')

# 8. TRACK MOVE 0x884B2CEE(SQ, seq, from, to): the track moves to 'to', the ones in between shift by one
fixture(named=True)
r0, B, A = run('track move 1 -> 3', MOVE_TRK, SQ, 1, 1, 3)
assert r0 == 0 and notes(A[1], 3) == [(t, 3, n) for t, tr, n in notes(B[1], 1)]
assert notes(A[1], 1) == [(t, 1, n) for t, tr, n in notes(B[1], 2)] and notes(A[1], 2) == [(t, 2, n) for t, tr, n in notes(B[1], 3)]
assert rec(A[1], 3) == rec(B[1], 1) and rec(A[1], 1) == rec(B[1], 2) and rec(A[1], 2) == rec(B[1], 3)
ok('TRACK MOVE 1 -> 3: track 1 becomes 3, 2 -> 1, 3 -> 2: events renumbered and the 48-byte records moved with them')
fixture(); r0, B, A = run('track move 3 -> 1', MOVE_TRK, SQ, 1, 3, 1)
assert notes(A[1], 1) == [(t, 1, n) for t, tr, n in notes(B[1], 3)] and notes(A[1], 2) == [(t, 2, n) for t, tr, n in notes(B[1], 1)]
fixture(); r0, B, A = run('track move unused', MOVE_TRK, SQ, 9, 1, 2)
assert r0 == E_UNUSED and A == B and o.r16(SQ_CURNUM) == 9
ok('TRACK MOVE 3 -> 1 works the other way; on an unused seq r0 26, nothing changed BUT the OS selected seq 9')

# 9. memory: room for the undo copy (block size + 0x1000) is checked first -> r0 3, nothing changed
def full_fixture():
    small = fixture(); used = sum(len(b) for b in small.values())
    big = bytearray(ARENA_SIZE - used - len(small[1]) - 0x800 - 16); struct.pack_into('<I', big, 0, len(big)); big[0x15] = 50
    return fixture(extra=[bytes(big)])
for name, addr, regs, stack in (('delete bars', DEL_BARS, (SQ, 1, 2, 2), ()), ('insert bars', INS_BARS, (SQ, 1, 1, 1), ((4 << 8) | 4,)),
                                ('copy bars', COPY_BARS, (SQ, 2, 1, 1), (1, 1, 1)), ('copy track', COPY_TRK, (SQ, 1, 5), ()),
                                ('track move', MOVE_TRK, (SQ, 1, 1, 2), ())):
    full_fixture(); r0, B, A = run(name + ' (full)', addr, *regs, stack=stack)
    assert r0 == E_MEM and A == B, (name, r0)
ok('memory nearly full (< block size + 4 KB free): delete / insert / copy bars, copy track, track move return 3, nothing')
ok('   changed and no popup from the core routine (the page handler shows it)')
full_fixture(); r0, B, A = run('length (full)', SEQ_LEN, SQ, 4, 2)
ok('SEQUENCE LENGTH with memory full: r0 %d, edited anyway: bars %d, undo made: %s' % (
    r0, struct.unpack_from('<H', A[1], 0x1C)[0], 100 in A))

# 10. while the sequencer plays (play state 1): the OS select refuses (0x884B0710), the core routines don't check
fixture(cur=2); o.w32(PLAYSTATE, 1)
r0, B, A = run('delete bars seq 1 while playing seq 2', DEL_BARS, SQ, 1, 2, 2)
hit = [n for n in B if n in A and A[n] != B[n]]
ok('PLAYING: delete bars of seq 1 while seq 2 plays -> r0 %d, sequences changed: %s (the PLAYING one, not seq 1!),'
   % (r0, sorted(set(hit) | (set(A) ^ set(B)))))
ok('   blocks moved under the sequencer: MIDI Screen must refuse while playing / recording (like SEQ_OP)')
o.w32(PLAYSTATE, 0)

# 11. time: instructions for one op with ~1 MB of other sequences after the edited one (blocks move)
big = bytearray(0x100000); struct.pack_into('<I', big, 0, len(big)); big[0x15] = 60
fixture(extra=[bytes(big)]); r0, B, A = run('insert bars, 1 MB after', INS_BARS, SQ, 1, 1, 1, stack=[(4 << 8) | 4])
ok('cost: INSERT BARS with 1 MB of other sequences behind it: %d instructions (the undo keeps the old block in place as' % o.steps)
ok('   #100 and appends the edited copy at the end: the 1 MB never moves; deleting an OLD #100 / #101 first does move it)')
ok('every routine above: interrupts never masked (no ldc ..,sr), only the OS lock counter (back to 0), no GUI call')
print('ALL OK')
