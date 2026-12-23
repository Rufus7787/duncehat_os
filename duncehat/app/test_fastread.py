"""
test_fastread.py - MIDI Screen v18 fast reads (PEEK7 + HASH) and the sequence cache, against the VIRTUAL MPC.

    python test_fastread.py

Checks:
    1. v18 read = the same sequence as the old v14 read (PEEK 32), with fewer bytes on the wire and two reads in flight
    2. the second read of the same sequence comes from the cache: HASH only, nothing but pointer + header PEEKed
    3. a note changed on the MPC: only the 4 KB piece around it is read again, the result has the new note
    4. a recording made the sequence longer: the pieces before the change come from the cache, the rest is read
    5. the disk cache: a new SeqCache on the same folder (= the app started again) still skips the reading
    6. a wrong cache (other autoload, same number + name) is never used: the hashes differ, everything is read
    7. an older MIDI Screen (no HASH) with a filled cache: the cache can't be checked, so everything is read
"""
import os
import struct
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QStandardPaths
from PySide6.QtWidgets import QApplication

QStandardPaths.setTestModeEnabled(True)
import link as LK
import protocol as P
import seqread as S

app = QApplication(sys.argv)
made = []
_orig_vt = LK.VirtualTransport


class SpyTransport(_orig_vt):
    def __init__(self):
        super().__init__()
        made.append(self.mpc)


LK.VirtualTransport = SpyTransport
fails = []


def wait(cond, secs=10.0, what=""):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.002)
    raise AssertionError("timeout: " + what)


def check(ok, text):
    print(("  ok   " if ok else "  FAIL ") + text)
    if not ok:
        fails.append(text)


L = LK.Link(demo=True)
L.start()
wait(lambda: made and L.version, 5, "link up")
mpc = made[0]
check(L.version == P.FAST_VERSION and L.fast_reads() and L.peek_max == 63, f"virtual MPC answers v{L.version}, peek_max 63")


def big_block(n_notes, seed=0):
    """The demo sequence's header + n_notes notes (tracks 1..6), sorted by tick, end marker."""
    hdr = bytearray(mpc.seq_blk[:S.EV_OFF])
    ev = []
    for i in range(n_notes):
        ev.append(S.event_bytes(i * 12, 1 + (i + seed) % 6, 36 + (i * 7 + seed) % 40, 40 + (i * 13) % 80, 10))
    body = b"".join(ev) + struct.pack("<I12x", S.END)
    blk = hdr + body
    struct.pack_into("<I", blk, 0, len(blk))
    for t in range(1, 7):                                       # tracks in use: recorded on
        blk[S.TRACK_OFF + S.TRACK_SIZE * t + S.USED_OFF] = 1
    return blk


def read(reader):
    res = []
    reader.done.connect(res.append)
    errs = []
    reader.failed.connect(errs.append)
    b0, o0 = mpc.peek_bytes, L.worker.st["overlap"]
    t0 = time.time()
    reader.start()
    wait(lambda: res or errs, 30, "read done")
    reader.done.disconnect(res.append)
    reader.failed.disconnect(errs.append)
    assert not errs, errs
    return res[0], mpc.peek_bytes - b0, L.worker.st["overlap"] - o0, time.time() - t0


def same(a, b):
    return (a["notes"] == b["notes"] and a["tracks"] == b["tracks"] and a["name"] == b["name"]
            and a["ticks"] == b["ticks"] and a["head_raw"] == b["head_raw"])


# 1. old path vs v18
mpc.seq_blk = bytearray(big_block(600))
L.version = 14                                               # the old way: PEEK 32, one at a time, no cache
old_reader = S.SeqReader(L, cache=S.SeqCache())
r_old, b_old, ov_old, _ = read(old_reader)
L.version = P.FAST_VERSION
cache = S.SeqCache()
rd = S.SeqReader(L, cache=cache)
h0 = mpc.hashes
r1, b1, ov1, _ = read(rd)
check(same(r_old, r1) and len(r1["notes"]) == 600, f"1. v18 read = v14 read ({len(r1['notes'])} notes, 6 tracks)")
check(ov_old <= 1 and ov1 > 10, f"1. reads in flight at once: v14 {ov_old} (a LED poll queued just before the switch may overlap), v18 {ov1}")
check(mpc.hashes == h0, "1. first read: nothing to hash")
w14 = (b_old + 31) // 32 * 70
w18 = (b1 + 62) // 63 * 79
check(w18 < 0.62 * w14, f"1. reply bytes on the wire ~{w18} B with v18 vs ~{w14} B with v14 (x{w14 / w18:.2f})")

# 2. same sequence again
h0 = mpc.hashes
r2, b2, _, _ = read(rd)
check(same(r1, r2), "2. second read: same sequence")
check(b2 <= 4 + 2 * S.HEAD_LEN + 4 and mpc.hashes - h0 == 3 + 6,
      f"2. from the cache: {b2} bytes PEEKed (pointer + header twice), {mpc.hashes - h0} hashes (3 x 4 KB events + 6 tracks)")

# 3. one note changed on the MPC (velocity of note 400, in the second 4 KB piece)
at = S.EV_OFF + 16 * 400 + 7
mpc.seq_blk[at] = 127
r3, b3, _, _ = read(rd)
check(r3["notes"][400]["vel"] == 127 and r3["notes"][399] == r1["notes"][399], "3. the changed note is read, the rest kept")
check(b3 <= 4096 + 100, f"3. only its piece read again: {b3} bytes")

# 4. longer sequence (notes added at the end, like an overdub in the last bars)
blk = big_block(700)
blk[at] = 127
mpc.seq_blk = bytearray(blk)
r4, b4, _, _ = read(rd)
check(len(r4["notes"]) == 700 and r4["notes"][400]["vel"] == 127 and r4["notes"][699]["tick"] == 699 * 12,
      "4. longer sequence read right (700 notes)")
check(b4 < 0.5 * 16 * 701, f"4. the unchanged first pieces from the cache: {b4} of {16 * 701} bytes read")

# 5. disk cache survives a restart
folder = tempfile.mkdtemp(prefix="dhsq_")
disk = S.SeqCache(folder)
r5, b5, _, _ = read(S.SeqReader(L, cache=disk))
files = os.listdir(folder)
check(len(files) == 1 and files[0].endswith(".bin"), f"5. one file on disk: {files}")
again = S.SeqCache(folder)                                   # empty memory, same folder
r6, b6, _, _ = read(S.SeqReader(L, cache=again))
check(same(r5, r6) and b6 <= 4 + 2 * S.HEAD_LEN + 4, f"5. after a 'restart': same sequence, {b6} bytes PEEKed")

# 6. a cache entry that doesn't belong to this MPC's sequence (same number + name, other notes)
mpc.seq_blk = bytearray(big_block(700, seed=3))
r7, b7, _, _ = read(S.SeqReader(L, cache=again))
truth, _, _, _ = read(S.SeqReader(L, cache=S.SeqCache()))
check(same(r7, truth) and b7 >= 16 * 701, f"6. wrong cache never used: everything read ({b7} bytes), same as a fresh read")

# 7. MIDI Screen v14 with a filled cache (the bug of the first version: the cached part was skipped, 0 notes)
L.version = 14
r8, b8, _, _ = read(S.SeqReader(L, cache=again))
L.version = P.FAST_VERSION
check(same(r8, truth) and b8 >= 16 * 701, f"7. v14 + filled cache: everything read ({b8} bytes), {len(r8['notes'])} notes")

L.stop()
print("ALL OK" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
