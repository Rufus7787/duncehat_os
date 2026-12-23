"""
seqtrack.py - SEQUENCE & TRACK mode: the MPC's own sequence, LIVE.

The MPC is the boss here. Nothing is copied or saved in the app: what you see is what is in the MPC's memory, and
(later) every change goes straight into the MPC. Read-only parts work now; writing (mute/unmute) is built but
switched off until we have tested it together on the hardware (start the app with --live-writes).

Two parts:
    LiveSeq        the engine: reads the sequence (seqread.SeqReader), watches it for changes, follows the
                   MPC's playhead, and does the (guarded) writes: mutes, and note edits (velocity so far). No widgets.
    SeqTrackPage   the page: track list on the left, the grid in the middle (with LIVE EDIT on: velocity lane).

How "live" works, all with small PEEKs that go out only when the link is idle:
    every 1 s      pointer + 32-byte header: another sequence selected, notes added/removed (size changes),
                   bars/tempo/name changed  ->  read everything again
    every 4 s      the mute byte of each track with notes (track mutes on the MPC itself)
    while playing  the MPC's play pointer, ~7x a second -> the playhead in the grid
Nothing at all while the MPC records: everything we send would end up in the sequence (see link.recording).
Not seen by the watch: an in-place change on the MPC that keeps the size (e.g. step-edit a velocity): press ↻.
"""
import json
import os
import struct
import time

from PySide6.QtCore import Qt, QObject, QTimer, Signal, QStandardPaths, QSize
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QCheckBox, QListWidget,
                               QListWidgetItem, QSplitter, QScrollBar, QApplication, QMenu, QMessageBox,
                               QDoubleSpinBox, QInputDialog, QSpinBox, QWidgetAction,
                               QComboBox, QSizePolicy)

import protocol as P
import seqread as S
from grid import GridView, pad_label, HEADER_W, ARROW_W, RULER_H, BANK_COLS, SNAPS
from model import Note, Pattern, Project, PPQ
from PySide6.QtGui import QPainter, QColor, QPen
from PySide6.QtCore import QRectF, QPointF, QEvent
from theme import C, ui_font
from progedit import PadPanel
from chroma import Audition                 # plays one pad at any pitch (retune it, hit it, put the tune back)
from seqlist import SeqPanel, grey_out, popup

BARS_WAIT_MS = 700            # length box: same idea (shortening may ask a question: wait for the last click)
TEMPO_WAIT_MS = 500           # tempo box: write this long after the last change (turning = many small steps)
PLAYPTR = 0x8847CBD0          # address of the next event the MPC's sequencer will play
MUTE_OFF = 0x29               # in a track record: bit 7 = muted (confirmed on HW 2026-12-12)
# Traffic budget (2026-12-13: Rufus heard crackling on the MPC with SEQ + TRACK open; the app was sending ~17
# requests/s while playing vs 4 in MPC mode, and the MPC has to answer every one). While the MPC plays we ask less.
WATCH_MS, PLAY_MS = 1000, 400        # watch tick; play pointer (the playhead is interpolated in between)
WATCH_EVERY_PLAYING = 3              # while playing: header check only every 3rd tick
OCT_CHECK_EVERY = 20                 # every 20th watch: look for the OCTNOTES hooks (first watch too)
TC_NAMES = [("1/8", 48), ("1/8(3)", 32), ("1/16", 24), ("1/16(3)", 16), ("1/32", 12), ("1/32(3)", 8), ("OFF", 1)]
TC_CHECK_EVERY = 3                   # every 3rd watch: the MPC's Timing Correct + swing (one 2-byte PEEK)
MUTES_PER_TICK = 2                   # mute bytes read per check (round-robin), never all tracks in one burst


def plural(n, word):
    """'1 note', '2 notes' (every count shown to the user goes through here)."""
    return f"{n} {word}{'' if n == 1 else 's'}"


def skipped_text(seq, short=False):
    """The events the grid doesn't show (not notes), the same words in the top bar and the status line:
    '⚠ 1 SysEx event (not shown)', '3 other events (not shown)', both joined with '+'. '' = none.
    SysEx in a sequence = something got recorded that shouldn't have (see link.recording); other types: pitch
    bend / Q-link / ...? (types in --seq-debug). short = without '(not shown)'."""
    sysex = seq["types"].get(0xF0, 0)
    other = seq["skipped"] - sysex
    parts = ([f"⚠ {plural(sysex, 'SysEx event')}"] if sysex else []) + \
            ([plural(other, "other event")] if other else [])
    if not parts:
        return ""
    return " + ".join(parts) + ("" if short else " (not shown)")


class LiveSeq(QObject):
    changed = Signal()            # a new full read is in (self.seq)
    header_changed = Signal()     # only name / tempo / bars / a track name changed (no full read needed)
    wrote = Signal()              # one of OUR header / name writes stuck (the page then nudges the MPC's screen)
    mutes_changed = Signal()
    octave_changed = Signal(bool)  # OCTNOTES hooks seen / gone (seqread.OCT_ACTIVE): piano roll range ±12 <-> ±36
    mute_wrote = Signal()         # one of OUR mute writes stuck (MIDI Screen < v15: the page then re-opens TRACK MUTE)
    notes_written = Signal(list, list)   # note edit done: [event numbers written OK], [event numbers that failed]
    status = Signal(str)          # one line for the page's top bar
    message = Signal(str)         # for the app's status line
    logged = Signal(str)          # something that happened on the MPC because of us (history)
    tc_changed = Signal(int, int)     # the MPC's Timing Correct (ticks, 1 = OFF) and swing % changed (or first seen)

    def __init__(self, link):
        super().__init__()
        self.link = link
        self.reader = S.SeqReader(link)
        self.reader.done.connect(self._read_done)
        self.reader.failed.connect(self._read_failed)
        self.reader.progress.connect(lambda g, t: self.status.emit(f"reading {min(100, 100 * g // max(1, t))}%"))
        link.peek_reply.connect(self._on_reply)
        self.seq = None               # last full read (dict from SeqReader)
        self._again = False           # read() asked while a read was in flight: read again when it ends
        self.active = False           # page visible: only then do we watch
        self.follow = True
        self._tr = None                   # track record read in progress (read_track)
        self._step = None             # watch step waiting for its reply
        self._n = 0
        self._mute_q = []
        self._mw = None               # mute write in progress (v15: also solo bits + the solo switch, via TRACK_OP)
        self.solo_switch = None       # the MPC's solo switch (P.SOLO_SWITCH, v15 only), None = not read yet
        self._ew = None               # note (event) write in progress
        self._sw = None               # add / remove / move job in progress (MIDI Screen v13)
        self._bw = None               # tempo / name write in progress (write_fields)
        self._aw = None               # guarded writes at absolute addresses in progress (write_abs: Fix Tempo)
        self.tc_word = None           # the MPC's Timing Correct word (P.TC_WORD), None = not read yet
        self._tcw = None              # Timing Correct write in progress
        self._pp = None               # last play pointer
        self.anchor = None            # (tick, time) of the last event the MPC played
        self.t_watch = QTimer(self)
        self.t_watch.timeout.connect(self._watch)
        self.t_watch.start(WATCH_MS)
        self.t_play = QTimer(self)
        self.t_play.timeout.connect(self._poll_play)
        self.t_play.start(PLAY_MS)

    # ---- state helpers
    def _idle(self):
        """OK to send a small request now? Not while recording, and not when requests are piling up (your button
        presses go first). A request that is in flight (e.g. the LED poll) is fine: ours just waits behind it.
        (First version demanded a completely idle line: with the 250 ms LED poll in phase, the watch could skip
        every single round. That's why switching sequences wasn't picked up on the hardware.)"""
        w = self.link.worker
        return bool(w and self.link.connected and len(w.reqs) <= 1 and not self.link.recording)

    def _dbg(self, text):
        if getattr(self.link, "seq_debug", False):
            print(f"[seq {time.strftime('%H:%M:%S')}] {text}", flush=True)

    @property
    def length(self):
        return (self.seq["bars"] if self.seq else 1) * 4 * PPQ

    @property
    def tempo(self):
        return (self.seq or {}).get("tempo") or 100.0

    # ---- full read
    def read(self):
        if self.reader.busy:
            # Asked again mid-read (a sequence op, a write that needs a re-read): the read in flight may have
            # started BEFORE that change (blocks moved, notes added). Don't drop the ask: read once more when this
            # one ends, and don't show the old result (seen 2026-12-23: after NEW the grid kept another sequence).
            self._again = True
            return
        self._again = False
        if self.link.recording:
            self.status.emit("MPC is recording: reading waits until it stops")
            return
        self._step = None
        self.status.emit("reading…")
        self.reader.start()

    def _read_done(self, seq):
        if self._again and not self.link.recording:     # asked again while this one was read: it may be stale
            self.read()
            return
        self._again = False
        self.seq = seq
        self.anchor = None
        self._pp = None
        types = ", ".join(f"{n}× type 0x{t:02X}" for t, n in sorted(seq["types"].items())) or "none"
        self._dbg(f"read '{seq['name']}' at 0x{seq['addr']:08X}: {len(seq['notes'])} notes, "
                  f"other events: {types}, tempo {seq['tempo']}")
        self.status.emit(self.live_text())
        self.changed.emit()

    def past_end(self):
        """How many notes start after the last bar. The MPC keeps them but doesn't play them (seen with sequences
        made shorter on the MPC itself); the grid doesn't draw them either. Nothing deletes them by itself."""
        seq = self.seq
        return sum(1 for e in seq["notes"] if e["tick"] >= self.length) if seq else 0

    def live_variants(self):
        """The top bar's line, long -> short (the label shows the longest that fits; the note count always stays)."""
        seq = self.seq
        notes = plural(len(seq["notes"]), "note")
        past = self.past_end()
        past_t = f" · {past} past the end" if past else ""
        skipped = skipped_text(seq)
        warn = " ⚠" if past or skipped else ""
        used = len({n["track"] for n in seq["notes"]})       # tracks with notes (the list may show empty ones too)
        mid = f"{notes}{past_t} · {plural(used, 'track')}"
        sx = " ⚠" if skipped else ""
        out = [f"live · {mid}" + (f" · {skipped}" if skipped else ""),
               f"live · {mid}" + (f" · {skipped_text(seq, short=True)}" if skipped else ""),
               f"live · {mid}{sx}", mid + sx, notes + past_t + sx, notes + warn]
        return [v for k, v in enumerate(out) if v not in out[:k]]

    def live_tip(self):
        """Tooltip of the top bar's line: the whole text, and what the warnings mean."""
        seq = self.seq
        tip = [self.live_variants()[0]]
        if self.past_end():
            tip.append(f"{self.past_end()} past the end: notes after the last bar ({seq['bars']}). The MPC doesn't "
                       "play them and the grid doesn't draw them (Tab skips them). Nothing is deleted: make the "
                       "sequence longer to see them again.")
        if seq["types"].get(0xF0, 0):
            tip.append("SysEx events: the MPC records every SysEx that comes in on MIDI IN while REC / OVERDUB is on "
                       "(e.g. an app message sent during a take). They don't sound; the app doesn't show or change "
                       "them.")
        return "\n".join(tip)

    def live_text(self):
        return self.live_variants()[0]

    def _read_failed(self, text):
        if self._again and not self.link.recording:
            self.read()                         # asked again meanwhile: that read may well work
            return
        self._again = False
        if "No sequence" in text:
            self.seq = None
            self.changed.emit()
        self.status.emit(text)

    # ---- watching
    def _watch(self):
        if (not (self.active and self.follow) or self.reader.busy or self._step or self._mw or self._ew or self._sw
                or self._bw or self._tcw or self._aw):
            return
        if self.link.recording:
            self.status.emit("MPC recording · live view paused (our messages would be recorded)")
            return
        if not self._idle():
            self._dbg("watch skipped: link busy")
            return
        self._tick = getattr(self, "_tick", 0) + 1
        if self.link.playing and self.seq and self._tick % WATCH_EVERY_PLAYING:
            return                                # playing: check less often (see traffic budget)
        if self.seq is None and not getattr(self, "_tried", False):
            self._tried = True            # first visit: read straight away
            self.read()
            return
        self._n += 1
        if self._n % OCT_CHECK_EVERY == 1:          # now and then: is the OCTNOTES add-on hooked in? (2 small PEEKs)
            self._step = "oct"
            self.link.peek(S.LIT_A, 4, "seqw:oct")
            return
        if self._n % TC_CHECK_EVERY == 0:           # the MPC's Timing Correct + swing (the grid follows it)
            self._step = "tc"
            self.link.peek(P.TC_WORD, 2, "seqw:tc")
            return
        self._step = "ptr"
        self.link.peek(S.CURSEQ, 4, "seqw:ptr")

    def _set_oct(self, on):
        if on != S.OCT_ACTIVE:
            S.OCT_ACTIVE = on
            self._dbg(f"OCTNOTES hooks {'in' if on else 'gone'}")
            self.octave_changed.emit(on)

    def _poll_play(self):
        if (not (self.active and self.seq and self.link.playing) or self._step or self._mw or self._ew or self._sw or self._bw
                or self._aw or not self._idle()):
            if not self.link.playing:
                self.anchor = None
            return
        self._step = "pp"
        self.link.peek(PLAYPTR, 4, "seqw:pp")

    def _on_reply(self, tag, d):
        if not tag.startswith("seqw:"):
            return
        what = tag[5:]
        if what == "tr":
            self._tr_step(d)
            return
        if what.startswith("mw_"):
            self._mute_step(what, d)
            return
        if what.startswith("ew_"):
            self._edit_step(what, d)
            return
        if what.startswith("sw_"):
            self._sw_step(what, d)
            return
        if what.startswith("bw_"):
            self._bw_step(what, d)
            return
        if what.startswith("tcw_"):
            self._tc_step(what, d)
            return
        if what.startswith("aw_"):
            self._aw_step(what, d)
            return
        self._step = None
        if d.get("timeout"):
            return
        b = bytes(d.get("bytes") or [])
        if what == "oct" and len(b) >= 4:          # the note player's voice-trigger literal: stock, or our wrapper?
            lit = struct.unpack("<I", b[:4])[0]
            if lit == S.TRIG or not 0x88000000 <= lit < 0x90000000 + 0x10000000:   # stock, or nothing that's RAM
                self._set_oct(False)
            else:
                self._step = "octb"
                self.link.peek(lit - S.OCT_W_OFF, 8, "seqw:octb")
            return
        if what == "octb":
            self._set_oct(len(b) >= 4 and b[:4] == S.OCT_MAGIC)
            return
        if what == "tc":
            if len(b) >= 2:
                self._tc_seen(b[0] | b[1] << 8)
            return
        if what == "ptr":
            addr = struct.unpack("<I", b[:4])[0] if len(b) >= 4 else 0
            if not S.ARENA_LO <= addr < S.ARENA_HI:   # no sequence selected on the MPC
                if self.seq:
                    self.seq = None
                    self.changed.emit()
                self.status.emit("no sequence selected on the MPC")
            elif not self.seq or addr != self.seq["addr"]:
                self._dbg(f"pointer 0x{addr:08X} (was 0x{(self.seq or {}).get('addr', 0):08X}) -> read")
                self.read()                       # another sequence selected (or none before)
            else:
                self._step = "head"
                self.link.peek(addr, 32, "seqw:head")
        elif what == "head":                      # first 32 header bytes; the tempo sits just after them
            self._head = b
            self._step = "head2"
            self.link.peek(self.seq["addr"] + 32, S.HEAD_LEN - 32, "seqw:head2")
        elif what == "head2":
            b = self._head + b
            new, old = S.parse_header(b), S.parse_header(self.seq["head_raw"])
            if b != self.seq["head_raw"] and all(new[k] == old[k] for k in ("size", "name", "bars", "tempo")):
                # Another header byte changed, nothing that changes what we show. Seen on HW: +0x1F flips when
                # something else changes on the MPC (selected track?). Don't spend 13 s re-reading for that.
                self._dbg("header byte changed, no re-read: " + " ".join(
                    f"+{i:02X}:{o:02X}>{n:02X}" for i, (o, n) in enumerate(zip(self.seq["head_raw"], b)) if o != n))
                self.seq["head_raw"] = b
            elif b != self.seq["head_raw"] and all(new[k] == old[k] for k in ("size", "bars")):
                # Only the name and/or tempo changed (e.g. the tempo turned on the MPC): no need to read all notes.
                self._dbg(f"name/tempo changed on the MPC: '{old['name']}' {old['tempo']} -> '{new['name']}' "
                          f"{new['tempo']}, no re-read")
                self._set_head(b)
            elif b != self.seq["head_raw"]:
                self._dbg("header changed -> read: " + " ".join(f"+{i:02X}:{o:02X}>{n:02X}" for i, (o, n)
                                                               in enumerate(zip(self.seq["head_raw"], b)) if o != n))
                self.read()                       # notes added/removed, bars, tempo or name changed
            else:                                 # a few mute bytes per check, round-robin over the tracks
                tracks = sorted(self.seq["tracks"])
                if tracks:
                    k = getattr(self, "_mute_rr", 0) % len(tracks)
                    self._mute_q = (tracks[k:] + tracks[:k])[:MUTES_PER_TICK]
                    self._mute_rr = k + MUTES_PER_TICK
                    self._mute_changed = False
                    self._sw_due = self.link.track_ops
                    self._next_mute()
        elif what == "solosw":
            if len(b) >= 2:
                on = bool(b[0] | b[1] << 8)
                if on != self.solo_switch:
                    self._dbg(f"solo switch {'on' if on else 'off'} on the MPC")
                    self.solo_switch = on
                    self._mute_changed = True
            self._next_mute()
        elif what.startswith("mute"):
            t = int(what[4:])
            tr = self.seq["tracks"].get(t) if self.seq else None
            if tr is not None and b:
                muted, soloed = bool(b[0] & S.MUTE_BIT), bool(b[0] & S.SOLO_BIT)
                if muted != tr["muted"]:
                    tr["muted"] = muted
                    self._mute_changed = True
                    self._dbg(f"track {t} {'muted' if muted else 'unmuted'} on the MPC")
                if soloed != tr.get("soloed", False):
                    tr["soloed"] = soloed
                    self._mute_changed = True
                    self._dbg(f"track {t} {'in' if soloed else 'out of'} the solo selection on the MPC")
            self._next_mute()
        elif what == "pp":
            ptr = struct.unpack("<I", b[:4])[0] if len(b) >= 4 else 0
            ticks = self.seq["ticks"]
            idx = (ptr - (self.seq["addr"] + S.EV_OFF)) // S.EV_SIZE
            if ptr != self._pp and 0 < idx <= len(ticks):
                self.anchor = (ticks[idx - 1], time.perf_counter())
            self._pp = ptr

    def _next_mute(self):
        if self._mute_q and self.seq and not self.link.recording:
            t = self._mute_q.pop(0)
            self._step = f"mute{t}"
            self.link.peek(self.seq["addr"] + S.TRACK_OFF + S.TRACK_SIZE * t + MUTE_OFF, 1, f"seqw:mute{t}")
        elif getattr(self, "_sw_due", False) and self.seq and not self.link.recording:
            self._sw_due = False                  # v15: the MPC's solo switch too (one 2-byte PEEK per round)
            self._step = "solosw"
            self.link.peek(P.SOLO_SWITCH, 2, "seqw:solosw")
        elif getattr(self, "_mute_changed", False):
            self._mute_changed = False
            self.mutes_changed.emit()

    def playhead(self):
        """Estimated tick the MPC is playing now: last event it played + time since then (or None)."""
        if not (self.anchor and self.link.playing):
            return None
        t, at = self.anchor
        pos = t + (time.perf_counter() - at) * self.tempo / 60.0 * PPQ
        return pos % self.length

    # ---- writing: mute / unmute (guarded)
    def set_mute(self, t, on):
        return self.set_mutes({t: on})

    def set_mutes(self, changes, label=None, done=None):
        """Mute/unmute one or more tracks: check once that the same sequence is still selected, then per track:
        read the byte -> change only bit 7 -> POKE -> read back. changes = {track: muted}. done(ok) is called at
        the end (solo uses it). One history line: `label`, or "Track 05 muted on the MPC" for a single track."""
        L = self.link
        if not L.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to change mutes on the MPC")
            return False
        if L.recording:
            self.message.emit("The MPC is recording: no changes now")
            return False
        if not self.seq or self._busy_writing() or not changes:
            return False
        if L.track_ops:                           # MIDI Screen v15: the OS's own mute setter (+ its redraw)
            todo = [(P.TOP_MUTE, t, on) for t, on in sorted(changes.items())]
            self._mw = {"ops": True, "todo": todo, "ok": [], "failed": [], "label": label, "done": done}
        else:
            self._mw = {"todo": sorted(changes.items()), "ok": [], "failed": [], "label": label, "done": done}
        L.peek(S.CURSEQ, 4, "seqw:mw_ptr")
        return True

    def set_solo(self, soloed, switch, label=None, done=None):
        """MIDI Screen v15 only: the MPC's OWN solo. soloed = {track: in the solo selection (bit 6)}, switch = the
        MPC's solo switch afterwards (None = leave it). The OS then plays only the solo tracks, on every page, and
        ignores the mutes (they are untouched). Switch on: bits first; switch off: the switch first (no silent gap).
        Opening / leaving TRACK MUTE on the MPC sets the switch again (the watch shows what the MPC does)."""
        L = self.link
        if not L.track_ops:
            return False
        if not L.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to solo on the MPC")
            return False
        if L.recording:
            self.message.emit("The MPC is recording: no changes now")
            return False
        if not self.seq or self._busy_writing():
            return False
        bits = [(P.TOP_SOLO, t, on) for t, on in sorted(soloed.items())]
        sw = [] if switch is None else [(P.TOP_SWITCH, 0, bool(switch))]
        todo = (bits + sw) if switch else (sw + bits)
        if not todo:
            return False
        self._mw = {"ops": True, "todo": todo, "ok": [], "failed": [], "label": label, "done": done}
        L.peek(S.CURSEQ, 4, "seqw:mw_ptr")
        return True

    def _mute_next(self):
        mw = self._mw
        if mw.get("ops"):
            self._ops_next()
            return
        if mw["todo"]:
            t, on = mw["todo"][0]
            mw["addr"] = self.seq["addr"] + S.TRACK_OFF + S.TRACK_SIZE * t + MUTE_OFF
            self.link.peek(mw["addr"], 1, "seqw:mw_get")
            return
        self._mw = None                           # all done
        for t, on in mw["ok"]:
            self.seq["tracks"][t]["muted"] = on
        self.mutes_changed.emit()
        if mw["failed"]:
            self.message.emit("The MPC did not keep the mute change for track(s) "
                              + ", ".join(f"{t:02d}" for t in mw["failed"]))
        if mw["label"]:
            self.logged.emit(mw["label"])
        elif len(mw["ok"]) == 1:
            t, on = mw["ok"][0]
            self.logged.emit(f"Track {t:02d} {'muted' if on else 'unmuted'} on the MPC")
        if mw["ok"]:
            self.mute_wrote.emit()
        if mw["done"]:
            mw["done"](not mw["failed"])

    def _ops_next(self):
        """MIDI Screen v15: one TRACK_OP per item; the OS redraws the MPC's page after each one itself."""
        mw = self._mw
        if mw["todo"]:
            op, t, on = mw["todo"][0]
            self.link.track_op(op, t, int(on), "seqw:mw_top")
            return
        self._mw = None
        tracks = self.seq["tracks"] if self.seq else {}
        for op, t, on in mw["ok"]:
            if op == P.TOP_SWITCH:
                self.solo_switch = on
            elif t in tracks:
                tracks[t]["muted" if op == P.TOP_MUTE else "soloed"] = on
        self.mutes_changed.emit()
        if mw["failed"]:
            self.message.emit("The MPC did not take the change for track(s) "
                              + ", ".join(f"{t:02d}" if t else "solo switch" for t in mw["failed"]))
        if mw["label"]:
            self.logged.emit(mw["label"])
        elif len(mw["ok"]) == 1 and mw["ok"][0][0] == P.TOP_MUTE:
            _op, t, on = mw["ok"][0]
            self.logged.emit(f"Track {t:02d} {'muted' if on else 'unmuted'} on the MPC")
        if mw["done"]:
            mw["done"](not mw["failed"])

    def _mute_step(self, what, d):
        mw = self._mw
        if not mw:
            return
        L = self.link
        if d.get("timeout"):
            self._mw = None
            self.message.emit("The MPC didn't answer: mutes may be half changed (check TRACK MUTE on the MPC)")
            self.read()
            if mw["done"]:
                mw["done"](False)
            return
        b = bytes(d.get("bytes") or [])
        t, on = mw["todo"][0][-2:] if mw["todo"] else (None, None)    # v15 items are (op, track, on)
        if what == "mw_ptr":
            if len(b) < 4 or struct.unpack("<I", b[:4])[0] != self.seq["addr"]:
                self._mw = None
                self.message.emit("Another sequence is selected on the MPC: reading it again, nothing changed")
                self.read()
                if mw["done"]:
                    mw["done"](False)
                return
            self._mute_next()
        elif what == "mw_top":                    # v15 reply: status 0 and the bit now as asked = it stuck
            op, t, on = mw["todo"].pop(0)
            bit = {P.TOP_MUTE: 2, P.TOP_SOLO: 1}.get(op)
            ok = d.get("status") == 0 and (bool(d.get("switch")) == on if bit is None
                                            else bool(d.get("bits", 0) & bit) == on)
            (mw["ok"] if ok else mw["failed"]).append((op, t, on) if ok else t)
            self._ops_next()
        elif what == "mw_get":
            old = b[0]
            new = (old | S.MUTE_BIT) if on else (old & ~S.MUTE_BIT & 0xFF)
            mw["new"] = new
            if new == old:                        # already like that
                mw["todo"].pop(0)
                mw["ok"].append((t, on))
                self._mute_next()
                return
            L.poke(mw["addr"], [new], "seqw:mw_set")
        elif what == "mw_set":
            L.peek(mw["addr"], 1, "seqw:mw_chk")
        elif what == "mw_chk":
            mw["todo"].pop(0)
            (mw["ok"] if b and b[0] == mw["new"] else mw["failed"]).append((t, on) if b and b[0] == mw["new"] else t)
            self._mute_next()


    # ---- writing: tempo and names (guarded, plain POKEs: nothing moves in memory, so also fine while playing)
    def _busy_writing(self):
        return bool(self._mw or self._ew or self._sw or self._bw or self._aw)

    def _set_head(self, b):
        """New header bytes (our own write, or a tempo/name change seen on the MPC): update what we show."""
        self.seq["head_raw"] = bytes(b)
        h = S.parse_header(self.seq["head_raw"])
        self.seq["name"], self.seq["tempo"] = h["name"], h["tempo"]
        self.header_changed.emit()

    def set_tempo(self, bpm):
        """Sequence tempo on the MPC: the u16 'tempo x 10' at block +0x20."""
        if not self.seq:
            return False
        new = S.tempo_bytes(bpm)
        old = self.seq["head_raw"][S.TEMPO_OFF:S.TEMPO_OFF + 2]
        if new == old:
            return True
        bpm = struct.unpack("<H", new)[0] / 10
        return self.write_fields([(S.TEMPO_OFF, old, new)], f"{self.seq['name']}: tempo {bpm:.1f} BPM on the MPC")

    def rename_seq(self, name):
        if not self.seq:
            return False
        problem = S.name_problem(name)
        if problem:
            self.message.emit(f"Can't rename the sequence: {problem}")
            return False
        old = self.seq["head_raw"][S.NAME_OFF:S.NAME_OFF + S.SNAME_LEN]
        new = S.name_bytes(name, S.SNAME_LEN)
        if new == old:
            return True
        return self.write_fields([(S.NAME_OFF, old, new)], f"Sequence '{self.seq['name']}' renamed to '{name}' on the MPC")

    def rename_track(self, t, name):
        tr = self.seq["tracks"].get(t) if self.seq else None
        if not tr or "raw_name" not in tr:
            self.message.emit(f"Track {t:02d}: its record wasn't read yet, press ↻ first")
            return False
        problem = S.name_problem(name)
        if problem:
            self.message.emit(f"Can't rename track {t:02d}: {problem}")
            return False
        new = S.name_bytes(name, S.TNAME_LEN)
        if new == tr["raw_name"]:
            return True
        off = S.TRACK_OFF + S.TRACK_SIZE * t

        def apply():
            tr["raw_name"], tr["name"] = new, S.cstr(new)
        return self.write_fields([(off, tr["raw_name"], new)],
                                 f"Track {t:02d} '{tr['name']}' renamed to '{name}' on the MPC", after=apply)

    @staticmethod
    def _raw_sync(tr):
        """Bring the record copy up to date with what our own writes changed (mute bit +0x29, used +0x23, name), so
        a guarded write over a longer span compares against the bytes the MPC really has now."""
        raw = bytearray(tr["raw"])
        raw[0x29] = (raw[0x29] | S.MUTE_BIT) if tr["muted"] else (raw[0x29] & ~S.MUTE_BIT & 0xFF)
        raw[S.USED_OFF] = tr.get("used", raw[S.USED_OFF])
        if "raw_name" in tr:
            raw[0:S.TNAME_LEN] = tr["raw_name"]
        tr["raw"] = bytes(raw)

    def set_track_program(self, t, name, idx, done=None):
        """Give track t another program: name (+0x11), number (+0x22 and its copy +0x2B), one guarded write.
        Also fine while the MPC plays (only the track record changes, like a mute)."""
        tr = self.seq["tracks"].get(t) if self.seq else None
        if not tr or "raw" not in tr:
            self.message.emit(f"Track {t:02d}: its record wasn't read yet, press ↻ first")
            return False
        self._raw_sync(tr)
        lo, hi = S.PROG_SPAN
        old = tr["raw"][lo:hi]
        new = S.program_bytes(tr["raw"], name, idx)
        if new == old:
            if done:
                done(True)
            return True
        off = S.TRACK_OFF + S.TRACK_SIZE * t

        def apply():
            raw = bytearray(tr["raw"])
            raw[lo:hi] = new
            tr["raw"] = bytes(raw)
            tr["program"], tr["b22"], tr["used"] = name, idx, raw[S.USED_OFF]
        return self.write_fields([(off + lo, old, new)],
                                 f"Track {t:02d} program {tr.get('program') or '?'} → {name} on the MPC",
                                 done=done, after=apply)

    def mark_used(self, t, done=None):
        """Set track t's 'recorded on' byte (+0x23) to 1 if it's 0, else the MPC doesn't play its notes (a new
        sequence's tracks all start at 0). Guarded like the other writes. done(ok)."""
        tr = self.seq["tracks"].get(t) if self.seq else None
        if not tr or tr.get("used", 1):
            if done:
                done(True)
            return True

        def apply():
            tr["used"] = 1
        return self.write_fields([(S.TRACK_OFF + S.TRACK_SIZE * t + S.USED_OFF, b"\0", b"\1")],
                                 f"Track {t:02d} marked as recorded on (else the MPC doesn't play it)",
                                 done=done, after=apply)

    def length_cut(self, bars):
        """Shortening to `bars`: (note dicts that would be cut off, number of other events cut off)."""
        end = bars * S.BAR_TICKS
        notes = [n for n in self.seq["notes"] if n["tick"] >= end]
        others = sum(1 for t in self.seq["ticks"] if t >= end) - len(notes)
        return notes, others

    def set_length(self, bars, done=None):
        """Sequence length in bars (1..999), only while the MPC is stopped. Writes the u16 at +0x1C. Checked first:
        the bar table (+0x30, u32 per bar: start tick | time signature << 24) must be plain 4/4 at the old and the
        new end, exactly as the OS pre-fills it (seen on HW: all 1000 entries 4/4). Shortening: the notes after the
        new end must be gone already (the page removes them first, with the user's OK)."""
        seq = self.seq
        if not seq:
            return False
        if not S.BARS_MIN <= bars <= S.BARS_MAX:
            self.message.emit(f"Length must be {S.BARS_MIN}-{S.BARS_MAX} bars")
            return False
        if self.link.playing:
            self.message.emit("Stop the MPC first: the length only changes while it's stopped")
            return False
        old = seq["bars"]
        if bars == old:
            return True
        notes, others = self.length_cut(bars)
        if notes or others:
            self.message.emit(f"There are still {len(notes) + others} events after bar {bars}: nothing changed")
            return False
        why = ("This sequence's bar table is not plain 4/4 (other time signatures?): change its length on the MPC "
               "for now. Nothing written")
        items = [(S.BART_OFF + 4 * k, S.bar_entry(k), S.bar_entry(k), why) for k in (old, bars)]
        items.append((S.BARS_OFF, struct.pack("<H", old), struct.pack("<H", bars)))
        return self.write_fields(items, f"{seq['name']}: length {old} -> {bars} bars on the MPC", done=done)

    # ---- the MPC's Timing Correct + swing (global, P.TC_WORD): read with the watch, written on request
    def _tc_seen(self, word):
        if word == self.tc_word:
            return
        self.tc_word = word
        v = P.tc_unpack(word)
        if v:
            self.tc_changed.emit(*v)

    def set_tc(self, ticks=None, swing=None):
        """Set the MPC's Timing Correct (ticks from P.TC_TICKS) and / or swing (50..75). Checked like every write:
        PEEK (must still be what we saw, else the MPC changed it meanwhile: take that), POKE, PEEK back."""
        L = self.link
        if not L.allow_writes or L.recording or self.tc_word is None or self._tcw or not P.tc_unpack(self.tc_word):
            return False
        t0, s0 = P.tc_unpack(self.tc_word)
        new = P.tc_pack(self.tc_word, t0 if ticks is None else ticks, s0 if swing is None else swing)
        if new == self.tc_word:
            return True
        self._tcw = {"old": self.tc_word, "new": new}
        L.peek(P.TC_WORD, 2, "seqw:tcw_chk")
        return True

    def _tc_step(self, what, d):
        w = self._tcw
        if w is None:
            return
        b = bytes(d.get("bytes") or [])
        if d.get("timeout"):
            self._tcw = None
            self.message.emit("Timing Correct: the MPC didn't answer, nothing changed")
            return
        if what == "tcw_chk":
            now = b[0] | b[1] << 8 if len(b) >= 2 else None
            if now != w["old"]:                      # changed on the MPC meanwhile: the MPC wins
                self._tcw = None
                if now is not None:
                    self._tc_seen(now)
                self.message.emit("Timing Correct was just changed on the MPC: kept the MPC's")
                return
            self.link.poke(P.TC_WORD, [w["new"] & 0xFF, w["new"] >> 8], "seqw:tcw_poke")
        elif what == "tcw_poke":
            self.link.peek(P.TC_WORD, 2, "seqw:tcw_back")
        elif what == "tcw_back":
            self._tcw = None
            now = b[0] | b[1] << 8 if len(b) >= 2 else None
            if now == w["new"]:
                self.tc_word = now                   # ours: no tc_changed (the grid is already there)
                t, sw = P.tc_unpack(now)
                name = "OFF" if t == 1 else next(n for n, v in TC_NAMES if v == t)
                self.logged.emit(f"MPC Timing Correct → {name}" + (f" · swing {sw}%" if t in P.SWING_TICKS else ""))
                self.wrote.emit()                    # the MPC redraws its page (v15: any page, e.g. TIMING CORRECT)
            else:
                self.message.emit("Timing Correct: the MPC didn't keep it")
                if now is not None:
                    self._tc_seen(now)

    def write_fields(self, items, label, done=None, after=None):
        """Guarded byte writes in the current sequence block. items = [(offset in the block, bytes the app expects
        there now, new bytes[, text])], each at most 32 bytes. With old == new and a text: a check only (when the
        bytes differ: stop with that text, no re-read). Check once that the same sequence is still selected, then per
        item: PEEK -> must equal the expected bytes (else: stop, read again) -> POKE only if different -> PEEK back.
        after() runs when everything stuck (to update the app's copy); done(ok) at the end."""
        L = self.link
        if not L.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to change the MPC")
            return False
        if L.recording:
            self.message.emit("The MPC is recording: no changes now")
            return False
        if not self.seq or self._busy_writing() or self.reader.busy:
            self.message.emit("Busy with another change on the MPC: try again in a moment")
            return False
        todo = []
        for it in items:
            off, old, new = it[:3]
            assert len(old) == len(new) <= S.PEEK_MAX and off + len(new) <= S.EV_OFF, (off, old, new)
            todo.append((off, bytes(old), bytes(new), it[3] if len(it) > 3 else None))
        self._bw = {"todo": todo, "label": label, "done": done, "after": after}
        L.peek(S.CURSEQ, 4, "seqw:bw_ptr")
        return True

    def write_abs(self, items, label, done=None):
        """Guarded writes anywhere in sequence memory, not only the current block (Fix Tempo: every sequence's
        header). items = [(address, bytes the app expects there now, new bytes)], each at most 32 bytes; old == new
        = a check only (e.g. "this block still has that number"). Per item: PEEK -> must equal old (else stop: the
        MPC changed or moved something) -> POKE only if different -> PEEK back. done(ok, written) at the end, where
        written = how many items really changed. No pointer check: the checks in the items do that job."""
        L = self.link
        if not L.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to change the MPC")
            return False
        if L.recording:
            self.message.emit("The MPC is recording: no changes now")
            return False
        if self._busy_writing() or self.reader.busy:
            self.message.emit("Busy with another change on the MPC: try again in a moment")
            return False
        todo = []
        for addr, old, new in items:
            assert len(old) == len(new) <= S.PEEK_MAX and S.ARENA_LO <= addr < S.ARENA_HI, (hex(addr), old, new)
            todo.append((addr, bytes(old), bytes(new)))
        if not todo:
            return False
        self._aw = {"todo": todo, "n": len(todo), "written": 0, "label": label, "done": done, "changed": []}
        self._aw_next()
        return True

    def _aw_next(self):
        aw = self._aw
        if aw["todo"]:
            addr, old, _new = aw["todo"][0]
            self.link.peek(addr, len(old), "seqw:aw_get")
            return
        self._aw = None
        self._aw_mine(aw["changed"])
        self.logged.emit(aw["label"])
        self.wrote.emit()                         # the MPC redraws its page
        if aw["done"]:
            aw["done"](True, aw["written"])

    def _aw_mine(self, changed):
        """Our writes that landed inside the current block: update the app's copy of its header (tempo shown)."""
        if not self.seq:
            return
        head, base = bytearray(self.seq["head_raw"]), self.seq["addr"]
        hit = False
        for addr, new in changed:
            if base <= addr and addr + len(new) <= base + len(head):
                head[addr - base:addr - base + len(new)] = new
                hit = True
        if hit:
            self._set_head(bytes(head))

    def _aw_stop(self, text):
        aw, self._aw = self._aw, None
        self._aw_mine(aw["changed"])
        done_n = aw["n"] - len(aw["todo"])
        self.message.emit(f"{text} (stopped after {done_n} of {aw['n']} steps, {aw['written']} written)")
        if aw["written"]:
            self.logged.emit(aw["label"] + f" · stopped part way ({aw['written']} written)")
            self.wrote.emit()
        if aw["done"]:
            aw["done"](False, aw["written"])

    def _aw_step(self, what, d):
        aw = self._aw
        if not aw:
            return
        if d.get("timeout"):
            self._aw_stop("The MPC didn't answer: the last change may or may not be in")
            return
        b = bytes(d.get("bytes") or [])
        addr, old, new = aw["todo"][0]
        if what == "aw_get":
            if b != old:                          # changed / moved on the MPC since the app read it
                self._aw_stop("Something changed on the MPC since the app read it: nothing more written")
                return
            if b == new:
                aw["todo"].pop(0)
                self._aw_next()
                return
            self.link.poke(addr, new, "seqw:aw_set")
        elif what == "aw_set":
            self.link.peek(addr, len(new), "seqw:aw_chk")
        elif what == "aw_chk":
            if b != new:
                self._aw_stop("The MPC did not keep a change")
                return
            aw["todo"].pop(0)
            aw["written"] += 1
            aw["changed"].append((addr, new))
            self._aw_next()

    def _bw_next(self):
        bw = self._bw
        if bw["todo"]:
            off, old, _new, _why = bw["todo"][0]
            self.link.peek(self.seq["addr"] + off, len(old), "seqw:bw_get")
            return
        self._bw = None
        if bw["after"]:
            bw["after"]()
        self.logged.emit(bw["label"])
        self.header_changed.emit()
        self.wrote.emit()
        if bw["done"]:
            bw["done"](True)

    def _bw_stop(self, text, reread=True):
        bw, self._bw = self._bw, None
        self.message.emit(text)
        if reread:
            self.read()
        if bw["done"]:
            bw["done"](False)

    def _bw_step(self, what, d):
        bw = self._bw
        if not bw:
            return
        if d.get("timeout"):
            self._bw_stop("The MPC didn't answer: the change may or may not be in. Reading the sequence again")
            return
        b = bytes(d.get("bytes") or [])
        if what == "bw_ptr":
            if len(b) < 4 or struct.unpack("<I", b[:4])[0] != self.seq["addr"]:
                self._bw_stop("Another sequence is selected on the MPC: reading it again, nothing changed")
                return
            self._bw_next()
            return
        off, old, new, why = bw["todo"][0]
        if what == "bw_get":
            if b != old:                          # changed on the MPC since we read it: don't overwrite blindly
                if why:                           # a check-only item (old == new) with its own explanation
                    self._bw_stop(why, reread=False)
                else:
                    self._bw_stop("That changed on the MPC since the app read it: nothing written, reading again")
                return
            if b == new:
                bw["todo"].pop(0)
                self._bw_next()
                return
            self.link.poke(self.seq["addr"] + off, new, "seqw:bw_set")
        elif what == "bw_set":
            self.link.peek(self.seq["addr"] + off, len(new), "seqw:bw_chk")
        elif what == "bw_chk":
            if b != new:
                self._bw_stop("The MPC did not keep the change: reading the sequence again")
                return
            if off < S.HEAD_LEN:                  # header bytes: keep the app's copy equal, so the watch stays quiet
                raw = bytearray(self.seq["head_raw"])
                raw[off:off + len(new)] = new
                self.seq["head_raw"] = bytes(raw)
                h = S.parse_header(self.seq["head_raw"])
                self.seq["name"], self.seq["tempo"], self.seq["bars"] = h["name"], h["tempo"], h["bars"]
            bw["todo"].pop(0)
            self._bw_next()

    # ---- writing: note events (guarded). Velocity now; length / pad / time later use the same path.
    # One edit = (event number, {field: new value}), fields from seqread.EV_FIELDS ("vel", "len", "note", "tick").
    # Per job: check once that the same sequence is still selected. Per event: read its 16 bytes and compare them with
    # what the app read earlier (tick, track, type, note, velocity, length) -> only if they match, POKE just the bytes
    # that change -> read the 16 bytes back. Anything unexpected: stop, nothing more is written, read everything again.
    def note_event(self, idx):
        """The note dict (from the last read) of event number idx, or None."""
        if not self.seq:
            return None
        if self.seq.get("_by_idx") is None:
            self.seq["_by_idx"] = {n["idx"]: n for n in self.seq["notes"]}
        return self.seq["_by_idx"].get(idx)

    def move_bounds(self, evs):
        """For moving the events `evs` (event numbers) in time WITHOUT changing their order in memory: per event the
        tick range (lo, hi) it may take = the ticks of the nearest events before and after it that don't move along
        (every event counts: notes of all tracks, SysEx, other types). Equal ticks are fine (order kept)."""
        ticks = self.seq["ticks"]
        end = self.length - 1
        out = {}
        for e in evs:
            j = e - 1
            while j >= 0 and j in evs:
                j -= 1
            lo = ticks[j] if j >= 0 else 0
            j = e + 1
            while j < len(ticks) and j in evs:
                j += 1
            hi = min(ticks[j], end) if j < len(ticks) else end
            t = ticks[e]
            out[e] = (min(lo, t), max(hi, t))           # never a range that pushes the note itself (unsorted data)
        return out

    def write_notes(self, edits, label, done=None):
        """edits = [(event number, {"vel": 90}), ...]. done(ok, failed) at the end (lists of event numbers).
        Returns False (and writes nothing) if it can't start now."""
        L = self.link
        if not L.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to change notes on the MPC")
            return False
        if L.recording:
            self.message.emit("The MPC is recording: no changes now")
            return False
        if not self.seq or self._busy_writing() or self.reader.busy:
            self.message.emit("Busy with the MPC (reading or writing): try again in a moment")
            return False
        todo = [(i, dict(ch)) for i, ch in edits if self.note_event(i) is not None and ch]
        if not todo:
            return False
        self._ew = {"todo": todo, "ok": [], "failed": [], "label": label, "done": done}
        L.peek(S.CURSEQ, 4, "seqw:ew_ptr")
        return True

    def read_track(self, t, done, n=1):
        """Read track t's 0x30-byte record (2 PEEKs) -> done(dict from seqread.parse_track, or None).
        n > 1: the records of tracks t .. t+n-1 in one go (the whole table: read_track(1, done, 48) = 72 PEEKs,
        37 with MIDI Screen v18's 63-byte PEEK7)
        -> done({track: dict}) or None. All PEEKs go to the block the read started on (its address is kept)."""
        if not self.seq or self.link.recording:      # no PEEKs while recording (they'd land in the sequence)
            done(None)
            return
        self._tr = {"t": t, "n": n, "addr": self.seq["addr"], "buf": b"", "done": done}
        self.link.peek(self.seq["addr"] + S.TRACK_OFF + S.TRACK_SIZE * t,
                       min(getattr(self.link, "peek_max", S.PEEK_MAX), S.TRACK_SIZE * n), "seqw:tr")

    def _tr_step(self, d):
        tr = self._tr
        if not tr:
            return
        if d.get("timeout"):
            self._tr = None
            tr["done"](None)
            return
        tr["buf"] += bytes(d.get("bytes") or [])
        total = S.TRACK_SIZE * tr["n"]
        if len(tr["buf"]) < total:
            if self.link.recording:                  # recording started meanwhile: stop asking
                self._tr = None
                tr["done"](None)
                return
            a = tr["addr"] + S.TRACK_OFF + S.TRACK_SIZE * tr["t"] + len(tr["buf"])
            self.link.peek(a, min(getattr(self.link, "peek_max", S.PEEK_MAX), total - len(tr["buf"])), "seqw:tr")
            return
        self._tr = None
        b, size = tr["buf"], S.TRACK_SIZE
        if tr["n"] == 1:
            tr["done"](S.parse_track(b[:size]))
        else:
            tr["done"]({tr["t"] + i: S.parse_track(b[i * size:(i + 1) * size]) for i in range(tr["n"])})

    def _ev_addr(self, idx):
        return self.seq["addr"] + S.EV_OFF + S.EV_SIZE * idx

    def _edit_next(self):
        ew = self._ew
        if ew["todo"]:
            idx = ew["todo"][0][0]
            self.link.peek(self._ev_addr(idx), S.EV_SIZE, "seqw:ew_get")
            return
        self._edit_finish()

    def _edit_finish(self, abort_text=None):
        ew, self._ew = self._ew, None
        if abort_text:
            ew["failed"] += [i for i, _ in ew["todo"]]
            self.message.emit(abort_text)
        elif ew["failed"]:
            self.message.emit(f"The MPC did not keep {len(ew['failed'])} of the note changes: shown as before")
        if ew["ok"] and ew["label"]:
            self.logged.emit(ew["label"] + ("" if not ew["failed"] else f" ({len(ew['failed'])} failed)"))
        self.notes_written.emit(list(ew["ok"]), list(ew["failed"]))
        if ew["done"]:
            ew["done"](list(ew["ok"]), list(ew["failed"]))
        if abort_text:
            self.read()                                    # the app's picture is out of date: read it again

    @staticmethod
    def _expected(n):
        """The bytes we believe event n has (only the fields we know)."""
        return {"tick": n["tick"], "track": n["track"], "type": S.TYPE_NOTE, "note": n["note"], "vel": n["vel"],
                "len": n["len"], "level": n.get("level", 0)}

    @staticmethod
    def _get(b, field):
        off, size = S.EV_FIELDS[field]
        return int.from_bytes(b[off:off + size], "little")

    @staticmethod
    def _put(b, field, value):
        off, size = S.EV_FIELDS[field]
        b[off:off + size] = int(value).to_bytes(size, "little")

    def _edit_step(self, what, d):
        ew = self._ew
        if not ew:
            return
        if d.get("timeout"):
            self._edit_finish("The MPC didn't answer: some notes may not have changed. Reading the sequence again.")
            return
        b = bytearray(d.get("bytes") or [])
        if what == "ew_ptr":
            if len(b) < 4 or struct.unpack("<I", bytes(b[:4]))[0] != self.seq["addr"]:
                self._edit_finish("Another sequence is selected on the MPC: nothing changed, reading it again")
                return
            self._edit_next()
            return
        idx, ch = ew["todo"][0]
        n = self.note_event(idx)
        if what == "ew_get":
            if len(b) < S.EV_SIZE or any(self._get(b, f) != v for f, v in self._expected(n).items()):
                self._dbg(f"event {idx} not as expected: {bytes(b).hex(' ')}")
                self._edit_finish("The sequence changed on the MPC (that note isn't where the app thought): "
                                  "nothing more written, reading it again")
                return
            new = bytearray(b)
            for f, v in ch.items():
                self._put(new, f, v)
            diff = [k for k in range(S.EV_SIZE) if new[k] != b[k]]
            ew["new"] = new
            if not diff:                                   # already like that
                self._edit_done_one(idx, ch, True)
                return
            lo, hi = diff[0], diff[-1] + 1                 # POKE only the bytes that change (one block)
            self.link.poke(self._ev_addr(idx) + lo, new[lo:hi], "seqw:ew_set")
        elif what == "ew_set":
            self.link.peek(self._ev_addr(idx), S.EV_SIZE, "seqw:ew_chk")
        elif what == "ew_chk":
            self._edit_done_one(idx, ch, bytes(b[:S.EV_SIZE]) == bytes(ew["new"]))

    def _edit_done_one(self, idx, ch, ok):
        ew = self._ew
        ew["todo"].pop(0)
        if ok:
            n = self.note_event(idx)
            for f, v in ch.items():                         # the app's copy of the event follows
                n[f] = v                                    # (field names = the note dict's keys)
            if "tick" in ch:
                self.seq["ticks"][idx] = ch["tick"]         # event tick list (move bounds, playhead)
            ew["ok"].append(idx)
        else:
            ew["failed"].append(idx)
        self._edit_next()

    # ---- writing: add / remove notes, and moves past other events (MIDI Screen v13, only while the MPC is stopped)
    # These change the ORDER of the events in the MPC's memory, which a POKE can't do safely: MIDI Screen v13 shifts
    # the memory itself (NOTE_ADD / NOTE_DEL / NOTE_MOVE) and checks everything again on its side. Per job: check the
    # pointer once. Per op:
    #   add    NOTE_ADD with the 16 new bytes
    #   del    read the event, compare with the app's copy -> NOTE_DEL with exactly the 16 bytes we read
    #   move   read the event, compare -> (other pad: POKE the note byte, read it back) -> NOTE_MOVE with the new tick
    # After each OK the app's copy follows (the event numbers after that spot shift by one), so there is no 13 s
    # re-read. If the MPC put the event somewhere else than the app expected, the app reads everything again.
    # op dicts: {"op": "add", "tick", "track", "note", "vel", "len"} / {"op": "del", "n": note dict} /
    #           {"op": "move", "n": note dict, "tick": new tick, "note": new note number}
    def can_edit_structure(self):
        """None when add / remove / move can run now, otherwise the reason (one line for the status bar)."""
        L = self.link
        if not L.allow_writes:
            return "LIVE EDIT is off: switch it on (top right) to change notes on the MPC"
        if L.recording:
            return "The MPC is recording: no changes now"
        if L.playing:
            return "Stop the MPC first: adding, removing and moving notes past others only works while it's stopped"
        if (L.version or 0) < P.NOTES_VERSION:
            have = L.version
            L.version = None                     # ask again (maybe v13 was loaded since): the next CAPS round pings
            return (f"Adding / removing notes needs MIDI Screen v{P.NOTES_VERSION} on the MPC (this one says "
                    f"v{have}): load MIDISCR.WAV from duncehat\\build")
        if not self.seq or self._busy_writing() or self.reader.busy:
            return "Busy with the MPC (reading or writing): try again in a moment"
        return None

    def edit_structure(self, ops, label, done=None):
        """Run add / del / move ops in order. done(ok ops, failed ops) at the end. False = refused (says why)."""
        why = self.can_edit_structure()
        if why:
            self.message.emit(why)
            return False
        if not ops:
            return False
        self._sw = {"todo": [dict(o) for o in ops], "ok": [], "failed": [], "label": label, "done": done,
                    "desync": False}
        self.link.peek(S.CURSEQ, 4, "seqw:sw_ptr")
        return True

    def _sw_next(self):
        sw = self._sw
        if not sw["todo"]:
            self._sw_finish()
            return
        op = sw["todo"][0]
        if op["op"] == "add":
            op["bytes"] = S.event_bytes(op["tick"], op["track"], op["note"], op["vel"], op["len"], op.get("level", 0))
            self.link.note_add(self.seq["addr"], op["bytes"], "seqw:sw_add")
            return
        n = op["n"]
        if self.note_event(n["idx"]) is not n:         # not in the app's copy any more (removed earlier in this job)
            sw["todo"].pop(0)
            sw["failed"].append(op)
            self._sw_next()
            return
        self.link.peek(self._ev_addr(n["idx"]), S.EV_SIZE, "seqw:sw_get")

    def _sw_send(self, op):
        n, addr = op["n"], self.seq["addr"]
        if op["op"] == "del":
            self.link.note_del(addr, n["idx"], op["expected"], "seqw:sw_del")
        elif op["tick"] == n["tick"]:                  # only the pad changed: done already
            self._sw["todo"].pop(0)
            self._sw["ok"].append(op)
            self._sw_next()
        else:
            self.link.note_move(addr, n["idx"], op["expected"], op["tick"], "seqw:sw_move")

    def _sw_finish(self, abort_text=None, reread=True):
        sw, self._sw = self._sw, None
        if abort_text:
            sw["failed"] += sw["todo"]
            self.message.emit(abort_text)
        if sw["ok"] and sw["label"]:
            self.logged.emit(sw["label"] + ("" if not sw["failed"] else f" ({len(sw['failed'])} not done)"))
        if self.seq:
            self.status.emit(self.live_text())
        if sw["done"]:
            sw["done"](list(sw["ok"]), list(sw["failed"]))
        if (abort_text and reread) or sw["desync"]:
            if sw["desync"]:
                self._dbg("the MPC put an event somewhere else than the app expected -> read again")
            self.read()

    def _sw_step(self, what, d):
        sw = self._sw
        if not sw:
            return
        if d.get("timeout"):
            self._sw_finish("The MPC didn't answer: the change may or may not have happened. Reading the sequence again.")
            return
        op = sw["todo"][0] if sw["todo"] else None
        b = bytes(d.get("bytes") or [])
        if what == "sw_ptr":
            if len(b) < 4 or struct.unpack("<I", b[:4])[0] != self.seq["addr"]:
                self._sw_finish("Another sequence is selected on the MPC: nothing changed, reading it again")
                return
            self._sw_next()
        elif what == "sw_get":
            n = op["n"]
            if len(b) < S.EV_SIZE or any(self._get(b, f) != v for f, v in self._expected(n).items()):
                self._dbg(f"event {n['idx']} not as expected: {b.hex(' ')}")
                self._sw_finish("The sequence changed on the MPC (that note isn't where the app thought): "
                                "nothing more changed, reading it again")
                return
            op["expected"] = b[:S.EV_SIZE]
            if op["op"] == "move":                      # other pad and/or other tune: POKE those bytes first, in place
                new = bytearray(op["expected"])
                for f in ("note", "level"):
                    if op.get(f) is not None:
                        self._put(new, f, op[f])
                diff = [k for k in range(S.EV_SIZE) if new[k] != op["expected"][k]]
                if diff:
                    op["new"] = bytes(new)
                    lo, hi = diff[0], diff[-1] + 1
                    self.link.poke(self._ev_addr(n["idx"]) + lo, new[lo:hi], "seqw:sw_note")
                    return
            self._sw_send(op)
        elif what == "sw_note":
            self.link.peek(self._ev_addr(op["n"]["idx"]), S.EV_SIZE, "seqw:sw_nchk")
        elif what == "sw_nchk":
            if b[:S.EV_SIZE] != op["new"]:
                self._sw_finish("The MPC did not keep the new pad / tune of a moved note: reading the sequence again")
                return
            for f in ("note", "level"):
                if op.get(f) is not None:
                    op["n"][f] = op[f]
            op["expected"] = op["new"]
            self._sw_send(op)
        else:                                           # reply to NOTE_ADD / NOTE_DEL / NOTE_MOVE
            st = d.get("status")
            if st != P.NOTE_OK:
                reread = st in (P.NOTE_NOT_CURRENT, P.NOTE_CHANGED)
                self._sw_finish(f"Not done: {P.NOTE_STATUS.get(st, f'status {st}')}"
                                + (" · reading the sequence again" if reread else ""), reread=reread)
                return
            if what == "sw_add":
                self._local_add(op, d["idx"])
            elif what == "sw_del":
                self._local_del(op["n"])
            elif what == "sw_move":
                self._local_move(op["n"], d["idx"], op["tick"])
            sw["todo"].pop(0)
            sw["ok"].append(op)
            self.status.emit(self.live_text())          # the top bar's note count follows every note, not only the end
            self._sw_next()

    # the app's copy follows the MPC (same rules as the MPC: a new tick goes after the events with the same tick)
    def _place(self, tick, skip=None):
        j = 0
        for i, t in enumerate(self.seq["ticks"]):
            if i == skip:
                continue
            if t > tick:
                break
            j += 1
        return j

    def _resized(self, delta):
        h = bytearray(self.seq["head_raw"])
        struct.pack_into("<I", h, 0, struct.unpack_from("<I", h, 0)[0] + delta)   # block size: the watch checks it
        self.seq["head_raw"] = bytes(h)
        self.seq["notes"].sort(key=lambda m: m["idx"])
        self.seq["_by_idx"] = None

    def _local_add(self, op, j):
        seq = self.seq
        if self._place(op["tick"]) != j:
            self._sw["desync"] = True
        seq["ticks"].insert(j, op["tick"])
        for m in seq["notes"]:
            if m["idx"] >= j:
                m["idx"] += 1
        op["n"] = {"tick": op["tick"], "track": op["track"], "note": op["note"], "vel": op["vel"], "len": op["len"],
                   "level": op.get("level", 0), "idx": j}
        seq["notes"].append(op["n"])
        self._resized(S.EV_SIZE)

    def _local_del(self, n):
        seq, i = self.seq, n["idx"]
        seq["ticks"].pop(i)
        seq["notes"] = [m for m in seq["notes"] if m is not n]
        for m in seq["notes"]:
            if m["idx"] > i:
                m["idx"] -= 1
        self._resized(-S.EV_SIZE)

    def _local_move(self, n, j, tick):
        seq, i = self.seq, n["idx"]
        if self._place(tick, skip=i) != j:
            self._sw["desync"] = True
        seq["ticks"].pop(i)
        seq["ticks"].insert(j, tick)
        for m in seq["notes"]:
            if m is n:
                continue
            if i < m["idx"] <= j:
                m["idx"] -= 1
            elif j <= m["idx"] < i:
                m["idx"] += 1
        n["idx"], n["tick"] = j, tick
        self._resized(0)


# ------------------------------------------------------------------ app click -> the MPC selects that track
def track_at(codes, cursor):
    """The track the LCD cursor sits on, as the MPC500 shows it: bank letter + number, 'Tr:A1-Track01' -> 1,
    'B1' -> 13, 'D12' -> 48 (12 tracks per letter, like the pads). Plain numbers ('07') also count.
    codes = the 32 LCD characters (2 lines of 16), cursor = position 0..31, -1 = no cursor. None = no track there."""
    def ch(i):
        return chr(codes[i]) if 0 <= i < len(codes) else ""
    line = cursor // 16
    for at in (cursor, cursor - 1):
        if at < 0 or at // 16 != line:
            continue
        # walk left to the start of the label: digits, maybe one letter A-D in front of them
        lo = at
        while lo - 1 >= line * 16 and ch(lo - 1).isdigit():
            lo -= 1
        if not ch(lo).isdigit() and ch(lo) not in "ABCD":
            continue
        if ch(lo).isdigit() and lo - 1 >= line * 16 and ch(lo - 1) in "ABCD":
            lo -= 1                                       # cursor on a digit of 'A12': include the letter
        bank = "ABCD".index(ch(lo)) if ch(lo) in "ABCD" and ch(lo) else None
        hi = lo + (1 if bank is not None else 0)
        digits = ""
        while hi // 16 == line and ch(hi).isdigit():
            digits += ch(hi)
            hi += 1
        if not digits or not lo <= at < hi:
            continue
        n = int(digits)
        if bank is None:
            return n
        return bank * 12 + n if 1 <= n <= 12 else None
    return None


class FieldSelect(QObject):
    """Make the MPC change one number field the way a person would: press the page key, check on the LCD that the
    cursor is on that field, turn the DATA wheel. Every step is checked by reading the MPC's own number back
    (ADDR, a u16 in RAM):

        1. never while REC / OVERDUB is on (subclasses may refuse more, see `_refuse`)
        2. after the page key the cursor must be on the field showing the current value, else the wheel is not
           touched (a subclass may first walk the cursor there with the cursor keys, see `_walk`)
        3. the wheel first goes ONE step; only if the value moved by exactly 1 (= the cursor really is on our field)
           the rest follows. If it didn't move: one step back (undo whatever we nudged) and stop.
        4. read back; wrong -> correct (batches of single clicks, give up after 2 batches without progress)

    `select(v)` while a selection is running just changes the target: the running job aims at the new value.
    Subclasses: TrackSelect ([TRACK], track 1..48) and SeqSelect ([SEQUENCE], sequence 1..99)."""

    done = Signal(bool, str)              # ok, message
    KEY, ADDR, LO, HI = None, None, 1, 1
    NOUN, TAG = "value", "fsel:"
    WAIT_LCD = 1.5                        # s: how long we wait for the field on the LCD after pressing KEY
    SETTLE = 150                          # ms between a wheel turn and reading the value back (the OS needs a moment)
    BATCH = 8                             # wheel clicks per round, then read back (the OS's event queue is small)

    def __init__(self, link):
        super().__init__()
        self.link = link
        self.want = None
        self.step = None                  # None = idle, "lcd", "probe", "check"
        self.lcd = None                   # last (codes, cursor) seen
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._timeout)
        link.display.connect(self._on_display)
        link.peek_reply.connect(self._on_reply)

    # ---- what subclasses fill in
    def _cur(self):
        """The MPC's value as the app knows it now (read with the LEDs)."""
        raise NotImplementedError

    def _store(self, v):
        raise NotImplementedError

    def _field_value(self, codes, cursor):
        """The value the cursor sits on, if it is our field; None = cursor not on it (yet)."""
        raise NotImplementedError

    def _refuse(self, v):
        """Text = don't start (and why); None = go ahead."""
        if self.link.recording:
            return f"MPC is recording: not switching to {self.NOUN} {v:02d} (never while recording)"
        return None

    def _walk(self, codes, cursor):
        """Cursor not on our field: press a cursor key to get it there? True = pressed one (wait for the screen)."""
        return False

    def _addr(self):
        """Where the value is read back."""
        return self.ADDR

    def _matches(self, n):
        """Is the number under the cursor the MPC's current value (= the cursor is really on our field)?"""
        cur = self._cur()
        return cur is None or n == cur

    def _start(self, n):
        """The value the wheel turns from (normally what the LCD showed)."""
        return n

    def _after(self, v, delta):
        """What one wheel click of `delta` (+1/-1) should give, starting at v."""
        return v + delta

    def _clicks(self, v):
        """How many wheel clicks from v to the target (sign = direction)."""
        return self.want - v

    # ---- the job
    @property
    def busy(self):
        return self.step is not None

    def select(self, v):
        L = self.link
        why = self._refuse(v)
        if why:
            self.done.emit(False, why)
            return
        if not L.connected:
            self.done.emit(False, f"MPC not connected: can't select the {self.NOUN} there")
            return
        self.want = v
        if self.busy:
            return                        # the running job picks up the new target
        if self._cur() == v:
            self.done.emit(True, f"MPC is already on {self.NOUN} {v:02d}")
            return
        self.tries = 0
        self.moves = 0
        self.hold = 0.0
        self.step = "lcd"
        self._press_key(v)
        self.timer.start(int(self.WAIT_LCD * 1000))

    def _press_key(self, v):
        """Press the page key (the history gets one line for it, see link.tap)."""
        self.link.tap(self.KEY)

    def _lcd_text(self):
        if not self.lcd:
            return "(no LCD seen)"
        codes, cur = self.lcd
        txt = "".join(chr(c) if 32 <= c < 127 else "·" for c in codes)
        return f"'{txt[:16]}' / '{txt[16:]}', cursor at {cur}"

    def _on_display(self, codes, cursor):
        self.lcd = (list(codes), cursor)
        if self.step != "lcd" or time.time() < self.hold:
            return
        n = self._field_value(codes, cursor)
        if n is None or not self.LO <= n <= self.HI or not self._matches(n):
            if self._walk(codes, cursor):              # pressed a cursor key: look again once the screen changed
                self.moves += 1
                self.hold = time.time() + 0.25
                self.timer.start(int(self.WAIT_LCD * 1000))
            return                        # not (yet) our field: wait for the next screen or the timeout
        self.start = self._start(n)
        if self.start == self.want:
            self._finish(True)
            return
        self._turn(1 if self.want > self.start else -1, "probe")

    def _turn(self, delta, next_step):
        if self.link.recording:
            self._finish(False, "REC/OVERDUB came on: stopped")
            return
        self.step = next_step
        self.timer.stop()
        delta = max(-self.BATCH, min(self.BATCH, delta))
        self.link.wheel_steps(delta)      # single clicks: one big wheel message moves a field only a few steps
        self.last_delta = delta
        QTimer.singleShot(self.SETTLE + 40 * abs(delta), self._read)   # ~40 ms per click to send it

    def _read(self):
        if self.busy:
            self.link.peek(self._addr(), 2, self.TAG + self.step)
            self.timer.start(1500)

    def _on_reply(self, tag, d):
        if not tag.startswith(self.TAG) or tag[len(self.TAG):] != self.step:
            return
        self.timer.stop()
        b = d.get("bytes") or []
        if d.get("timeout") or len(b) < 2:
            self._finish(False, f"no answer when reading the {self.NOUN} back")
            return
        v = b[0] | b[1] << 8
        if self.step == "probe":
            if v == self._after(self.start, self.last_delta):
                self.before = v
                self._set(v)
                if v == self.want:
                    self._finish(True)
                else:
                    self._turn(self._clicks(v), "check")       # field confirmed: the rest in one go
            else:
                self.link.wheel_steps(-self.last_delta)        # undo the one step, whatever it changed
                self._finish(False, f"one DATA step didn't change the {self.NOUN} (still {v:02d}): stepped back. "
                                    f"MPC screen was {self._lcd_text()}")
        else:                                                  # "check": one batch done
            self._set(v)
            if v == self.want:
                self._finish(True)
                return
            if v == self.before:                               # a whole batch changed nothing: give up
                self.tries += 1
                if self.tries >= 2:
                    self._finish(False, f"MPC stays on {self.NOUN} {v:02d}, wanted {self.want:02d}")
                    return
            else:
                self.tries = 0
            self.before = v
            if self.LO <= v <= self.HI:
                self._turn(self._clicks(v), "check")
            else:
                self._finish(False, f"MPC reported {self.NOUN} {v} (not {self.LO}..{self.HI}): stopped")

    def _set(self, v):
        if self.LO <= v <= self.HI and v != self._cur():
            self._store(v)
            self.link.state_changed.emit()

    def _timeout(self):
        if self.step == "lcd":
            self._finish(False, f"after [{self.KEY}] the cursor wasn't on the {self.NOUN} number, so the DATA wheel "
                                f"was not touched. MPC screen: {self._lcd_text()}")
        elif self.busy:
            self._finish(False, f"no answer when reading the {self.NOUN} back")

    def _finish(self, ok, text=None):
        self.step = None
        self.timer.stop()
        self.done.emit(ok, text or f"MPC: {self.NOUN} {self.want:02d} selected")


class TrackSelect(FieldSelect):
    """[TRACK] page, field 'Tr:A1-Track01' (A1 = 1 ... D12 = 48), value read back from P.CUR_TRACK."""

    KEY, ADDR, LO, HI = "TRACK", P.CUR_TRACK, 1, 48
    NOUN, TAG = "track", "seqt:"
    describe = None                       # set by the page: track number -> "Track 03 (Snare)" for the history

    def select(self, v, log=True):
        """log = False: no history line for this one (the page's re-pick logs its own, once)."""
        self._log = log
        super().select(v)

    def _press_key(self, v):
        """[TRACK] without link.tap's bare "TRACK" history line: one line that says which track instead."""
        L = self.link
        L.press(self.KEY)
        L.release(self.KEY)
        if getattr(self, "_log", True):
            what = self.describe(v) if self.describe else f"Track {v:02d}"
            L.sent.emit(f"TRACK → {what}")

    def _cur(self):
        return self.link.mpc_track

    def _store(self, v):
        self.link.mpc_track = v

    def _field_value(self, codes, cursor):
        n = track_at(codes, cursor)
        cur = self.link.mpc_track
        if n is None and cur is not None and self._on_track_label(codes, cursor, cur):
            n = cur                       # digits blanked by the cursor blink ('Tr:B--'), but it is the track field
        return n

    @staticmethod
    def _on_track_label(codes, cursor, cur):
        """Cursor right after 'Tr:' on the bank letter of the current track (A = 1..12, B = 13..24, ...)."""
        txt = "".join(chr(c) if 32 <= c < 127 else " " for c in codes)
        return (3 <= cursor < len(txt) and txt[cursor - 3:cursor] == "Tr:"
                and txt[cursor] == "ABCD"[(cur - 1) // 12])


def seq_at(codes, cursor):
    """MAIN page, 2nd line 'Sq:01-Sequence01': the sequence number when the cursor is on its digits (LCD 19/20).
    -1 = the cursor is there but the digits are blanked by the cursor blink. None = not that field."""
    txt = "".join(chr(c) if 32 <= c < 127 else " " for c in codes)
    if len(txt) < 32 or not txt[16:].startswith("Sq:") or cursor not in (19, 20):
        return None
    d = txt[19:21]
    return int(d) if d.isdigit() else -1


class SeqSelect(FieldSelect):
    """[SEQUENCE] = the MAIN page; its 'Sq:' field. Two modes, like on the unit (manual ch. 3, "Next Sequence"):

    MPC stopped: the wheel switches the sequence; read back P.CUR_SEQ (u16, 1..99).
    MPC playing: the same wheel QUEUES a "next sequence": the MPC plays it when the current one reaches its end.
        Read back P.NEXT_SEQ (u16 at sequencer + 0xAE4, 0 = nothing queued). The OS's own setter (884B8620) SKIPS
        empty sequences, so one wheel click goes to the next USED number (from the sequences list, `used()`), and
        an empty sequence can't be queued at all. Picking the sequence that is playing = cancel the queue
        ([<STEP], as on the unit). Never while recording (the manual: next sequence can't be used then).

    [SEQUENCE] may leave the cursor on another field (bar, tempo): the cursor keys walk it to 'Sq:' first.
    On the MAIN page they only move the cursor, they never change a value."""

    KEY, ADDR, LO, HI = "SEQUENCE", P.CUR_SEQ, 1, 99
    NOUN, TAG = "sequence", "seqs:"
    MAX_MOVES = 6
    CANCEL_WAIT = 300                     # ms after [<STEP] before reading the queue back

    def __init__(self, link, used=None):
        super().__init__(link)
        self.used = used or (lambda: None)  # -> set of used sequence numbers (None = unknown)
        self.queue = False
        self._requeued = False            # this request already switched from "switch" to "queue" once
        self._why = ""                    # put in front of the finish message after such a switch

    def select(self, v, _requeue=False):
        L = self.link
        if not _requeue and not self.busy:
            self._requeued, self._why = False, ""
        if self.busy:
            if self.queue == (L.playing and not L.recording):
                self.want = v             # same mode: the running job aims at the new target
            return
        self.queue = bool(L.playing and not L.recording)
        if self.queue and v == L.mpc_seq:                     # the one that's playing: cancel the queue
            if not L.mpc_next:
                self.done.emit(True, f"Sequence {v:02d} is already playing")
                return
            self.want = 0
            self.step = "cancel"
            L.tap("STEP_BACK")
            QTimer.singleShot(self.CANCEL_WAIT, self._read)
            return
        used = self.used()
        if self.queue and used is not None and v not in used:
            self.done.emit(False, f"Sequence {v:02d} is empty: the MPC only queues sequences that have "
                                  "something in them")
            return
        super().select(v)

    def _refuse(self, v):
        if self.link.recording:
            return f"MPC is recording: not switching to sequence {v:02d} (never while recording)"
        return None

    def _cur(self):
        if self.queue:
            return self.link.mpc_next or self.link.mpc_seq    # the wheel turns from the queued one, else the playing one
        return self.link.mpc_seq

    def _store(self, v):
        if self.queue:
            self.link.mpc_next = v
        else:
            self.link.mpc_seq = v

    def _addr(self):
        return P.NEXT_SEQ if self.queue else P.CUR_SEQ

    def _matches(self, n):
        if self.queue:                    # the field may show the playing one or the queued one
            return n in (self.link.mpc_seq, self.link.mpc_next)
        return super()._matches(n)

    def _start(self, n):
        return self._cur() if self.queue else n

    def _steps(self, v, d):
        """Used numbers after v in direction d (+1/-1), nearest first; None = list unknown."""
        used = self.used()
        if used is None:
            return None
        return sorted((u for u in used if (u - v) * d > 0), key=lambda u: abs(u - v))

    def _after(self, v, delta):
        if not self.queue:
            return v + delta
        nxt = self._steps(v, delta)
        if nxt is None:
            return v + delta
        return nxt[0] if nxt else v       # nothing used that way: the OS leaves it

    def _clicks(self, v):
        if not self.queue:
            return self.want - v
        d = 1 if self.want > v else -1
        nxt = self._steps(v, d)
        if nxt is None:
            return self.want - v
        return d * sum(1 for u in nxt if (self.want - u) * d >= 0)

    # ---- the MPC started playing while we were switching (PLAY pressed on the MPC, or the app's hold ran out).
    # The wheel now QUEUES instead of switching, so the old job can't reach its target and the MPC plays whatever
    # number the wheel was passing. Do what the user wanted the playing way: queue the target as "next sequence".
    def _play_started(self):
        L = self.link
        return (self.busy and self.step not in ("cancel", "rq") and not self.queue and not self._requeued
                and L.playing and not L.recording)

    def _requeue(self):
        # Wheel clicks of the old batch that arrived after PLAY already turned the QUEUE (maybe all the way to our
        # target). So first read where the queue is (after the clicks settled), then queue from there.
        self.timer.stop()
        self._requeued = True
        self._why = f"The MPC started playing during the switch (on {self.link.mpc_seq or 0:02d}): "
        self.step = "rq"
        QTimer.singleShot(self.SETTLE + 200, lambda: self.link.peek(P.NEXT_SEQ, 2, self.TAG + "rq"))
        self.timer.start(2000)

    def _requeue_read(self, d):
        self.timer.stop()
        b = d.get("bytes") or []
        if d.get("timeout") or len(b) < 2:
            self._finish(False, "no answer when reading the queue back")
            return
        v = b[0] | b[1] << 8
        self.link.mpc_next = v
        self.link.state_changed.emit()
        want = self.want
        if v == want:                                   # the old clicks did it already
            self.queue = True
            self._finish(True)
            return
        self.step = None
        self.select(want, _requeue=True)

    def _turn(self, delta, next_step):
        if self._play_started():
            self._requeue()
            return
        super()._turn(delta, next_step)

    def _on_reply(self, tag, d):
        if tag == self.TAG + "rq" and self.step == "rq":
            self._requeue_read(d)
            return
        if self._play_started() and tag.startswith(self.TAG) and tag[len(self.TAG):] == self.step:
            self._requeue()
            return
        if tag == self.TAG + "cancel" and self.step == "cancel":
            self.timer.stop()
            b = d.get("bytes") or []
            if d.get("timeout") or len(b) < 2:
                self._finish(False, "no answer when reading the queue back")
                return
            v = b[0] | b[1] << 8
            self.link.mpc_next = v
            self.link.state_changed.emit()
            self._finish(v == 0, "Next sequence cancelled" if v == 0 else
                         f"[<STEP] didn't cancel the queue (still {v:02d})")
            return
        super()._on_reply(tag, d)

    def _read(self):
        if self.step == "cancel":
            self.link.peek(P.NEXT_SEQ, 2, self.TAG + "cancel")
            self.timer.start(1500)
            return
        super()._read()

    def _finish(self, ok, text=None):
        if not ok and self._play_started():              # failed because playback began: queue it instead
            self._requeue()
            return
        if ok and text is None and self.queue:
            text = f"Sequence {self.want:02d} queued: the MPC plays it when this one ends"
        super()._finish(ok, self._why + (text or f"MPC: sequence {self.want:02d} selected") if self._why else text)

    def _field_value(self, codes, cursor):
        n = seq_at(codes, cursor)
        if n == -1:
            return self._cur()            # on the field, digits mid-blink
        return n

    def _walk(self, codes, cursor):
        txt = "".join(chr(c) if 32 <= c < 127 else " " for c in codes)
        if not txt[16:].startswith("Sq:") or cursor < 0 or self.moves >= self.MAX_MOVES:
            return False                  # not the MAIN page (yet), no cursor, or tried enough
        if cursor < 16:
            key = "CURSOR_DOWN" if self.moves < 2 else "CURSOR_RIGHT"
        else:
            key = "CURSOR_RIGHT" if cursor < 19 else "CURSOR_LEFT"
        self.link.tap(key)
        return True


class ProgMaps(QObject):
    """Reads which program has which index (names at program + 4) and the pad -> note table of every program the
    sequence's tracks use, so each track's notes land on the right pad rows - not on the rows of whatever program
    the MPC is on right now (that made copies look like they replaced their originals, HW 2026-12-15).

        maps.load({"DJ-Hip_Set", "DRUMS2"})   ->  ready signal (only when something new was read)
        maps.note_map("DRUMS2")               ->  [48 notes] or None (unknown / OFF: use the current program)"""

    ready = Signal()
    MAX_PROGS = 64                        # safety cap for the name scan
    EMPTY_STOP = 2                        # stop the scan after this many empty slots in a row

    def __init__(self, link):
        super().__init__()
        self.link = link
        self.reset()
        link.peek_reply.connect(self._on_reply)

    def reset(self):
        """Forget everything (programs may have been loaded / renamed on the MPC)."""
        self.index = {}                   # program name -> index
        self.maps = {}                    # program name -> [48 MIDI notes]
        self.scanned = False
        self.busy = False
        self.need = set()

    @staticmethod
    def _key(name):
        return (name or "").strip()

    def note_map(self, prog):
        return self.maps.get(self._key(prog))

    def programs(self):
        """[(number, name)] of the MPC's programs, in slot order (after scan())."""
        return sorted((i, n) for n, i in self.index.items())

    def scan(self):
        """Read the program names (once); ready fires when done."""
        if self.scanned or self.busy:
            return
        self.busy, self.new = True, True
        self.i, self.empty = 0, 0
        self._ask_name()

    def load(self, names):
        need = {self._key(n) for n in names if self._key(n) and self._key(n).upper() != "OFF"}
        self.need |= {n for n in need if n not in self.maps}
        if not self.need or self.busy:
            return
        self.busy, self.new = True, False
        if self.scanned:
            self._next_map()
        else:
            self.i, self.empty = 0, 0
            self._ask_name()

    def _ask_name(self):
        self.link.peek(P.PROG_BASE + self.i * P.PROG_STRIDE + 4, 16, "seqm:name")

    def _next_map(self):
        while self.need:
            name = self.need.pop()
            if name in self.index:                       # (a name the MPC doesn't have: stays on the fallback)
                self.cur, self.buf = name, b""
                self.link.peek(P.PROG_BASE + self.index[name] * P.PROG_STRIDE + P.PAD_TO_NOTE, 32, "seqm:map")
                return
        self.busy = False
        if self.new:
            self.ready.emit()

    def _on_reply(self, tag, d):
        if not tag.startswith("seqm:") or not self.busy:
            return
        b = bytes(d.get("bytes") or [])
        if d.get("timeout"):
            self.busy = False                            # try again at the next load()
            return
        if tag == "seqm:name":
            name = b.split(b"\0")[0].decode("latin-1").strip()
            if name and name[0].isprintable():
                self.index.setdefault(name, self.i)      # (two programs with the same name: the first one)
                self.empty = 0
            else:
                self.empty += 1
            self.i += 1
            if self.empty < self.EMPTY_STOP and self.i < self.MAX_PROGS:
                self._ask_name()
            else:
                self.scanned = True
                self._next_map()
        elif tag == "seqm:map":
            self.buf += b
            if len(self.buf) < 48:
                a = P.PROG_BASE + self.index[self.cur] * P.PROG_STRIDE + P.PAD_TO_NOTE + len(self.buf)
                self.link.peek(a, 48 - len(self.buf), "seqm:map")
                return
            self.maps[self.cur] = list(self.buf[:48])
            self.new = True
            self._next_map()


def note_map_for(track, seq, link, maps):
    """pad -> note table that track uses: its own program's, else (OFF / not read yet) the MPC's current one."""
    tr = seq["tracks"].get(track) if seq else None
    m = maps.note_map(tr.get("program")) if maps and tr else None
    return m or link.note_map


def build_pattern(seq, link, maps=None):
    """MPC sequence -> Pattern for the grid (rows = pads; each note through its own track's program, see ProgMaps).
    Returns (pattern, lost notes)."""
    p = Pattern(seq["name"], seq["bars"], seq["tempo"] or 100.0)
    p.tracks = seq["tracks"]                  # the same dicts: mute updates show up without rebuilding
    lost = 0
    for e in seq["notes"]:
        m = note_map_for(e["track"], seq, link, maps)
        pad = m.index(e["note"]) if e["note"] in m else None
        if pad is None:
            lost += 1
            continue
        p.set_note(Note(pad, e["tick"], max(1, e["len"]), e["vel"], track=e["track"], level=e["level"],
                        ev=e.get("idx")))
    return p, lost


# ------------------------------------------------------------------ the grid, read-only
class LiveGrid(GridView):
    """The DAW grid's drawing, with only the edits that go straight into the MPC: click a note to see what it is;
    zoom/scroll as usual; click a pad name to hear it (not while the MPC records).
    LIVE EDIT on:
        velocity lane     drag bars up/down -> on release `edited` ("vel", [(note, old velocity)])
        note right edge   drag = length (snaps; Shift = free) -> on release `edited` ("len", [(note, old length)])
        note middle       drag up/down = other pad, left/right = time (snaps; Shift = free) -> `edited` ("move",
                          [(note, (old tick, old pad))]). While the MPC plays (or MIDI Screen < v13): never past the
                          events next to it in the MPC's memory. Stopped + v13: anywhere (the MPC reorders).
    MIDI Screen v13, MPC stopped (the page does the writing, LiveSeq.edit_structure):
        double-click empty spot   add a note there (pad row, snapped) on the picked track -> `add_requested`
        double-click a note       remove it; Del / Backspace = remove the selected notes -> `delete_requested`
        click an empty spot       puts the paste marker there (dashed line)
        drag on an empty spot     box select (Shift = add to the selection); works any time, LIVE EDIT or not; also
                                  Ctrl+drag (even on a note) and a drag from a pad name into the grid (tick 0 notes)
        Ctrl+C / Ctrl+X / Ctrl+V  copy / cut / paste at the marker, snapped to the grid (Ctrl+Shift+V = exactly there)
                                  -> `paste_requested`; the pasted notes come selected; Ctrl+A = select all
        Esc                       clears the selection; in the piano roll, with nothing selected: back to the pads
    The page writes them into the MPC (LiveSeq.write_notes) and puts back what the MPC didn't take.

    Velocity lane scope (it got crowded with every note of every track on one strip): the lane's own bars are the
    notes of the clicked pad row (click a note or a pad name) and of the focused track (track list); everything else
    is a faint hairline, and dragging only touches the lane's own bars. Click an empty spot / Esc = all notes again."""
    picked = Signal(object)          # Note or None
    pad_picked = Signal(int)         # a pad name in the left column was clicked
    edited = Signal(str, list)       # field ("vel" / "len"), [(Note, old value), ...] after a drag
    refused = Signal(str)            # an edit that can't happen now (LIVE EDIT off, recording, busy)
    add_requested = Signal(int, int, int)    # pad, tick, level byte (double-click on an empty spot; tune row = tune)
    delete_requested = Signal(list)      # [Note, ...]
    paste_requested = Signal(int)        # tick (the paste marker)
    move_requested = Signal(list, int)   # [Note, ...], target track (right-click menu)
    copy_requested = Signal(list, int)   # same, but copy (adds notes: MPC stopped, MIDI Screen v13)
    roll_requested = Signal(int)         # double-click on a pad name: open its piano roll
    roll_closed = Signal()               # ◂ PADS / Esc: back to all pads
    roll_key = Signal(int, bool)         # piano roll keyboard: semitone, down / up
    selection_changed = Signal()         # box select / Ctrl+A done (the page shows a summary of the selection)
    track_jump = Signal(object)          # note menu "Go to track": highlight the note's track, keep the note picked
    play_requested = Signal(object)      # note menu "Play": hear this note's pad (also with audition off)
    cursor_tick = None               # paste marker (tick) or None
    cursor_raw = None                # the marker's exact (unsnapped) tick: Ctrl+V snaps it to the grid of NOW
    live_clip = []                   # copied notes: [{"dt", "pad", "len", "vel", "track"}]
    busy = False                     # set by the page while a write job runs
    _quiet = False                   # picked by a right-click: no audition
    active_pad = None                # velocity lane scope: pad row (None = all pads)
    vel_hint_base = ""               # second line of the lane's label (set by the page: LIVE or read-only)
    bounds_for = None                # set by the page: {event numbers} -> {event: (lo tick, hi tick)} (LiveSeq)

    # ---- velocity lane scope
    def lane_scope(self, n):
        return ((self.active_pad is None or n.pad == self.active_pad)
                and (self.focus_track is None or n.track == self.focus_track))

    def scope_text(self):
        bits = []
        if self.active_pad is not None:
            bits.append(f"pad {pad_label(self.active_pad)}")
        if self.focus_track is not None:
            bits.append(f"track {self.focus_track:02d}")
        return " · ".join(bits) if bits else "all notes · click a pad"

    def set_active_pad(self, pad):
        self.active_pad = pad
        self.update()

    def paintEvent(self, e):
        self.vel_hint = f"{self.scope_text()}\n{self.vel_hint_base}"
        super().paintEvent(e)
        if self.cursor_tick is not None:                     # paste marker: dashed line where Ctrl+V pastes
            g = self.grid_rect()
            x = self.x_of(self.paste_tick())
            if g.left() <= x <= g.right():
                p = QPainter(self)
                pen = QPen(QColor(C["accent"]), 1.2, Qt.DashLine)
                p.setPen(pen)
                p.drawLine(QPointF(x, g.top()), QPointF(x, g.bottom()))
                p.end()
        d = self.drag
        if d and (d.get("mode") == "len" or (d.get("mode") == "move" and d.get("started"))):   # a label at the note
            a = d["anchor"]
            r = self.note_rect(a)
            text = f"{a.length} ticks · {self._len_mode()}" if d["mode"] == "len" else self._move_text()
            p = QPainter(self)
            p.setFont(ui_font(10, True))
            w = p.fontMetrics().horizontalAdvance(text) + 14
            box = QRectF(min(r.right() + 6, self.width() - w - 4), r.top() - 24, w, 20)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(C["danger"] if d.get("free") or d.get("blocked") else C["chrome"]))
            p.drawRoundedRect(box, 4, 4)
            p.setPen(QColor(C["text"]))
            p.drawText(box, Qt.AlignCenter, text)
            p.end()

    def _can_edit(self, what):
        """LIVE EDIT on, not recording, no write running? Otherwise say why (refused) and return False."""
        if not self.link.allow_writes:
            self.refused.emit(f"{what}: switch LIVE EDIT on (top right) to change notes on the MPC")
        elif self.link.recording:
            self.refused.emit("The MPC is recording: no changes now")
        elif self.busy:
            self.refused.emit("Still writing the last change to the MPC: try again in a moment")
        else:
            return True
        return False

    # ---- velocity lane
    def _vel_targets(self, t):
        """Notes under the mouse in the velocity lane: only the lane's own bars (scope), only what you can see
        (hide muted) and only notes that came from the MPC; the selected ones first (like the DAW grid)."""
        tol = max(4 / self.ppt, 3)
        near = [n for n in self.visible_notes() if abs(n.tick - t) <= tol and n.ev is not None and self.lane_scope(n)]
        if self.sel:
            sel = [n for n in near if n.id in self.sel]
            return sel or near
        return near

    def _vel_paint(self, pos):
        v = self.vel_rect()
        vel = int(max(1, min(127, round((v.bottom() - 3 - pos.y()) / (v.height() - 10) * 127))))
        for n in self._vel_targets(self.tick_of(pos.x())):
            n.vel = vel
            self.drag["touched"].add(n.id)
        self.message.emit(f"velocity {vel}")

    # ---- note length
    EDGE_MIN_W = 9                        # px: narrower notes are all "move" (zoom in to change their length)

    def _on_edge(self, n, pos):
        """Is pos on note n's length grip: the right end INSIDE the note (3..8 px, at least 6 px are left to move
        it). What you see is what you grab: a press just next to a note is an empty spot (box / paste marker).
        (Claude 2026-12-23: the old grip reached 6 px past narrow notes, so a box started there grabbed the note.)"""
        r = self.note_rect(n)
        if r.width() < self.EDGE_MIN_W or not r.contains(pos):
            return False
        return pos.x() > r.right() - max(3, min(8, r.width() / 4))

    def _len_drag(self, pos, free):
        d = self.drag
        d["free"], d["last"] = free, pos
        dt = (pos.x() - d["p0"].x()) / self.ppt
        step = 1 if free or self.snap <= 1 else self.snap
        dl = int(round(dt / step)) * step
        end = self.pat.length
        for n, old in d["orig"]:
            hi = max(old, end - n.tick)                   # not past the sequence end (unless it already was)
            n.length = max(1, min(old + dl, hi, 0xFFFF))  # u16 in the MPC's event
        a = d["anchor"]
        self.message.emit(f"length {a.length} ticks ({a.length / PPQ:.2f} beats) · {self._len_mode()}")

    def _len_mode(self):
        """'free' with Shift, otherwise the snap ('snap 1/16 · Shift = free')."""
        if self.drag and self.drag.get("free"):
            return "free"
        return f"snap {self.snap_name()} · Shift = free" if self.snap > 1 else "free"

    # ---- moving notes (pad / time)
    def _move_drag(self, pos, free):
        d = self.drag
        d["free"], d["last"] = free, pos
        if not d["started"]:
            if abs(pos.x() - d["p0"].x()) < 4 and abs(pos.y() - d["p0"].y()) < 4:
                return                                  # a click, not a drag (yet)
            if not self._can_edit("Move"):
                self.drag = None
                return
            d["started"] = True
            # Stopped + MIDI Screen v13: notes may pass others (the MPC reorders them). Otherwise: not past the
            # neighbouring events in memory (a plain POKE of the tick has to keep the order).
            d["bounded"] = bool(self.bounds_for) and (self.link.playing or (self.link.version or 0) < P.NOTES_VERSION)
            d["bounds"] = self.bounds_for({n.ev for n, _, _ in d["orig"]}) if d["bounded"] else {}
        a_tick = next(t for n, t, _ in d["orig"] if n is d["anchor"])
        raw = (pos.x() - d["p0"].x()) / self.ppt
        d["sideways"] = d.get("sideways") or abs(pos.x() - d["p0"].x()) >= 4
        if not d["sideways"]:
            dt = 0                                       # straight up/down: keep the time (no snapping onto the grid)
        else:
            dt = int(round(raw)) if free or self.snap <= 1 else self.snap_tick(a_tick + raw) - a_tick
        if d["bounded"]:
            lo = max((d["bounds"].get(n.ev, (0, 0))[0] - t for n, t, _ in d["orig"]), default=0)
            hi = min((d["bounds"].get(n.ev, (0, 0))[1] - t for n, t, _ in d["orig"]), default=0)
        else:                                            # anywhere inside the sequence
            lo = max((-t for _, t, _ in d["orig"]), default=0)
            hi = min((self.pat.length - 1 - t for _, t, _ in d["orig"]), default=0)
        d["blocked"] = not lo <= dt <= hi
        dt = max(lo, min(hi, dt))
        dp = self.pad_of(pos.y()) - self.pad_of(d["p0"].y())
        dp = max(-min(p for _, _, p in d["orig"]), min(47 - max(p for _, _, p in d["orig"]), dp))
        # An unfolded pad (12 LEVELS tune rows): up/down INSIDE its rows = another tune (the +0x0B byte), not another
        # pad. Only notes of unfolded pads get retuned; out of the pad's rows it's a normal pad move again.
        ap = next(p for n, _, p in d["orig"] if n is d["anchor"])
        dtu = 0
        if ap in self.unfolded:
            pad_now, tu1 = self.tune_at(pos.y())
            if pad_now == ap:
                dp = 0
                tu0 = self.tune_at(d["p0"].y())[1]
                if tu1 is None:                          # on the pad's own row: as if on its top tune row
                    tu1 = self._layout()["rows"][ap][0]
                dtu = tu1 - tu0 if tu0 is not None else 0
        d["dtu"] = dtu
        for n, t, p in d["orig"]:
            n.tick, n.pad = t + dt, p + dp
            lv0 = d["lv"][n.id]
            n.level = (S.tune_byte(max(S.tune_min(), min(S.tune_max(), S.tune_of(lv0) + dtu)))
                       if dtu and p in self.unfolded else lv0)
        if dp != d.get("last_dp"):                       # another pad row: hear it (like the DAW grid)
            d["last_dp"] = dp
            if dp and not self.link.recording:
                pad = d["anchor"].pad
                self.link.play_pad_note(pad, 90, True)
                QTimer.singleShot(90, lambda pd=pad: self.link.play_pad_note(pd, 0, False))

    def _move_text(self):
        d, a = self.drag, self.drag["anchor"]
        t = f"{self.fmt(a.tick)} · pad {pad_label(a.pad)} · {'free' if d.get('free') else 'snap ' + self.snap_name()}"
        if a.pad in self.unfolded:
            t += f" · tune {S.tune_label(a.level) or '0'}"
        if d.get("blocked") and d.get("bounded"):
            return t + " · can't pass the next note" + (" (stop the MPC to pass it)" if self.link.playing else "")
        return t

    # ---- mouse
    def mousePressEvent(self, e):
        self.setFocus()
        pos = e.position()
        g = self.grid_rect()
        if self.vel_rect().contains(pos) and e.button() == Qt.LeftButton:
            if self._can_edit("Velocity"):
                self.drag = {"mode": "vel", "before": {n.id: n.vel for n in self.pat.notes.values()},
                             "touched": set()}
                self._vel_paint(pos)
                self.update()
            return
        if self.roll is not None and pos.x() < HEADER_W:
            if pos.y() < RULER_H:                          # "◂ PADS" in the corner: back to all pads
                self.close_roll()
            elif g.top() < pos.y() < g.bottom() and e.button() == Qt.LeftButton:
                tune = self.tune_at(pos.y())[1]            # a key of the keyboard: hear the pad at that pitch
                if tune is not None:
                    self.drag = {"mode": "key", "tune": tune}
                    self._key(tune, True)
            return
        if pos.x() < HEADER_W and g.top() < pos.y() < g.bottom():
            pad, tune = self.tune_at(pos.y())
            if (pos.x() >= HEADER_W - ARROW_W - 6 and tune is None and 0 <= pad < 48
                    and (pad in self.unfolded or pad in self.tuned_pads())):
                self.toggle_unfold(pad)              # ▸ / ▾: 12 LEVELS tune rows
                self.message.emit(f"pad {pad_label(pad)}: " + ("one row per semitone (12 LEVELS Tune) · drag a note "
                                                               "up/down to retune it" if pad in self.unfolded
                                                               else "tune rows folded"))
                return
            if 0 <= pad < 48:
                self.pad_picked.emit(pad)
                self.set_active_pad(pad)
            if not self.link.recording:
                super().mousePressEvent(e)       # audition the pad
                if self.drag and self.drag.get("mode") == "audition" and e.button() == Qt.LeftButton:
                    # dragged on into the grid = a selection box from here (see mouseMoveEvent): the name column is
                    # the only spot left of tick 0, so a box can start before notes at the very start
                    self.drag.update(p0=pos, shift=bool(e.modifiers() & Qt.ShiftModifier))
            return
        n = self.note_at(pos) if g.contains(pos) else None
        if e.modifiers() & Qt.ControlModifier and e.button() == Qt.LeftButton:
            n = None                             # Ctrl+drag = selection box, also when it starts on a note (FL Studio)
        elif n is None and e.button() == Qt.LeftButton and g.contains(pos) and self.other_note_at(pos) is not None:
            self.message.emit("Another track's note: right-click it → Go to track")
        before_sel = set(self.sel)
        on_edge = bool(n and e.button() == Qt.LeftButton and n.ev is not None and self.link.allow_writes
                       and self._on_edge(n, pos))
        if n and e.modifiers() & Qt.ShiftModifier and not on_edge:
            self.sel.symmetric_difference_update({n.id})
        elif not n or n.id not in self.sel:
            self.sel = {n.id} if n else set()
        self.active_pad = n.pad if n else None
        if not n and g.contains(pos) and e.button() == Qt.LeftButton:
            # empty spot: a click puts the paste marker here (on release), a drag draws a selection box
            shift = bool(e.modifiers() & Qt.ShiftModifier)
            if shift:
                self.sel = before_sel
            self.drag = {"mode": "box", "p0": pos, "p1": pos, "base": before_sel if shift else set(), "moved": False}
        self.picked.emit(n)
        if on_edge and self._can_edit("Length"):
            ids = self.sel if n.id in self.sel else {n.id}
            notes = [m for m in self.pat.notes.values() if m.id in ids and m.ev is not None]
            self.drag = {"mode": "len", "p0": pos, "anchor": n, "orig": [(m, m.length) for m in notes],
                         "free": bool(e.modifiers() & Qt.ShiftModifier)}
            self.message.emit(f"length {n.length} ticks · {self._len_mode()}")
        elif (n and not on_edge and e.button() == Qt.LeftButton and n.ev is not None and self.link.allow_writes
              and not e.modifiers() & Qt.ShiftModifier):
            ids = self.sel if n.id in self.sel else {n.id}
            notes = [m for m in self.pat.notes.values() if m.id in ids and m.ev is not None]
            self.drag = {"mode": "move", "p0": pos, "anchor": n, "started": False,
                         "orig": [(m, m.tick, m.pad) for m in notes], "lv": {m.id: m.level for m in notes}}
        self.update()

    def mouseReleaseEvent(self, e):
        d, self.drag = self.drag, None
        if d and d.get("mode") == "box":
            if not d["moved"]:                       # a click, not a drag: paste marker here
                pos = e.position()
                self.cursor_raw = max(0, min(self.pat.length - 1, int(self.tick_of(pos.x()))))
                self.cursor_tick = max(0, min(self.pat.length - 1, self.snap_tick(self.cursor_raw, "floor")))
            else:
                k = len(self.sel)
                self.message.emit(f"{k} note{'s' * (k != 1)} selected" + (" · Ctrl+C to copy, Del to remove"
                                                                         if k else ""))
                self.selection_changed.emit()
        elif d and d.get("mode") == "audition":
            self.drag = d
            super().mouseReleaseEvent(e)
            self.drag = None
        elif d and d.get("mode") == "key":
            self._key(d["tune"], False)
        elif d and d.get("mode") == "vel":
            notes = self.pat.notes
            edits = [(notes[i], d["before"][i]) for i in d["touched"] if i in notes and notes[i].vel != d["before"][i]]
            if edits:
                self.edited.emit("vel", edits)
        elif d and d.get("mode") == "len":
            edits = [(n, old) for n, old in d["orig"] if n.length != old]
            if edits:
                self.edited.emit("len", edits)
        elif d and d.get("mode") == "move" and d["started"]:
            edits = [(n, (t, p, d["lv"][n.id])) for n, t, p in d["orig"] if (n.tick, n.pad, n.level) != (t, p, d["lv"][n.id])]
            if edits:
                self.edited.emit("move", edits)
        self.update()

    def mouseMoveEvent(self, e):
        m = self.drag.get("mode") if self.drag else None
        if m == "audition" and "p0" in self.drag and e.position().x() >= HEADER_W + 4:
            # from a pad name into the grid: the pad's note off, a box from the press on (it catches tick 0 notes;
            # Claude 2026-12-23: a box couldn't start left of them, the press there auditioned or grabbed a note)
            d = self.drag
            self.link.play_pad_note(d["pad"], 0, False)
            self.drag = {"mode": "box", "p0": d["p0"], "p1": d["p0"], "base": set(self.sel) if d["shift"] else set(),
                         "moved": False}
            if not d["shift"]:
                self.sel = set()
            self.active_pad = None                       # (like a box from an empty spot: the lane shows all notes)
            m = "box"
        if m == "key":                                   # glide over the keyboard with the button held
            tune = self.tune_at(e.position().y())[1]
            if tune is not None and tune != self.drag["tune"]:
                self._key(self.drag["tune"], False)
                self.drag["tune"] = tune
                self._key(tune, True)
            return
        if m == "box":
            d, pos = self.drag, e.position()
            d["p1"] = pos
            d["moved"] = d["moved"] or abs(pos.x() - d["p0"].x()) >= 4 or abs(pos.y() - d["p0"].y()) >= 4
            if d["moved"]:
                r = QRectF(d["p0"], pos).normalized()
                self.sel = set(d["base"]) | {n.id for n in self.visible_notes() if n.ev is not None
                                             and self.pickable(n) and r.intersects(self.note_rect(n))}
            self.update()
        elif m == "vel":
            self._vel_paint(e.position())
            self.update()
        elif m == "len":
            self._len_drag(e.position(), bool(e.modifiers() & Qt.ShiftModifier))
            self.update()
        elif m == "move":
            self._move_drag(e.position(), bool(e.modifiers() & Qt.ShiftModifier))
            self.update()
        elif not self.drag:
            super().mouseMoveEvent(e)                # hover highlight
            pos = e.position()
            arrow = None                             # the ▸ / ▾ button under the mouse
            if (self.roll is None and HEADER_W - ARROW_W - 6 <= pos.x() < HEADER_W
                    and self.grid_rect().top() < pos.y() < self.grid_rect().bottom()):
                pad, tune = self.tune_at(pos.y())
                if tune is None and (pad in self.unfolded or pad in self.tuned_pads()):
                    arrow = pad
            if arrow != self.hover_arrow:
                self.hover_arrow = arrow
                self.setToolTip("Show / hide this pad's 12 LEVELS tune rows (one row per semitone)" if arrow is not None
                                else "")
                self.update()
            if arrow is not None:
                self.setCursor(Qt.PointingHandCursor)
                return
            n = self.hover_note
            if n and self.link.allow_writes and n.ev is not None and self._on_edge(n, e.position()):
                self.setCursor(Qt.SizeHorCursor)     # grab here for length
            else:
                self.setCursor(Qt.PointingHandCursor if n else Qt.ArrowCursor)

    def leaveEvent(self, e):
        if self.hover_arrow is not None:
            self.hover_arrow = None
            self.update()
        super().leaveEvent(e)

    def mouseDoubleClickEvent(self, e):
        """Double-click: on an empty spot = add a note there, on a note = remove it (the page checks the rest)."""
        pos = e.position()
        g = self.grid_rect()
        if (e.button() == Qt.LeftButton and self.roll is None and pos.x() < HEADER_W - ARROW_W - 6
                and g.top() < pos.y() < g.bottom()):
            pad, tune = self.tune_at(pos.y())           # double-click a pad name: its piano roll
            if tune is None and 0 <= pad < 48:
                self.roll_requested.emit(pad)
            return
        if e.button() != Qt.LeftButton or not g.contains(pos):
            return
        self.drag = None
        n = self.note_at(pos)
        if n is not None:
            if n.ev is not None:
                self.delete_requested.emit([n])
            return
        pad, tune = self.tune_at(pos.y())
        if self.roll is not None and (tune is None or not S.tune_min() <= tune <= S.tune_max()):
            self.refused.emit("A note holds at most ±12 semitones of its own (the MPC's note tune byte): the darker "
                              "rows are for listening only. Load OCTNOTES.WAV on the MPC for ±36")
            return
        if 0 <= pad < 48:
            t = max(0, min(self.pat.length - 1, self.snap_tick(self.tick_of(pos.x()), "floor")))
            self.add_requested.emit(pad, t, S.tune_byte(tune) if tune is not None else 0)

    def paste_tick(self, free=False):
        """Where Ctrl+V pastes: the marker snapped to the grid as it is NOW, like a double-click add ("floor": the
        grid line at or before the spot). The grid may have changed since the click (Claude 2026-12-23: a paste
        landed on 13.1.08 with Grid 1/16, the marker was put with 1/32T). free (Ctrl+Shift+V) = exactly there."""
        if self.cursor_tick is None:
            return None
        raw = self.cursor_tick if self.cursor_raw is None else self.cursor_raw
        t = raw if free else self.snap_tick(raw, "floor")
        return max(0, min(self.pat.length - 1, t))

    def _shift_changed(self, e):
        d = self.drag
        if d and e.key() == Qt.Key_Shift and (d.get("mode") == "len" or (d.get("mode") == "move" and d["started"])):
            free = e.type() == QEvent.KeyPress              # same mouse spot, other mode
            (self._len_drag if d["mode"] == "len" else self._move_drag)(d.get("last", d["p0"]), free)
            self.update()
            return True
        return False

    def keyReleaseEvent(self, e):
        if not self._shift_changed(e):
            e.ignore()

    # ---- a highlighted track = only its notes can be picked (Rufus 2026-12-15: deleting the copies on track 05 also
    # deleted track 01's originals lying exactly under them, because selections ignored the highlight)
    # ---- piano roll keyboard
    def _key(self, tune, on):
        (self.roll_down.add if on else self.roll_down.discard)(tune)
        self.roll_key.emit(tune, on)
        self.update()

    def close_roll(self):
        for t in list(self.roll_down):
            self._key(t, False)
        self.leave_roll()
        self.active_pad = None
        self.roll_closed.emit()

    def pickable(self, n):
        return self.focus_track is None or n.track == self.focus_track

    def other_note_at(self, pos):
        """A note you can see but not pick (another track's, faded) under pos, or None."""
        for n in reversed(self.visible_notes()):
            if not self.pickable(n) and self.note_rect(n).contains(pos):
                return n
        return None

    def fold_counts(self, n):
        """Fold: a pad keeps its row when the highlighted track (or, with none, any track) has a note on it."""
        return self.pickable(n)

    _fold_seen = None                # pads that had a row since the last (re)fold: they keep it while you edit
    _fold_key = None

    def fold_hidden(self):
        """GridView's Fold, but a row you have seen stays while you edit: removing a pad's last note (or adding the
        first note on an empty track, which shows all 48 rows) would make the rows below jump, and the next click
        would land on another pad. Rows only go at a re-fold: Fold off / on, another highlighted track, hide muted,
        another sequence (`refold`)."""
        hidden = super().fold_hidden()
        if not self.fold or self.roll is not None:
            return hidden
        key = (self.focus_track, self.hide_muted)
        if self._fold_seen is None or self._fold_key != key:
            self._fold_key, self._fold_seen = key, set()
        self._fold_seen |= set(range(48)) - hidden
        return frozenset(hidden - self._fold_seen)

    def refold(self):
        """Fold afresh: only pads with notes get a row again."""
        self._fold_seen = None
        self._lay = None

    # ---- Quantize (top bar button, Q, note menu): the selected notes onto the grid (the Grid box = self.snap)
    def grid_name(self):
        return self.snap_name() + (f" · swing {self.swing}%" if self.swung() else "")

    def quantize_selected(self):
        """Snap each selected note's start to the nearest grid line -> `edited` ("quant", [(note, (tick, pad,
        level))]); the page writes it like a move. While the MPC plays (or MIDI Screen < v13) a note can't pass
        its neighbours in memory: those stay where they are (counted in the message)."""
        sel = [n for n in self.selected() if n.ev is not None]
        if not sel:
            self.refused.emit("Quantize: select notes first (click, Shift+click, drag a box, Ctrl+A)")
            return
        if self.snap <= 1:
            self.refused.emit("Quantize: the Grid is off: pick 1/16 or so in the Grid box (top bar)")
            return
        if not self._can_edit("Quantize"):
            return
        bounded = bool(self.bounds_for) and (self.link.playing or (self.link.version or 0) < P.NOTES_VERSION)
        bounds = self.bounds_for({n.ev for n in sel}) if bounded else {}
        edits, stuck = [], 0
        for n in sel:
            t = max(0, min(self.pat.length - 1, self.snap_tick(n.tick)))
            if t == n.tick:
                continue
            if bounded and not bounds.get(n.ev, (t, t))[0] <= t <= bounds.get(n.ev, (t, t))[1]:
                stuck += 1                       # would pass another event while playing: leave it
                continue
            edits.append((n, (n.tick, n.pad, n.level)))
            n.tick = t
        if edits:
            self.edited.emit("quant", edits)
        more = f" · {stuck} would pass other notes while playing: stop the MPC for those" if stuck else ""
        if not edits:
            self.message.emit(f"Quantize: {'nothing moved' if stuck else 'already on the grid'} "
                              f"({self.grid_name()}){more}")
        elif stuck:
            self.message.emit(f"Quantize {len(edits)} notes to {self.grid_name()}{more}")
        self.update()

    # ---- Tab / Shift+Tab: next / previous note in time (Reaper style), the grid scrolls to it
    def focusNextPrevChild(self, nxt):
        return False                     # Tab is ours (stepping through notes), not "next widget"

    def step_note(self, d):
        """Select the next (d = 1) / previous (d = -1) note of what you can pick, sorted by time then pad. Starts
        after the selection, else from the paste marker / start. Wraps around at the end. Notes past the end of
        the sequence are skipped: the grid doesn't draw them (the top bar counts them: 'N past the end')."""
        end = self.pat.length
        notes = sorted((n for n in self.visible_notes() if self.pickable(n) and n.ev is not None and n.tick < end),
                       key=lambda n: (n.tick, n.pad, n.id))
        if not notes:
            self.refused.emit("No notes to step through" + (f" on track {self.focus_track:02d}"
                                                            if self.focus_track is not None else ""))
            return None
        cur = [i for i, n in enumerate(notes) if n.id in self.sel]
        if cur:
            i = max(cur) + 1 if d > 0 else min(cur) - 1
        else:
            t0 = self.cursor_tick or 0
            i = next((k for k, n in enumerate(notes) if n.tick >= t0), 0) if d > 0 else \
                max([k for k, n in enumerate(notes) if n.tick < t0] or [len(notes) - 1])
        n = notes[i % len(notes)]
        self.sel = {n.id}
        self.active_pad = n.pad
        self.show_note(n)
        self.picked.emit(n)
        self.update()
        return n

    def show_note(self, n):
        """Scroll (not zoom) so note n is on screen: sideways when it's near / past an edge, up/down to the middle."""
        g = self.grid_rect()
        x = self.x_of(n.tick)
        if x < g.left() + 20 or x + max(3.0, n.length * self.ppt) > g.right() - 20:
            self.scroll_x = max(0.0, n.tick - (g.width() / self.ppt) / 4)
            self.auto_fit = False
        r = self.note_rect(n)
        if r.top() < g.top() or r.bottom() > g.bottom():
            self.scroll_y += r.center().y() - g.center().y()
        self._clamp()
        self._sync_bars()

    def note_at(self, pos):
        for n in reversed(self.visible_notes()):
            if self.pickable(n) and self.note_rect(n).contains(pos):
                return n
        return None

    def selected(self):
        return [n for n in super().selected() if self.pickable(n)]

    def track_label(self, t):
        tr = self.pat.tracks.get(t)
        if not tr:
            return f"Track{t:02d} · no notes"
        return f"{tr.get('name') or f'Track{t:02d}'} · {tr.get('program') or '?'}"

    # ---- right-click on a note: the note menu (Rufus 2026-12-19: "a cool ass menu", go-to-track lives here)
    def notes_here(self, pos):
        """Every note under pos, top first: the one you see on top, then the ones behind it (faded tracks too)."""
        return [n for n in reversed(self.visible_notes()) if self.note_rect(n).contains(pos)]

    def note_line(self, n):
        tr = self.pat.tracks.get(n.track, {})
        names = self.link.pad_names
        name = names[n.pad] if n.pad < len(names) else ""
        return (f"Track {n.track:02d}" + (" (muted)" if tr.get("muted") else "") + f"  ·  {pad_label(n.pad)} {name}"
                f"  ·  {self.fmt(n.tick)}  ·  vel {n.vel}")

    def _menu_header(self, menu, n):
        """The LCD-style first line: track · pad · where · velocity (not clickable), bank colour on the left."""
        tr = self.pat.tracks.get(n.track, {})
        names = self.link.pad_names
        name = names[n.pad] if n.pad < len(names) else ""
        lab = QLabel(f"{(tr.get('name') or f'Track{n.track:02d}')[:16]}  ·  {pad_label(n.pad)} {name}\n"
                     f"{self.fmt(n.tick)}  ·  vel {n.vel}  ·  len {n.length}"
                     + (f"  ·  tune {S.tune_label(n.level)}" if S.tune_label(n.level) else "")
                     + ("  ·  MUTED" if tr.get("muted") else ""))
        lab.setStyleSheet(f"background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {C['lcd_top']}, "
                          f"stop:1 {C['lcd_bot']}); color: {C['dot_on']}; font-family: Consolas, 'Courier New', "
                          f"monospace; font-size: 12px; font-weight: bold; padding: 6px 10px; margin: 4px 4px 6px 8px;"
                          f" border-radius: 3px; border: 1px solid {C['lcd_edge']};")
        act = QWidgetAction(menu)
        act.setDefaultWidget(lab)
        act.setEnabled(False)
        menu.addAction(act)

    @staticmethod
    def menu_style(col):
        """Dark menu like the app, the note's bank colour as a stripe on the left and on the hovered item."""
        return (f"QMenu {{ background: {C['chrome']}; color: {C['text']}; border: 1px solid {C['line']};"
                f" border-left: 4px solid {col}; padding: 4px 0; }}"
                f" QMenu::item {{ padding: 5px 28px 5px 14px; }}"
                f" QMenu::item:selected {{ background: {C['chrome_hi']}; color: {col}; }}"
                f" QMenu::item:disabled {{ color: #5a5a60; }}"
                f" QMenu::separator {{ height: 1px; background: {C['line']}; margin: 4px 8px; }}"
                f" QMenu::section {{ color: {C['text_dim']}; padding: 6px 14px 2px; font-size: 10px; }}")

    def _section(self, m, text):
        m.addSection(text) if hasattr(m, "addSection") else m.addSeparator()

    def _act(self, m, text, fn, shortcut=None, why=None):
        """One menu item; why = reason it can't happen now (greyed out, reason on hover)."""
        a = m.addAction(text)
        if shortcut:
            a.setShortcut(shortcut)
            a.setShortcutVisibleInContextMenu(True)
        if why:
            a.setEnabled(False)
            a.setToolTip(why)
        else:
            a.triggered.connect(fn)
        return a

    def _edit_why(self):
        if not self.link.allow_writes:
            return "Switch LIVE EDIT on (top right) to change notes on the MPC"
        if self.link.recording:
            return "The MPC is recording: no changes now"
        if self.busy:
            return "Still writing the last change to the MPC"
        return None

    def note_menu(self, here, at):
        """The menu for the notes under the mouse (here[0] = the one on top)."""
        top = next((n for n in here if self.pickable(n)), here[0])
        mine = self.pickable(top)
        if mine and top.id not in self.sel:          # right-click an unselected note: it becomes the selection
            self.sel = {top.id}
            self.active_pad = top.pad
            self._quiet = True                       # (no audition for a right-click)
            self.picked.emit(top)
            self._quiet = False
            self.update()
        col = BANK_COLS[top.pad // 12]
        m = QMenu(self)
        m.setToolTipsVisible(True)
        m.setStyleSheet(self.menu_style(col))
        self._menu_header(m, top)
        if len(here) > 1:                            # the notes behind it, faded ones too
            sub = m.addMenu(f"Notes here ({len(here)})")
            sub.setStyleSheet(self.menu_style(col))
            for n in here:
                def pick(_c=False, n=n):
                    if self.pickable(n):
                        self.sel, self.active_pad = {n.id}, n.pad
                        self.picked.emit(n)
                        self.update()
                    else:
                        self.track_jump.emit(n)      # behind = another track: go there, it gets picked
                sub.addAction(self.note_line(n) + ("" if self.pickable(n) else "   → go there")).triggered.connect(pick)
        self._section(m, "GO TO")
        here_track = top.track == self.focus_track
        self._act(m, f"Go to track {top.track:02d}", lambda: self.track_jump.emit(top),
                  why="This is the highlighted track" if here_track else None)

        def roll():
            if not self.pickable(top) or self.focus_track is None:
                self.track_jump.emit(top)
            self.roll_requested.emit(top.pad)
        self._act(m, f"Piano roll for {pad_label(top.pad)}", roll,
                  why="Already in the piano roll" if self.roll is not None else None)
        self._act(m, "Play it", lambda: self.play_requested.emit(top),
                  why="The MPC is recording: it would record the hit" if self.link.recording else None)
        if not mine:
            m.addSeparator()
            a = m.addAction(f"Go to track {top.track:02d} to select or edit this note")
            a.setEnabled(False)
            self._popup(m, at)
            return
        self._section(m, "SELECT")
        t, pad = top.track, top.pad

        def select(ids, what):
            self.sel = ids
            self.active_pad = pad
            self.selection_changed.emit()
            self.message.emit(f"{len(ids)} notes selected: {what}")
            self.update()
        mine_ids = lambda keep: {n.id for n in self.visible_notes() if n.ev is not None and self.pickable(n) and keep(n)}
        self._act(m, f"All {pad_label(pad)} notes on track {t:02d}",
                  lambda: select(mine_ids(lambda n: n.pad == pad and n.track == t), f"{pad_label(pad)} on track {t:02d}"))
        if self.focus_track is None:
            self._act(m, f"All {pad_label(pad)} notes on all tracks",
                      lambda: select(mine_ids(lambda n: n.pad == pad), f"{pad_label(pad)} on all tracks"))
        self._act(m, f"All notes of track {t:02d}",
                  lambda: select(mine_ids(lambda n: n.track == t), f"track {t:02d}"))
        sel = [n for n in self.selected() if n.ev is not None]
        many = f"{len(sel)} note{'s' * (len(sel) > 1)}"
        self._section(m, "EDIT")
        self._act(m, f"Quantize {many} to {self.grid_name()}", self.quantize_selected, "Q",
                  why=self._edit_why() or ("The Grid is off (top bar)" if self.snap <= 1 else None))
        self._act(m, f"Delete {many}", lambda: self.delete_requested.emit(sel), "Del", why=self._edit_why())
        self._section(m, "MOVE / COPY")
        self._track_menu(m.addMenu(f"Move {many} to track"), sel, self.move_requested)
        self._track_menu(m.addMenu(f"Copy {many} to track"), sel, self.copy_requested)
        for a in m.actions():
            if a.menu():
                a.menu().setStyleSheet(self.menu_style(col))
        self._popup(m, at)

    def contextMenuEvent(self, e):
        """Right-click: a note = the note menu; pad name = select that pad's notes; with notes selected = move them
        to another track."""
        if self.drag:
            return
        pos = QPointF(e.pos())
        g = self.grid_rect()
        if g.contains(pos):
            here = self.notes_here(pos)
            if here:
                self.note_menu(here, e.globalPos())
                return
        m = QMenu(self)
        if pos.x() < HEADER_W and g.top() < pos.y() < g.bottom():
            pad = self.pad_of(pos.y())
            if 0 <= pad < 48:
                def pick(only_focus, pad=pad):
                    self.sel = {n.id for n in self.visible_notes() if n.pad == pad and n.ev is not None
                                and (not only_focus or n.track == self.focus_track)}
                    self.message.emit(f"{len(self.sel)} notes of pad {pad_label(pad)} selected · right-click: "
                                      "move to track")
                    self.update()
                if self.focus_track is not None:      # highlighted track: only its notes can be picked
                    m.addAction(f"Select pad {pad_label(pad)}'s notes on track {self.focus_track:02d}",
                                lambda: pick(True))
                else:
                    m.addAction(f"Select pad {pad_label(pad)}'s notes on all tracks", lambda: pick(False))
                m.addSeparator()
        sel = [n for n in self.selected() if n.ev is not None]
        if sel:
            many = f"{len(sel)} selected note{'s' * (len(sel) > 1)}"
            self._track_menu(m.addMenu(f"Move {many} to track"), sel, self.move_requested)
            self._track_menu(m.addMenu(f"Copy {many} to track"), sel, self.copy_requested)
        else:
            a = m.addAction("Select notes first (drag a box, or right-click a pad name) to move them to a track")
            a.setEnabled(False)
        self._popup(m, e.globalPos())

    def _track_menu(self, sub, sel, signal):
        """Banks A-D, 12 tracks each; picking one emits signal(sel, track)."""
        for b, bank in enumerate("ABCD"):
            bm = sub.addMenu(f"{bank}1 – {bank}12  (tracks {b * 12 + 1:02d}–{b * 12 + 12:02d})")
            for i in range(1, 13):
                t = b * 12 + i
                a = bm.addAction(f"{bank}{i}  ·  {t:02d}  {self.track_label(t)}")
                a.setEnabled(any(n.track != t for n in sel))
                # t=t, sel=sel: freeze this entry's values (else every entry would use the loop's last t)
                a.triggered.connect(lambda _c=False, t=t, sel=sel: signal.emit(sel, t))

    def _popup(self, menu, at):
        """Open a menu, don't wait: the choice runs through the items' triggered signals (its own method so tests
        can look at the menu instead)."""
        popup(self, menu, at)

    def keyPressEvent(self, e):
        if self._shift_changed(e):
            return
        # Esc: first the selection goes (nothing left for a stray Del), the next Esc leaves the piano roll
        if e.key() == Qt.Key_Escape and not self.drag and self.roll is not None and not self.sel:
            self.close_roll()
            return
        if e.key() == Qt.Key_Escape and not self.drag:
            self.sel = set()
            self.active_pad = None
            self.picked.emit(None)
            self.update()
            return
        if self.drag:
            e.ignore()
            return
        k, ctrl = e.key(), bool(e.modifiers() & Qt.ControlModifier)
        sel = [n for n in self.selected() if n.ev is not None]
        if k in (Qt.Key_Delete, Qt.Key_Backspace) and sel:
            self.delete_requested.emit(sel)
        elif ctrl and k == Qt.Key_A:                 # (not the notes past the end: you can't see them)
            self.sel = {n.id for n in self.visible_notes() if self.pickable(n) and n.tick < self.pat.length}
            self.selection_changed.emit()
            self.update()
        elif k == Qt.Key_Q and not ctrl:
            self.quantize_selected()
        elif k in (Qt.Key_Tab, Qt.Key_Backtab) and not ctrl:
            self.step_note(-1 if k == Qt.Key_Backtab or e.modifiers() & Qt.ShiftModifier else 1)
        elif ctrl and k in (Qt.Key_C, Qt.Key_X) and sel:
            t0 = min(n.tick for n in sel)
            self.live_clip = [{"dt": n.tick - t0, "pad": n.pad, "len": n.length, "vel": n.vel, "track": n.track,
                               "level": n.level}
                              for n in sorted(sel, key=lambda n: n.tick)]
            self.message.emit(f"{len(sel)} note{'s' * (len(sel) > 1)} copied · click where they go, Ctrl+V")
            if k == Qt.Key_X:
                self.delete_requested.emit(sel)
        elif ctrl and k == Qt.Key_V:
            if not self.live_clip:
                self.refused.emit("Nothing copied yet: select notes, Ctrl+C")
            elif self.cursor_tick is None:
                self.refused.emit("Click an empty spot first (dashed line): Ctrl+V pastes there")
            else:                                    # (Shift = free: no snapping, like dragging)
                self.paste_requested.emit(self.paste_tick(free=bool(e.modifiers() & Qt.ShiftModifier)))
        else:
            e.ignore()


# ------------------------------------------------------------------ top bar
class FitLabel(QLabel):
    """A one-line label that never pushes its neighbours away (the top bar's state line). It shows the longest of
    its variants (long -> short) that fits; when even the shortest doesn't, that one cut off with '…'. The full
    text is always in the tooltip. text() = the full text (what was set), not the shortened one on screen.
    The narrowest it gets = the shortest variant (so with variants the important part stays readable);
    a plain text without variants may shrink to 60 px."""

    def __init__(self, text=""):
        super().__init__()
        self._full, self._variants = "", [""]
        self.min_changed = None                   # called when the narrowest width changes (the top bar re-fits)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setText(text)

    def text(self):
        return self._full

    def setText(self, text, variants=None, tip=None):
        self._full = text
        self._variants = list(variants or [text])
        self.setToolTip(tip or text)
        fm = self.fontMetrics()
        short = fm.horizontalAdvance(self._variants[-1]) + 4 if variants else 60
        if short != self.minimumWidth():
            self.setMinimumWidth(short)
            if self.min_changed:
                self.min_changed()
        self._fit()

    def sizeHint(self):
        s = super().sizeHint()
        s.setWidth(self.fontMetrics().horizontalAdvance(self._variants[0]) + 4)
        return s

    def _fit(self):
        fm, w = self.fontMetrics(), self.width() - 4
        show = next((v for v in self._variants if fm.horizontalAdvance(v) <= w), None)
        if show is None:
            show = fm.elidedText(self._variants[-1], Qt.ElideRight, max(0, w))
        if show != super().text():
            super().setText(show)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()


class TopBar(QWidget):
    """The SEQ + TRACK top bar. It has to fit a 1366 px laptop screen too: when the window is too narrow for the
    whole bar, it tightens step by step (apply(level), level 0 = as designed; see SeqTrackPage._bar_level) instead
    of making the window wider. Each level's minimum width is measured (fonts differ per OS) by trying it, and the
    first level that fits is used; the window's minimum = the last (tightest) level's. Measured again only when a
    widget's size changes (a sequence name, LIVE EDIT ON/OFF, the state line)."""

    def __init__(self, apply, levels):
        super().__init__()
        self.apply, self.levels, self.level = apply, levels, 0
        self._mins, self._sig, self._busy = None, None, False

    def _signature(self):
        lay = self.layout()
        ws = [lay.itemAt(i).widget() for i in range(lay.count())]
        return (self.level,) + tuple((0 if w.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored else
                                      w.sizeHint().width(), w.minimumWidth(), w.isVisible()) for w in ws if w)

    def refit(self):
        if self._busy or self.layout() is None:
            return
        self._busy = True
        try:
            sig = self._signature()
            if self._mins is None or sig != self._sig:
                keep, mins = self.level, []
                for k in range(self.levels):
                    self.apply(k)
                    self.layout().invalidate()
                    mins.append(self.layout().minimumSize().width())
                self.apply(keep)
                self.layout().invalidate()
                old = self._mins
                self._mins, self._sig = mins, self._signature()
                if not old or old[-1] != mins[-1]:
                    self.updateGeometry()        # the window's minimum width changes
            w = self.width()
            lvl = next((k for k, m in enumerate(self._mins) if m <= w), self.levels - 1)
            if lvl != self.level:
                self.level = lvl
                self.apply(lvl)
                self._sig = self._signature()
        finally:
            self._busy = False

    def minimumSizeHint(self):
        s = super().minimumSizeHint()
        if self._mins:
            s.setWidth(self._mins[-1])
        return s

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.refit()

    def event(self, e):
        if e.type() == QEvent.LayoutRequest:      # a child's size changed: maybe another level fits now
            QTimer.singleShot(0, self.refit)
        return super().event(e)


# ------------------------------------------------------------------ track list
class TrackList(QListWidget):
    """The track list. A click on a row = highlight it (and, with 'click = select on MPC', select it on the MPC).
    QListWidget also moves the current row on a RIGHT press, so a right-click (just to open the track menu) would
    switch the MPC's track; while playing the pads then play / record on another track. So: the right button never
    changes the current row here; the menu (customContextMenuRequested) still opens and acts on the row under the
    mouse. (The right button's events are left unaccepted: newer Qt sends the context menu event only then.)"""

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:
            e.ignore()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if e.buttons() & Qt.RightButton:
            e.ignore()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.RightButton:          # (would emit itemClicked for the row)
            e.ignore()
            return
        super().mouseReleaseEvent(e)


class TrackRow(QWidget):
    def __init__(self, num, track, count, on_mute, on_solo):
        super().__init__()
        self.num = num
        self.empty = count == 0                   # no notes: name + count dimmed (the 48 button lists these too)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 2, 6, 2)
        lay.setSpacing(6)
        n = QLabel(f"{num:02d}")
        n.setFixedWidth(22)
        n.setAlignment(Qt.AlignCenter)
        self.num_lbl = n
        self.set_mpc(False)
        self.name = QLabel()
        self.name.setStyleSheet("font-weight: bold;")
        self.prog = QLabel()
        self.prog.setStyleSheet(f"color: {C['text_dim']};")
        for lbl in (self.name, self.prog):    # a long name / program gets clipped, it doesn't squeeze the count
            lbl.setMinimumWidth(1)
        self.cnt = QLabel(str(count))
        self.cnt.setStyleSheet(f"color: {C['text_dim']};")
        self.cnt.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.cnt.setToolTip("notes on this track")
        self.cnt.ensurePolished()             # (the style sheet's font) -> room for the whole number ("5560")
        self.cnt.setMinimumWidth(self.cnt.fontMetrics().horizontalAdvance(self.cnt.text()) + 4)
        self.mute = QPushButton("M")
        self.mute.setCheckable(True)
        self.mute.setFixedSize(26, 22)
        self.mute.setToolTip("Mute / unmute this track on the MPC")
        self.mute.clicked.connect(lambda on: on_mute(num, on))
        self.solo = QPushButton("S")
        self.solo.setCheckable(True)
        self.solo.setFixedSize(26, 22)
        self.solo.setToolTip("Solo: only this track plays (click it again: solo off).\n"
                             "Ctrl+click: add / remove this track from the solo.\n"
                             "MIDI Screen v15: the MPC's own solo (mutes untouched; opening / leaving TRACK MUTE\n"
                             "on the MPC can switch it off). Older MIDI Screen: the others get muted, and SAVE on\n"
                             "the MPC while that solo is on saves those mutes.")
        self.solo.clicked.connect(lambda _on: on_solo(num, bool(QApplication.keyboardModifiers()
                                                                 & (Qt.ControlModifier | Qt.ShiftModifier))))
        col = QVBoxLayout()
        col.setSpacing(0)
        col.addWidget(self.name)
        col.addWidget(self.prog)
        lay.addWidget(n)
        lay.addLayout(col, 1)
        lay.addWidget(self.cnt)
        lay.addWidget(self.mute)
        lay.addWidget(self.solo)
        self.update_from(track)

    def set_mpc(self, on):
        """on = this is the track the MPC is on right now: the number gets a yellow badge (like a lit LED)."""
        if on:
            self.num_lbl.setStyleSheet(f"background: {C['accent']}; color: {C['bg']}; font-weight: bold;"
                                       " border-radius: 3px;")
            self.num_lbl.setToolTip("The MPC is on this track right now")
        else:
            self.num_lbl.setStyleSheet(f"color: {C['accent']}; font-weight: bold;")
            self.num_lbl.setToolTip("")

    def update_from(self, track, soloed=False, solo_on=False, before_solo=None, native=False):
        """before_solo = this track's mute from before the solo (only while a solo is on). Then M shows THAT,
        dimmed and locked: your own mute setup stays visible during the solo and comes back at solo off.
        native = the MPC's own solo (MIDI Screen v15): mutes are untouched by it, so M stays usable."""
        self.name.setText(track["name"] or f"Track{self.num:02d}")
        self.prog.setText(track["program"])
        self.mute.blockSignals(True)
        self.mute.setChecked(track["muted"] if before_solo is None else before_solo)
        self.mute.blockSignals(False)
        self.mute.setStyleSheet("QPushButton { padding: 0; font-weight: bold; }"
                                "QPushButton:checked { background: #3a1612; color: %s; border-color: %s; }"
                                "QPushButton:checked:disabled { background: #22100d; color: #8a3a32;"
                                " border-color: #5a2a24; }"
                                % (C["danger"], C["danger"]))
        self.mute.setToolTip("Mute / unmute this track on the MPC (heard again once solo is off)" if native else
                             "Your mute from before the solo: it comes back at solo off" if solo_on else
                             "Mute / unmute this track on the MPC")
        self.name.setStyleSheet(("font-weight: normal;" if self.empty else "font-weight: bold;")
                                + (f" color: {C['text_dim']};" if track["muted"] or self.empty else ""))
        self.solo.blockSignals(True)
        self.solo.setChecked(soloed)
        self.solo.blockSignals(False)
        self.solo.setStyleSheet("QPushButton { padding: 0; font-weight: bold; }"
                                "QPushButton:checked { background: #2e2a10; color: %s; border-color: %s; }"
                                % (C["accent"], C["accent"]))
        self.mute.setEnabled(native or not solo_on)   # old app-made solo: M would fight with it


# ------------------------------------------------------------------ the page
class SeqTrackPage(QWidget):
    message = Signal(str)
    logged = Signal(str)

    def __init__(self, link, parent=None):
        super().__init__(parent)
        self.link = link
        self.live = LiveSeq(link)
        self.holder = Project()                  # the grid wants a project; this one is never saved
        self.grid = LiveGrid(self.holder, link)
        self.grid.show_names = True
        self.rows = {}

        # top bar
        bar = QHBoxLayout()
        bar.setContentsMargins(8, 6, 8, 6)
        bar.setSpacing(8)
        h = QLabel("SEQUENCE")
        h.setObjectName("h")
        self.title = QPushButton("—")             # the sequence name: click = rename on the MPC
        self.title.setFlat(True)
        self.title.setCursor(Qt.PointingHandCursor)
        self.title.setStyleSheet("QPushButton { font-size: 15px; font-weight: 900; border: none; padding: 0 2px; }"
                                 f"QPushButton:hover {{ color: {C['accent']}; }}")
        self.title.setToolTip("Rename this sequence on the MPC (max 10 characters; needs LIVE EDIT)")
        self.title.clicked.connect(self._rename_seq)
        self.bars_box = QSpinBox()                 # the sequence length: changes go to the MPC (LIVE EDIT, stopped)
        self.bars_box.setRange(S.BARS_MIN, S.BARS_MAX)
        self.bars_box.setSuffix(" bars")
        self.bars_box.setKeyboardTracking(False)
        self.bars_box.setFocusPolicy(Qt.StrongFocus)
        self.bars_box.setMinimumWidth(90)
        self.bars_box.setToolTip("Length of this sequence (1 - 999 bars) on the MPC. Longer = empty bars at the end;\n"
                                 "shorter = the notes after the new end are removed (asks first). MPC stopped + LIVE "
                                 "EDIT.\nWritten a moment after you stop clicking.")
        self.bars_box.valueChanged.connect(self._bars_turned)
        self._bars_timer = QTimer(self)
        self._bars_timer.setSingleShot(True)
        self._bars_timer.setInterval(BARS_WAIT_MS)
        self._bars_timer.timeout.connect(self._bars_write)
        self.tempo_box = QDoubleSpinBox()          # the sequence tempo: changes go to the MPC (LIVE EDIT)
        self.tempo_box.setRange(S.TEMPO_MIN, S.TEMPO_MAX)
        self.tempo_box.setDecimals(1)
        self.tempo_box.setSingleStep(0.1)
        self.tempo_box.setSuffix(" bpm")
        self.tempo_box.setKeyboardTracking(False)  # typing: only Enter / leaving the box counts
        self.tempo_box.setFocusPolicy(Qt.StrongFocus)  # the mouse wheel only turns it after a click into it
        self.tempo_box.setMinimumWidth(100)
        self.tempo_box.setToolTip("Tempo of this sequence (30.0 - 300.0) on the MPC. Arrows / wheel: 0.1, PgUp/PgDn: 1.\n"
                                  "Needs LIVE EDIT. Written half a second after you stop turning.")
        self.tempo_box.valueChanged.connect(self._tempo_turned)
        self._tempo_timer = QTimer(self)           # write once the turning stops (not one write per 0.1 step)
        self._tempo_timer.setSingleShot(True)
        self._tempo_timer.setInterval(TEMPO_WAIT_MS)
        self._tempo_timer.timeout.connect(self._tempo_write)
        self.state = FitLabel("not read yet")     # shortens itself (full text in the tooltip) so the top bar still
        self.state.setStyleSheet(f"color: {C['text_dim']};")   # fits next to Grid / Quantize; the note count stays
        self.follow = QCheckBox("follow MPC")
        self.follow.setChecked(True)
        self.follow.setToolTip("Keep watching the MPC: another sequence, new notes, mutes, the playhead.")
        self.follow.toggled.connect(lambda on: setattr(self.live, "follow", on))
        again = self.again_btn = QPushButton("↻  Read again")
        again.setToolTip("Read the whole sequence again (needed after in-place step edits on the MPC).")
        again.clicked.connect(self._read_again)
        self.writes = QPushButton()               # LIVE EDIT on/off: may the app change the MPC's memory?
        self.writes.setCheckable(True)
        self.writes.setMinimumWidth(130)
        self.writes.toggled.connect(self._set_live)
        self.pads_btn = QPushButton("PADS")
        self.pads_btn.setCheckable(True)
        self.pads_btn.setChecked(True)
        self.pads_btn.setToolTip("Show / hide the pad panel (sound settings of the current program, live)")
        self.seqs_btn = QPushButton("SEQS")
        self.seqs_btn.setCheckable(True)
        self.seqs_btn.setChecked(True)
        self.seqs_btn.setToolTip("Show / hide the list of all sequences on the MPC")
        fit = QPushButton("Fit")
        fit.setToolTip("Whole sequence in view (width)")
        fit.clicked.connect(self.grid.fit)
        self.grid_box = QComboBox()              # the grid: drag / length / add / paste snap here, Quantize uses it
        for name, ticks in SNAPS:
            self.grid_box.addItem(f"Grid {name}", ticks)
        self.grid_box.setCurrentIndex(next(i for i, (_n, t) in enumerate(SNAPS) if t == self.grid.snap))
        self.grid_box.setFocusPolicy(Qt.NoFocus)
        self.grid_box.setToolTip("Grid: dragging, length, double-click add and paste snap to it (Shift = free),\n"
                                 "and Quantize puts the selected notes on it. T = triplets.")
        self.grid_box.currentIndexChanged.connect(lambda i: self._grid_snap(self.grid_box.itemData(i)))
        self.grid_box.setToolTip(self.grid_box.toolTip() + "\nFollows the MPC's Timing Correct; with LIVE EDIT on, "
                                 "picking one here sets it on the MPC too\n(1/4 is app only: the MPC has no 1/4).")
        self.swing_box = QSpinBox()              # MPC swing 50..75 % (1/8, 1/16, 1/32 only)
        self.swing_box.setRange(50, 75)
        self.swing_box.setSuffix("% swing")
        self.swing_box.setValue(50)
        self.swing_box.setKeyboardTracking(False)
        self.swing_box.setFocusPolicy(Qt.StrongFocus)
        self.swing_box.setToolTip("Swing (like the MPC's Timing Correct window): every 2nd grid line comes later.\n"
                                  "50 = straight. Only with 1/8, 1/16, 1/32. Drag, add and Quantize use it.\n"
                                  "Follows the MPC; with LIVE EDIT on it sets the MPC's swing too.")
        self.swing_box.valueChanged.connect(self._swing_turned)
        self._swing_timer = QTimer(self)          # write once the turning stops
        self._swing_timer.setSingleShot(True)
        self._swing_timer.setInterval(TEMPO_WAIT_MS)
        self._swing_timer.timeout.connect(lambda: self._tc_write(swing=self.swing_box.value()))
        self._from_mpc = False                    # the grid box / swing box are being set FROM the MPC (no write back)
        self.quant_btn = QPushButton("Quantize")
        self.quant_btn.setFocusPolicy(Qt.NoFocus)
        self.quant_btn.setToolTip("Selected notes onto the grid (Q). Needs LIVE EDIT.\n"
                                  "While the MPC plays a note can't pass its neighbours: stop it for big moves.")
        self.quant_btn.clicked.connect(self.grid.quantize_selected)
        self.fold_btn = QPushButton("Fold")      # Ableton style: only pads with notes get a row
        self.fold_btn.setCheckable(True)
        self.fold_btn.setChecked(True)
        self.fold_btn.setFocusPolicy(Qt.NoFocus)
        self.fold_btn.setToolTip("Fold: only pads with notes on the highlighted track (or any track) get a row.\n"
                                 "Off = all 48 pads, e.g. to double-click a note onto an empty pad.\n"
                                 "A row stays while you edit (its last note removed): Fold off and on again tidies up.")
        self.grid.fold = True
        self.fold_btn.toggled.connect(self._fold)
        self.audition_cb = QCheckBox("audition")
        self.audition_cb.setChecked(True)
        self.audition_cb.setToolTip("Clicking a note (or Tab to it) plays its pad on the MPC, so you hear which one you\n"
                                    "grabbed. Plays the MPC's CURRENT program. Never while the MPC records.")
        zooms = []                                # zoom: ⇔ = time (Ctrl + wheel), ⇕ = row height (Alt + wheel)
        for text, tip, fn in (("⇔ −", "Zoom out in time (Ctrl + wheel)", lambda: self.grid.zoom_x(1 / 1.3)),
                              ("⇔ +", "Zoom in in time (Ctrl + wheel)", lambda: self.grid.zoom_x(1.3)),
                              ("⇕ −", "Shorter rows (Alt + wheel)", lambda: self.grid.zoom_y(1 / 1.15)),
                              ("⇕ +", "Taller rows (Alt + wheel)", lambda: self.grid.zoom_y(1.15))):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.setFocusPolicy(Qt.NoFocus)
            b.setAutoRepeat(True)
            b.clicked.connect(fn)
            b.setFixedWidth(42)                   # narrow: the top bar has to fit a 1920 px screen
            b.setStyleSheet("padding: 4px 2px;")  # (with the usual 10 px padding '⇔ −' didn't fit in 42 px)
            zooms.append(b)
        self.zooms = zooms
        self.seq_h = h
        for w in (h, self.title, self.bars_box, self.tempo_box, self.state):
            bar.addWidget(w)
        bar.setStretchFactor(self.state, 1)        # the state text takes the free room (and gives it up first)
        for w in (self.writes, self.follow, self.audition_cb, again, self.seqs_btn, self.pads_btn,
                  self.grid_box, self.swing_box, self.quant_btn, *zooms, self.fold_btn, fit):
            bar.addWidget(w)
        top = self.topbar = TopBar(self._bar_level, 5)
        top.setLayout(bar)
        top.setStyleSheet(f"background: {C['chrome']};")
        self.state.min_changed = top.refit

        # track list
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(8, 8, 4, 8)
        th = QHBoxLayout()
        t = QLabel("TRACKS")
        t.setObjectName("h")
        self.all_btn = QPushButton("All")
        self.all_btn.setCheckable(True)          # on = overview: every track the same, and it STAYS that way
        self.all_btn.setToolTip("Overview: all tracks the same (no highlight), Fold over every track's pads.\n"
                                "Stays on when the MPC changes track; click a track to leave it.")
        self.all_btn.clicked.connect(self._overview)
        # 48 = list every track, also the empty ones (dimmed); off = only tracks in use: with notes, set up on the
        # MPC (own name, a program, MIDI with a channel), the MPC's current one, and ones you clicked / edited
        self.all48_btn = QPushButton("48")
        self.all48_btn.setCheckable(True)
        self.all48_btn.setToolTip("ON: list all 48 tracks (empty ones dimmed).\n"
                                  "OFF: only tracks in use: with notes, set up on the MPC (own name, a program,\n"
                                  "MIDI with a channel), the MPC's current track, and tracks you clicked or edited.")
        self.all48_btn.toggled.connect(self._show_all48)
        # SOLO 21 + "solo off" live in this header row, next to All: a row that is already there, with a button
        # of the same height, so the track list doesn't jump down when a solo starts (it used to get its own row)
        # one yellow button shows the solo AND switches it off: "SOLO 21  ✕"
        self.solo_off = QPushButton("")
        self.solo_off.setStyleSheet(f"QPushButton {{ color: {C['accent']}; border-color: {C['accent']};"
                                    f" background: #2e2a10; font-weight: bold; padding: 4px 8px; }}")
        self.solo_off.clicked.connect(lambda: self._apply_solo(set()))
        self.solo_off.setVisible(False)
        th.addWidget(t)
        th.addStretch(1)
        th.addWidget(self.solo_off)
        th.addWidget(self.all48_btn)
        th.addWidget(self.all_btn)
        ll.addLayout(th)
        opts = QHBoxLayout()
        self.sel_cb = QCheckBox("click = select on MPC")
        self.sel_cb.setChecked(True)
        self.sel_cb.setToolTip("Clicking a track here also selects it on the MPC: the app presses [TRACK] and turns\n"
                               "the DATA wheel (checked step by step; never while the MPC records).")
        opts.addWidget(self.sel_cb)
        self.hide_cb = QCheckBox("hide muted")
        self.hide_cb.setToolTip("Hide muted tracks here and their notes in the grid (the MPC doesn't change)")
        self.hide_cb.toggled.connect(self._hide_muted)
        opts.addWidget(self.hide_cb)
        opts.addStretch(1)
        ll.addLayout(opts)
        self.solo = self._load_solo()  # sequence name -> {"saved": {track: muted before solo}, "on": {soloed}}
        self.tracks = TrackList()                           # right-click = menu only (never a track select)
        self.tracks.currentItemChanged.connect(self._row_picked)
        self.tracks.itemClicked.connect(self._row_clicked)   # also a click on the row that's already highlighted
        self.tracks.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tracks.customContextMenuRequested.connect(self._track_menu)
        ll.addWidget(self.tracks, 1)
        # The help under the list: one line per tip, wrapped to the column (it used to run off the right edge).
        # It gives its room up when the list needs it (a low window, many tracks: _fit_hint); the same text is
        # always the tooltip of the TRACKS heading.
        hint = self.hint = QLabel("Click a track to highlight it · All = overview of every track · "
                                  "48 = list the empty tracks too.\n"
                                  "M = mute · S = solo (Ctrl+click: more tracks).\n"
                                  "Dashed notes = muted track · +3 / −5 = 12 LEVELS tune (▸ = rows).\n"
                                  "Drag on an empty spot = select (Shift: add).\n"
                                  "MPC stopped + LIVE EDIT: double-click = add a note (on the highlighted track) / "
                                  "remove a note · Del.\n"
                                  "Ctrl+C, click a spot, Ctrl+V = paste there.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {C['text_dim']};")
        t.setToolTip(hint.text())
        ll.addWidget(hint)
        self.tracks.installEventFilter(self)         # list resized: room for the help? (_fit_hint)
        # all sequences on the MPC, above the tracks (drag the divider; SEQS button hides it)
        self.seqs = SeqPanel(link)
        self.seqs.picked.connect(self._seq_picked)
        self.seqs.play_next.connect(lambda: self._next_key("STEP_FWD"))
        self.seqs.cancel_next.connect(lambda: self._next_key("STEP_BACK"))
        self._seq_seen = None                               # MPC sequence number as last handled
        leftsplit = QSplitter(Qt.Vertical)
        leftsplit.addWidget(self.seqs)
        leftsplit.addWidget(left)
        leftsplit.setStretchFactor(1, 1)
        leftsplit.setSizes([260, 540])
        leftsplit.setMinimumWidth(230)
        leftsplit.setMaximumWidth(340)
        self.seqs_btn.toggled.connect(self.seqs.setVisible)

        # grid + scrollbars + note info
        self.hbar = QScrollBar(Qt.Horizontal)
        self.vbar = QScrollBar(Qt.Vertical)
        self.grid.hbar, self.grid.vbar = self.hbar, self.vbar
        self.hbar.valueChanged.connect(self.grid.set_hscroll)
        self.vbar.valueChanged.connect(self.grid.set_vscroll)
        mid = QWidget()
        ml = QVBoxLayout(mid)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(0)
        gl = QHBoxLayout()
        gl.setSpacing(0)
        gl.addWidget(self.grid, 1)
        gl.addWidget(self.vbar)
        ml.addLayout(gl, 1)
        ml.addWidget(self.hbar)
        self.info = QLabel("Click a note to see what it is.  Tab / Shift+Tab = next / previous note")
        self.info.setStyleSheet(f"background: {C['chrome']}; color: {C['text_dim']}; padding: 4px 10px;")
        self.info.setMinimumWidth(60)             # a long line (Ctrl+A's summary) is cut off, it never widens the
        self.info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)   # page (that would move / refit the grid)
        ml.addWidget(self.info)

        # the PAD panel under the grid (drag the divider to resize; PADS button in the top bar hides it)
        self.pads = PadPanel(link)
        self.pads.setObjectName("padpanel")
        self.pads.setAttribute(Qt.WA_StyledBackground, True)
        self.pads.setStyleSheet(f"#padpanel {{ background: {C['chrome']}; }} #padpanel QLabel {{ background: transparent; }}")
        vsplit = QSplitter(Qt.Vertical)
        vsplit.addWidget(mid)
        vsplit.addWidget(self.pads)
        vsplit.setStretchFactor(0, 1)
        vsplit.setSizes([560, 285])
        self.pads_btn.toggled.connect(self.pads.setVisible)
        self.pads.live.status.connect(lambda _t: self._pads_context())   # a program was (re)read

        split = QSplitter(Qt.Horizontal)
        split.addWidget(leftsplit)
        split.addWidget(vsplit)
        split.setStretchFactor(1, 1)
        split.setSizes([260, 1100])
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(top)
        lay.addWidget(split, 1)

        L = self.live
        L.changed.connect(self._rebuild)
        L.header_changed.connect(self._header)
        L.wrote.connect(self._redraw_mpc)
        self._lcd = None                                    # last MPC screen (codes, cursor): see _redraw_mpc
        link.display.connect(lambda codes, cur: setattr(self, "_lcd", (list(codes), cur)))
        L.mutes_changed.connect(self._mutes)
        L.octave_changed.connect(self._octave)
        L.mute_wrote.connect(self._redraw_mute_page)
        self._mute_hop = None                               # [SEQUENCE] -> [TRACK MUTE] in progress
        L.status.connect(self._state_text)
        L.tc_changed.connect(self._mpc_tc)
        L.message.connect(self.message)
        L.logged.connect(self.logged)
        self.grid.picked.connect(self._pick_note)
        self.grid.selection_changed.connect(self._show_selection)
        self.grid.track_jump.connect(self._note_track_jump)
        self.grid.play_requested.connect(lambda n: self._audition(n, force=True))
        self.grid.pad_picked.connect(self.pads.select_pad)
        self.grid.edited.connect(self._write_notes)
        self.grid.bounds_for = lambda evs: self.live.move_bounds(evs)
        self.grid.refused.connect(self.message)
        self.grid.add_requested.connect(self._add_note)
        self.aud = Audition(link)                    # piano roll keyboard: the pad at any pitch (chroma.py)
        self.aud.message.connect(self.message)
        self.grid.roll_requested.connect(self._open_roll)
        self.grid.roll_closed.connect(self._roll_closed)
        self.grid.roll_key.connect(self._roll_key)
        self.grid.delete_requested.connect(self._delete_notes)
        self.grid.paste_requested.connect(self._paste)
        self.grid.move_requested.connect(self._move_to_track)
        self.grid.copy_requested.connect(self._copy_to_track)
        self._last_track = None                  # track / velocity of the last clicked note: new notes use them
        self._last_vel = 127
        P = self.pads.live
        P.logged.connect(self.logged)
        P.message.connect(self.message)
        self.maps = ProgMaps(link)                          # each track's own program: note <-> pad rows
        self.maps.ready.connect(self._maps_ready)
        link.state_changed.connect(self._note_map_check)
        link.state_changed.connect(self._mpc_track_check)
        link.state_changed.connect(self._mpc_seq_check)
        self.sel = TrackSelect(link)                        # app click -> the MPC selects the track
        self.sel.describe = self._track_words               # its history line: "TRACK → Track 03 (Snare)"
        self.sel.done.connect(self._sel_done)   # after _note_map_check: a track change often changes
        self.seqsel = SeqSelect(link, used=lambda: set(self.seqs.lst.entries) if self.seqs.lst.used is not None
                                else None)          # click in the sequences list -> the MPC switches / queues
        self.seqsel.done.connect(self._seqsel_done)
        # PLAY / START / REC+PLAY from the app wait while the wheel is switching sequence (link.START_KEYS)
        link.hold_start = lambda: self.seqsel.busy and not self.seqsel.queue
        self.seqs.op_requested.connect(self._seq_op)        # right-click in the list: new / copy / delete (v14)
        self.seqs.can_op = self._seq_op_why
        self.seqs.can_fix = lambda: (None if self.link.allow_writes and not self.link.recording else "no")
        self._seqop = None                                  # label of the SEQ_OP waiting for its answer
        link.peek_reply.connect(self._seq_op_reply)
        self._pinned = {}                                   # tracks kept listed (also without notes) until another
                                                            # sequence: shown by hand, clicked, edited, emptied, or
                                                            # the MPC stayed on them: track -> record (see _keep)
        self._ghost = None                                  # the MPC's current track, listed although it has no notes
        self._ghost_since = None                            # when it got listed (None = hidden by hand: may go again)
        self._table = {}                                    # all 48 track records of this sequence (read once per
        self._table_name = None                             # sequence, in the background; _want_table)
        self._table_tries = 0
        self._pending_add = None                            # an add waiting for its track's program table
        self._retry = None                                  # key of an edit refused while busy ("Del"): said again at the end
        self._bounce = None                                 # track to come back to after a re-pick (program change)
        self._mpc_seen = None                               # the program too, and that one rebuilds the list
        self._rebuilt_name = None                           # sequence shown last (see _rebuild)
        self._map_seen = None
        self.anim = QTimer(self)
        self.anim.timeout.connect(self._tick)
        self.anim.start(33)
        self._writes_label()
        self._rebuild()

    # ---- the help under the track list: shown only while the list has room for all its tracks anyway
    def eventFilter(self, obj, e):
        if obj is self.tracks and e.type() == QEvent.Resize:
            QTimer.singleShot(0, self._fit_hint)
        return super().eventFilter(obj, e)

    def _fit_hint(self):
        """Hide the help when the list would need its room (the same answer whether it's shown or not, so it
        doesn't flip back and forth)."""
        lst, hint = self.tracks, self.hint
        rows = sum(lst.sizeHintForRow(i) for i in range(lst.count()) if not lst.item(i).isHidden())
        need = rows + 2 * lst.frameWidth()
        gap = hint.parentWidget().layout().spacing()
        hh = hint.heightForWidth(max(1, lst.width())) + gap
        room = lst.height() + (0 if hint.isHidden() else hh)    # list + help share this
        show = room - hh >= need
        if show == hint.isHidden():
            hint.setVisible(show)

    # ---- visibility: only watch the MPC while this page is shown
    def showEvent(self, e):
        self.live.active = True
        self.pads.set_active(True)
        self.link.set_led_interval(500)          # LEDs matter less here: half the LED reads (traffic budget)
        self.seqs.refresh()
        self.aud.fix_leftover()                  # a pad left retuned by a session that ended badly
        super().showEvent(e)

    def hideEvent(self, e):
        self.aud.restore()                       # never leave a pad retuned behind our back
        self.live.active = False
        self.pads.set_active(False)
        self.link.set_led_interval(250)
        super().hideEvent(e)

    # ---- piano roll (FL Studio style): one pad of the highlighted track, a keyboard on the left
    def _open_roll(self, pad):
        if not self.live.seq:
            return
        g = self.grid
        track = g.focus_track if g.focus_track is not None else self._track_for_new()
        if track is None:
            self.message.emit("Click a track first: the piano roll shows one pad of one track")
            return
        if g.focus_track != track:
            self._focus(track)
        g.enter_roll(pad)
        g.set_active_pad(pad)
        self.aud.select(pad)
        self.message.emit(f"Piano roll · pad {pad_label(pad)} · track {track:02d} · keys on the left = hear it · "
                          f"double-click = add a note · drag a note up/down = retune · Esc or \u25c2 PADS = back")

    def _roll_closed(self):
        self.aud.restore()
        self.message.emit("All pads again")

    def _roll_key(self, tune, on):
        if on:
            self.aud.press(tune, self._last_vel or 100)
        else:
            self.aud.release(tune, bool(self.grid.roll_down))

    def shutdown(self):
        """The app closes: put a retuned pad back before the link stops."""
        self.aud.restore_now()

    def _set_live(self, on):
        if on == self.link.allow_writes:
            self._writes_label()
            return
        self.link.allow_writes = on
        self._writes_label()
        self.pads._enable()
        self.logged.emit("LIVE EDIT on: changes go straight into the MPC" if on else "LIVE EDIT off (view only)")
        self.message.emit("LIVE EDIT on: mutes, pad settings and notes (velocity, length) change the MPC right away (its memory, "
                          "not the card: SAVE on the MPC to keep them)" if on else "LIVE EDIT off: the app only watches the MPC")

    # ---- the top bar on a narrow window (TopBar): tighter, shorter labels; tooltips keep the full story
    def _bar_level(self, k):
        """k = 0: the bar as designed (1600 px and wider). 1, 2: less room between the controls. 3: 'SEQ',
        '↻', 'follow'. 4 (a 1366 px screen): smaller zoom keys, 'LIVE EDIT' without ON/OFF (○ / ● and the red
        button show it), swing as 'NN%'."""
        self.topbar.layout().setSpacing((8, 6, 4, 4, 4)[k])
        self.seq_h.setText("SEQ" if k >= 3 else "SEQUENCE")
        self.again_btn.setText("↻" if k >= 3 else "↻  Read again")
        self.follow.setText("follow" if k >= 3 else "follow MPC")
        for b in self.zooms:
            b.setFixedWidth(36 if k >= 4 else 42)
        self.swing_box.setSuffix("%" if k >= 4 else "% swing")
        self._writes_label(k)

    def _state_text(self, text):
        """LiveSeq.status -> the top bar. The live line comes in variants (long -> short) and with its own tooltip."""
        live = self.live
        if live.seq and text == live.live_text():
            self.state.setText(text, live.live_variants(), live.live_tip())
        else:
            self.state.setText(text)

    def _writes_label(self, level=None):
        on = self.link.allow_writes
        short = (self.topbar.level if level is None else level) >= 4
        self.writes.blockSignals(True)
        self.writes.setChecked(on)
        self.writes.blockSignals(False)
        self.writes.setText(("●  LIVE EDIT" if on else "○  LIVE EDIT") if short else
                            ("●  LIVE EDIT: ON" if on else "○  LIVE EDIT: OFF"))
        self.writes.setMinimumWidth(0 if short else 130)
        self.grid.vel_hint_base = "drag bars: writes to MPC" if on else "read-only (LIVE EDIT off)"
        self.grid.update()
        self.writes.setStyleSheet(
            f"QPushButton {{ font-weight: bold; color: {C['text_dim']}; }}"
            f"QPushButton:checked {{ color: {C['danger']}; border-color: {C['danger']}; background: #3a1612; }}")
        self.writes.setToolTip("ON: mute buttons (and later edits) change the MPC's memory right away. Nothing is "
                               "written to the card or flash: save on the MPC to keep changes.\n"
                               "OFF: the app only watches. Start with --live-writes to have it ON from the start.")

    # ---- building the view
    def _rebuild(self):
        seq = self.live.seq
        same = bool(seq) and seq["name"] == self._rebuilt_name
        if not same:
            self._pinned = {}                    # another sequence: its own empty tracks
            self.grid.refold()                   # and its own Fold rows
        if not same:
            self._table, self._table_name, self._table_tries = {}, None, 0   # its own track table (read anew)
        if seq:
            before = self.holder.pattern.tracks if self.holder.patterns else {}
            had = {n.track for n in self.holder.pattern.notes.values()} if self.holder.patterns else set()
            if same and before is not seq["tracks"]:
                for t, rec in before.items():    # listed before, no notes now (the last one removed): stays listed
                    if t not in seq["tracks"]:
                        if t == self._ghost:
                            seq["tracks"][t] = rec
                        elif t in had or not self.all48_btn.isChecked():   # (48: only listed, nothing to keep)
                            self._pinned[t] = rec
            for t, rec in self._pinned.items():  # a re-read only lists tracks WITH notes: put the pinned ones back
                seq["tracks"].setdefault(t, rec)
            if self._ghost not in seq["tracks"]:
                self._ghost = None
            self._track_view(seq)                # 48 on: every track; off: + the ones set up on the MPC
        if seq:
            p, lost = build_pattern(seq, self.link, self.maps)
            self._header()
            extra = []
            if lost:
                extra.append(f"{plural(lost, 'note')} {'has' if lost == 1 else 'have'} no pad in their track's program")
            if seq["skipped"]:
                extra.append(skipped_text(seq))          # same words as the top bar
            if extra:
                self.message.emit(f"{seq['name']}: " + " · ".join(extra))
        else:
            p = Pattern("no sequence", 2, 100.0)
            self._header()
        self.holder.patterns = [p]
        self.holder.current = 0
        self._map_seen = list(self.link.note_map)
        if seq and seq["name"] != self._rebuilt_name:
            self._guess_solo(seq)                # only when a sequence is (first) shown, not on every mute change
        self._fill_tracks()
        self._want_maps()
        name = seq["name"] if seq else None
        other = name != self._rebuilt_name
        if other:                                # another sequence: start on the track the MPC is on
            self._rebuilt_name = name            # (a re-read of the same one keeps focus as it was: none)
            if self.link.mpc_track in self.rows and not self.all_btn.isChecked():   # overview stays overview
                self._focus(self.link.mpc_track)
        self.grid.sel = set()
        self.grid._clamp()
        if other or getattr(self.grid, "auto_fit", True):
            self.grid.fit()                      # another sequence (or Fit is on): all of it in view
        else:                                    # a re-read of the same one (after an edit the MPC didn't take as
            self.grid._sync_bars()               # expected, a timeout, a change on the MPC): zoom + scroll stay
        self.grid.update()
        self._ghost_check()                      # the MPC's track without notes: list it too (read async)
        self._want_table()                       # all 48 track records, once per sequence (background)
        if getattr(self, "_retry", None):        # an edit refused while this read ran: say it can go now (a read
            hint = self._retry_hint()            # draws every note anew: nothing is selected any more)
            self.message.emit("Read from the MPC" + hint.replace(": press Del", ": select the notes, press Del"))

    # ---- the whole track table: which tracks are set up, and the 48 button
    @staticmethod
    def _set_up(t, rec):
        """A track without notes that was set up on the MPC: its own name, a program, or MIDI with a channel.
        (A NEW sequence has 'Track01' .. 'Track48', program OFF, DRUM: none of these count.)"""
        prog = (rec.get("program") or "").strip()
        name = (rec.get("name") or "").strip()
        return (prog not in ("", "OFF") or name not in ("", f"Track{t:02d}")
                or (rec.get("type") == 1 and bool(rec.get("chan"))))

    def _track_view(self, seq):
        """Put the table's tracks into the app's copy: all of them (48 on), or only the set-up ones (48 off).
        48 off also drops empty tracks that are only there because 48 was on (not pinned, not the MPC's)."""
        tb = self._table if self._table_name == seq["name"] else {}
        for t, rec in seq["tracks"].items():     # what the app read / wrote since is newer than the table
            if t in tb:
                tb[t] = rec
        all48 = self.all48_btn.isChecked()
        used = self._used_tracks()
        if not all48:
            keep = used | set(self._pinned) | {self._ghost, self.link.mpc_track}
            for t in [t for t in seq["tracks"] if t not in keep and t in tb and not self._set_up(t, tb[t])]:
                del seq["tracks"][t]
        for t, rec in tb.items():
            if all48 or self._set_up(t, rec):
                seq["tracks"].setdefault(t, rec)
        if all48 and self._ghost is not None:    # listed anyway: no ghost to drop later
            self._ghost = None

    def _want_table(self):
        """Read all 48 track records once per sequence (72 PEEKs, ~2 s over MIDI, in between other requests).
        Not while the MPC records, not while a sequence read runs (that one is fresher and comes first)."""
        seq = self.live.seq
        if (not seq or self._table_name == seq["name"] or self._table_tries >= 3 or self.link.recording
                or self.live.reader.busy):
            return
        if self.live._tr is not None:            # another track record is being read: one at a time
            QTimer.singleShot(300, self._want_table)
            return
        name, addr = seq["name"], seq["addr"]
        self._table_tries += 1
        if self.all48_btn.isChecked():
            self.message.emit("Reading the track list from the MPC…")

        def got(table):
            s = self.live.seq
            if not table or not s or s["name"] != name or s["addr"] != addr:
                QTimer.singleShot(500, self._want_table)    # moved or switched meanwhile: try again (max 3)
                return
            self._table, self._table_name = table, name
            listed = set(s["tracks"])
            self._track_view(s)
            if set(s["tracks"]) != listed:       # only then: the list (not the grid: a drag / selection goes on)
                self._relist()
            if self.all48_btn.isChecked():
                self.message.emit("Track list read: all 48 tracks listed")
        self.live.read_track(1, got, S.TRACKS)

    def _show_all48(self, on):
        """The 48 button: list every track (empty ones dimmed), or only the tracks in use."""
        seq = self.live.seq
        if not seq:
            return
        if on and self._table_name != seq["name"]:
            self._table_tries = 0
            self._want_table()                   # not read yet: they come in when it's done
        if not on and self.link.mpc_track in seq["tracks"] and self.link.mpc_track not in self._used_tracks() \
                and self.link.mpc_track not in self._pinned:
            self._ghost, self._ghost_since = self.link.mpc_track, time.time()   # the MPC's: stays while it's on it
        self._track_view(seq)
        self._relist()

    def _relist(self):
        """Tracks came / went in the app's copy, notes didn't: only the list is built again. The grid's pattern
        shares seq["tracks"] (build_pattern), so its notes, a drag in progress and the selection stay as they are."""
        seq = self.live.seq
        focus = self.grid.focus_track
        self._want_maps()                        # a new track's program: its pad -> note table
        self._fill_tracks()
        self._focus(focus if seq and focus in seq["tracks"] else None)
        self.grid.update()
        if not self.live.reader.busy:
            self.state.setText(self.live.live_text())
            self.state.setToolTip(self.state.text())

    # ---- tracks without notes in the list (the MPC's current one = 'ghost'; others pinned by hand)
    def _used_tracks(self):
        """Tracks that have notes (the solo only looks at these; empty listed tracks are just placeholders)."""
        seq = self.live.seq
        return {n["track"] for n in seq["notes"]} if seq else set()

    def _real_tracks(self, seq):
        used = self._used_tracks()
        return {t: tr for t, tr in seq["tracks"].items() if t in used}

    GHOST_KEEP = 1.5              # s: the MPC stayed on an empty track this long -> it stays listed (tests change it)

    def _ghost_check(self):
        """Keep the MPC's current track in the list even without notes (a new sequence has none at all), so you
        can see it, pick it and double-click its first note in. When the MPC moves to another track the ghost stays
        listed (until another sequence) if the MPC was on it for GHOST_KEEP s or you used it (clicked it in the list,
        added / removed notes: `_keep`); only a track the MPC merely passed (the DATA wheel turning by) goes again."""
        seq, t = self.live.seq, self.link.mpc_track
        if not seq:
            return
        g = self._ghost
        if g is not None and g != t:
            self._ghost = None
            if g in seq["tracks"] and g not in self._used_tracks() and g not in self._pinned:
                since = self._ghost_since
                if since is not None and time.time() - since >= self.GHOST_KEEP:
                    self._pinned[g] = seq["tracks"][g]
                else:
                    del seq["tracks"][g]
                    self._refresh(select_idx=[n.ev for n in self.grid.selected() if n.ev is not None])
        if t is None or not 1 <= t <= S.TRACKS or t in seq["tracks"]:
            return
        if self.link.recording:                  # no PEEKs while recording (they'd land in the sequence)
            return
        self._show_track(t)

    def _keep(self, tracks):
        """You used these tracks (clicked one in the list, added / removed notes): they stay listed until another
        sequence, also once they have no notes (any more) and the MPC is on another track."""
        seq = self.live.seq
        for t in tracks:
            if seq and t in seq["tracks"]:
                self._pinned[t] = seq["tracks"][t]
                if self._ghost == t:
                    self._ghost = None

    def _show_track(self, t, done=None, pin=False):
        """Read track t's record (program, type, name) and list it without notes. done(ok) afterwards."""
        seq = self.live.seq
        if not seq:
            if done:
                done(False)
            return
        if t in seq["tracks"]:
            if pin and t not in self._used_tracks():
                self._pinned[t] = seq["tracks"][t]
                if self._ghost == t:
                    self._ghost = None
            if done:
                done(True)
            return
        if self.live._tr is not None:            # another track record is being read: one at a time
            QTimer.singleShot(150, lambda: self._show_track(t, done, pin))
            return

        def got(rec):
            s = self.live.seq
            ok = rec is not None and s is seq
            if ok and not pin and t != self.link.mpc_track:
                ok = False                       # the MPC moved on meanwhile: that one gets its own read
            if ok and pin:
                self._pinned[t] = s["tracks"].get(t, rec)
                if self._ghost == t:
                    self._ghost = None
            if ok and t not in s["tracks"]:
                s["tracks"][t] = rec
                if not pin:
                    self._ghost = t
                    self._ghost_since = time.time()
                self._want_maps()                # its program's pad -> note table (for adding notes)
                self._refresh(select_idx=[n.ev for n in self.grid.selected() if n.ev is not None])
                if pin or t == self.link.mpc_track:
                    self._focus(t)
            if done:
                done(ok)
        self.live.read_track(t, got)

    # ---- sequence name, tempo, track names (LiveSeq.write_fields)
    def _header(self):
        """Show name / bars / tempo as the app's copy has them now (after a read, our write, or an MPC change)."""
        seq = self.live.seq
        self._tempo_timer.stop()
        self._bars_timer.stop()
        self.tempo_box.blockSignals(True)
        self.bars_box.blockSignals(True)
        if seq:
            self.title.setText(seq["name"])
            self.bars_box.setEnabled(True)
            self.bars_box.setSpecialValueText("")
            self.bars_box.setValue(seq["bars"])
            p = self.holder.pattern
            if p.bars != seq["bars"]:              # our length change: the grid gets the new length, keeps zoom
                p.bars = seq["bars"]
                self.grid._clamp()
                self.grid._sync_bars()
                self.grid.update()
            self.tempo_box.setEnabled(seq["tempo"] is not None)
            if seq["tempo"] is not None:
                self.tempo_box.setSpecialValueText("")
                self.tempo_box.setValue(seq["tempo"])
            else:
                self._blank(self.tempo_box)
            self.holder.pattern.name = seq["name"]
            if seq["tempo"]:
                self.holder.pattern.tempo = seq["tempo"]
        else:                                      # e.g. the MPC is on an unused sequence number: nothing to show
            self.title.setText("—")                # (the boxes used to keep the last sequence's bars / BPM)
            self._blank(self.bars_box)
            self._blank(self.tempo_box)
        self.tempo_box.blockSignals(False)
        self.bars_box.blockSignals(False)
        if seq and self.state.text().startswith("live ·"):
            self._state_text(self.live.live_text())   # bars changed: 'N past the end' too
        for num, row in getattr(self, "rows", {}).items():   # track names (rename)
            tr = seq["tracks"].get(num) if seq else None
            if tr:
                row.name.setText(tr["name"] or f"Track{num:02d}")
        if hasattr(self, "seqs"):
            self.seqs.update_current(seq)                   # its row in the sequences list: name / bars / tempo / events

    @staticmethod
    def _blank(box):
        """No value to show: '—', greyed out (the minimum value shows the special text; cleared again in _header)."""
        box.setSpecialValueText("—")
        box.setValue(box.minimum())
        box.setEnabled(False)

    def _tempo_turned(self, _v):
        if not self.link.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to change the tempo on the MPC")
            self._header()                         # back to what the MPC has
            return
        self._tempo_timer.start()

    def _tempo_write(self):
        seq = self.live.seq
        if not seq or seq["tempo"] is None:
            return
        want = round(self.tempo_box.value(), 1)
        if abs(want - seq["tempo"]) < 0.05:
            return
        if self.live._busy_writing() or self.live.reader.busy:
            self._tempo_timer.start()              # something else is being written: try again a bit later
            return
        if not self.live.set_tempo(want):
            self._header()
        else:
            self.message.emit(f"Tempo {want:.1f} BPM → MPC")

    # ---- sequence length (LiveSeq.set_length; shortening removes the notes after the new end first, via v13)
    def _bars_turned(self, _v):
        if not self.link.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to change the length on the MPC")
            self._header()
            return
        self._bars_timer.start()

    def _bars_write(self):
        seq, live = self.live.seq, self.live
        if not seq:
            return
        want = self.bars_box.value()
        if want == seq["bars"]:
            return
        if live._busy_writing() or live.reader.busy:
            self._bars_timer.start()
            return
        if self.link.playing:
            self.message.emit("Stop the MPC first: the length only changes while it's stopped")
            self._header()
            return
        notes, others = live.length_cut(want)
        if others:
            self.message.emit(f"After bar {want} there {'is' if others == 1 else 'are'} {plural(others, 'event')} that "
                              f"{'isn' if others == 1 else 'aren'}'t notes (SysEx, tempo, ...): "
                              "shorten on the MPC for now. Nothing changed")
            self._header()
            return
        if not notes:
            if not live.set_length(want):
                self._header()
            return
        tracks = sorted({n["track"] for n in notes})
        if not self._confirm(f"Shorten '{seq['name']}' from {seq['bars']} to {want} bars?\n\n"
                             f"The {len(notes)} notes after bar {want} (tracks "
                             f"{', '.join(f'{t:02d}' for t in tracks)}) are removed from the MPC first."
                             "\n(Only the MPC's memory: SAVE on the MPC to keep it, reload to get them back.)",
                             "Shorten sequence"):
            self.message.emit("Length unchanged")
            self._header()
            return

        def removed(ok, failed):
            self._structure_done(ok, failed, False)       # grid: the cut notes are gone
            if failed or self.live.length_cut(want)[0]:
                self.message.emit("Not all notes after the new end could be removed: length unchanged")
                self._header()
                return
            if not self.live.set_length(want):
                self._header()
        ops = [{"op": "del", "n": n} for n in sorted(notes, key=lambda n: -n["idx"])]
        if live.edit_structure(ops, f"Remove {len(notes)} notes after bar {want} (shorten)", done=removed):
            self.grid.busy = True
            self.message.emit(f"Removing {len(notes)} notes after bar {want} on the MPC…")
        else:
            self._header()

    # ---- after our own writes: the MPC only redraws a page when it is opened, so open it again for it
    def _redraw_mpc(self):
        """MAIN page (2nd line 'Sq:…') -> [SEQUENCE]; TRACK page ('Tr:…') -> [TRACK]: the same page comes back,
        now showing the new tempo / name. Any other page: left alone (we don't know what pressing would do)."""
        L = self.link
        if L.recording or not L.connected:
            return
        if L.track_ops:                           # MIDI Screen v15: the OS redraws whatever page it shows
            L.track_op(P.TOP_REDRAW, 0, 0, None)
            return
        if not self._lcd or self.sel.busy:
            return
        codes, _cur = self._lcd
        line2 = "".join(chr(c) if 32 <= c < 127 else " " for c in codes[16:32])
        key = "SEQUENCE" if line2.startswith("Sq:") else "TRACK" if line2.startswith("Tr:") else None
        if key:
            L.press(key)                          # (not link.tap: a bare "TRACK" in the history looks like a select)
            L.release(key)
            L.sent.emit(f"{key} (MPC page redrawn after the write)")

    def _redraw_mute_page(self):
        """After OUR mute write: the MPC's TRACK MUTE page (field text 'Track MUTE', from the firmware's
        TrackMutePageBuilder) only draws the M/. row when it is opened, and pressing [TRACK MUTE] while already on
        it does NOT redraw (HW 2026-12-16). So: [SEQUENCE] (main page, harmless) -> wait until the LCD has left
        the page -> [TRACK MUTE]. Not in solo mode ('Track SOLO'): leaving the page cancels the solo (manual)."""
        L = self.link
        if L.recording or not L.connected or not self._lcd or self.sel.busy or self._mute_hop:
            return
        if "Track MUTE" not in self._lcd_text():
            return
        self._mute_hop = {"polls": 0}
        L.tap("SEQUENCE")
        QTimer.singleShot(60, self._mute_hop_poll)

    def _mute_hop_poll(self):
        hop, L = self._mute_hop, self.link
        if not hop:
            return
        hop["polls"] += 1
        if not L.connected or L.recording:
            self._mute_hop = None
            return
        if "Track MUTE" not in self._lcd_text() or hop["polls"] >= 15:   # left the page (or ~0.9 s: go back anyway)
            self._mute_hop = None
            L.tap("TRACK_MUTE")
            return
        QTimer.singleShot(60, self._mute_hop_poll)

    def _lcd_text(self):
        if not self._lcd:
            return ""
        return "".join(chr(c) if 32 <= c < 127 else " " for c in self._lcd[0][:32])

    def _ask_tempo(self, current):
        """Ask the tempo for Fix tempo (tests replace this). None = cancelled."""
        v, ok = QInputDialog.getDouble(self, "Fix tempo", "Tempo for ALL sequences (BPM):", current,
                                       S.TEMPO_MIN, S.TEMPO_MAX, 1)
        return v if ok else None

    def _fix_tempo(self):
        """SEQ EDIT → Fix tempo, from the app: every sequence's tempo (u16 x10 at block +0x20) set to one BPM.
        Plain guarded header writes per block (write_abs): first check the block still has its number (+0x15),
        then the tempo bytes the list read -> new. Fine while playing (a tempo POKE plays from the next loop)."""
        L, lst = self.link, self.seqs.lst
        if not L.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to fix the tempo on the MPC")
            return
        if L.recording:
            self.message.emit("The MPC is recording: no changes now")
            return
        if lst.used is None or lst.busy or not lst.entries:
            self.message.emit("The sequences list isn't read yet: try again in a moment")
            return
        cur = self.live.seq["tempo"] if self.live.seq and self.live.seq.get("tempo") else 120.0
        bpm = self._ask_tempo(cur)
        if bpm is None:
            return
        new = S.tempo_bytes(bpm)
        bpm = struct.unpack("<H", new)[0] / 10
        items, change = [], []
        for n, e in sorted(lst.entries.items()):
            if e["tempo_raw"] == new:
                continue
            items.append((e["addr"] + S.NUM_OFF, bytes([n]), bytes([n])))      # check: still sequence n here
            items.append((e["addr"] + S.TEMPO_OFF, e["tempo_raw"], new))
            change.append(n)
        total = len(lst.entries)
        if not change:
            self.message.emit(f"All {total} sequences are already at {bpm:.1f} BPM")
            return
        if not self._confirm(f"Set all {total} sequences to {bpm:.1f} BPM?\n{len(change)} of them change "
                             f"({', '.join(f'{n:02d}' for n in change[:12])}{' …' if len(change) > 12 else ''}).\n\n"
                             "(Only the MPC's memory: SAVE on the MPC to keep it.)", "Fix tempo"):
            return

        def done(ok, written):
            self.seqs.refresh()
            if ok:
                self.message.emit(f"Fix tempo: {written} sequence(s) now at {bpm:.1f} BPM")
        if self.live.write_abs(items, f"Fix tempo: {len(change)} sequence(s) → {bpm:.1f} BPM on the MPC", done):
            self.message.emit(f"Fix tempo: setting {len(change)} sequence(s) to {bpm:.1f} BPM on the MPC…")

    def _ask_name(self, title, current):
        """Ask for a name (tests replace this). None = cancelled."""
        text, ok = QInputDialog.getText(self, title, f"New name (max {S.NAME_MAX} characters):", text=current)
        return text if ok else None

    def _rename_seq(self):
        seq = self.live.seq
        if not seq:
            return
        if not self.link.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to rename on the MPC")
            return
        name = self._ask_name("Rename sequence", seq["name"])
        if name is not None and name.strip() != seq["name"]:
            other = self.name_taken(name.strip(), seq)
            if other:
                self.message.emit(f"Sequence {other:02d} is already called '{name.strip()}': the MPC keeps "
                                  "sequence names unique, pick another name")
                return
            self.live.rename_seq(name.strip())

    def name_taken(self, name, seq):
        """Number of ANOTHER sequence with exactly this name (from the list), else None. The MPC never has two
        sequences with the same name (its copy / new bump the number in the name: firmware 884B0C14)."""
        mine = seq["head_raw"][S.NUM_OFF] if seq.get("head_raw") and len(seq["head_raw"]) > S.NUM_OFF else None
        return next((n for n, e in self.seqs.lst.entries.items() if e["name"] == name and n != mine), None)

    def _track_menu(self, pos):
        it = self.tracks.itemAt(pos)
        seq = self.live.seq
        if not seq:
            return
        menu = QMenu(self)
        if it:
            num = it.data(Qt.UserRole)
            act = menu.addAction(f"Rename track {num:02d}…")
            act.triggered.connect(lambda: self._rename_track(num))
            prog = menu.addMenu(f"Program for track {num:02d}")
            self._program_menu(prog, num)
            why = self._track_write_why()
            if why:                                  # greyed out + the reason, like the sequences list's menu
                grey_out(menu, why, [act, prog.menuAction()])
            if num in self._pinned and num not in self._used_tracks() and not self.all48_btn.isChecked():
                act = menu.addAction(f"Hide track {num:02d} (no notes)")
                act.triggered.connect(lambda: self._hide_track(num))
            menu.addSeparator()
        if self.all48_btn.isChecked():           # every track is listed already
            if menu.actions():
                self._popup(menu, self.tracks.viewport().mapToGlobal(pos))
            return
        sub = menu.addMenu("Show a track without notes")
        for b, bank in enumerate("ABCD"):
            bm = sub.addMenu(f"{bank}1 – {bank}12  (tracks {b * 12 + 1:02d}–{b * 12 + 12:02d})")
            for i in range(1, 13):
                t = b * 12 + i
                a = bm.addAction(f"{bank}{i}  ·  {t:02d}" + ("  (listed)" if t in seq["tracks"] else ""))
                a.setEnabled(t not in seq["tracks"])
                a.triggered.connect(lambda _c=False, t=t: self._pin_track(t))
        self._popup(menu, self.tracks.viewport().mapToGlobal(pos))

    def _program_menu(self, sub, t):
        """The MPC's programs (from ProgMaps' name scan) + OFF; the track's current one is ticked."""
        tr = self.live.seq["tracks"].get(t) or {}
        cur = (tr.get("program") or "").strip()
        if not self.maps.scanned:
            a = sub.addAction("reading the MPC's program list… (open this menu again in a moment)")
            a.setEnabled(False)
            self.maps.scan()
            return
        for idx, name in [(0, "OFF")] + self.maps.programs():
            a = sub.addAction(f"{name}" + (f"   #{idx}" if idx else ""))
            a.setCheckable(True)
            a.setChecked(name == cur)
            a.triggered.connect(lambda _c=False, n=name, i=idx: self._set_program(t, n, i))

    def _set_program(self, t, name, idx):
        tr = self.live.seq["tracks"].get(t) if self.live.seq else None
        if not tr or (tr.get("program") or "").strip() == name:
            return

        def done(ok):
            if not ok:
                return
            self._want_maps()                     # its notes go to the new program's pad rows
            self._refresh(select_idx=[n.ev for n in self.grid.selected() if n.ev is not None])
            self._focus(t)
            self._pads_context()
            self.message.emit(f"Track {t:02d} now plays {name}")
            if t == self.link.mpc_track:
                self._repick(t)                   # the MPC's pads keep the old program until the track is picked
        if self.live.set_track_program(t, name, idx, done=done):
            self.message.emit(f"Track {t:02d}: program → {name}…")

    def _pin_track(self, t):
        """Right-click > Show a track without notes: list it, highlight it (and select it on the MPC)."""
        def done(ok):
            if not ok:
                self.message.emit(f"Couldn't read track {t:02d} from the MPC")
                return
            self._focus(t)
            if self.sel_cb.isChecked() and t != self.link.mpc_track:
                self.select_on_mpc(t)
            self.message.emit(f"Track {t:02d} listed · double-click in the grid to add its first note")
        self.message.emit(f"Reading track {t:02d}…")
        self._show_track(t, done, pin=True)

    def _hide_track(self, t):
        seq = self.live.seq
        self._pinned.pop(t, None)
        if seq and t in seq["tracks"] and t not in self._used_tracks() and t != self.link.mpc_track:
            del seq["tracks"][t]
            focus = self.grid.focus_track
            self._refresh(select_idx=[n.ev for n in self.grid.selected() if n.ev is not None])
            if focus != t:
                self._focus(focus)
        elif t == self.link.mpc_track:
            self._ghost = t                      # the MPC is on it: stays listed until the MPC moves on
            self._ghost_since = None             # (then it goes: you hid it)

    def _popup(self, menu, at):
        """Open a menu (tests replace this to pick an action)."""
        popup(self, menu, at)

    def _track_write_why(self):
        """None when the track list's menu may change a track on the MPC now (rename, program), else why not. Both
        are fine while the MPC plays (only the track record changes, like a mute)."""
        if not self.link.allow_writes:
            return "LIVE EDIT is off: switch it on (top right) to change tracks on the MPC"
        if self.link.recording:
            return "The MPC is recording: no changes now"
        return None

    def _rename_track(self, num):
        tr = self.live.seq["tracks"].get(num) if self.live.seq else None
        if not tr:
            return
        if not self.link.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to rename on the MPC")
            return
        name = self._ask_name(f"Rename track {num:02d}", tr["name"])
        if name is not None and name.strip() != tr["name"]:
            self.live.rename_track(num, name.strip())

    # ---- each track's own program (ProgMaps)
    def _note_for(self, track, pad):
        """MIDI note for pad on this track: through the track's own program (OFF / unknown: the MPC's current)."""
        return note_map_for(track, self.live.seq, self.link, self.maps)[pad]

    def _want_maps(self):
        seq = self.live.seq
        if seq:
            self.maps.load(tr.get("program") for tr in seq["tracks"].values())

    def _maps_ready(self):
        """New program tables arrived: put every note on its own program's row (keeps zoom, focus, selection)."""
        if self.live.seq:
            keep = [n.ev for n in self.grid.selected() if n.ev is not None]
            self._refresh(select_idx=keep)
        add, self._pending_add = self._pending_add, None
        if add:
            self._add_note(*add)

    def _read_again(self):
        self.maps.reset()                                   # programs may have changed on the MPC too
        self.live.read()
        self.seqs.refresh()

    # ---- the sequences panel (seqlist.py)
    def _next_key(self, key):
        """▶ now / ✕ under the list: the MPC's own keys for the queue ([STEP>] / [<STEP], manual ch. 3). Only
        while it plays with something queued: otherwise those keys move the playhead."""
        L = self.link
        if not (L.playing and L.mpc_next) or L.recording or self.seqsel.busy:
            self.message.emit("Nothing queued right now")
            return
        L.tap(key)
        self.message.emit("Playing the queued sequence now" if key == "STEP_FWD" else "Cancelling the queued sequence")

    def _mpc_seq_check(self):
        """Sequence changed on the MPC -> mark it in the list and read the list again (cheap, and sequences
        may have been made / copied on the MPC meanwhile). The grid follows by itself (LiveSeq watches the pointer)."""
        self.seqs.set_next(self.link.mpc_next)
        s = self.link.mpc_seq
        if s is None or s == self._seq_seen:
            return
        first = self._seq_seen is None
        self._seq_seen = s
        self.seqs.set_current(s)
        if not first and self.isVisible():
            self.seqs.refresh()

    def _seq_picked(self, num):
        """Click in the sequences list = the MPC switches to that sequence ([SEQUENCE] + DATA wheel, checked).
        The grid follows by itself once the MPC is there (LiveSeq sees the sequence pointer change)."""
        L = self.link
        if num == L.mpc_seq and not self.seqsel.busy and not (L.playing and L.mpc_next):
            return                                           # (playing one + something queued = cancel the queue)
        if self.sel.busy:                                    # both turn the DATA wheel: one at a time
            self.message.emit("Busy selecting a track on the MPC: click the sequence again in a moment")
            return
        e = self.seqs.lst.entries.get(num)
        what = f"sequence {num:02d}" + (f" ({e['name']})" if e else " (unused)")
        self.message.emit(f"Queueing {what} as the next sequence…" if L.playing and not L.recording
                          else f"Switching the MPC to {what}…")
        self.seqsel.select(num)

    # ---- new / copy / delete a whole sequence: MIDI Screen v14 runs the OS's own routines (seqops findings).
    # The app only checks, asks, sends ONE request and reads everything again afterwards (blocks move in memory).
    def _seq_op_why(self):
        """None when new / copy / delete can run now, otherwise the reason (shown greyed out in the menu)."""
        L = self.link
        if not L.allow_writes:
            return "LIVE EDIT is off: switch it on (top right) to change sequences on the MPC"
        if L.recording:
            return "The MPC is recording: no changes now"
        if L.playing:          # (the app's PLAY reading can lag ~1 s; the MPC checks again itself and refuses)
            return "Stop the MPC first (new / copy / delete only while it's stopped)"
        if (L.version or 0) < P.SEQOPS_VERSION:
            return (f"Needs MIDI Screen v{P.SEQOPS_VERSION} on the MPC (this one says v{L.version}): "
                    "load MIDISCR.WAV from duncehat\\build")
        if self._seqop or self.seqsel.busy or self.sel.busy or self.live._busy_writing():
            return "Busy with the MPC: try again in a moment"
        if self.seqs.lst.used is None or self.seqs.lst.busy:
            return "The sequence list isn't read yet"
        return None

    def _seq_op(self, kind, a, b):
        if kind == "fixtempo":
            self._fix_tempo()
            return
        why = self._seq_op_why()
        if why:
            self.message.emit(why)
            return
        L, E = self.link, self.seqs.lst.entries
        name = lambda n: f"{n:02d} ({E[n]['name']})" if n in E else f"{n:02d}"
        undo = "\n\nLike the MPC's own DO IT, this also clears the MPC's ERASE/UNDO of the last overdub."
        if kind == "new":
            op, label = P.OP_NEW, f"New sequence {a:02d}"
        elif kind == "copy":
            op, label = P.OP_COPY, f"Copy sequence {name(a)} to {b:02d}"
            if b in E:
                if not self._confirm(f"Sequence {name(b)} is in use.\nReplace it with a copy of {name(a)}?" + undo,
                                     "Copy sequence"):
                    return
                op = P.OP_COPY_OVER
        elif kind == "delete":
            if not self._confirm(f"Delete sequence {name(a)} from the MPC?\n\nThe app has no undo for this "
                                 "(SAVE on the MPC keeps a copy on the card)." + undo, "Delete sequence"):
                return
            op, label = P.OP_DELETE, f"Delete sequence {name(a)}"
        else:
            return
        self._seqop = label
        self._seqop_sel = L.mpc_seq or a
        self.message.emit(label + "…")
        L.seq_op(op, a, b, self._seqop_sel, "seqop")      # the MPC stays on the sequence it's on

    def _seq_op_reply(self, tag, d):
        if tag != "seqop" or not self._seqop:
            return
        label, self._seqop = self._seqop, None
        if d.get("timeout"):
            self.message.emit(f"{label}: no answer from the MPC. Reading the list again to see what happened.")
            self.logged.emit(f"{label}: no answer (list read again)")
        elif d.get("status") == P.NOTE_OK:
            want, cur = getattr(self, "_seqop_sel", None), d.get("cur")
            if want and cur and cur != want:            # should never happen: say it instead of hiding it
                self.message.emit(f"{label}: done, but the MPC is on {cur:02d} (the app asked for {want:02d})")
                self.logged.emit(f"{label} · MPC on {cur:02d}, asked {want:02d}")
            else:
                self.message.emit(f"{label}: done on the MPC")
                self.logged.emit(label)
        else:
            st = d.get("status")
            self.message.emit(f"{label}: refused · {P.SEQ_STATUS.get(st, f'status {st}')}")
            self.logged.emit(f"{label}: refused by the MPC · {P.SEQ_STATUS.get(st, f'status {st}')}")
        if not d.get("timeout") and d.get("cur"):
            self.seqs.set_current(d["cur"])
        # Read again after a change, a lost answer, or 'memory full' (a copy may have dropped the OS's hidden
        # sequences 100/101 first = blocks moved). Other refusals changed nothing: no re-read, so its status text
        # doesn't wipe the refusal message straight away.
        if d.get("timeout") or d.get("status") in (P.NOTE_OK, P.NOTE_FULL):
            self._read_again()

    def _seqsel_done(self, ok, text):
        self.message.emit(text)
        if not ok:
            self.logged.emit("Sequence select: " + text)
            self.seqs.set_current(self.link.mpc_seq)     # the list shows where the MPC really is

    def _note_map_check(self):
        """The program changed on the MPC (other pad->note table): put the notes on the right rows again."""
        if self.live.seq and self._map_seen is not None and self.link.note_map != self._map_seen:
            focus = self.grid.focus_track
            self._rebuild()
            self._focus(focus)

    # ---- the MPC's current track (link.mpc_track, read together with the LEDs)
    def _mark_mpc(self):
        for num, row in getattr(self, "rows", {}).items():
            row.set_mpc(num == self.link.mpc_track)

    def _track_prog(self, t):
        """Program name stored in track t's record, None when we don't have the record (track without notes)."""
        seq = self.live.seq
        tr = seq["tracks"].get(t) if seq and t is not None else None
        return tr.get("program") if tr else None

    def _pads_context(self):
        """Tell (in the PADS panel) whose program it edits. The panel always edits the MPC's CURRENT program (that's
        what the pads play), which is the program of the MPC's current track."""
        live, mpc, focus = self.pads.live, self.link.mpc_track, self.grid.focus_track
        if mpc is None or live.prog is None:
            self.pads.set_context("")
            return
        name = live.prog_name or f"#{live.prog}"
        own = self._track_prog(mpc)
        if own is not None and own.strip().upper() == "OFF":
            self.pads.set_context(f"MPC track {mpc:02d} has no program (OFF). The pads still play program {name}: "
                                  "changes here go to that program.", warn=True)
            return
        if focus is not None and focus != mpc:
            theirs = self._track_prog(focus)
            if theirs is not None and theirs != (own or live.prog_name):
                self.pads.set_context(f"Showing {name} (the MPC's track {mpc:02d}). Highlighted track {focus:02d} "
                                      f"uses {theirs}: click it with 'click = select on MPC' on to edit that one.",
                                      warn=True)
                return
        self.pads.set_context(f"Program {name} · track {mpc:02d}" + (f" ({own})" if own and own != name else ""))

    def _mpc_track_check(self):
        """Track changed on the MPC -> badge it and focus it here (same as clicking it in the list)."""
        t = self.link.mpc_track
        if t is None or t == self._mpc_seen:
            return
        self._mpc_seen = t
        self._mark_mpc()
        self._pads_context()
        self._ghost_check()                      # drops the old empty ghost, lists this one if it has no notes
        if t in self.rows and self.all_btn.isChecked():
            pass                                 # overview: the badge moves, the highlight doesn't come back
        elif t in self.rows:
            self._focus(t)
        elif self.live.seq and 1 <= t <= S.TRACKS:
            self.message.emit(f"MPC is on track {t:02d}: no notes on it yet · double-click in the grid to add the "
                              "first one")

    def _fill_tracks(self):
        self.tracks.blockSignals(True)
        self.tracks.clear()
        self.rows = {}
        p = self.holder.pattern
        count = {}
        for n in p.notes.values():
            count[n.track] = count.get(n.track, 0) + 1
        for num in sorted(p.tracks):
            row = TrackRow(num, p.tracks[num], count.get(num, 0), self._mute_clicked, self._solo_clicked)
            it = QListWidgetItem()
            it.setData(Qt.UserRole, num)
            # width = what the row can't do without (number, count, M, S): a narrow list clips the name / program
            # instead of pushing the buttons out of sight
            it.setSizeHint(QSize(row.minimumSizeHint().width(), row.sizeHint().height()))
            self.tracks.addItem(it)
            self.tracks.setItemWidget(it, row)
            self.rows[num] = row
        self.tracks.blockSignals(False)
        self.grid.focus_track = None
        self._mutes()
        self._mark_mpc()
        self._fit_hint()                         # more / fewer tracks: room for the help under the list?

    # ---- the solo survives a restart: it's kept in Documents/duncehatOS/solo.json
    SOLO_FILE = None                   # tests can point this somewhere else

    def _solo_path(self):
        if self.SOLO_FILE:
            return self.SOLO_FILE
        d = os.path.join(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation), "duncehatOS")
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "solo.json")

    def _load_solo(self):
        """JSON only knows lists and text keys, so turn them back into sets and track numbers."""
        try:
            with open(self._solo_path(), encoding="utf-8") as f:
                raw = json.load(f)
            return {name: {"saved": {int(t): bool(m) for t, m in st["saved"].items()},
                           "on": {int(t) for t in st["on"]}} for name, st in raw.items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}                  # no file yet, or a broken one: start without a solo

    def _save_solo(self):
        raw = {name: {"saved": {str(t): m for t, m in st["saved"].items()}, "on": sorted(st["on"])}
               for name, st in self.solo.items()}
        try:
            with open(self._solo_path(), "w", encoding="utf-8") as f:
                json.dump(raw, f, indent=1)
        except OSError as e:
            self.message.emit(f"couldn't save the solo: {e}")

    def _guess_solo(self, seq):
        """No solo remembered, but exactly ONE track plays and all the others (at least 2) are muted? That's a solo
        (made before the app remembered solos, or the app was closed some other way): show it as one.
        We don't know the mutes from before it, so 'solo off' then unmutes every track."""
        if seq["name"] in self.solo or self.link.track_ops:     # v15: the MPC's own solo is shown instead
            return
        tracks = self._real_tracks(seq)
        playing = [t for t, tr in tracks.items() if not tr["muted"]]
        if len(tracks) < 3 or len(playing) != 1:
            return
        self.solo[seq["name"]] = {"saved": {t: False for t in tracks}, "on": set(playing)}
        self._save_solo()
        self.message.emit(f"Track {playing[0]:02d} is the only one playing: shown as SOLO "
                          f"(solo off unmutes all tracks)")

    def _solo_state(self):
        seq = self.live.seq
        if not seq:
            return None
        if self.link.track_ops:                   # v15: the MPC's own solo (switch on + tracks with bit 6)
            if not self.live.solo_switch:
                return None
            on = {t for t, tr in self._real_tracks(seq).items() if tr.get("soloed")}
            return {"on": on, "native": True} if on else None
        st = self.solo.get(seq["name"])
        if st and not self.live._mw and getattr(self, "_solo_pending", None) is None:
            # The MPC is the boss: a remembered solo only counts while its mutes are still there
            # (soloed tracks playing, every other track muted). Changed on the MPC itself? Then forget it.
            tracks = self._real_tracks(seq)
            if not st["on"] or any(tr["muted"] == (t in st["on"]) for t, tr in tracks.items()):
                self.solo.pop(seq["name"], None)
                self._save_solo()
                return None
        return st

    def _octave(self, on):
        """OCTNOTES hooks in / gone: the piano roll's darker rows (beyond ±12) become writable / listen-only again."""
        self.grid.update()
        self.state.setText("OCTNOTES add-on on the MPC: notes can be written ±36 semitones" if on
                           else "OCTNOTES add-on not hooked in: notes hold ±12 semitones")

    def _mutes(self):
        """Show mutes / solo as the MPC has them now; hide muted rows if asked."""
        p = self.holder.pattern
        st = self._solo_state()
        on = st["on"] if st else set()
        for i in range(self.tracks.count()):
            it = self.tracks.item(i)
            num = it.data(Qt.UserRole)
            native = bool(st and st.get("native"))
            self.rows[num].update_from(p.tracks[num], num in on, bool(st),
                                       st["saved"].get(num, False) if st and not native else None, native)
            it.setHidden(self.hide_cb.isChecked() and p.tracks[num]["muted"])
        self._show_solo(on if st else set())
        self.grid.update()

    def _hide_muted(self, on):
        self.grid.hide_muted = on
        self._mutes()
        self._fit_hint()

    # ---- solo, built from the mute bits (the MPC's own solo only lives on its TRACK MUTE page)
    def _show_solo(self, on, waiting=False):
        """The SOLO button in the TRACKS header. Up to 3 track numbers, then '+n' (the full list on hover)."""
        nums = [f"{t:02d}" for t in sorted(on)]
        short = " ".join(nums[:3]) + (f" +{len(nums) - 3}" if len(nums) > 3 else "")
        self.solo_off.setText(("SOLO " + short if nums else "solo off") + ("  …" if waiting else "  ✕"))
        self.solo_off.setToolTip(("Soloed: " + " ".join(nums) + "\n" if nums else "") +
                                 "Click: solo off, every track gets its own mute back")
        self.solo_off.setVisible(bool(nums) or waiting)

    def _solo_clicked(self, num, add):
        """Click: solo only this track (click it again: solo off). Ctrl/Shift+click: add/remove it."""
        st = self._solo_state()
        current = set(st["on"]) if st else set()
        if getattr(self, "_solo_pending", None) is not None:
            current = set(self._solo_pending)     # build on the choice that is still waiting
        if add:
            new = current ^ {num}
        else:
            new = set() if current == {num} else {num}
        if not self._apply_solo(new):
            self._mutes()                         # refused: put the S buttons back

    def _apply_solo(self, new):
        """new = the tracks that should play (empty = solo off). Like the MPC's solo: the mutes from before the
        solo are remembered, and solo off puts exactly those back."""
        seq = self.live.seq
        if not seq:
            return False
        if not self.link.allow_writes:
            self.message.emit("LIVE EDIT is off: switch it on (top right) to solo on the MPC")
            return False
        if self.live._mw:                         # still writing the previous change: do this one right after
            self._solo_pending = set(new)
            self._show_solo(new, waiting=True)
            return True
        if self.link.track_ops:
            return self._apply_native_solo(seq, new)
        tracks, key = self._real_tracks(seq), seq["name"]
        st = self.solo.get(key)
        if not new and not st:
            return True
        if new and not st:
            st = {"saved": {t: tr["muted"] for t, tr in tracks.items()}, "on": set()}
        target = {t: (t not in new) for t in tracks} if new else {t: st["saved"].get(t, tracks[t]["muted"])
                                                                  for t in tracks}
        changes = {t: m for t, m in target.items() if tracks[t]["muted"] != m}
        label = ("Solo " + ", ".join(f"track {t:02d}" for t in sorted(new))) if new else \
            "Solo off: mutes restored"

        def done(ok):
            if new:
                st["on"] = set(new)
                self.solo[key] = st
            else:
                self.solo.pop(key, None)
            self._save_solo()
            self._mutes()
            nxt, self._solo_pending = getattr(self, "_solo_pending", None), None
            if nxt is not None and nxt != set(new):
                self._apply_solo(nxt)

        if not changes:
            done(True)
            self.logged.emit(label)
            return True
        if not self.live.set_mutes(changes, label, done):
            return False
        self.message.emit(f"{label} · {len(changes)} track(s) changing on the MPC…")
        return True

    def _apply_native_solo(self, seq, new):
        """MIDI Screen v15: the MPC's own solo. On: the solo selection (bit 6) becomes exactly `new`, then the solo
        switch goes on (heard on every page, mutes untouched). Off: only the switch goes off, the selection stays
        on the MPC like after leaving its SOLO page (opening SOLO there shows it again)."""
        tracks = seq["tracks"]
        if new:
            changes = {t: True for t in new if not tracks.get(t, {}).get("soloed")}
            changes.update({t: False for t, tr in tracks.items() if tr.get("soloed") and t not in new})
            known = sum(1 for tr in tracks.values() if tr.get("soloed"))
            if seq["head_raw"][S.SOLO_CNT_OFF] > known:     # bits on tracks we never read: clear all the others
                changes.update({t: False for t in range(1, S.TRACKS + 1) if t not in new and t not in changes})
            label = "Solo " + ", ".join(f"track {t:02d}" for t in sorted(new))
            switch = True
        else:
            changes, switch, label = {}, False, "Solo off"
        if self.live.solo_switch == switch and not changes:
            self._mutes()
            return True

        def done(_ok):
            self._mutes()
            nxt, self._solo_pending = getattr(self, "_solo_pending", None), None
            if nxt is not None and nxt != set(new):
                self._apply_solo(nxt)
        if not self.live.set_solo(changes, switch, label, done):
            return False
        self.message.emit(f"{label} on the MPC…")
        return True

    def _mute_clicked(self, num, on):
        if not self.live.set_mute(num, on):
            self._mutes()                         # put the button back the way the MPC has it
        else:
            self.message.emit(f"Track {num:02d}: {'muting' if on else 'unmuting'} on the MPC…")

    def _row_picked(self, cur, _prev):
        num = cur.data(Qt.UserRole) if cur else None
        if num is not None:
            self._keep([num])                    # (an empty track you clicked doesn't vanish when the MPC moves on)
        self._focus(num, from_list=True)
        if num is not None and self.sel_cb.isChecked():
            self.select_on_mpc(num)

    def _row_clicked(self, item):
        """A click on the highlighted row doesn't change the current row (no _row_picked): still select on the MPC,
        e.g. after the MPC was moved to another track by hand."""
        num = item.data(Qt.UserRole)
        self._keep([num])
        if (num == self.grid.focus_track and self.sel_cb.isChecked() and num != self.link.mpc_track
                and not self.sel.busy):
            self.select_on_mpc(num)

    def _track_words(self, t):
        """'Track 03', or 'Track 03 (Snare)' when the track has its own name (history lines)."""
        tr = self.live.seq["tracks"].get(t) if self.live.seq else None
        name = ((tr or {}).get("name") or "").strip()
        if name and name.replace(" ", "").lower() != f"track{t:02d}":
            return f"Track {t:02d} ({name})"
        return f"Track {t:02d}"

    def select_on_mpc(self, num):
        if self.seqsel.busy:                                 # both turn the DATA wheel: one at a time
            self.message.emit("Busy switching the sequence on the MPC: click the track again in a moment")
            return
        self.message.emit(f"Selecting track {num:02d} on the MPC…")
        self.sel.select(num)

    def _repick(self, t):
        """The MPC loads the current track's program into the pads only when a track gets picked (firmware 884B86D6:
        by name, into 0x8847CBF8 / 0x8847CBFC). So after a program change on its current track: one step away and
        back, with the same checked track select as a click in the list."""
        if self.link.recording or self.sel.busy or self.seqsel.busy:
            self.message.emit(f"Pick track {t:02d} again on the MPC to make its pads play the new program")
            return
        self._bounce = t
        self.sel.select(t + 1 if t < S.TRACKS else t - 1, log=False)   # one history line: the way back to t

    def _sel_done(self, ok, text):
        back, self._bounce = self._bounce, None
        if back is not None:
            if ok:
                self.message.emit(f"Re-picking track {back:02d} on the MPC (loads its new program)…")
                self.sel.select(back)
            else:
                self.message.emit(f"Pick track {back:02d} again on the MPC to make its pads play the new program "
                                  f"({text})")
            return
        self.message.emit(text)
        if not ok:
            self.logged.emit("Track select: " + text)

    def _note_track_jump(self, n):
        """Note menu "Go to track" (or a note of another track under "Notes here"): highlight its track (and select it
        on the MPC, like a click in the track list), keep the note selected and right where it was under the mouse
        (Fold changes the rows, so scroll to make up for it)."""
        g = self.grid
        if n.track == g.focus_track or n.track not in self.rows:
            return
        y0 = g.note_rect(n).center().y()
        self._focus(n.track)
        g.sel, g.active_pad = {n.id}, n.pad
        g._lay = None
        g.scroll_y += g.note_rect(n).center().y() - y0
        g._clamp()
        g._sync_bars()
        g.update()
        self.pads.select_pad(n.pad)
        self._note_info(n)
        if self.sel_cb.isChecked() and not self.link.recording:
            self.select_on_mpc(n.track)
        else:
            self.message.emit(f"Track {n.track:02d} highlighted")

    def _overview(self, on):
        """All (checkable): on = no highlighted track, every track's notes alike; off = back to the MPC's track."""
        if on:
            self._focus(None)
        elif self.link.mpc_track in self.rows:
            self._focus(self.link.mpc_track)
        else:
            self.all_btn.setChecked(False)

    def _focus(self, num, from_list=False):
        g = self.grid
        self.all_btn.setChecked(num is None)     # All lit = overview (a track picked anywhere switches it off)
        g.focus_track = num
        sel = {i for i in g.sel if i in g.pat.notes and g.pickable(g.pat.notes[i])}   # nothing hidden stays picked
        if sel != g.sel:                         # (same set otherwise: a running paste sees nobody touched it)
            g.sel = sel
        self._pads_context()
        if not from_list:
            self.tracks.blockSignals(True)
            self.tracks.setCurrentRow(-1)
            for i in range(self.tracks.count()):
                if self.tracks.item(i).data(Qt.UserRole) == num:
                    self.tracks.setCurrentRow(i)
            self.tracks.blockSignals(False)
        self.grid.update()

    # ---- note edits -> the MPC
    NAMES = {"vel": "Velocity", "len": "Length", "move": "Move"}

    def _changes(self, kind, n, old):
        """What to write for one edited note: {event field: new value}."""
        if kind == "vel":
            return {"vel": n.vel}
        if kind == "len":
            return {"len": n.length}
        ch = {}                                           # move: time, pad (= the pad's note number) and/or tune
        if n.tick != old[0]:
            ch["tick"] = n.tick
        if n.pad != old[1]:
            ch["note"] = self._note_for(n.track, n.pad)
        if len(old) > 2 and n.level != old[2]:
            ch["level"] = n.level
        return ch

    @staticmethod
    def _restore(kind, n, old):
        if kind == "vel":
            n.vel = old
        elif kind == "len":
            n.length = old
        else:
            n.tick, n.pad = old[:2]
            if len(old) > 2:
                n.level = old[2]

    def _write_notes(self, kind, edits):
        """edits = [(Note, old value)] from the grid (velocity lane, note edge, note move), already shown; write them
        into the MPC, and put back the ones the MPC didn't take. old = (tick, pad, level byte) for a move."""
        quant = kind == "quant"                  # Quantize: written exactly like a move, labelled as itself
        if quant:
            kind = "move"
        name = self.NAMES[kind]
        g = self.grid
        if quant:
            label = f"Quantize {len(edits)} note{'s' * (len(edits) > 1)} to {g.grid_name()} on the MPC"
        elif len(edits) == 1:
            n, old = edits[0]
            where = f"Track {n.track:02d} pad {pad_label(n.pad)} at {g.fmt(n.tick)}"
            retune = kind == "move" and len(old) > 2 and n.level != old[2]
            tunes = f"tune {S.tune_label(old[2]) or '0'} → {S.tune_label(n.level) or '0'}" if retune else ""
            if retune and (n.tick, n.pad) == tuple(old[:2]):
                label = f"Tune · {where} · {tunes}"
            elif kind == "move":
                label = (f"Move · Track {n.track:02d} pad {pad_label(old[1])} {g.fmt(old[0])} → pad {pad_label(n.pad)} "
                         f"{g.fmt(n.tick)}" + (f" · {tunes}" if retune else ""))
            else:
                label = f"{name} {old} → {n.vel if kind == 'vel' else n.length} · {where}"
        else:
            label = f"{name} of {len(edits)} notes on the MPC" if kind != "move" else f"Move {len(edits)} notes on the MPC"
        if kind == "move" and self._needs_reorder(edits):
            ops = [{"op": "move", "n": self.live.note_event(n.ev), "tick": n.tick, "note": self._note_for(n.track, n.pad),
                    "level": n.level if len(old) > 2 and n.level != old[2] else None} for n, old in edits]
            if not self._structure(ops, label, select=True):
                for n, old in edits:
                    self._restore(kind, n, old)
                g.update()
            return
        back = {n.ev: (n, old) for n, old in edits}
        started = self.live.write_notes([(n.ev, self._changes(kind, n, old)) for n, old in edits], label,
                                        done=lambda ok, failed: self._write_done(kind, back, ok, failed))
        if not started:
            self._write_done(kind, back, [], list(back))
            return
        g.busy = True
        self.message.emit(f"Writing {name.lower()} of {len(edits)} note{'s' * (len(edits) > 1)} to the MPC…")

    def _write_done(self, kind, back, ok, failed):
        g = self.grid
        g.busy = False
        for idx in failed:
            n, old = back[idx]
            self._restore(kind, n, old)                   # the MPC didn't take it: show what the MPC has
        hint = self._retry_hint()
        if ok and not failed:
            self.message.emit(f"{self.NAMES[kind]} written to the MPC ({len(ok)} note{'s' * (len(ok) > 1)})" + hint)
        elif hint:
            self.message.emit(hint[3:])
        sel = [n for n, _ in back.values() if n.id in g.sel]
        if sel:
            self._pick_note(sel[0])                       # the info line shows the new value
        g.update()

    # ---- add / remove / reorder (MIDI Screen v13, MPC stopped): LiveSeq.edit_structure
    def _needs_reorder(self, edits):
        """Does a move pass other events in the MPC's memory (then the MPC has to reorder: NOTE_MOVE)?"""
        bounds = self.live.move_bounds({n.ev for n, _ in edits})
        return any(not bounds[n.ev][0] <= n.tick <= bounds[n.ev][1] for n, _ in edits if n.ev in bounds)

    def _busy(self, key, extra=""):
        """A write (or a read) with the MPC is still running: say so, with what to do again (key = "Del", "Ctrl+V" or
        "double-click"). True = refused.
        (Claude 2026-12-23: Del during a running write looked silently dropped: the general 'busy' line was
        overwritten by the job's 'Done' right away, and the job then selected its own notes.)"""
        L = self.live
        if not self.link.allow_writes or not (self.grid.busy or L._busy_writing() or L.reader.busy):
            return False                         # (LIVE EDIT off etc.: edit_structure says that itself)
        self._retry = key
        self.message.emit(f"Busy {'reading the sequence from' if L.reader.busy else 'writing to'} the MPC: "
                          f"{self._again(key)} in a moment{'' if L.reader.busy else extra}")
        return True

    @staticmethod
    def _again(key):
        return f"{key} again" if key == "double-click" else f"press {key} again"

    def _retry_hint(self):
        """' · the Del wasn't done …' for the next 'done' line, once."""
        key, self._retry = self._retry, None
        return f" · the {key} wasn't done while it was busy: {self._again(key)} now" if key else ""

    def _structure(self, ops, label, select=False, before_refresh=None, retry=None):
        ops = [o for o in ops if o["op"] == "add" or o.get("n") is not None]
        if not ops:
            return False
        if retry and self._busy(retry):
            return False
        g = self.grid
        sel0 = (g.sel, set(g.sel))               # the selection now (the set itself + what's in it: Esc / a click /
        evs = {n.id: self.live.note_event(n.ev) for n in g.pat.notes.values() if n.ev is not None}   # a box make a
        # new set, Shift+click changes it in place), and each note's event (event numbers shift during the job)

        def done(ok, failed):
            if ok and before_refresh:
                before_refresh()
            self._structure_done(ok, failed, select, sel0, evs)
        started = self.live.edit_structure(ops, label, done=done)
        if started:
            self.grid.busy = True
            self.message.emit(f"{label} · writing to the MPC…")
        return started

    def _mark_used(self, tracks):
        """After notes landed on these tracks: make sure the MPC plays them (track record +0x23, one at a time)."""
        seq = self.live.seq
        todo = [t for t in sorted(set(tracks)) if seq and seq["tracks"].get(t, {}).get("used", 1) == 0]
        if not todo:
            return
        if self.live._busy_writing() or self.live.reader.busy:
            QTimer.singleShot(150, lambda: self._mark_used(todo))
            return
        t = todo[0]
        self.live.mark_used(t, done=lambda ok: ok and self._mark_used(todo[1:]))

    def _structure_done(self, ok, failed, select, sel0=None, evs=None):
        g = self.grid
        g.busy = False
        self._mark_used(o["track"] for o in ok if o["op"] == "add")
        self._keep({o["track"] if o["op"] == "add" else o["n"]["track"] for o in ok if o.get("n") or o["op"] == "add"})
        keep = {o["n"]["idx"] for o in ok if select and o["op"] in ("add", "move") and o.get("n")}
        touched = sel0 is not None and (g.sel is not sel0[0] or g.sel != sel0[1])
        if evs is not None and (not select or touched or self._retry):
            # picked other notes (or Esc, or a Del that had to wait) while it wrote: that selection stays, not the
            # job's (Claude 2026-12-23: Esc right after Ctrl+V, the paste finished and selected its notes again, the
            # next Del removed them)
            alive = {id(m) for m in self.live.seq["notes"]} if self.live.seq else set()
            keep = {evs[i]["idx"] for i in g.sel if evs.get(i) is not None and id(evs[i]) in alive}
        self._refresh(keep)
        t, self._after_focus = getattr(self, "_after_focus", None), None
        if t is not None:
            self._focus(t)
        hint = self._retry_hint()
        if ok and not failed:
            self.message.emit(f"Done on the MPC ({len(ok)} note{'s' * (len(ok) > 1)})"
                              + (f" · track {t:02d} highlighted" if t is not None else "") + hint)
        elif hint:
            self.message.emit(hint[3:])

    def _refresh(self, select_idx=()):
        """The app's copy changed (add / remove / reorder): draw it again, keep zoom, scroll and the picked track."""
        seq = self.live.seq
        if not seq:
            self._rebuild()
            return
        p, _lost = build_pattern(seq, self.link, self.maps)
        self._want_maps()                        # (a track that just got notes may use a program we haven't read)
        focus = self.grid.focus_track
        self.holder.patterns = [p]
        self.holder.current = 0
        self._fill_tracks()
        self._focus(focus)
        self.grid.sel = {n.id for n in p.notes.values() if n.ev in set(select_idx)}
        self.grid._clamp()
        self.grid._sync_bars()
        self.grid.update()
        self.seqs.update_current(seq)            # sequences list: this sequence's event count + memory
        if not self.live.reader.busy:            # top bar 'live · N notes · M tracks' (a track may have come / gone)
            self.state.setText(self.live.live_text())
            self.state.setToolTip(self.state.text())

    def _track_for_new(self):
        """The track new notes go on: the highlighted track, else the MPC's current track (also when it has no notes
        yet: it gets read first), else the track of the last clicked note."""
        seq = self.live.seq
        if not seq:
            return None
        g, mpc = self.grid.focus_track, self.link.mpc_track
        if g is not None and g in seq["tracks"]:
            return g
        if mpc is not None and 1 <= mpc <= S.TRACKS:
            return mpc
        if self._last_track is not None and self._last_track in seq["tracks"]:
            return self._last_track
        return None

    def _prog_waiting(self, track):
        """Is this track's own pad -> note table still being read? (Then a new note would get the note number of
        the MPC's current program's pad, which may be another sound.)"""
        tr = self.live.seq["tracks"].get(track) or {}
        prog = (tr.get("program") or "").strip()
        if not prog or prog.upper() == "OFF" or self.maps.note_map(prog) is not None:
            return False
        if prog == (self.pads.live.prog_name or "").strip():
            return False                         # the MPC's current program: link.note_map is its table
        if self.maps.scanned and prog not in self.maps.index:
            return False                         # the MPC has no program by that name: current one, as before
        self.maps.load([prog])
        return True

    def _add_note(self, pad, tick, level=0):
        g = self.grid
        self._pending_add = None
        track = self._track_for_new()
        if track is None:
            self.message.emit("Pick a track first (click it in the track list): the new note goes on that track")
            return
        if track not in self.live.seq["tracks"]:            # no notes yet: read its record (program, type) first
            self.message.emit(f"Reading track {track:02d} (no notes yet)…")

            def then(ok):
                if ok:
                    self._add_note(pad, tick, level)
                else:
                    self.message.emit(f"Couldn't read track {track:02d} from the MPC: nothing added")
            self._show_track(track, then, pin=True)
            return
        if self._prog_waiting(track):
            self._pending_add = (pad, tick, level)
            self.message.emit(f"Reading track {track:02d}'s program first…")
            return
        length = max(1, min(g.snap if g.snap > 1 else PPQ // 4, self.live.length - tick))
        op = {"op": "add", "tick": tick, "track": track, "note": self._note_for(track, pad), "vel": self._last_vel,
              "len": length, "level": level}
        self._structure([op], f"Add · Track {track:02d} pad {pad_label(pad)} at {g.fmt(tick)} · velocity "
                              f"{self._last_vel}" + (f" · tune {S.tune_label(level)}" if level else ""), select=True,
                        retry="double-click")

    def _delete_notes(self, notes):
        g = self.grid
        mine = [n for n in notes if n.ev is not None]
        if mine and self._busy("Del", f" (the {len(mine)} note{'s stay' if len(mine) > 1 else ' stays'} selected)"):
            return                               # (first: while a job runs, the event numbers are being shifted)
        notes = [n for n in mine if self.live.note_event(n.ev)]
        if not notes:
            return
        if len(notes) == 1:
            n = notes[0]
            label = f"Remove · Track {n.track:02d} pad {pad_label(n.pad)} at {g.fmt(n.tick)}"
        else:
            label = f"Remove {len(notes)} notes on the MPC"
        self._structure([{"op": "del", "n": self.live.note_event(n.ev)} for n in notes], label)

    def _paste(self, t0):
        g = self.grid
        end = self.live.length
        fallback = self._track_for_new()
        ops, skipped = [], 0
        for c in g.live_clip:
            t = t0 + c["dt"]
            track = c["track"] if self.live.seq and c["track"] in self.live.seq["tracks"] else fallback
            if t >= end or track is None:
                skipped += 1
                continue
            ops.append({"op": "add", "tick": t, "track": track, "note": self._note_for(track, c["pad"]), "vel": c["vel"],
                        "len": max(1, min(c["len"], end - t)), "level": c.get("level", 0)})
        if not ops:
            self.message.emit("Nothing to paste there (past the end of the sequence, or pick a track first)")
            return
        label = f"Paste {len(ops)} note{'s' * (len(ops) > 1)} at {g.fmt(t0)}"
        if self._structure(ops, label, select=True, retry="Ctrl+V") and skipped:
            self.message.emit(f"{label} · {skipped} left out (past the end / no track)")

    # ---- move notes to another track (in place: only the track byte, so it also works while the MPC plays)
    def _confirm(self, text, title="Move notes"):
        """Yes/no question (tests replace this)."""
        return QMessageBox.question(self, title, text) == QMessageBox.Yes

    def _move_to_track(self, notes, target):
        self._to_track(notes, target, "move")

    def _copy_to_track(self, notes, target):
        self._to_track(notes, target, "copy")

    def _to_track(self, notes, target, how):
        notes = [n for n in notes if n.track != target and n.ev is not None]
        seq = self.live.seq
        if not notes or not seq:
            return
        if not self.link.allow_writes:
            self.message.emit(f"LIVE EDIT is off: switch it on (top right) to {how} notes on the MPC")
            return
        why = self.live.can_edit_structure() if how == "copy" else None     # None = can add notes now
        if why:
            self.message.emit(why)              # MPC playing / MIDI Screen too old / busy
            return
        go = self._move_go if how == "move" else self._copy_go
        if target in seq["tracks"]:
            go(notes, target, seq["tracks"][target])
        else:                                   # a track without notes: read its record first (program, type)
            self.message.emit(f"Reading track {target:02d}…")
            self.live.read_track(target, lambda rec: go(notes, target, rec))

    def _track_warnings(self, notes, target, rec):
        """Why these notes would sound different on the target track (program / DRUM-MIDI type)."""
        seq = self.live.seq
        kind = {0: "DRUM", 1: "MIDI"}
        warn = []
        for s in sorted({n.track for n in notes}):
            src = seq["tracks"].get(s, {})
            if src.get("program", "").strip() != rec["program"].strip():
                warn.append(f"track {s:02d} plays program {src.get('program') or '?'}, track {target:02d} plays "
                            f"{rec['program'] or '?'}: the notes will trigger that program's pads instead")
            if src.get("type", 0) != rec["type"]:
                warn.append(f"track {s:02d} is a {kind.get(src.get('type'), '?')} track, track {target:02d} is a "
                            f"{kind.get(rec['type'], '?')} track")
        return warn

    @staticmethod
    def _what(notes, target, rec):
        n = len(notes)
        return f"{n} note{'s' * (n > 1)} to track {target:02d} ({rec['name'] or f'Track{target:02d}'})"

    def _move_go(self, notes, target, rec):
        if rec is None or not self.live.seq:
            self.message.emit(f"Couldn't read track {target:02d} from the MPC: nothing moved")
            return
        warn = self._track_warnings(notes, target, rec)
        what = self._what(notes, target, rec)
        if warn and not self._confirm(f"Move {what}?\n\n" + "\n".join("• " + w for w in warn)):
            self.message.emit("Move cancelled: nothing changed")
            return
        ok = self.live.write_notes([(x.ev, {"track": target}) for x in notes], f"Move {what}",
                                   done=lambda ok, failed: self._moved(target, rec, ok, failed))
        if ok:
            self.message.emit(f"Moving {what} on the MPC…")

    def _copy_go(self, notes, target, rec):
        """Copy = add new notes on the target track at the same spots (exact copies: note number, velocity, length,
        12 LEVELS). Adding needs the MPC stopped (MIDI Screen v13 NOTE_ADD)."""
        seq = self.live.seq
        if rec is None or not seq:
            self.message.emit(f"Couldn't read track {target:02d} from the MPC: nothing copied")
            return
        warn = self._track_warnings(notes, target, rec)
        what = self._what(notes, target, rec)
        if warn and not self._confirm(f"Copy {what}?\n\n" + "\n".join("• " + w for w in warn)):
            self.message.emit("Copy cancelled: nothing changed")
            return
        ops = []
        for x in sorted(notes, key=lambda x: x.tick):
            e = self.live.note_event(x.ev)              # the MPC's own values, not the grid's rounded ones
            ops.append({"op": "add", "tick": e["tick"], "track": target, "note": e["note"], "vel": e["vel"],
                        "len": e["len"], "level": e.get("level", 0)})

        def first():                                    # the track gets notes: show it in the list
            if target not in seq["tracks"]:
                seq["tracks"][target] = rec
            self._after_focus = target                  # copies lie exactly on the originals: highlight the target
        self._structure(ops, f"Copy {what}", select=True, before_refresh=first)

    def _moved(self, target, rec, ok, failed):
        seq = self.live.seq
        if ok and seq and target not in seq["tracks"]:
            seq["tracks"][target] = rec             # it has notes now: show it in the list
        self._refresh(select_idx=ok)
        if ok:
            self._mark_used([target])
        if ok:
            self._focus(target)                         # show where they went
        if ok and not failed:
            self.message.emit(f"{len(ok)} note{'s' * (len(ok) > 1)} now on track {target:02d}")

    def _mpc_tc(self, ticks, swing):
        """The MPC's Timing Correct / swing changed (or was first read): the app's grid follows."""
        self._from_mpc = True
        try:
            i = next((i for i in range(self.grid_box.count()) if self.grid_box.itemData(i) == ticks), None)
            if i is not None:
                self.grid_box.setCurrentIndex(i)
                self._grid_snap(ticks)            # (also when the index didn't change: message + swing box state)
            self.swing_box.setValue(swing)
            self.grid.swing = swing
            self.grid.update()
        finally:
            self._from_mpc = False
        name = next(n for n, v in TC_NAMES if v == ticks)
        self.message.emit(f"MPC Timing Correct {name}" + (f" · swing {swing}%" if ticks in P.SWING_TICKS else "")
                          + ": the grid follows it")

    def _swing_turned(self, v):
        self.grid.swing = v
        self.grid.update()
        if not self._from_mpc:
            self._swing_timer.start()

    def _tc_write(self, ticks=None, swing=None):
        """App -> the MPC's Timing Correct (LIVE EDIT on only). Off: the app's grid alone changes, the MPC keeps its."""
        if self.live.tc_word is None:
            return
        if not self.link.allow_writes:
            self.message.emit("LIVE EDIT off: only the app's grid changed (the MPC's Timing Correct stays)")
            return
        self.live.set_tc(ticks, swing)

    def _grid_snap(self, ticks):
        g = self.grid
        g.snap = ticks
        self.swing_box.setEnabled(ticks in P.SWING_TICKS)
        g.update()
        if ticks <= 1:
            self.message.emit("Grid off: drag and length move freely (tick by tick), Quantize is off; "
                              "the grid shows beats only")
        elif not g.grid_lines_shown():
            self.message.emit(f"Grid {g.snap_name()}: snapping is on, but its lines are too close to draw at this "
                              "zoom: zoom in (Ctrl + wheel or ⇔ +)")
        else:
            self.message.emit(f"Grid {g.snap_name()}: drag, length, add and Quantize snap to it")
        if not self._from_mpc and ticks in P.TC_TICKS:      # last, so its message (if any) is the one you see
            self._tc_write(ticks=ticks)

    def _fold(self, on):
        g = self.grid
        g.fold = on
        g.refold()
        g._clamp()
        g._sync_bars()
        g.update()
        self.message.emit("Fold on: only pads with notes get a row" if on else "Fold off: all 48 pads")

    def _audition(self, n, force=False):
        """Play the clicked note's pad on the MPC (its own velocity), short. Never while recording: it would
        record the hit. force = the note menu's "Play it" (also with the checkbox off); right-click = silent."""
        if self.link.recording or (not force and (not self.audition_cb.isChecked() or self.grid._quiet)):
            return
        semis = int(round(S.tune_of(n.level)))
        if not semis:                                   # a normal note: just hit the pad
            self.link.play_pad_note(n.pad, n.vel, True)
            QTimer.singleShot(150, lambda pad=n.pad: self.link.play_pad_note(pad, 0, False))
            return
        # A tuned note (12 LEVELS / OCTNOTES octave): a plain pad hit would sound at the pad's own pitch. Play it the
        # way the piano roll keyboard does: retune the pad's layers by `semis`, hit, note-off, put the tune back.
        self._aud_job = job = (n.pad, semis, max(1, n.vel))
        if self.grid.roll is None or self.aud.pad != n.pad:
            self.aud.select(n.pad)                      # reads the pad's layers first (a few PEEKs)
        self._aud_wait(job, time.time() + 1.5)

    def _aud_wait(self, job, until):
        """Play the tuned audition once the pad is read; give up quietly after `until` or if a newer one came."""
        if getattr(self, "_aud_job", None) is not job:
            return
        pad, semis, vel = job
        if not (self.aud.ready and self.aud.pad == pad):
            if time.time() < until:
                QTimer.singleShot(20, lambda: self._aud_wait(job, until))
            return
        self.aud.press(semis, vel)
        QTimer.singleShot(150, lambda: self._aud_off(job, semis))

    def _aud_off(self, job, semis):
        self.aud.release(semis, False)
        if self.grid.roll is None:                      # outside the roll: never leave the pad retuned
            self.aud.restore()

    def _show_selection(self):
        """Info line for several selected notes: how many, where, and the values (one value or 'mixed lo-hi')."""
        sel = sorted(self.grid.selected(), key=lambda n: (n.tick, n.pad))
        if len(sel) <= 1:
            self._note_info(sel[0] if sel else None)
            return

        def span(vals):
            lo, hi = min(vals), max(vals)
            return str(lo) if lo == hi else f"mixed {lo}–{hi}"
        pads = sorted({n.pad for n in sel})
        names = self.link.pad_names
        padtxt = (f"pad {pad_label(pads[0])} {names[pads[0]] if pads[0] < len(names) else ''}".rstrip()
                  if len(pads) == 1 else f"{len(pads)} pads")
        tracks = sorted({n.track for n in sel})
        trtxt = f"track {tracks[0]:02d}" if len(tracks) == 1 else f"{len(tracks)} tracks"
        bits = [f"{len(sel)} notes selected", trtxt, padtxt,
                f"{self.grid.fmt(sel[0].tick)} – {self.grid.fmt(sel[-1].tick)}",
                f"velocity {span([n.vel for n in sel])}", f"length {span([n.length for n in sel])}",
                "drag the velocity lane = all of them · Tab = next note"]
        self.info.setText("  ·  ".join(bits))
        self.info.setStyleSheet(f"background: {C['chrome']}; color: {C['text']}; padding: 4px 10px;")

    def _pick_note(self, n):
        if n:
            self.pads.select_pad(n.pad)          # its pad's sound settings in the panel
            self._last_track, self._last_vel = n.track, n.vel
            self._audition(n)
        if n and len(self.grid.selected()) > 1:   # Shift+click added it: show the whole selection
            self._show_selection()
            return
        self._note_info(n)

    def _note_info(self, n):
        if not n:
            self.info.setText("Click a note to see what it is.  Tab / Shift+Tab = next / previous note")
            self.info.setStyleSheet(f"background: {C['chrome']}; color: {C['text_dim']}; padding: 4px 10px;")
            return
        p = self.holder.pattern
        tr = p.tracks.get(n.track, {})
        tune = S.tune_label(n.level)
        name = self.link.pad_names[n.pad] if n.pad < len(self.link.pad_names) else ""
        bits = [f"Track {n.track:02d} {tr.get('name', '')}" + (" (muted)" if tr.get("muted") else ""),
                f"pad {pad_label(n.pad)} {name}".rstrip(), f"at {self.grid.fmt(n.tick)}", f"length {n.length}",
                f"velocity {n.vel}"]
        if tune:
            bits.append(f"tune {tune} semitones (12 LEVELS)")
        self.info.setText("  ·  ".join(bits))
        self.info.setStyleSheet(f"background: {C['chrome']}; color: {C['text']}; padding: 4px 10px;")

    def _tick(self):
        pos = self.live.playhead()
        g = self.grid
        if pos is None:
            if g.playing:
                g.playing = False
                g.update()
            return
        g.playing = True
        g.playhead = pos
        g.update()
