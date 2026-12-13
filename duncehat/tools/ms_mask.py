"""
ms_mask.py - EMULATOR ONLY (no MPC): how long does MIDI Screen block interrupts in one go?

Crackle hunt 2026-12-13: on the MPC a 32-byte PEEK reply (70 B) crackled, everything up to ~56 B didn't. In the emulator
that was the longest blocked stretch: 575 instructions vs <= 463. MIDI Screen v12 copies in pieces: <= 168.

    set OPEN500_FIRMWARE=C:\git\duncehat_os\firmware\open500\MPC500.bin
    python ms_mask.py

Builds sdk/MIDISCR.WAV from sdk/addons/wav_midiscreen.py and measures, per situation, the longest stretch with
SR.IMASK = 15. (shemu ignores 'ldc rn,sr', so SR is tracked here; 'stc sr' returns e.srv.)
"""
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "sdk", "addons"))
sys.path.insert(0, os.path.join(HERE, "..", "..", "sdk"))
sys.argv = [sys.argv[0]]
import wav_midiscreen as M
from validate import Harness
out = os.path.join(os.path.dirname(M.__file__), '..', 'MIDISCR.WAV'); M.pg.build_wav(out)
h = Harness(os.path.join(os.path.dirname(M.__file__), '..', 'mpc500_loader.bin')); h.fill_scratch(); e = h.emu
h.ram_w32(M.TXWR, M.TXQ); h.ram_w32(M.TXRD, M.TXQ)
run = [0, 0]                                   # current masked run, longest in this fire
orig = e.step
def step():
    w = e.rd(e.pc, 2)
    orig()
    if w & 0xF0FF == 0x400E: e.srv = e.r[(w >> 8) & 15]          # ldc rn,sr
    if (getattr(e, 'srv', 0) >> 4) & 15 == 15:
        run[0] += 1; run[1] = max(run[1], run[0])
    else: run[0] = 0
e.step = step
budget = [0.0]
def drain(k):
    r = h.ram_r32(M.TXRD); w = h.ram_r32(M.TXWR); i = 0
    while r != w and i < k: r = M.TXQ if r == M.TXQ_END else r + 1; i += 1
    h.ram_w32(M.TXRD, r)
def fire1():
    h.ram_w32(M.FRAMES, (h.ram_r32(M.FRAMES) + 128) & 0xFFFFFFFF); run[1] = 0; h.fire(1)
    budget[0] += 128 * 3125 / 44100; k = int(budget[0]); budget[0] -= k; drain(k); return run[1]
def rx(bs):
    w = h.ram_r32(M.RXWR)
    for b in bs: h.ram_w8(w, b); w = M.RXQ if w == M.RXQ_END else w + 1
    h.ram_w32(M.RXWR, w)
def v(x, n): return [(x >> (7 * i)) & 0x7F for i in range(n)]
h.load_hub(); h.load_wav(out)
for _ in range(60): fire1()
h.ram_w32(M.RXWR, M.RXQ + 100); h.ram_w32(M.MYRD, 0)
for _ in range(10): fire1()
print("app closed, no requests: longest masked stretch %d instr" % max(fire1() for _ in range(700)))
rx([0xF0, 0x7D, 0x18, 3, 0, 0xF7])            # CAPS = app connected -> system views (MPC MODE)
print("app connected (CAPS), no requests: longest %d instr" % max(fire1() for _ in range(700)))
rid = 5
for n in (1, 8, 16, 24, 32):
    worst = 0
    for rep in range(6):
        for _ in range(40): fire1()
        rid = rid % 120 + 1; rx([0xF0, 0x7D, 0x12, rid] + v(0x8837B5AC, 5) + [n, 0xF7])
        worst = max([worst] + [fire1() for _ in range(6)])
    print("PEEK %2d (reply %2d B): longest masked stretch %4d instr" % (n, 6 + 2 * n, worst))
