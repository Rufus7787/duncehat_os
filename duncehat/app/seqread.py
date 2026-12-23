"""
seqread.py - read the sequence that is open on the MPC, READ-ONLY (PEEK only, nothing is written to the MPC).

Memory layout (found with Open500's Grid Seq source + tools/seq_probe.py on the real 500, 2026-12-12):
    *(u32*)0x8847CBC8  address of the current sequence block (format = MPC1000 .SEQ file 1.00)
    block +0x00   u32  block size in bytes
    block +0x04   16 B sequence name
    block +0x1A   u16  1000 on every sequence seen so far: unknown (NOT the tempo, that was a wrong guess)
    block +0x1C   u16  bars
    block +0x20   u16  tempo x 10 (Sequence14: 1608 = 160.8 BPM, confirmed by Rufus 2026-12-12)
    block +0x30        bar table, u32 per bar: start tick (low 24 bits), time signature (high byte, 0x60 = 4/4)
    block +0xFD0       track records, 0x30 bytes each, record i = track i (1..48):
                       +0x00 name (16 B), +0x11 program name (16 B, "OFF" = none), +0x29 bit 7 = muted, bit 6 = in the solo selection
    block +0x1C10      events, 16 bytes each, sorted by tick, ended by tick 0x7FFFFFFF
                       note: u32 tick | u8 track | u8 0x90 | u8 note | u8 velocity | u16 length | u8 ? | u8 12-LEVELS
                       other types seen: 0xF0 = SysEx (stored in chunks) - skipped here

The two halves of this file:
    parse_*()   pure functions: bytes in, Python data out. No MIDI, no Qt -> easy to test.
    SeqReader   asks the MPC for those bytes, one PEEK (max 32 bytes; 63 with MIDI Screen v18) at a time, through Link.
    SeqCache    what was read before; checked with HASH (v18) instead of read again.
"""
import os
import struct

from PySide6.QtCore import QObject, Signal

import protocol as P

CURSEQ = 0x8847CBC8
ARENA_LO, ARENA_HI = 0x881DB59C, 0x881DB59C + 0x1A0000
NAME_OFF, BARS_OFF, TEMPO_OFF, BART_OFF, TRACK_OFF, EV_OFF = 0x04, 0x1C, 0x20, 0x30, 0xFD0, 0x1C10
NUM_OFF = 0x15                   # u8: the block's sequence NUMBER 1..99 (firmware 884B05CC finds sequence n this way)
HEAD_LEN = 0x24                  # header bytes we use (size ... tempo): 2 PEEKs
TRACK_SIZE, TRACKS = 0x30, 48
EV_SIZE, END = 16, 0x7FFFFFFF
TYPE_NOTE = 0x90
MUTE_BIT = 0x80
SOLO_BIT = 0x40                  # +0x29 bit 6: in the MPC's solo selection (TRACK MUTE page, SOLO mode)
SOLO_CNT_OFF, MUTE_CNT_OFF = 0x1E, 0x1F   # header u8s: how many tracks have the solo / mute bit (the OS keeps them)
PEEK_MAX = 32
# Where the fields sit inside one 16-byte note event (see EVENT_FMT): live note edits write only these bytes.
EV_FIELDS = {"tick": (0, 4), "track": (4, 1), "type": (5, 1), "note": (6, 1), "vel": (7, 1), "len": (8, 2),
             "level": (0x0B, 2)}
# "level" = the u16 at +0x0B: low byte = 12 LEVELS tune (+0x0B), high byte = octave (+0x0C, OCTNOTES add-on). The two
# bytes sit side by side, so every edit path that copies / compares / POKEs "level" carries the octave along. A normal
# note has 0 there, so its level is the same small number as before.

# u32 tick, u8 track, u8 type, u8 note, u8 vel, u16 length, u8 extra, u8 level (12 LEVELS tune), 4 bytes "unknown":
# the first is the OCTNOTES octave (+0x0C), the rest always 0 (133,794 notes in Rufus' backups)
EVENT_FMT = "<IBBBBHBB4s"


def cstr(b):
    """bytes up to the first 0 -> text (latin-1 keeps every byte, the MPC only uses plain ASCII anyway)."""
    return bytes(b).split(b"\0")[0].decode("latin-1").strip()


def parse_header(b):
    """First HEAD_LEN bytes of the block -> dict. 'events' = how many events, worked out from the block size."""
    size = struct.unpack_from("<I", b, 0)[0]
    tempo10 = struct.unpack_from("<H", b, TEMPO_OFF)[0]
    return {"size": size,
            "name": cstr(b[NAME_OFF:NAME_OFF + 16]) or "Sequence",
            "bars": max(1, struct.unpack_from("<H", b, BARS_OFF)[0]),
            "tempo": tempo10 / 10 if 300 <= tempo10 <= 3000 else None,
            "events": max(0, (size - EV_OFF) // EV_SIZE - 1)}


# Track record +0x23: 0 on every track of a NEW sequence, 1 once something was recorded on it. While it's 0 the MPC
# skips the track on playback, even with notes in the event list (HW 2026-12-18: the app's notes in a new sequence
# stayed silent; one OVERDUB pass changed only this byte, 0 -> 1, and they played).
USED_OFF = 0x23

# Track program (HW 2026-12-18, Program assign track 02 DJ-Hip_Set -> DRUMS changed exactly these): name at +0x11
# (16 bytes, zero-filled), program number at +0x22 AND a copy at +0x2B. Number = the program's slot in RAM
# (PROG_BASE + n * PROG_STRIDE, same as the PADS panel's index); OFF = name "OFF", number 0.
# Firmware 2026-12-18: picking a track (884B86D6) loads its program BY NAME into the current program
# (0x8847CBF8 / 0x8847CBFC), but only when +0x23 = 1; with 0 it keeps the current program. The OS's own
# Program assign (param 0x20012) first marks the track as used (884B0D84), then writes number + name.
PNAME_OFF, PIDX_OFF, PIDX2_OFF = 0x11, 0x22, 0x2B
PNAME_LEN = 16
PROG_SPAN = (PNAME_OFF, PIDX2_OFF + 1)                 # one guarded write covers 0x11 .. 0x2B (27 bytes)


def program_bytes(raw, name, idx):
    """New bytes for record[0x11:0x2C] with program `name` (number idx), everything else in that span kept."""
    lo, hi = PROG_SPAN
    b = bytearray(raw[lo:hi])
    b[0:PNAME_LEN] = name.encode("latin-1")[:PNAME_LEN].ljust(PNAME_LEN, b"\0")
    b[PIDX_OFF - lo] = idx & 0xFF
    b[PIDX2_OFF - lo] = idx & 0xFF
    if name != "OFF":
        b[USED_OFF - lo] = 1          # like the OS's Program assign (884B0D84): a track with +0x23 = 0 ignores its program
    return bytes(b)


def parse_track(b):
    """One 0x30-byte track record -> dict."""
    return {"name": cstr(b[0:16]), "program": cstr(b[0x11:0x21]), "muted": bool(b[0x29] & MUTE_BIT),
            "soloed": bool(b[0x29] & SOLO_BIT) if len(b) > 0x29 else False,
            "raw_name": bytes(b[0:TNAME_LEN]),                # as stored: a rename checks these are still there
            "type": b[0x24] if len(b) > 0x24 else 0,        # 0 DRUM, 1 MIDI (confirmed on HW)
            "chan": b[0x25] if len(b) > 0x25 else 0,        # MIDI channel, 0 = OFF
            "b22": b[0x22] if len(b) > 0x22 else None,     # program index? (1 = ARUMS2 = program #1, HW 2026-12-18)
            "used": b[USED_OFF] if len(b) > USED_OFF else 1,  # 0 = never recorded on: the MPC doesn't play the track
            "raw": bytes(b[:TRACK_SIZE])}                     # the whole record: guarded writes compare against it


# ---- names and tempo, as the MPC stores them (seen in tools/header*.bin, dumps of the real 500, 2026-12-12)
# Sequence name: block +0x04, at most 10 characters, then a 0 at +0x0E. The bytes after it (+0x0F.. " 1.00") are
#   left over from the "MPC1000 SEQ 1.00" file text: a rename never touches them.
# Track name: record +0x00, 16 bytes, padded with 0 (the program name starts at +0x11).
NAME_MAX = 10                                         # manual: names are up to 10 characters
SNAME_LEN = NAME_MAX + 1                              # the 10 name bytes + the 0 at +0x0E
TNAME_LEN = 16
NAME_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 -_.!#&+()'")
TEMPO_MIN, TEMPO_MAX = 30.0, 300.0                    # manual: 30.0 - 300.0 BPM
BARS_MIN, BARS_MAX = 1, 999                           # manual: sequence length 1 - 999 bars
BAR_TICKS = 4 * 96                                    # a 4/4 bar
SIG_44 = 0x60                                         # bar table: high byte of a 4/4 bar


def bar_entry(k):
    """Bar table entry k (start of bar k+1) as the OS pre-fills it for plain 4/4: start tick | 0x60 << 24."""
    return struct.pack("<I", (SIG_44 << 24) | (k * BAR_TICKS))


def name_problem(text):
    """Why this can't be an MPC name (text for the user), or None when it's fine."""
    if not text.strip():
        return "the name is empty"
    if len(text) > NAME_MAX:
        return f"the MPC allows {NAME_MAX} characters ({len(text)} typed)"
    bad = sorted(set(text) - NAME_CHARS)
    if bad:
        return "the MPC can't show " + " ".join(repr(c) for c in bad)
    return None


def name_bytes(text, size):
    """Name -> the bytes the MPC stores: ASCII, padded with 0 to `size` (so the last byte is always 0)."""
    return text.encode("ascii")[:NAME_MAX].ljust(size, b"\0")


def tempo_bytes(bpm):
    """BPM -> the u16 'tempo x 10' at block +0x20 (rounded to 0.1, kept inside 30.0 - 300.0)."""
    v = round(max(TEMPO_MIN, min(TEMPO_MAX, bpm)) * 10)
    return struct.pack("<H", v)


# 12 LEVELS Tune (HW 2026-12-17, twelve-levels-findings): the note's +0x0B byte is a SIGNED tune offset, 10 per
# semitone: (T + pad - 1) * 10. 0 = no offset (a normal note, or the level that lands on 0). Velo mode stores nothing
# here (only the velocity). The byte can hold -12.8 .. +12.7 semitones; the app's rows go from -12 to +12.
TUNE_MIN, TUNE_MAX = -12, 12
# OCTNOTES add-on (sdk/addons/wav_octnotes.py, HW test pending): the sequencer adds +0x0C (signed, -3..+3) * 12
# semitones on top. Only while its hooks are in does the MPC play that byte, so the app widens the range only then.
OCT_MIN, OCT_MAX = -3, 3
OCT_RANGE = 36                   # the voice engine's own limit: the OS clamps the whole pitch sum to 0..7200 cents
OCT_ACTIVE = False               # set by the SEQ + TRACK page when it sees the hooks (LIT_A points at the 'OCT1' blob)
LIT_A, TRIG, OCT_MAGIC, OCT_W_OFF = 0x884B6550, 0x884C2E1A, b"OCT1", 8


def tune_min():
    """Lowest pitch a note can be written with now: -36 with the OCTNOTES hooks in, else -12."""
    return -OCT_RANGE if OCT_ACTIVE else TUNE_MIN


def tune_max():
    return OCT_RANGE if OCT_ACTIVE else TUNE_MAX


def _s8(b):
    b &= 0xFF
    return b - 256 if b >= 128 else b


def tune_of(level):
    """The note's level (u16 at +0x0B) -> pitch offset in semitones, as the MPC plays it: the tune byte / 10, plus
    octave * 12 when the OCTNOTES hooks are in (the stock OS ignores +0x0C)."""
    t = _s8(level) / 10
    if OCT_ACTIVE:
        t += 12 * max(OCT_MIN, min(OCT_MAX, _s8(level >> 8)))
    return t


def octave_of(level):
    """The raw octave byte (+0x0C) of a level, signed."""
    return _s8(level >> 8)


def tune_byte(semis):
    """Semitones -> level (u16: tune byte + octave byte). Within +-12 the octave stays 0, so such notes play the same
    with or without the add-on; beyond that (only with OCTNOTES) the octave takes whole 12s and the tune byte the rest
    (always within +-12): +13 -> octave 1 + tune 1, -30 -> octave -2 + tune -6."""
    oct_ = 0
    if OCT_ACTIVE and abs(semis) > TUNE_MAX:
        oct_ = int((abs(semis) - TUNE_MAX + 11.999) // 12) * (1 if semis > 0 else -1)
        oct_ = max(OCT_MIN, min(OCT_MAX, oct_))
    v = max(-128, min(127, int(round((semis - 12 * oct_) * 10))))
    return (v & 0xFF) | ((oct_ & 0xFF) << 8)


def tune_label(level):
    """'+3', '−12', '+2.5' for a tuned note, '' for 0 (a normal note)."""
    t = tune_of(level)
    if not t:
        return ""
    s = f"{abs(t):.1f}".rstrip("0").rstrip(".")
    return ("+" if t > 0 else "\u2212") + s


def parse_events(raw):
    """Event bytes -> (notes, skipped). notes = list of dicts; skipped = how many non-note events (SysEx...)."""
    notes, skipped = [], 0
    for off in range(0, len(raw) - EV_SIZE + 1, EV_SIZE):
        tick, track, typ, note, vel, length, _extra, level, rest = struct.unpack_from(EVENT_FMT, raw, off)
        if tick == END:
            break
        if typ != TYPE_NOTE:
            skipped += 1
            continue
        level |= rest[0] << 8                         # +0x0C: OCTNOTES octave (see EV_FIELDS "level")
        notes.append({"tick": tick, "track": track, "note": note, "vel": vel, "len": length, "level": level,
                      "idx": off // EV_SIZE})          # event number: address = block + EV_OFF + EV_SIZE * idx
    return notes, skipped


def event_types(raw):
    """How many events of each non-note type: {0xF0: 34, ...}. 0xF0 = SysEx; other types: still to find out."""
    out = {}
    for off in range(0, len(raw) - EV_SIZE + 1, EV_SIZE):
        tick, _track, typ = struct.unpack_from("<IBB", raw, off)
        if tick == END:
            break
        if typ != TYPE_NOTE:
            out[typ] = out.get(typ, 0) + 1
    return out


def event_ticks(raw):
    """The tick of EVERY event (notes and others), in memory order: event i of the list starts at tick ticks[i].
    Used to turn the MPC's play pointer (an address in this list) into a position."""
    ticks = []
    for (tick,) in struct.iter_unpack("<I12x", raw[:len(raw) // EV_SIZE * EV_SIZE]):
        if tick == END:
            break
        ticks.append(tick)
    return ticks


def event_bytes(tick, track, note, vel, length, level=0):
    """A new 16-byte note event (for MIDI Screen v13 NOTE_ADD). The unknown bytes stay 0, like Open500's Grid Seq
    writes them (its notes play fine on the real MPC)."""
    return struct.pack(EVENT_FMT, tick, track, TYPE_NOTE, note, max(1, min(127, vel)), max(1, min(0xFFFF, length)),
                       0, level & 0xFF, bytes([(level >> 8) & 0xFF, 0, 0, 0]))


# ------------------------------------------------------------------ talking to the MPC
class SeqCache:
    """What SeqReader read last, per sequence: the event list and the track records (raw bytes). Nothing in here is
    trusted by itself: SeqReader asks the MPC for a HASH of each piece (MIDI Screen v18) and uses the cached bytes only
    when the hash matches. So a stale cache (other autoload, edits on the MPC, a recording) only costs a few hashes.

    Key = sequence number + name. Kept in memory; with a folder also on disk (one small file per sequence), so the
    first load after starting the app is fast too."""
    MAGIC = b"DHSQ1"

    def __init__(self, folder=None):
        self.folder = folder
        self.mem = {}

    @staticmethod
    def key(num, name):
        return f"{num:02d}_" + "".join(c if c.isalnum() or c in "-_" else "_" for c in name)[:24]

    def get(self, key):
        """-> {"events": bytes, "tracks": {track: 48 bytes}} or None."""
        if key in self.mem:
            return self.mem[key]
        if not self.folder:
            return None
        try:
            with open(os.path.join(self.folder, key + ".bin"), "rb") as f:
                b = f.read()
            if not b.startswith(self.MAGIC):
                return None
            p = len(self.MAGIC)
            n = struct.unpack_from("<I", b, p)[0]
            p += 4
            ev = b[p:p + n]
            p += n
            tracks = {}
            count, p = b[p], p + 1
            for _ in range(count):                    # per track: its number, then its 0x30-byte record
                tracks[b[p]] = b[p + 1:p + 1 + TRACK_SIZE]
                p += 1 + TRACK_SIZE
            if len(ev) != n or any(len(r) != TRACK_SIZE for r in tracks.values()):
                return None
        except (OSError, IndexError, struct.error):
            return None
        self.mem[key] = {"events": ev, "tracks": tracks}
        return self.mem[key]

    def put(self, key, events, tracks):
        self.mem[key] = {"events": bytes(events), "tracks": {t: bytes(r) for t, r in tracks.items()}}
        if not self.folder:
            return
        b = bytearray(self.MAGIC) + struct.pack("<I", len(events)) + bytes(events) + bytes([len(tracks)])
        for t, r in sorted(tracks.items()):
            b += bytes([t]) + bytes(r)
        try:
            os.makedirs(self.folder, exist_ok=True)
            tmp = os.path.join(self.folder, key + ".tmp")
            with open(tmp, "wb") as f:
                f.write(b)
            os.replace(tmp, os.path.join(self.folder, key + ".bin"))
        except OSError:
            pass                              # only a cache: next time it reads from the MPC again


def default_cache_folder():
    """Documents/duncehatOS/seqcache (next to the app's settings.json)."""
    from PySide6.QtCore import QStandardPaths
    return os.path.join(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation), "duncehatOS", "seqcache")


_CACHES = {}


def cache_for(link):
    """One cache per kind of link: the real MPC gets the disk cache, the virtual one (demo, tests) memory only."""
    real = not getattr(link, "demo", True)
    if real not in _CACHES:
        _CACHES[real] = SeqCache(default_cache_folder() if real else None)
    return _CACHES[real]


class SeqReader(QObject):
    """Reads the current sequence piece by piece. The next piece goes out when a reply is in (two at a time with
    MIDI Screen v18, whose replies overlap on the line), so a button you press in the app meanwhile gets its turn in
    between. Steps: pointer -> header -> events -> records of the tracks in use -> header again -> pointer again.

    MIDI Screen v18: pieces of up to 63 bytes (PEEK7), and every part we have in the cache (SeqCache) is checked with
    a HASH (4 KB of events, or one track record) instead of being read: a sequence seen before loads in a few round
    trips. A part whose hash differs (a note changed on the MPC) is read again, the rest is kept.

        reader = SeqReader(link); reader.done.connect(...); reader.start()
    """
    progress = Signal(int, int)     # bytes read, bytes to read
    done = Signal(dict)             # {"name", "bars", "tempo", "tracks": {n: track}, "notes": [...], "skipped": n}
    failed = Signal(str)

    def __init__(self, link, cache=None):
        super().__init__()
        self.link = link
        self.busy = False
        self.gen = 0                 # bumps on every start(): late replies of an older read are ignored
        self._cache = cache          # None = cache_for(link) (decided at start: the link can switch to demo)
        self.stats = {}              # last read: {"read": bytes PEEKed, "hashed": bytes checked by HASH, "hashes": n}
        link.peek_reply.connect(self._on_reply)

    @property
    def cache(self):
        return self._cache if self._cache is not None else cache_for(self.link)

    def start(self):
        if self.link.recording:
            self.failed.emit("The MPC is recording: stop it first (reading now would put our messages in the sequence).")
            return
        self.gen += 1
        self.busy = True
        self.seq = None
        self.head = None
        self.total = self.got = 0
        self.stats = {"read": 0, "hashed": 0, "hashes": 0}
        fast = bool(getattr(self.link, "fast_reads", lambda: False)())
        self.fast = fast
        self.step = getattr(self.link, "peek_max", PEEK_MAX) if fast else PEEK_MAX
        self.window = 2 if fast else 1
        self.units, self.todo, self.out, self.k = {}, [], 0, 0
        self.ptr = bytearray(4)
        self._phase([self._read(CURSEQ, self.ptr, 0, 4)], self._got_ptr)

    def cancel(self):
        self.gen += 1
        self.busy = False

    # ---- units: one PEEK (or PEEK7) or one HASH each; replies land in a buffer at an offset, in any order ----
    def _read(self, addr, buf, off, n, count=False):
        return {"kind": "read", "addr": addr, "buf": buf, "off": off, "n": n, "count": count}

    def _reads(self, addr, buf, off, n, count=True):
        return [self._read(addr + k, buf, off + k, min(self.step, n - k), count) for k in range(0, n, self.step)]

    def _hash(self, addr, buf, off, cached):
        return {"kind": "hash", "addr": addr, "buf": buf, "off": off, "n": len(cached), "cached": cached}

    def _phase(self, units, then):
        self.todo, self.then = list(units), then
        self._pump()

    def _pump(self):
        while self.busy and self.out < self.window and self.todo:
            u = self.todo.pop(0)
            self.k += 1
            self.units[self.k] = u
            self.out += 1
            tag = f"seq:{self.gen}:{self.k}"
            if u["kind"] == "hash":
                self.link.hash(u["addr"], u["n"], tag)
            else:
                self.link.peek(u["addr"], u["n"], tag)
        if self.busy and not self.out and not self.todo:
            self.units = {}
            self.then()

    def _fail(self, text):
        self.busy = False
        self.failed.emit(text)

    def _on_reply(self, tag, d):
        if not tag.startswith("seq:"):
            return
        _, gen, k = tag.split(":", 2)
        if not self.busy or int(gen) != self.gen or not k.isdigit() or int(k) not in self.units:
            return
        u = self.units.pop(int(k))
        self.out -= 1
        if d.get("timeout"):
            self._fail("The MPC stopped answering while reading the sequence (is MIDI Screen loaded?). Try again.")
            return
        if u["kind"] == "hash":
            self.stats["hashes"] += 1
            if d.get("status") == 0 and d.get("hash") == P.fnv_hash(u["cached"]):
                u["buf"][u["off"]:u["off"] + u["n"]] = u["cached"]
                self.stats["hashed"] += u["n"]
                self._count(u["n"])
            else:                           # changed on the MPC (or refused): read that part
                self.todo += self._reads(u["addr"], u["buf"], u["off"], u["n"])
        else:
            b = bytes(d.get("bytes") or [])[:u["n"]]
            if not b or d.get("refused"):
                self._fail("The MPC sent an empty reply while reading the sequence. Try again.")
                return
            u["buf"][u["off"]:u["off"] + len(b)] = b
            self.stats["read"] += len(b)
            if u["count"]:
                self._count(len(b))
            if len(b) < u["n"]:             # short reply: ask for the rest
                self.todo.insert(0, self._read(u["addr"] + len(b), u["buf"], u["off"] + len(b), u["n"] - len(b),
                                               u["count"]))
        self._pump()

    def _count(self, n):
        self.got += n
        self.progress.emit(self.got, self.total)

    def _can_hash(self, addr):
        return self.fast and not addr & 3 and hasattr(self.link, "hash")

    # ---- the steps ----
    def _got_ptr(self):
        self.seq = struct.unpack("<I", bytes(self.ptr))[0]
        if not ARENA_LO <= self.seq < ARENA_HI:
            self._fail("No sequence selected on the MPC.")
            return
        self.hbuf = bytearray(HEAD_LEN)
        self._phase(self._reads(self.seq, self.hbuf, 0, HEAD_LEN, count=False), self._got_head)

    def _got_head(self):
        self.head_raw = bytes(self.hbuf)
        self.head = parse_header(self.head_raw)
        self.key = SeqCache.key(self.head_raw[NUM_OFF], self.head["name"])
        self.cached = self.cache.get(self.key) or {"events": b"", "tracks": {}}
        n = EV_SIZE * (self.head["events"] + 1)
        self.total = n
        self.evbuf = bytearray(n)
        base, old, units = self.seq + EV_OFF, self.cached["events"], []
        for off in range(0, n, P.HASH_MAX):
            ln = min(P.HASH_MAX, n - off)
            have = max(0, min(ln, len(old) - off)) & ~(EV_SIZE - 1)     # bytes of this piece in the cache
            if not self._can_hash(base + off):
                have = 0                       # no HASH (MIDI Screen < v18): the cache can't be checked, read it all
            if have:
                units.append(self._hash(base + off, self.evbuf, off, old[off:off + have]))
            units += self._reads(base + off + have, self.evbuf, off + have, ln - have) if ln > have else []
        self._phase(units, self._got_events)

    def _got_events(self):
        raw = bytes(self.evbuf)
        self.events_raw = raw
        self.notes, self.skipped = parse_events(raw)
        self.ticks = event_ticks(raw)
        self.types = event_types(raw)
        used = sorted({n["track"] for n in self.notes if 1 <= n["track"] <= TRACKS})
        self.track_list = used
        self.total += TRACK_SIZE * len(used)
        self.tbufs, units = {}, []
        for t in used:
            a = self.seq + TRACK_OFF + TRACK_SIZE * t
            self.tbufs[t] = bytearray(TRACK_SIZE)
            old = self.cached["tracks"].get(t)
            if old and len(old) == TRACK_SIZE and self._can_hash(a):
                units.append(self._hash(a, self.tbufs[t], 0, old))
            else:
                units += self._reads(a, self.tbufs[t], 0, TRACK_SIZE)
        self._phase(units, self._got_tracks)

    def _got_tracks(self):
        self.tracks = {t: parse_track(bytes(b)) for t, b in self.tbufs.items()}
        self.cbuf = bytearray(HEAD_LEN)          # header again at the end: did the sequence change meanwhile?
        self._phase(self._reads(self.seq, self.cbuf, 0, HEAD_LEN, count=False), self._got_check)

    def _got_check(self):
        if bytes(self.cbuf) != self.head_raw:
            self._fail("The sequence changed while it was being read. Read it again.")
            return
        self.ptr2 = bytearray(4)                  # and is the MPC still ON it? (switched mid-read: read the new one)
        self._phase([self._read(CURSEQ, self.ptr2, 0, 4)], self._got_ptr2)

    def _got_ptr2(self):
        # The MPC switched to another sequence while we read this one (the wheel, a loop end with a queued
        # sequence, a click in the list): what we read is right, but no longer what the MPC shows. Read the
        # one it is on now instead of handing out the old one (the grid would show it until the next watch).
        if struct.unpack("<I", bytes(self.ptr2))[0] != self.seq:
            self.start()
            return
        if self.stats["read"] or self.key not in self.cache.mem:
            self.cache.put(self.key, self.events_raw, {t: bytes(b) for t, b in self.tbufs.items()})
        self._finish()

    def _finish(self):
        self.busy = False
        self.done.emit({"name": self.head["name"], "bars": self.head["bars"], "tempo": self.head["tempo"],
                        "tracks": self.tracks, "notes": self.notes, "skipped": self.skipped,
                        "addr": self.seq, "head_raw": self.head_raw, "ticks": self.ticks, "types": self.types})


# ------------------------------------------------------------------ a test sequence (virtual MPC + tests)
def demo_block(note_for_pad):
    """A small MPC-style sequence block: 2 bars, track 1 kick/snare, track 2 hats, track 3 (muted) a 12-LEVELS Tune
    run (-12 .. -1 semitones), track 4 a long note over the bar line, plus one SysEx event that the reader must skip.
    note_for_pad = the program's pad -> note list (48)."""
    kick, snare, hat, perc = (note_for_pad[i] for i in (0, 1, 2, 8))    # A01 KICK_01, A02 SNARE_02, A03, A09
    ev = []
    for bar in range(2):
        t0 = bar * 384
        for q in range(4):
            ev.append((t0 + q * 96, 1, kick if q % 2 == 0 else snare, 120 - 10 * q, 40, 0))
        for e in range(8):
            ev.append((t0 + e * 48 + (3 if e % 2 else 0), 2, hat, 60 + 8 * e, 18, 0))
    for k in range(12):
        ev.append((k * 32, 3, perc, 127, 24, 136 + 10 * k))
    ev.append((288, 4, note_for_pad[10], 100, 300, 0))
    ev.sort(key=lambda e: e[0])
    raw = [struct.pack(EVENT_FMT, t, tr, TYPE_NOTE, n, v, ln, 0, lv, bytes(4)) for t, tr, n, v, ln, lv in ev]
    # junk SysEx at tick 100, in its place by time like on the real MPC (events are always sorted by tick)
    at = next(i for i, e in enumerate(ev) if e[0] > 100)
    raw.insert(at, struct.pack("<IBB10s", 100, 20, 0xF0, bytes([0xF0, 0x7D, 0x12, 0x01]) + bytes(6)))
    body = b"".join(raw)
    body += struct.pack("<I12x", END)
    hdr = bytearray(EV_OFF)
    hdr[NAME_OFF:NAME_OFF + 16] = b"DemoSeq01".ljust(16, b"\0")
    struct.pack_into("<H", hdr, BARS_OFF, 2)
    struct.pack_into("<H", hdr, TEMPO_OFF, 925)
    for i in range((TRACK_OFF - BART_OFF) // 4):
        struct.pack_into("<I", hdr, BART_OFF + 4 * i, (0x60 << 24) | (384 * i))
    for t in range(TRACKS + 1):
        o = TRACK_OFF + TRACK_SIZE * t
        hdr[o:o + 16] = f"Track{t:02d}".encode().ljust(16, b"\0")
        hdr[o + 0x11:o + 0x21] = (b"Demo_Kit" if 1 <= t <= 4 else b"OFF").ljust(16, b"\0")
        hdr[o + 0x29] = MUTE_BIT if t == 3 else 0
        hdr[o + USED_OFF] = 1 if 1 <= t <= 4 else 0              # recorded on (the MPC plays only these)
    blk = hdr + body
    struct.pack_into("<I", blk, 0, len(blk))
    return bytes(blk)
