"""
virtual_mpc.py - a small pretend MPC500 for --demo: answers the Open500 protocol like MIDI Screen v11 does.

It is NOT an emulator of the real OS: it fakes enough screens (main, MODE + pads, LOAD/SAVE lists, SEQUENCE,
TRACK, PARAMS...) to click through the app without the hardware. Text is made up where the real wording is unknown.
"""
import math
import time

import protocol as P

NOTE_CHAR = 0x01            # the tempo note (custom character on the real LCD)

MODE_PAGES = {              # pad (0-based) -> page, from the panel print
    0: "SLIDER", 1: "LOAD", 2: "SAVE", 3: "RECORD", 4: "TRIM", 5: "PROGRAM", 6: "MIDI/SYNC", 7: "OTHER",
    8: "EFFECT", 9: "SEQ EDIT", 10: "STEP EDIT", 11: "SONG",
}
FILES = ["AUTOLOAD.ALL", "DJ-Hip_Set.PGM", "DRUMS2.PGM", "ARUMS2.PGM", "NJEMTOPJDNG.PGM", "Sunny_Set.PGM",
         "Top_Set.PGM", "emptyprogram.PGM", "KICK_01.WAV", "SNARE_02.WAV", "HAT_CL.WAV"]
PADS = ["KICK_01", "SNARE_02", "HAT_CL", "HAT_OP", "CLAP_X", "RIM_09", "TOM_LO", "TOM_HI", "PERC_3", "VOX_HEY",
        "BASS_C1", "STAB_F"] + [""] * 36
OTHER = ["Grid Seq", "Chop Shop", "Pad Mute", "Scale Pads", "Seq Tools", "Master FX"]


def demo_arena():
    """Sequence blocks before the virtual MPC's current sequence (it comes right after them), each a short drum
    pattern on track 1 that fits its own bars, with the track records the OS gives a recorded track (name, program
    Demo_Kit, 'recorded on'); every other track OFF, like demo_block. (number, name, bars, tempo x10, pattern):
    Verse = kick / snare on the beats + an open hat on each bar's 1 (20 events, the tests count them);
    Break = empty; Chorus = kick / snare on the beats + closed hats on the 8ths, all 8 bars.
    (Until 2026-12-23 this filled a fixed 0x1B120 bytes: the Chorus then held 5560 notes, far past its 8 bars.)"""
    import struct
    import seqread as S
    kick, snare, hat, ohat = (P.DEFAULT_NOTES[i] for i in (0, 1, 2, 3))   # pads A01..A04 of Demo_Kit

    def beats(bars, extra):
        ev = []
        for b in range(bars):
            for q in range(4):
                ev.append((b * 384 + q * 96, kick if q % 2 == 0 else snare, 110 if q % 2 == 0 else 100))
            ev += [(b * 384 + t, n, v) for t, n, v in extra]
        return sorted(ev)
    specs = [(3, "Verse", 4, 1200, beats(4, [(0, ohat, 90)])),
             (12, "Break", 1, 900, []),
             (7, "Chorus", 8, 955, beats(8, [(e * 48, hat, 70 + 4 * e) for e in range(8)]))]
    out = bytearray()
    for num, name, bars, tempo10, ev in specs:
        blk = bytearray(S.EV_OFF)
        blk[S.NAME_OFF:S.NAME_OFF + 16] = name.encode().ljust(16, b"\0")
        blk[S.NUM_OFF] = num
        struct.pack_into("<H", blk, S.BARS_OFF, bars)
        struct.pack_into("<H", blk, S.TEMPO_OFF, tempo10)
        for i in range((S.TRACK_OFF - S.BART_OFF) // 4):          # bar table: plain 4/4, like the OS fills it
            struct.pack_into("<I", blk, S.BART_OFF + 4 * i, (0x60 << 24) | (384 * i))
        for t in range(1, S.TRACKS + 1):
            o = S.TRACK_OFF + S.TRACK_SIZE * t
            blk[o:o + 16] = f"Track{t:02d}".encode().ljust(16, b"\0")
            blk[o + 0x11:o + 0x21] = (b"Demo_Kit" if t == 1 and ev else b"OFF").ljust(16, b"\0")
            blk[o + S.USED_OFF] = 1 if t == 1 and ev else 0
        for tick, note, vel in ev:
            blk += struct.pack(S.EVENT_FMT, tick, 1, S.TYPE_NOTE, note, vel, 24, 0, 0, bytes(4))
        blk += struct.pack("<I12x", S.END)
        struct.pack_into("<I", blk, 0, len(blk))
        out += blk
    return bytes(out)


class FakeSynth:
    """The app block of sdk/addons/wav_monosyn.py plus the HUB table that leads to it (addresses like on a real MPC).
    No sound: tests look at .stack (held notes) and .params()."""
    B, SLOT = 0x8FF20000, 2
    S = 0xAFF4F000                       # the add-on's memory (uncached address)

    def __init__(self, name=b"monosynd"):
        self.mem, self.stack, self.log, self.rd = {}, [], [], 0
        self.name = name
        self.opened = self.load = 0
        self.put(0x8848ED34, self.B)
        tab = [b"midiscr1", b"octnotes", name] + [b"\0" * 8] * 13
        for k, n in enumerate(tab):
            self.put(self.B + 0x144 + 4 * k, 1 if k <= self.SLOT else 0)
            self.put(self.B + 0x100 + 0x1C4 + 8 * k, int.from_bytes(n[:4], "little"))
            self.put(self.B + 0x100 + 0x1C8 + 8 * k, int.from_bytes(n[4:], "little"))
        self.put(self.B + 0x100 + 0x384 + 4 * self.SLOT, self.S)
        for i, v in enumerate((0, 80, 50, 20, 5, 40, 1, 2)):
            self.put(self.S + 0x44 + 4 * i, v)
        self.put(self.S + 0x64, 0x314E5953)
        for i in range(8):
            self.put(self.S + 0x6C + 4 * i, 0)
        self.tick()

    def put(self, a, v):
        for i in range(4):
            self.mem[a + i] = v >> 8 * i & 0xFF

    def get(self, a):
        return sum(self.mem.get(a + i, 0) << 8 * i for i in range(4))

    def params(self):
        return [self.get(self.S + 0x44 + 4 * i) for i in range(8)]

    def tick(self):
        """What the add-on does every fire: take the commands (from the last position on), write the status."""
        first = self.rd
        for k in range(8):
            pos = (first + k) % 8
            a = self.S + 0x6C + 4 * pos
            w = self.get(a)
            if not w:
                continue
            self.put(a, 0)
            self.rd = (pos + 1) % 8
            self.log.append(w)
            if w == 0x8002:
                self.opened = 1
            elif not self.hooked():
                continue
            elif w == 0x8001:
                self.stack = []
            else:
                n = w & 0x7F
                self.stack = [x for x in self.stack if x != n] + ([n] if w & 0x100 else [])
        armed = self.params()[7] != 0
        self.put(self.S + 0x68, int(self.hooked()) | armed << 2 | self.opened << 4 | (18 + 9 * bool(self.stack)) << 8
                 | len(self.stack) << 16 | ((self.stack[-1] | 0x80) << 24 if self.stack else 0))

    def hooked(self):
        return bool(self.opened and self.params()[7])


class VirtualMPC:
    def __init__(self):
        self.synth = FakeSynth()         # None = MONOSYN.WAV not loaded (tests)
        self.out = []
        self.seq_counter = 0
        self.seq_num = 1                 # current sequence number (P.CUR_SEQ on the real MPC; MAIN 'Sq:' field)
        self.next_seq = None             # MAIN wheel while playing: queued, like the real 'next sequence'
        self.bar, self.beat = 1, 1
        self.playing = False
        self.rec = self.overdub = False
        self.bank = 0
        self.page = "MAIN"
        self.mem = {}                    # bytes written with POKE
        self.tc_word = (2 << 13) | (50 << 6)     # Timing Correct 1/16, swing 50% (P.TC_WORD)
        self.menu_keys_off = False
        self.field = 1               # MAIN: 0 = bar, 1 = tempo, 2 = sequence
        self.list_pos = 0
        self.shift = False
        self.erase_held = False
        self.track = 1                   # current track 1..48 (P.CUR_TRACK on the real MPC; MAIN screen shows it)
        self.trk_field = 0               # TRACK page cursor: 0 = track number, 1 = program (tests set it)
        self.trk_blink = False           # tests: digits of the track label blanked, like the real LCD mid-blink
        self.trk_pgm = 0                 # how far the program field was turned (tests: must stay 0)
        self.msg_until = 0
        self.msg = None
        self.last_tick = time.perf_counter()
        self.last_screen = None
        self.last_send = 0
        self.wave_sent = False
        self.trim = [800, 4600, 5487]
        # a sequence in "RAM" for the sequence reader (seqread.py), at an address inside the real sequence arena
        import seqread
        self.seq_blk = bytearray(seqread.demo_block(P.DEFAULT_NOTES))
        self.seq_blk[seqread.NUM_OFF] = 1
        # more sequences BEFORE the current one, so the arena is a real chain of blocks (sequences panel):
        # in creation order, not number order, like the OS keeps them
        self.arena_pre = demo_arena()
        self.seq_addr = seqread.ARENA_LO + len(self.arena_pre)
        self.arena_post = b""            # blocks AFTER the open one (new / copied sequences go to the end of the chain)
        self.seq_dummy = False           # True = the MPC is on an unused number (pointer on the OS's empty template)
        self.usb_on = False                      # USB_OP (v16): LOAD page Type = USB
        self.ls_mode = 0                         # LOAD page function 0 Load .. 3 USB
        self.ms_version = P.FAST_VERSION         # MIDI Screen version it answers to PING (tests set 14 for the old path)
        self.hashes = 0                          # HASH requests answered (tests: the cache checks instead of reading)
        self.peek_bytes = 0                      # bytes sent back by PEEK / PEEK7 (tests: how much was read)
        self.solo_switch = 0             # P.SOLO_SWITCH: the OS sets it when TRACK MUTE opens in SOLO mode, clears it
        self.redraws = 0                 # TRACK_OP page redraws (tests)
        self.tempo = 92.0                # lives in the sequence header (+0x20, x10), like on the real MPC
        self.play_t0 = None
        # program #0 in "RAM", laid out like the real one (progedit.py / tools/prog_probe.py)
        prog = bytearray(P.PROG_STRIDE)
        for p, name in enumerate(PADS):
            o = 0x18 + p * 0xA4
            prog[o:o + 16] = name.encode()[:16].ljust(16, b"\0")
            prog[o + 0x11] = 100                                   # layer 1 level
            prog[o + 0x66], prog[o + 0x67], prog[o + 0x6B], prog[o + 0x72] = 0, 5, 100, 100
        prog[P.PAD_TO_NOTE:P.PAD_TO_NOTE + 48] = bytes(P.DEFAULT_NOTES[:48])
        prog[4:20] = b"Demo_Kit".ljust(16, b"\0")
        for p in range(48):
            prog[0x18 + p * 0xA4 + 0x71] = 1                      # filter type: lowpass
            prog[0x18 + p * 0xA4 + 0x90] = 50                     # pan: centre
        self.prog = prog                 # program #0; add_program() appends more right after it (like the real RAM)

    def used_seqs(self):
        """Numbers that have a block (= not 'unused')."""
        import seqread as S
        return {b[S.NUM_OFF] for b in self.blocks()}

    # ---- the chain of sequence blocks (MIDI Screen v14 SEQ_OP changes it, like the OS's own routines)
    @staticmethod
    def _split(raw):
        out, o = [], 0
        while o + 4 <= len(raw):
            size = int.from_bytes(raw[o:o + 4], "little")
            if not size:
                break
            out.append(bytearray(raw[o:o + size]))
            o += size
        return out

    def blocks(self):
        """All blocks in memory order (the open one included, unless the MPC is on an unused number)."""
        return self._split(self.arena_pre) + ([] if self.seq_dummy else [self.seq_blk]) + self._split(self.arena_post)

    def _poke_arena(self, a, v):
        """A POKE into a block before / after the open one (the open one is handled before this). True = done."""
        import seqread as S
        pre_lo = S.ARENA_LO
        if pre_lo <= a < pre_lo + len(self.arena_pre):
            b = bytearray(self.arena_pre)
            b[a - pre_lo] = v
            self.arena_pre = bytes(b)
            return True
        post_lo = pre_lo + len(self.arena_pre) + (0 if self.seq_dummy else len(self.seq_blk))
        if post_lo <= a < post_lo + len(self.arena_post):
            b = bytearray(self.arena_post)
            b[a - post_lo] = v
            self.arena_post = bytes(b)
            return True
        return False

    def arena_bytes(self):
        return b"".join(bytes(b) for b in self.blocks())

    def _select(self, num, blocks=None):
        """Like the OS's select 884B0710: the sequence pointer goes to the block numbered num (or the empty template)."""
        import struct
        import seqread as S
        blocks = self.blocks() if blocks is None else blocks
        i = next((k for k, b in enumerate(blocks) if b[S.NUM_OFF] == num), None)
        if i is None:
            self.arena_pre, self.arena_post = b"".join(bytes(b) for b in blocks), b""
            empty = bytearray(S.EV_OFF) + struct.pack("<I12x", S.END)
            struct.pack_into("<I", empty, 0, len(empty))
            struct.pack_into("<H", empty, S.BARS_OFF, 2)
            for k in range((S.EV_OFF - S.BART_OFF) // 4):
                struct.pack_into("<I", empty, S.BART_OFF + 4 * k, (0x60 << 24) | (k * 384))
            self.seq_blk, self.seq_addr, self.seq_dummy = empty, P.SEQ_DUMMY, True
        else:
            self.arena_pre = b"".join(bytes(b) for b in blocks[:i])
            self.arena_post = b"".join(bytes(b) for b in blocks[i + 1:])
            self.seq_blk, self.seq_dummy = bytearray(blocks[i]), False
            self.seq_addr = S.ARENA_LO + len(self.arena_pre)
        self.seq_num = num

    def unique_name(self, name, blocks):
        """Like the OS (884B0C14 -> 884B93A6): while another sequence has this name, bump the number at its end
        (HW: copy of Sequence01 -> Sequence04 when 02, 03 exist). A name without digits: '2' added (a guess: not
        seen on the MPC yet)."""
        import re
        import seqread as S
        taken = {bytes(b[S.NAME_OFF:S.NAME_OFF + 16]).split(b"\0")[0].decode("latin-1") for b in blocks}
        while name in taken:
            m = re.search(r"(\d+)$", name)
            name = (name[:m.start()] + str(int(m.group(1)) + 1).zfill(len(m.group(1)))) if m else name + "2"
            name = name[:S.NAME_MAX]
        return name

    def usb_op(self, body):
        """MIDI Screen v16 USB_OP -> (status, flags). Same checks as the add-on (usb_subs): only on the LOAD page
        (the real MPC's LOAD and SAVE are one page object), ENTER only when off, EXIT only in USB mode."""
        if len(body) != 5 or body[4] != P.chk(body, 1, 4):
            return 3, 0
        op, load = body[3], self.page in ("LOAD", "SAVE")
        if op == P.UOP_ENTER:
            if not load:
                st = P.USB_NOT_LOAD_PAGE
            elif self.ls_mode == 3 or self.usb_on:
                st = P.USB_ALREADY
            else:
                self.ls_mode, self.usb_on, st = 3, True, 0
                self.flash("USB<===>MPC500 !!")
        elif op == P.UOP_EXIT:
            if not load:
                st = P.USB_NOT_LOAD_PAGE
            elif self.ls_mode != 3:
                st = P.USB_ALREADY
            else:
                self.ls_mode, self.usb_on, st = 0, False, 0
        elif op == P.UOP_STATUS:
            st = 0
        else:
            return 3, 0
        flags = (P.USB_F_ON if self.usb_on else 0) | P.USB_F_CABLE | (P.USB_F_LOADPAGE if load else 0)
        return st, flags

    def track_op(self, body):
        """MIDI Screen v15 TRACK_OP -> (status, bits). Same checks as the add-on (trk_subs) and the OS setters
        0x884BC05E / 0x884BC0BA: bit 7 / bit 6 of track +0x29 plus the counters at +0x1F / +0x1E (only when the
        bit really changes), the solo switch, then a redraw of the current page."""
        import seqread as S
        if len(body) != 7 or P.chk(body, 1, 6) != body[6]:
            return P.NOTE_BAD, 0
        op, t, val = body[3:6]
        if val > 1:
            return P.NOTE_BAD, 0
        if self.seq_dummy:
            return P.SEQ_EMPTY, 0
        blk = self.seq_blk
        if op in (P.TOP_MUTE, P.TOP_SOLO):
            if not 1 <= t <= 48:
                return P.NOTE_BAD, 0
            off = S.TRACK_OFF + S.TRACK_SIZE * t + 0x29
            bit, cnt = (0x80, S.MUTE_CNT_OFF) if op == P.TOP_MUTE else (0x40, S.SOLO_CNT_OFF)
            if bool(blk[off] & bit) != bool(val):
                blk[off] ^= bit
                blk[cnt] = (blk[cnt] + (1 if val else -1)) & 0xFF
        elif t:
            return P.NOTE_BAD, 0
        elif op == P.TOP_SWITCH:
            self.solo_switch = val
        elif op != P.TOP_REDRAW or val:
            return P.NOTE_BAD, 0
        self.redraws += 1
        if self.page == "MUTE":                  # the OS redraws the page: the row shows the records now
            self.mute_row = None
        self.screen(force=True)
        if op in (P.TOP_MUTE, P.TOP_SOLO):
            return P.NOTE_OK, blk[S.TRACK_OFF + S.TRACK_SIZE * t + 0x29] >> 6
        return P.NOTE_OK, 0

    def seq_op(self, body):
        """MIDI Screen v14 SEQ_OP -> (status, current number). Same checks, same order as the add-on (seq_subs)."""
        import struct
        import seqread as S
        cur = self.seq_num
        if len(body) != 8 or P.chk(body, 1, 7) != body[7]:
            return P.NOTE_BAD, cur
        if self.playing or self.rec or self.overdub:
            return P.NOTE_PLAYING, cur
        op, a, b, sel = body[3:7]
        if not (1 <= a <= 99 and 1 <= sel <= 99):
            return P.NOTE_BAD, cur
        blocks = self.blocks()
        num = lambda x: x[S.NUM_OFF]
        used = {num(x) for x in blocks}
        free = (S.ARENA_HI - S.ARENA_LO) - sum(len(x) for x in blocks) - 4
        if op == P.OP_NEW:
            if a in used:
                return P.SEQ_USED, cur
            if free <= P.SEQ_NEW_SIZE:
                return P.NOTE_FULL, cur
            nb = bytearray(S.EV_OFF) + struct.pack("<I12x", S.END)     # the user-default sequence (2 bars, 120.0)
            struct.pack_into("<I", nb, 0, len(nb))
            nb[S.NAME_OFF:S.NAME_OFF + 16] = self.unique_name(f"Sequence{a:02d}", blocks).encode().ljust(16, b"\0")
            nb[S.NUM_OFF] = a
            struct.pack_into("<H", nb, S.BARS_OFF, 2)
            struct.pack_into("<H", nb, S.TEMPO_OFF, 1200)
            for k in range((S.TRACK_OFF - S.BART_OFF) // 4):
                struct.pack_into("<I", nb, S.BART_OFF + 4 * k, (0x60 << 24) | (k * 384))
            blocks.append(nb)
        elif op in (P.OP_COPY, P.OP_COPY_OVER):
            if a not in used:
                return P.SEQ_EMPTY, cur
            if not 1 <= b <= 99 or a == b:
                return P.NOTE_BAD, cur
            if b in used and op != P.OP_COPY_OVER:
                return P.SEQ_USED, cur
            src = next(x for x in blocks if num(x) == a)
            if len(src) >= free + 4:
                return P.NOTE_FULL, cur
            blocks = [x for x in blocks if num(x) not in (100, 101, b)]
            cp = bytearray(src)
            cp[S.NUM_OFF] = b
            nm = bytes(src[S.NAME_OFF:S.NAME_OFF + 16]).split(b"\0")[0].decode("latin-1")
            cp[S.NAME_OFF:S.NAME_OFF + 16] = self.unique_name(nm, blocks).encode().ljust(16, b"\0")
            blocks.append(cp)
        elif op == P.OP_DELETE:
            if a not in used:
                return P.SEQ_EMPTY, cur
            blocks = [x for x in blocks if num(x) not in (100, 101, a)]
        else:
            return P.NOTE_BAD, cur
        self._select(sel, blocks)
        return P.NOTE_OK, self.seq_num

    def _queue_step(self, delta):
        """Like the OS's 884B8620: from the queued one (else the playing one), go |delta| USED sequences that way;
        empty numbers are skipped, nothing further that way = stays."""
        used = self.used_seqs()
        v = self.next_seq or self.seq_num
        d = 1 if delta > 0 else -1
        for _ in range(abs(delta)):
            ahead = sorted((u for u in used if (u - v) * d > 0), key=lambda u: abs(u - v))
            if not ahead:
                break
            v = ahead[0]
        self.next_seq = v if v != self.seq_num else None

    def add_program(self, name, pad_notes):
        """Another program in RAM (index = how many there were), with its own name and pad -> note table."""
        prog = bytearray(P.PROG_STRIDE)
        prog[4:20] = name.encode()[:16].ljust(16, b"\0")
        prog[P.PAD_TO_NOTE:P.PAD_TO_NOTE + 48] = bytes(pad_notes[:48])
        self.prog += prog
        return len(self.prog) // P.PROG_STRIDE - 1

    # ---------------------------------------------------------------- io
    def take_output(self):
        o, self.out = self.out, []
        return o

    def sysex(self, body):
        self.out.append([0xF0] + list(body) + [0xF7])

    def receive(self, raw):
        if raw[0] == 0xF0:
            body = raw[1:-1]
            if len(body) < 3 or body[0] != P.OPEN500:
                return
            cmd, rid = body[1], body[2]
            if cmd == P.EVENT:
                self.on_event(P.num7(body, 3, 2), P.num7(body, 5, 2), P.num7(body, 7, 5))
                self.sysex([P.OPEN500, P.EVENT_R, rid])
            elif cmd == P.PING:
                self.sysex([P.OPEN500, P.PONG, rid, self.ms_version])
            elif cmd == P.CAPS:
                b = [P.OPEN500, P.CAPS_R, rid, 1, 3, 7, 1, 10, 1, 11, 1]
                self.sysex(b + [P.chk(b, 1, len(b))])
                self.publish_views()
            elif cmd == P.POKE:
                addr, n = P.num7(body, 3, 5), body[8]
                nib = body[9:9 + 2 * n]
                for k in range(n):
                    v = (nib[2 * k] << 4) | nib[2 * k + 1]
                    if self.seq_addr <= addr + k < self.seq_addr + len(self.seq_blk):
                        self.seq_blk[addr + k - self.seq_addr] = v      # writes into the sequence (mute...)
                    elif self._poke_arena(addr + k, v):
                        pass                                            # another sequence's block (Fix tempo...)
                    elif P.TC_WORD <= addr + k < P.TC_WORD + 2:
                        sh = 8 * (addr + k - P.TC_WORD)
                        self.tc_word = (self.tc_word & ~(0xFF << sh)) | (v << sh)
                    elif P.PROG_BASE <= addr + k < P.PROG_BASE + len(self.prog):
                        self.prog[addr + k - P.PROG_BASE] = v           # writes into program #0 (pad panel)
                    elif self.synth and addr + k in self.synth.mem:
                        self.synth.mem[addr + k] = v
                    else:
                        self.mem[addr + k] = v
                if self.synth:
                    self.synth.tick()
                if addr == P.INPUT_OBJ + P.IN_CANCEL_ON:
                    self.menu_keys_off = True
                self.sysex([P.OPEN500, P.POKE_R, rid])
            elif cmd == P.USB_OP and self.ms_version >= P.USBOPS_VERSION:
                st, flags = self.usb_op(body)
                b = [P.OPEN500, P.USB_OP_R, rid, st, flags, self.ls_mode & 0x7F]
                self.sysex(b + [P.chk(b, 1, len(b))])
            elif cmd == P.TRACK_OP and self.ms_version >= P.TRACKOPS_VERSION:
                st, bits = self.track_op(body)
                b = [P.OPEN500, P.TRACK_OP_R, rid, st, bits, self.solo_switch & 0x7F]
                self.sysex(b + [P.chk(b, 1, len(b))])
            elif cmd == P.SEQ_OP:
                st, cur = self.seq_op(body)
                b = [P.OPEN500, P.SEQ_OP_R, rid, st, cur & 0x7F]
                self.sysex(b + [P.chk(b, 1, len(b))])
            elif cmd in (P.NOTE_ADD, P.NOTE_DEL, P.NOTE_MOVE):
                st, idx = self.note_cmd(cmd, body)
                b = [P.OPEN500, cmd + 1, rid, st] + P.enc7(idx, 3)
                self.sysex(b + [P.chk(b, 1, len(b))])
            elif cmd == P.PEEK7 and self.ms_version >= P.FAST_VERSION:
                if len(body) != 10 or P.chk(body, 1, 9) != body[9] or not 1 <= body[8] <= P.PEEK7_MAX:
                    b = [P.OPEN500, P.PEEK7_R, rid, P.PEEK7_REFUSED]
                else:
                    data = [int(x) & 0xFF for x in self.peek(P.num7(body, 3, 5), body[8])][:body[8]]
                    self.peek_bytes += len(data)
                    b = [P.OPEN500, P.PEEK7_R, rid, len(data)] + P.pack7(data)
                self.sysex(b + [P.chk(b, 1, len(b))])
            elif cmd == P.HASH and self.ms_version >= P.FAST_VERSION:
                addr, ln = P.num7(body, 3, 5), P.num7(body, 8, 2)
                ok = (len(body) == 11 and P.chk(body, 1, 10) == body[10] and 0 < ln <= P.HASH_MAX
                      and not (addr | ln) & 3 and addr >> 27 == 0x11 and (addr + ln - 1) >> 27 == 0x11)
                h = P.fnv_hash(bytes(int(x) & 0xFF for x in self.peek(addr, ln))) if ok else 0
                self.hashes += ok
                b = [P.OPEN500, P.HASH_R, rid, 0 if ok else P.NOTE_BAD] + P.enc7(h, 5)
                self.sysex(b + [P.chk(b, 1, len(b))])
            elif cmd == P.PEEK:
                addr, n = P.num7(body, 3, 5), body[8]
                data = self.peek(addr, n)
                self.peek_bytes += len(data)
                b = [P.OPEN500, P.PEEK_R, rid, len(data)]
                for v in data:
                    b += [v >> 4, v & 15]
                self.sysex(b)
        # MIDI notes from the app play the sound only; the screen is driven by the pad event

    def note_cmd(self, cmd, body):
        """MIDI Screen v13 NOTE_ADD / NOTE_DEL / NOTE_MOVE on the pretend sequence -> (status, event number).
        Same checks and same order of events as the real add-on (sdk/addons/wav_midiscreen.py, note_subs)."""
        import struct
        import seqread as S
        length = {P.NOTE_ADD: 41, P.NOTE_DEL: 44, P.NOTE_MOVE: 49}[cmd] - 1      # body = 7D cmd id ... chk (no F0/F7)
        if len(body) != length + 1 or P.chk(body, 1, length) != body[length]:
            return P.NOTE_BAD, 0
        if self.playing:
            return P.NOTE_PLAYING, 0
        if P.num7(body, 3, 5) != self.seq_addr:
            return P.NOTE_NOT_CURRENT, 0
        at = 8 if cmd == P.NOTE_ADD else 11
        ev = bytes((body[at + 2 * k] << 4) | body[at + 2 * k + 1] for k in range(16))
        blk = self.seq_blk
        bars = struct.unpack_from("<H", blk, S.BARS_OFF)[0]
        end = struct.unpack_from("<I", blk, S.BART_OFF + 4 * bars)[0] & 0xFFFFFF
        n = (len(blk) - S.EV_OFF) // 16 - 1
        evs = [bytes(blk[S.EV_OFF + 16 * i:S.EV_OFF + 16 * i + 16]) for i in range(n)]
        tick = lambda e: struct.unpack_from("<I", e)[0]

        def place(t):
            j = 0
            while j < len(evs) and tick(evs[j]) <= t:
                j += 1
            return j
        if cmd == P.NOTE_ADD:
            if tick(ev) >= end:
                return P.NOTE_BAD, 0
            j = place(tick(ev))
            evs.insert(j, ev)
        else:
            i = P.num7(body, 8, 3)
            if i >= n:
                return P.NOTE_BAD, 0
            if evs[i] != ev:
                return P.NOTE_CHANGED, i
            if cmd == P.NOTE_DEL:
                evs.pop(i)
                j = i
            else:
                t = P.num7(body, 43, 5)
                if t >= end:
                    return P.NOTE_BAD, i
                e = evs.pop(i)
                j = place(t)
                evs.insert(j, struct.pack("<I", t) + e[4:])
        new = bytearray(blk[:S.EV_OFF]) + b"".join(evs) + blk[-16:]
        struct.pack_into("<I", new, 0, len(new))
        self.seq_blk = new
        return P.NOTE_OK, j

    def _play_ptr(self):
        import seqread
        ev0 = self.seq_addr + seqread.EV_OFF
        if not self.playing:
            self.play_t0 = None
            return ev0
        if self.play_t0 is None:
            self.play_t0 = time.perf_counter()
        hd = seqread.parse_header(bytes(self.seq_blk[:seqread.HEAD_LEN]))
        pos = ((time.perf_counter() - self.play_t0) * self.tempo / 60 * 96) % (hd["bars"] * 384)
        ticks = seqread.event_ticks(bytes(self.seq_blk[seqread.EV_OFF:]))
        i = next((k for k, t in enumerate(ticks) if t > pos), len(ticks))
        return ev0 + 16 * i

    # The tempo is the sequence's own (header +0x20, tempo x 10): a POKE from the app changes what the virtual MPC
    # plays and shows, the wheel on its MAIN screen changes the header. (Whether the REAL MPC picks up a POKEd tempo
    # straight away is what the hardware test has to show.)
    @property
    def tempo(self):
        import struct
        v = struct.unpack_from("<H", self.seq_blk, 0x20)[0]
        return v / 10 if 300 <= v <= 3000 else 100.0

    @tempo.setter
    def tempo(self, bpm):
        import struct
        struct.pack_into("<H", self.seq_blk, 0x20, round(bpm * 10))

    def peek(self, addr, n):
        import seqread
        if self.synth and addr in self.synth.mem:           # HUB table + Mono Synth add-on
            return [self.synth.mem.get(addr + i, 0) for i in range(n)]
        if addr == seqread.LIT_A:                          # note player's voice-trigger literal: stock, or the
            lit = 0x88F5FC08 if getattr(self, "octnotes", False) else seqread.TRIG    # OCTNOTES wrapper (test flag)
            return list(lit.to_bytes(4, "little"))[:n]
        if getattr(self, "octnotes", False) and addr == 0x88F5FC00:
            return list(seqread.OCT_MAGIC + (1).to_bytes(4, "little"))[:n]
        if addr == seqread.CURSEQ:
            return list(self.seq_addr.to_bytes(4, "little"))[:n]
        if addr == P.SOLO_SWITCH:
            return [self.solo_switch & 0xFF, 0][:n]
        if addr == 0x8847CBD0:                               # play pointer: next event to play
            return list(self._play_ptr().to_bytes(4, "little"))[:n]
        if self.seq_addr <= addr < self.seq_addr + len(self.seq_blk):
            off = addr - self.seq_addr
            return list(self.seq_blk[off:off + n]) + [0] * max(0, off + n - len(self.seq_blk))
        if seqread.ARENA_LO <= addr < seqread.ARENA_HI:              # the whole chain, then the size-0 end word
            whole = self.arena_bytes()
            off = addr - seqread.ARENA_LO
            return list(whole[off:off + n]) + [0] * max(0, off + n - len(whole))
        if addr == P.INPUT_OBJ + P.IN_ONESHOT:             # DO IT / CANCEL flags: on in LOAD / SAVE, like the real OS
            on = int(self.page in ("LOAD", "SAVE") and not getattr(self, "menu_keys_off", False))
            return ([0, 0, 0, 0] + [on, 0, 0, 0] * 2 + [1, 0, 0, 0])[:n]
        if addr == P.INPUT_OBJ + P.IN_LED_MASK:            # LED bits (index layout as in the firmware)
            b = [1, 2, 4] + [0] * 10
            on, blink = set(), set()
            if self.page in ("LOAD", "SAVE"):
                blink |= {P.LED_FULL_LEVEL, P.LED_12_LEVELS}     # DO IT / CANCEL available: they blink
            if self.playing:
                on.add(P.LED_PLAY)
            if self.rec:
                on.add(P.LED_REC)
            if self.overdub:
                on.add(P.LED_OVERDUB)
            for i in on:
                b[3 + i // 3] |= b[i % 3]
            for i in blink:
                b[8 + i // 3] |= b[i % 3]
            return b[:n]
        if addr == P.PROG_IDX:
            return [0, 0][:n]
        if P.TC_WORD <= addr < P.TC_WORD + 2:
            return ([self.tc_word & 0xFF, self.tc_word >> 8][addr - P.TC_WORD:] + [0] * n)[:n]
        if P.NEXT_SEQ <= addr < P.NEXT_SEQ + 2:
            q = self.next_seq or 0
            return ([q & 0xFF, q >> 8][addr - P.NEXT_SEQ:] + [0] * n)[:n]
        if P.CUR_SEQ <= addr < P.CUR_SEQ + 4:              # u16 sequence, u16 track, low byte first
            b = [self.seq_num & 0xFF, self.seq_num >> 8, self.track & 0xFF, self.track >> 8]
            off = addr - P.CUR_SEQ
            return (b[off:off + n] + [0] * n)[:n]
        if P.PROG_BASE <= addr < P.PROG_BASE + len(self.prog):
            off = addr - P.PROG_BASE
            return list(self.prog[off:off + n]) + [0] * max(0, off + n - len(self.prog))
        return [0] * n

    def publish_views(self):
        mix = [2, 0, self.bank] + [100 - (i * 7) % 40 for i in range(48)]
        self.view(P.VIEW_MIX, mix)
        pads = [2, 0]
        for name in PADS:
            pads += list(name.encode()[:16].ljust(16, b"\0"))
        self.view(P.VIEW_PADS, pads)

    def view(self, vw, data):
        self.seq_counter = (self.seq_counter + 1) & 0x7F
        parts = [data[i:i + 40] for i in range(0, len(data), 40)]
        for k, part in enumerate(parts):
            b = [P.OPEN500, P.VIEW, vw, 1, self.seq_counter, k, len(parts)] + P.pack7(part)
            self.sysex(b + [P.chk(b, 1, len(b))])

    # ---------------------------------------------------------------- the pretend OS
    def on_event(self, typ, code, data):
        """Like the OS's TRACK MUTE page: opening it sets the solo switch to its mode (SOLO = on), leaving clears it."""
        was = self.page
        self._on_event(typ, code, data)
        if was != self.page and "MUTE" in (was, self.page):
            self.solo_switch = int(self.page == "MUTE" and getattr(self, "mute_solo", False))

    def _on_event(self, typ, code, data):
        if typ == P.EV_WHEEL:
            delta = data - (1 << 32) if data & 0x80000000 else data
            self.on_wheel(delta)
            return
        if typ == P.EV_PAD:
            if data and self.page != "MODE":       # like the real OS: the MODE screen ignores pad events
                self.on_pad(code, data)
            return
        if typ == P.EV_PRESS and P.PAD_KEY0 <= code < P.PAD_KEY0 + 12:
            if self.page == "MODE":
                self.page = MODE_PAGES[code - P.PAD_KEY0]
                self.menu_keys_off = False
                self.list_pos = 0
                self.wave_sent = False
                self.screen(force=True)
            return
        if typ in (P.EV_CHAR_PRESS, P.EV_CHAR_RELEASE):
            if typ == P.EV_CHAR_PRESS:
                self.flash(f"Numeric: {chr(code)}")
                self.screen(force=True)
            return
        if typ == P.EV_RELEASE:
            if code == P.KEY["MODE"] and self.page == "MODE":
                self.page = getattr(self, "before_mode", "MAIN")     # like the real OS: MODE let go before a pad
                self.screen(force=True)
            if code == P.KEY["SHIFT"]:
                self.shift = False
            if code == P.KEY["ERASE"]:
                self.erase_held = False
            return
        if typ != P.EV_PRESS:
            return
        if code == P.KEY_DOIT:                          # what the OS posts for 12 LEVELS on a DO IT page
            if self.page in ("LOAD", "SAVE"):
                self.flash(("Loading " if self.page == "LOAD" else "Saving ") + FILES[self.list_pos % len(FILES)])
            return
        if code == P.KEY_CANCEL:                        # ... and for FULL LEVEL on a CANCEL page
            self.page = "MAIN"
            self.screen(force=True)
            return
        shifted = bool(code & P.EV_SHIFT) and code != P.KEY["SHIFT"]
        name = P.KEY_NAME.get(code & ~P.EV_SHIFT if shifted else code, "?")
        if name == "SHIFT":
            self.shift = True
        elif name == "ERASE":
            self.erase_held = True
            self.flash("Erase: hit pad   to erase notes")
        elif name in ("PLAY", "PLAY_START", "REC_PLAY", "OVERDUB_PLAY"):
            if name == "PLAY_START":
                self.bar, self.beat = 1, 1
            self.playing = True
            self.rec = name == "REC_PLAY"
            self.overdub = name == "OVERDUB_PLAY"
            self.last_tick = time.perf_counter()
        elif name == "STOP":
            self.playing = self.rec = self.overdub = False
        elif name in ("REC", "OVERDUB"):
            pass                                   # only meaningful held together with PLAY
        elif name.startswith("BANK_"):
            self.bank = "ABCD".index(name[-1])
            self.publish_views()
        elif name == "MODE":
            if self.page != "MODE":
                self.before_mode = self.page
            self.page = "MODE"
        elif name in ("SEQUENCE",):
            self.page = "MAIN"
        elif name == "TRACK":
            self.page = "TRACK"
        elif name == "PARAMS":
            self.page = "PARAMS"
        elif name == "STATUS":
            self.page = "STATUS"
        elif name == "TIMING_CORRECT":
            self.page = "TIMING"
        elif name == "METRONOME":
            self.page = "METRONOME"
        elif name == "NOTE_REPEAT":
            self.flash("Note repeat")
        elif name == "TRACK_MUTE":
            if self.page != "MUTE":
                self.mute_row = self._mute_row_text()
            self.page = "MUTE"
        elif name == "TAP_TEMPO":
            self.flash("Tap tempo")
        elif name == "NUMERIC":
            self.flash("Numeric mode")
        elif name == "FULL_LEVEL":                 # the raw keys only reach a page that has no DO IT / CANCEL
            self.flash("Full level")
        elif name == "LEVELS_12":
            self.flash("12 levels")
        elif name == "CURSOR_LEFT":
            self.field = max(0, self.field - 1)
        elif name == "CURSOR_RIGHT":
            self.field = min(2, self.field + 1)
        elif name in ("CURSOR_UP", "CURSOR_DOWN"):
            self.list_pos += -1 if name == "CURSOR_UP" else 1
        elif name in ("STEP_BACK", "STEP_FWD") and self.playing and self.next_seq:
            if name == "STEP_FWD":                               # manual: [STEP>] = play the next one now
                self._select(self.next_seq)                     # the block switches too, like the real OS
            self.next_seq = None                                 # [<STEP] = cancel; either way the queue is used
        elif name in ("STEP_BACK", "STEP_FWD"):
            d = -1 if name == "STEP_BACK" else 1
            if shifted:
                self.bar = max(1, self.bar + d)
                self.beat = 1
            else:
                self.beat += d
                if self.beat > 4:
                    self.bar, self.beat = self.bar + 1, 1
                if self.beat < 1:
                    self.bar, self.beat = max(1, self.bar - 1), 4
        elif name == "QLINK_AFTER":
            self.flash("Q-link: after")
        self.screen(force=True)

    def on_wheel(self, delta):
        if self.page == "MAIN":
            if self.field == 0:
                self.bar = max(1, self.bar + delta)
            elif self.field == 1:
                self.tempo = max(30.0, min(300.0, self.tempo + delta * 0.1 * (10 if self.shift else 1)))
            elif self.playing and not (self.rec or self.overdub):   # real MPC: queued as 'next sequence'
                self._queue_step(delta)
            else:
                self._select(max(1, min(99, self.seq_num + delta)))   # number AND block (was: number only)
        elif self.page == "TRACK":
            if self.trk_field == 0:
                # like the real OS: one wheel message moves this field at most a few tracks (HW 2026-12-15)
                self.track = max(1, min(48, self.track + max(-3, min(3, delta))))
            else:
                self.trk_pgm += delta
        else:
            self.list_pos += delta
        self.screen(force=True)

    def on_pad(self, pad, vel):
        if self.page == "MODE":
            self.page = MODE_PAGES[pad]
            self.list_pos = 0
            if self.page == "TRIM":
                self.wave_sent = False
        elif self.erase_held:
            self.flash(f"Erased {'ABCD'[self.bank]}{pad + 1:02d}")
        else:
            absolute = self.bank * 12 + pad
            note = P.DEFAULT_NOTES[absolute]
            self.out.append([0x90, note, vel])      # the MPC echoes its pads on MIDI OUT
            self.out.append([0x80, note, 0])
            if self.page == "MAIN" and not self.playing:
                self.flash(f"{'ABCD'[self.bank]}{pad + 1:02d} {PADS[absolute][:12] or '(empty)'}")
        self.screen(force=True)

    def flash(self, text):
        self.msg = (text + " " * 32)[:32]
        self.msg_until = time.perf_counter() + 1.2

    def tick(self):
        now = time.perf_counter()
        if self.playing:
            beats = (now - self.last_tick) * self.tempo / 60.0
            self.last_tick = now
            self.tick_f = getattr(self, "tick_f", 0.0) + beats
            while self.tick_f >= 1:
                self.tick_f -= 1
                self.beat += 1
                if self.beat > 4:
                    self.beat, self.bar = 1, self.bar + 1
                    if self.bar > 8:
                        self.bar = 1
                        if self.next_seq:                        # loop end: the queued sequence takes over
                            self._select(self.next_seq)          # number AND block (was: number only)
                            self.next_seq = None
        else:
            self.last_tick = now
        self.screen()
        if self.page == "TRIM" and not self.wave_sent:
            self.send_wave()

    def send_wave(self):
        peaks = [int(min(127, abs(math.sin(i / 6.0)) * 118 * math.exp(-i / 120) + 5)) for i in range(256)]
        for c in range(8):
            self.sysex([P.OPEN500, P.WAVE, 1, c] + peaks[c * 32:(c + 1) * 32])
        s, e, n = self.trim
        self.sysex([P.OPEN500, P.TRIM, 1] + P.enc7(n, 5) + P.enc7(s, 5) + P.enc7(e, 5))
        self.wave_sent = True

    # ---------------------------------------------------------------- screens
    def text(self):
        b = "ABCD"[self.bank]
        if self.msg and time.perf_counter() < self.msg_until:
            return self.msg, -1
        p, k = self.page, self.list_pos
        if p == "MAIN":
            row0 = f"{self.bar:03d}.{self.beat:02d} \x01:{self.tempo:5.1f} {b}"
            mark = "R" if self.rec else "O" if self.overdub else "-"
            row1 = f"Sq:{self.seq_num:02d}{mark}Sequence{self.seq_num:02d}"
            cursor = [2, 13, 20][self.field]
            return row0 + row1, cursor
        if p == "MODE":
            return "MODE: press a pad (1=SLD 2=LOAD..)", -1
        if p in ("LOAD", "SAVE"):
            f = FILES[k % len(FILES)]
            return f"{p:<6}{'CARD':>10}" + f"{f[:16]:<16}", 16
        if p == "TRIM":
            s, e, n = self.trim
            return f"TRIM {PADS[0]:<11}" + f"St:{s:<5} End:{e:<4}", 19
        if p == "PROGRAM":
            names = ["DJ-Hip_Set", "DRUMS2", "ARUMS2", "Sunny_Set", "Top_Set"]
            return f"Program:{names[k % 5]:<8}" + f"Pad:{b}01 Note:37 ", 8
        if p == "OTHER":
            return "OTHER" + " " * 11 + f"{OTHER[k % len(OTHER)]:<16}", 16
        if p == "MIDI/SYNC":
            return "Receive ch: ALL " + "Sync: OFF       ", 12
        if p == "TRACK":
            # like the real MPC500 (Rufus' LCD 2026-12-15): '001.01 :160.8 A ' / 'Tr:A1-Track01   ', cursor on the
            # 'A' (19). Tracks = bank letter + 1..12: A1 = 1, B1 = 13, D12 = 48. trk_field 1 = a made-up other field.
            label = "ABCD"[(self.track - 1) // 12] + str((self.track - 1) % 12 + 1)
            if self.trk_blink:                           # the real LCD was caught showing 'Tr:B--Track23'
                label = label[0] + "--"
            top = f"{self.bar:03d}.{self.beat:02d} :{self.tempo:5.1f} A"[:16].ljust(16)
            return top + f"Tr:{label}-Track{self.track:02d}"[:16].ljust(16), 19 if self.trk_field == 0 else 8
        if p == "PARAMS":
            return "Track params    " + "MIDI ch:1  Vel:100"[:16], 24
        if p == "STATUS":
            return "Memory  62% used" + "Samples: 24     ", -1
        if p == "TIMING":
            return "Timing correct  " + "Note: 1/16  Sw:50", 27
        if p == "METRONOME":
            return "Count in: REC   " + "Click: 1/4  Vol:80"[:16], 24
        if p == "MUTE":
            # real field texts (firmware TrackMutePageBuilder): 'Track MUTE' / 'Track SOLO'; row = M muted, . plays
            # like the real OS: the row is drawn when the page is OPENED (pressing [TRACK MUTE] on it doesn't redraw)
            solo = getattr(self, "mute_solo", False)
            row = getattr(self, "mute_row", None) or self._mute_row_text()
            return ("Track SOLO      " if getattr(self, "mute_solo", False) else "Track MUTE      ") + f"A:{row}  ", -1
        return f"{p:<16}" + "(virtual page)  ", -1

    def track_muted(self, n):
        """Bit 7 of the track record's byte +0x29 (what the app POKEs)."""
        import seqread
        off = seqread.TRACK_OFF + seqread.TRACK_SIZE * n + 0x29
        return off < len(self.seq_blk) and bool(self.seq_blk[off] & 0x80)

    def _mute_row_text(self):
        if getattr(self, "mute_solo", False):
            return "".join("S" if self.track_soloed(n) else "." for n in range(1, 13))
        return "".join("M" if self.track_muted(n) else "." for n in range(1, 13))

    def track_soloed(self, n):
        """Bit 6 of +0x29: in the solo selection (what the SOLO page shows; the real glyph is unknown)."""
        import seqread
        off = seqread.TRACK_OFF + seqread.TRACK_SIZE * n + 0x29
        return off < len(self.seq_blk) and bool(self.seq_blk[off] & 0x40)

    def screen(self, force=False):
        now = time.perf_counter()
        text, cursor = self.text()
        if text == self.last_screen and not force and now - self.last_send < 1.0:
            return
        if text != self.last_screen or force or now - self.last_send >= 1.0:
            self.last_screen, self.last_send = text, now
            codes = [ord(c) & 0x7F for c in text[:32].ljust(32)]
            self.seq_counter = (self.seq_counter + 1) & 0x7F
            self.sysex([P.OPEN500, P.DISPLAY, self.seq_counter, cursor + 1] + codes)
