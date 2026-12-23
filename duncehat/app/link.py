"""
link.py - the connection to the MPC500 (real one over MIDI, or the virtual one for --demo).

One worker thread owns the MIDI ports: it reads everything that comes in, sends notes at once, and sends the
Open500 requests (EVENT, PEEK, CAPS, PING) one at a time, waiting for each reply, as the MPC wants.

The GUI only talks to `Link` (a QObject that lives in the GUI thread):
    link.press("PLAY") / link.release("PLAY") / link.tap("PLAY", shift=False)
    link.wheel(+1)
    link.pad(i, velocity, on)        # i = 0..11 in the current bank
    link.note(note, velocity, on)    # raw MIDI note to the MPC
"""
import collections
import queue
import time

from PySide6.QtCore import QObject, QThread, Signal, QTimer

import lcdfont
import protocol as P

PORT_HINTS = ("u2midi", "mpc500", "mpc")
CLOCK_PPQ = 24


# ------------------------------------------------------------------ transports
class MidoTransport:
    """Real MIDI ports via mido + python-rtmidi."""

    def __init__(self, in_name=None, out_name=None):
        import mido
        self.mido = mido
        ins, outs = mido.get_input_names(), mido.get_output_names()
        self.in_name = in_name or pick_port(ins)
        self.out_name = out_name or pick_port(outs)
        if not self.in_name or not self.out_name:
            raise RuntimeError(f"no MPC MIDI port found (in: {ins}, out: {outs})")
        self.inp = mido.open_input(self.in_name)
        self.out = mido.open_output(self.out_name)
        self.name = f"{self.in_name} / {self.out_name}"

    def send_sysex(self, body):
        self.out.send(self.mido.Message("sysex", data=body))

    def send_bytes(self, raw):
        self.out.send(self.mido.Message.from_bytes(raw))

    def poll(self):
        return [m.bytes() for m in self.inp.iter_pending()]

    def close(self):
        for p in (self.inp, self.out):
            try:
                p.close()
            except Exception:
                pass


def pick_port(names):
    for hint in PORT_HINTS:
        for n in names:
            if hint in n.lower():
                return n
    return None


def list_ports():
    try:
        import mido
        return mido.get_input_names(), mido.get_output_names()
    except Exception as e:
        return [], [f"(mido/python-rtmidi missing: {e})"]


class VirtualTransport:
    """The virtual MPC500 (virtual_mpc.py) behind the same interface."""

    def __init__(self):
        from virtual_mpc import VirtualMPC
        self.mpc = VirtualMPC()
        self.name = "virtual MPC500 (demo)"

    def send_sysex(self, body):
        self.mpc.receive([0xF0] + list(body) + [0xF7])

    def send_bytes(self, raw):
        self.mpc.receive(list(raw))

    def poll(self):
        self.mpc.tick()
        return self.mpc.take_output()

    def close(self):
        pass


# ------------------------------------------------------------------ worker thread
class Request:
    __slots__ = ("kind", "args", "tag", "tries", "timeout", "rid", "deadline", "sent_at")

    def __init__(self, kind, args, tag=None, tries=1, timeout=0.3):
        self.kind, self.args, self.tag, self.tries, self.timeout = kind, args, tag, tries, timeout
        self.rid = self.deadline = self.sent_at = None


# MIDI Screen v18 reads that may overlap: the next one goes out while the MPC still sends the reply to the one before,
# so the MPC -> PC line never sits idle between replies (MIDI Screen answers one at a time, in order: it takes the
# next request as soon as the last reply is in its MIDI OUT queue). Only reads: a lost reply is simply asked again.
PIPE_KINDS = ("peek7", "hash")


class LinkWorker(QThread):
    message = Signal(dict)            # decoded MPC -> PC message
    midi_in = Signal(int, int, int)   # status, data1, data2 (notes from the MPC's pads/sequencer)
    reply = Signal(str, dict)         # tag, reply
    status = Signal(str, str)         # text, state: ok / wait / error
    stats = Signal(dict)

    def __init__(self, transport_factory):
        super().__init__()
        self.factory = transport_factory
        self.raw = queue.Queue()             # notes, clock: sent at once
        self.reqs = collections.deque()      # Open500 requests: one at a time (PEEK7 / HASH: two, see PIPE_KINDS)
        self.lock = __import__("threading").Lock()
        self.pending = None                  # the request in flight (the oldest one when two are)
        self.pending2 = None                 # a second PEEK7 / HASH, sent while the reply to `pending` is on its way
        self.rid = 0
        self.st = {"in": 0, "out": 0, "ok": 0, "timeouts": 0, "bad": 0, "rtt_ms": 0.0, "overlap": 0}

    # called from the GUI thread
    def put_raw(self, raw):
        self.raw.put(list(raw))

    def put_request(self, req):
        with self.lock:
            if req.kind == "wheel":       # turn the data wheel fast -> one message with the sum, not 40
                for q in reversed(self.reqs):
                    if q.kind == "wheel":
                        q.args = (q.args[0] + req.args[0],)
                        return
                    break
            self.reqs.append(req)

    def run(self):
        try:
            t = self.factory()
        except Exception as e:
            self.status.emit(str(e), "error")
            return
        self.status.emit(f"connected · {t.name}", "wait")
        asm = P.ViewAssembler()
        last_stats = 0.0
        try:
            while not self.isInterruptionRequested():
                busy = False
                # 1. incoming
                for raw in t.poll():
                    busy = True
                    self.st["in"] += len(raw)
                    if raw and raw[0] == 0xF0:
                        d = P.decode(raw[1:-1] if raw[-1] == 0xF7 else raw[1:])
                        if not d:
                            continue
                        if d["type"] == "bad":
                            self.st["bad"] += 1
                        elif d["type"] == "reply":
                            self._got_reply(d)
                        elif d["type"] == "viewpart":
                            v = asm.feed(d)
                            if v:
                                self.message.emit(v)
                        else:
                            self.message.emit(d)
                    elif raw and 0x80 <= raw[0] < 0xF0 and len(raw) >= 3:
                        self.midi_in.emit(raw[0], raw[1], raw[2])
                # 2. raw MIDI out (notes, clock): never waits
                while True:
                    try:
                        raw = self.raw.get_nowait()
                    except queue.Empty:
                        break
                    busy = True
                    t.send_bytes(raw)
                    self.st["out"] += len(raw)
                # 3. requests
                now = time.perf_counter()
                if self.pending2 and now > self.pending2.deadline:
                    p2, self.pending2 = self.pending2, None
                    self._timed_out(p2)
                if self.pending and now > self.pending.deadline:
                    p, self.pending, self.pending2 = self.pending, self.pending2, None
                    self._timed_out(p)        # (goes back in front of the queue, before a re-queued pending2)
                while not self.pending2:
                    with self.lock:
                        req = None
                        if self.reqs and (not self.pending or (self.pending.kind in PIPE_KINDS
                                                               and self.reqs[0].kind in PIPE_KINDS)):
                            req = self.reqs.popleft()
                    if not req:
                        break
                    busy = True
                    self._send_request(t, req)
                if now - last_stats > 0.5:
                    last_stats = now
                    self.stats.emit(dict(self.st))
                if not busy:
                    time.sleep(0.001)
        finally:
            t.close()

    def _timed_out(self, p):
        self.st["timeouts"] += 1
        p.tries -= 1
        if p.tries > 0:
            with self.lock:
                self.reqs.appendleft(p)
        elif p.tag:
            self.reply.emit(p.tag, {"timeout": True})

    def _send_request(self, t, r):
        self.rid = (self.rid + 1) & 0x7F
        r.rid = self.rid
        if r.kind == "event":
            body = P.encode_event(r.rid, *r.args)
        elif r.kind in ("wheel", "wheelstep"):
            body = P.encode_event(r.rid, P.EV_WHEEL, 0, r.args[0])
        elif r.kind == "peek":
            body = P.encode_peek(r.rid, *r.args)
        elif r.kind == "peek7":
            body = P.encode_peek7(r.rid, *r.args)
        elif r.kind == "hash":
            body = P.encode_hash(r.rid, *r.args)
        elif r.kind == "poke":
            body = P.encode_poke(r.rid, *r.args)
        elif r.kind == "caps":
            body = P.encode_caps(r.rid)
        elif r.kind == "ping":
            body = P.encode_ping(r.rid)
        elif r.kind == "action":
            body = P.encode_action(r.rid, *r.args)
        elif r.kind == "note_add":
            body = P.encode_note_add(r.rid, *r.args)
        elif r.kind == "note_del":
            body = P.encode_note_del(r.rid, *r.args)
        elif r.kind == "note_move":
            body = P.encode_note_move(r.rid, *r.args)
        elif r.kind == "seq_op":
            body = P.encode_seq_op(r.rid, *r.args)
        elif r.kind == "track_op":
            body = P.encode_track_op(r.rid, *r.args)
        elif r.kind == "usb_op":
            body = P.encode_usb_op(r.rid, *r.args)
        else:
            return
        r.sent_at = time.perf_counter()
        r.deadline = r.sent_at + r.timeout
        if self.pending:
            self.pending2 = r
            self.st["overlap"] += 1
        else:
            self.pending = r
        t.send_sysex(body)
        self.st["out"] += len(body) + 2

    def _got_reply(self, d):
        p = self.pending
        if p and d["id"] == p.rid:
            self.pending, self.pending2 = self.pending2, None
        elif self.pending2 and d["id"] == self.pending2.rid:
            p, self.pending2 = self.pending2, None     # the first one's reply got lost: it times out and goes again
        else:
            return
        self.st["ok"] += 1
        rtt = (time.perf_counter() - p.sent_at) * 1000
        self.st["rtt_ms"] = rtt if not self.st["rtt_ms"] else self.st["rtt_ms"] * 0.8 + rtt * 0.2
        if p.tag:
            self.reply.emit(p.tag, d)


# ------------------------------------------------------------------ the GUI-side object
class Link(QObject):
    """Everything the GUI needs: send controls, and the MPC's state as far as we know it."""
    display = Signal(list, int)          # codes[32], cursor
    message = Signal(dict)               # every decoded MPC message (wave, trim, mix, pads, ...)
    status = Signal(str, str)
    stats = Signal(dict)
    state_changed = Signal()             # bank / program / pad names / LEDs / transport
    pad_hit = Signal(int, int)           # absolute pad 0..47, velocity (0 = release): from the app OR the MPC
    note_in = Signal(int, int, int)      # note, velocity, channel: notes coming FROM the MPC
    sent = Signal(str)                   # human readable: "PLAY", "SHIFT+STOP", "PAD 5 (A05) vel 100", "DATA +3"
    lcd_unknown = Signal(int)
    peek_reply = Signal(str, dict)       # replies to PEEK/POKE tagged "seq…" (seqread.py, seqtrack.py)
    usb_reply = Signal(str, dict)        # replies to USB_OP tagged "usb:…" (usb.py), timeouts included
    dbg_reply = Signal(str, dict)        # replies tagged "dbg:…" (debugserver.py read-only peek)

    PAD_ROUTES = ("event+note", "event", "note")

    LEVEL_KEYS = ("FULL_LEVEL", "LEVELS_12")
    # Keys that start the sequencer. While the app is switching sequence (seqtrack SeqSelect turns the DATA wheel
    # 01 -> 02 -> 03), one of these would start whatever sequence the wheel is passing (chaos test 2026-12-22:
    # PLAY mid-switch = the MPC played the empty 02). So they wait until the switch is done (`hold_start`).
    START_KEYS = ("PLAY", "PLAY_START", "REC_PLAY", "OVERDUB_PLAY")
    HOLD_MAX = 5.0                       # s: never hold a start key longer than this (then it goes anyway)
    # app LED attribute -> MPC LED index (P.IN_LED_*): filled in as we confirm them on the hardware (--led-debug)
    LED_MAP = {"rec": P.LED_REC, "overdub": P.LED_OVERDUB, "full_level": P.LED_FULL_LEVEL, "playing": P.LED_PLAY,
               "levels12": P.LED_12_LEVELS}        # Q-LINK AFTER: not mapped yet (still follows our own presses)

    def __init__(self, demo=False, in_name=None, out_name=None, led_debug=False):
        super().__init__()
        self.demo = demo
        self.led_debug = led_debug
        self._lvl = {}                   # FULL LEVEL / 12 LEVELS press waiting for the DO IT / CANCEL flags
        self.mpc_leds = None             # (array A, array B) as read from the MPC, None = not read (yet)
        self.blink = set()               # LED attributes the MPC is blinking right now (the panel animates them)
        self.in_name, self.out_name = in_name, out_name
        self.worker = None
        # what we know about the MPC
        self.bank = 0
        self.program = None
        self.mpc_track = None            # the MPC's current track 1..48 (read with the LEDs), None = not read yet
        self.mpc_seq = None              # the MPC's current sequence number 1..99 (same read), None = not read yet
        self.mpc_next = 0                # queued "next sequence" (read while playing), 0 = none
        self.pad_names = [""] * 48
        self.note_map = list(P.DEFAULT_NOTES)
        self.note_map_real = False
        self.levels = [100] * 48
        self.version = None
        self.connected = False
        self.views_alive = 0.0
        # transport / LEDs (inferred from what we send: the MPC does not report its LEDs)
        self.playing = False
        self.rec = False
        self.overdub = False
        self.full_level = False
        self.levels12 = False
        self.qlink_after = False
        self.from_start = False
        self.pad_route = "event+note"
        self.channel = 0
        self.seen_unknown = set()
        self.allow_writes = False        # live edits into the MPC's memory (--live-writes); off until tested on HW
        self._quiet = False              # True while the MPC records: no background SysEx (see `recording`)
        self._resync = False             # one LED read allowed after a press of ours, even while quiet
        self._lcd_last = None            # LCD text as last received, and when it last changed
        self._lcd_at = 0.0
        self._lcd_checked = False        # did we already do the "LCD went still" LED check?
        self.hold_start = None           # callable -> True while start keys must wait (set by seqtrack.py)
        self._held = []                  # [(press?, name, shift)] start-key events waiting, in order
        self._held_since = 0.0
        self._hold_timer = QTimer(self)
        self._hold_timer.setInterval(30)
        self._hold_timer.timeout.connect(self._flush_held)
        self._caps = QTimer(self)
        self._caps.timeout.connect(self._subscribe)
        self._leds_timer = QTimer(self)
        self._leds_timer.timeout.connect(self._poll_leds)

    # ---- lifecycle
    def start(self):
        self.stop()
        demo, i, o = self.demo, self.in_name, self.out_name
        factory = (lambda: VirtualTransport()) if demo else (lambda: MidoTransport(i, o))
        if demo:                                      # DUNCEHAT_CHAOS=1: a badly behaved virtual MPC (chaos.py)
            from chaos import ChaosTransport, chaos_settings
            cfg = chaos_settings()
            if cfg:
                factory = lambda: ChaosTransport(cfg)
        self.worker = LinkWorker(factory)
        self.worker.message.connect(self._on_message)
        self.worker.midi_in.connect(self._on_midi_in)
        self.worker.reply.connect(self._on_reply)
        self.worker.status.connect(self._on_status)
        self.worker.stats.connect(self.stats)
        self.worker.start()
        self._caps.start(4000)
        self._leds_timer.start(250)
        QTimer.singleShot(300, self._subscribe)

    def stop(self):
        self._caps.stop()
        self._leds_timer.stop()
        if self.worker:
            self.worker.requestInterruption()
            self.worker.wait(1500)
            self.worker = None
        self.connected = False

    def set_ports(self, in_name, out_name, demo=False):
        self.in_name, self.out_name, self.demo = in_name, out_name, demo
        self.start()

    # ---- sending
    def _req(self, kind, args, tag=None, tries=1, timeout=0.3):
        if self.worker:
            self.worker.put_request(Request(kind, args, tag, tries, timeout))

    def raw(self, b):
        if self.worker:
            self.worker.put_raw(b)

    # ---- recording: keep quiet
    # The MPC's recorder stores EVERY SysEx that comes in on MIDI IN into the sequence (found 2026-12-12: our 250 ms
    # LED poll ended up as ~60 SysEx events in track 20). So while REC or OVERDUB is on we send no background
    # messages at all (LED poll, CAPS). We only read the LEDs once right after a press of ours (that press is SysEx
    # anyway), so a STOP on the MPC itself is picked up as soon as you touch anything in the app.
    # And without touching anything: the LCD keeps coming in (MIDI Screen sends it, we don't ask) and while the MPC
    # runs, the bar.beat counter on the main page changes every beat. When the LCD has been still for LCD_STILL
    # seconds we do ONE LED read: stopped -> back to normal; still recording (a page that doesn't change) -> at most
    # one stray SysEx in the take, and no further check until the LCD changes again.
    LCD_STILL = 2.5
    @property
    def recording(self):
        return self.rec or self.overdub

    def _update_quiet(self):
        q = self.recording
        if q != self._quiet:
            self._quiet = q
            self.status.emit("MPC recording: app background traffic paused (so it doesn't get recorded)" if q
                             else "link up · background traffic back on", "wait" if q else "ok")

    # ---- start keys wait while the app switches sequence (see START_KEYS)
    def _must_hold(self, name):
        if name not in self.START_KEYS:
            return False
        if self._held:                   # something is waiting already: stay in order behind it
            return True
        return bool(self.hold_start and self.hold_start())

    def _hold(self, press, name, shift):
        if not self._held:
            self._held_since = time.perf_counter()
            self._hold_timer.start()
        self._held.append((press, name, shift))

    def _flush_held(self):
        waited = time.perf_counter() - self._held_since
        if self.hold_start and self.hold_start() and waited < self.HOLD_MAX:
            return
        self._hold_timer.stop()
        held, self._held = self._held, []
        for press, name, shift in held:
            (self._press_now if press else self._release_now)(name, shift)

    def press(self, name, shift=False):
        if self._must_hold(name):
            self._hold(True, name, shift)
            return
        self._press_now(name, shift)

    def release(self, name, shift=False):
        if name in self.START_KEYS and self._held:   # its press is still waiting: the release goes after it
            self._hold(False, name, shift)
            return
        self._release_now(name, shift)

    def _press_now(self, name, shift=False):
        if self._quiet:
            self._resync = True
        if name in self.LEVEL_KEYS and not shift:
            self._level_press(name)
            return
        code = P.KEY[name] | (P.EV_SHIFT if shift and name != "SHIFT" else 0)
        self._req("event", (P.EV_PRESS, code, 0))
        self._track_leds(name, shift)

    def _release_now(self, name, shift=False):
        if name in self.LEVEL_KEYS and not shift:
            self._level_release(name)
            return
        code = P.KEY[name] | (P.EV_SHIFT if shift and name != "SHIFT" else 0)
        self._req("event", (P.EV_RELEASE, code, 0))

    def tap(self, name, shift=False):
        self.press(name, shift)
        self.release(name, shift)
        if not (name in self.LEVEL_KEYS and not shift):   # those report what they really sent (DO IT / CANCEL / ...)
            self.sent.emit(("SHIFT + " if shift else "") + nice(name))

    # ---- FULL LEVEL / 12 LEVELS = CANCEL / DO IT, decided like the OS does (see protocol.INPUT_OBJ)
    def _level_press(self, name):
        self._lvl[name] = {"state": "asking", "released": False, "code": None}
        self._req("peek", (P.INPUT_OBJ + P.IN_ONESHOT, 16), "lvl:" + name, tries=1, timeout=0.4)

    def _level_release(self, name):
        st = self._lvl.get(name)
        if st is None:
            return
        if st["state"] == "asking":
            st["released"] = True              # the press is still waiting for the flags: release right after it
            return
        if st["code"]:
            self._req("event", (P.EV_RELEASE, st["code"], 0))
        self._lvl.pop(name, None)

    def _level_decide(self, name, d):
        st = self._lvl.get(name)
        if st is None:
            return
        b = d.get("bytes") or []
        raw = P.KEY[name]
        if d.get("timeout") or len(b) < 16:
            code, label = raw, nice(name)
            self.status.emit("Could not read the DO IT / CANCEL state: sent " + nice(name), "wait")
        else:
            oneshot, cancel_on, doit_on = (P.u32(b, k) for k in (0, 4, 8))
            want, other = (doit_on, cancel_on) if name == "LEVELS_12" else (cancel_on, doit_on)
            if want:
                code = P.KEY_DOIT if name == "LEVELS_12" else P.KEY_CANCEL
                label = "DO IT" if name == "LEVELS_12" else "CANCEL"
                if oneshot:                    # the OS clears both flags itself on this press
                    self._req("poke", (P.INPUT_OBJ + P.IN_CANCEL_ON, [0] * 8))
            elif other:
                code, label = None, nice(name) + " (ignored on this page, like on the MPC)"
            else:
                code, label = raw, nice(name)
        if self.led_debug:
            fl = " ".join(f"+{0x94 + 4 * k:X}={P.u32(b, 4 * k)}" for k in range(4)) if len(b) >= 16 else "no flags"
            print(f"{nice(name)}: reply={'timeout' if d.get('timeout') else len(b)} bytes  {fl}  -> send "
                  f"{hex(code) if code else 'nothing'} ({label})")
        if code:
            self._req("event", (P.EV_PRESS, code, 0))
        if code == raw:
            self._track_leds(name, False)
        # DO IT / CANCEL: press only. The OS debounces these keys (0x884E869A: < 300 ticks since the press = nothing
        # posted), so a normal click never posts the release; ours landed on the NEXT window and switched CANCEL off.
        st.update(state="sent", code=code if code == raw else None)
        self.sent.emit(label)
        if st["released"]:
            self._level_release(name)

    # ---- LEDs read from the MPC (the button object keeps them as bits)
    def set_led_interval(self, ms):
        """How often the LEDs are read (250 ms in MPC MODE, slower where they matter less)."""
        if self._leds_timer.interval() != ms:
            self._leds_timer.setInterval(ms)

    def _poll_leds(self):
        w = self.worker
        if not (w and self.connected) or w.pending or w.reqs:
            return                             # never delay the user's own presses
        if self._quiet:
            if (not self._resync and not self._lcd_checked and self._lcd_at
                    and time.time() - self._lcd_at > self.LCD_STILL):
                self._resync = self._lcd_checked = True        # LCD went still: stopped? (see `recording`)
            if not self._resync:
                return                         # MPC is recording: see `recording`
            self._resync = False
        self._req("peek", (P.INPUT_OBJ + P.IN_LED_MASK, 13), "leds", tries=1, timeout=0.3)
        # Same moment: which sequence + track the MPC is on (4 bytes, cheap: the two u16s sit next to each other).
        # Not during the one-off LED check while recording: every SysEx we send then can end up in the recording.
        if not self._quiet:
            self._req("peek", (P.CUR_SEQ, 4), "track", tries=1, timeout=0.3)
            if self.playing or self.mpc_next:            # the queued next sequence matters only around playback
                self._req("peek", (P.NEXT_SEQ, 2), "nextseq", tries=1, timeout=0.3)

    def _on_track(self, b):
        """Reply to the sequence + track read: two u16, low byte first. Outside 1..99 / 1..48 = not a real reading."""
        if len(b) < 4:
            return
        s = b[0] | b[1] << 8                    # two bytes -> one number (little-endian, like the SH3 CPU)
        t = b[2] | b[3] << 8
        changed = False
        if 1 <= s <= 99 and s != self.mpc_seq:
            self.mpc_seq = s
            changed = True
        if 1 <= t <= 48 and t != self.mpc_track:
            self.mpc_track = t
            changed = True
        if changed:
            self.state_changed.emit()

    def _on_leds(self, b):
        leds = P.led_bits(b)
        if leds is None:
            return
        if leds != self.mpc_leds and self.led_debug:
            msg = f"MPC LEDs  A(+0xB8): {sorted(leds[0])}   B(+0xBD): {sorted(leds[1])}"
            print(msg)
            self.status.emit(msg, "ok")
        self.mpc_leds = leds
        # Always apply, even when the LEDs look the same as the last reading: our own presses also change these
        # attributes (_track_leds), so "same as last reading" doesn't mean "same as what the app believes".
        # (Bug found 2026-12-12: REC+PLAY from the app, STOP on the unit -> the reading after STOP equalled the one
        # from before recording, was skipped, and the app stayed in recording mode.)
        before = tuple(getattr(self, a) for a in self.LED_MAP) + (frozenset(self.blink),)
        for attr, idx in self.LED_MAP.items():
            setattr(self, attr, idx in leds[0])
        self.blink = {attr for attr, idx in self.LED_MAP.items() if idx in leds[1]}
        self._update_quiet()
        if before != tuple(getattr(self, a) for a in self.LED_MAP) + (frozenset(self.blink),):
            self.state_changed.emit()

    def pad_as_key(self, i, on=True):
        """A pad while MODE is on: the OS turns pads into keys 0x21 + pad (see protocol.PAD_KEY0)."""
        self._req("event", (P.EV_PRESS if on else P.EV_RELEASE, P.PAD_KEY0 + i, 0))
        self.pad_hit.emit(self.bank * 12 + i, 100 if on else 0)

    def numeric_pad(self, i, on=True):
        """A pad while NUMERIC is held: the OS posts the digit as a character event (4 press / 5 release)."""
        if i < 10:
            ch = ord(P.NUMERIC_CHARS[i])
        elif i == 10:
            if on:
                self._minus = not getattr(self, "_minus", False)
            ch = ord("-") if getattr(self, "_minus", False) else ord("+")
        else:
            return
        self._req("event", (P.EV_CHAR_PRESS if on else P.EV_CHAR_RELEASE, ch, 0))
        self.pad_hit.emit(self.bank * 12 + i, 100 if on else 0)

    def select_mode(self, i):
        """MODE then pad i (0-based), exactly the sequence the MPC makes itself: MODE on, pad-key press/release, MODE off."""
        self.press("MODE")
        self.pad_as_key(i, True)
        self.pad_as_key(i, False)
        self.release("MODE")

    def wheel(self, delta):
        if delta:
            self._req("wheel", (int(delta),))

    def wheel_steps(self, delta):
        """Turn the DATA wheel one click at a time, |delta| messages that are never merged. Needed where the OS moves
        a field by only a few steps per wheel message, whatever number it carries (the TRACK field: 1 -> 7 landed
        on 6, found on HW 2026-12-15)."""
        for _ in range(abs(int(delta))):
            self._req("wheelstep", (1 if delta > 0 else -1,))

    def pad(self, i, velocity, on=True, note=True):
        """i = 0..11 in the current bank. Same route as a pad on the panel: the OS pad event (menus, MODE + PAD,
        Grid Seq...) and/or the MIDI note (sound and recording). note=False: pad event only (MODE/NUMERIC + pad)."""
        absolute = self.bank * 12 + i
        vel = max(1, min(127, int(velocity))) if on else 0
        if self.pad_route in ("event+note", "event") or not note:
            self._req("event", (P.EV_PAD, i, vel))
        if self.pad_route in ("event+note", "note") and note:
            self.note(self.note_map[absolute], vel, on)
        self.pad_hit.emit(absolute, vel)
        if on:
            self.sent.emit(f"PAD {i + 1} ({'ABCD'[self.bank]}{i + 1:02d}) vel {vel}")

    def play_pad_note(self, absolute, velocity, on=True):
        """For the grid editor: play an absolute pad (0..47) through its MIDI note, whatever the bank."""
        self.note(self.note_map[absolute % 48], velocity if on else 0, on)

    def note(self, note, velocity, on=True):
        if on and velocity > 0:
            self.raw([0x90 | self.channel, note & 0x7F, max(1, min(127, int(velocity)))])
        else:
            self.raw([0x80 | self.channel, note & 0x7F, 0])

    def all_notes_off(self):
        self.raw([0xB0 | self.channel, 123, 0])

    def fast_reads(self):
        """MIDI Screen v18 on the MPC: PEEK7 (63 bytes per read) + HASH."""
        return (self.version or 0) >= P.FAST_VERSION

    @property
    def peek_max(self):
        """The most bytes one peek() returns: 63 with MIDI Screen v18, else 32."""
        return P.PEEK7_MAX if self.fast_reads() else 32

    def peek(self, addr, n, tag):
        """Read n bytes (up to peek_max) of the MPC's memory. With v18 it goes as PEEK7: same reply dict ("bytes")."""
        if self.fast_reads():
            self._req("peek7", (addr, min(n, P.PEEK7_MAX)), tag, tries=2, timeout=0.6)
        else:
            self._req("peek", (addr, n), tag, tries=2, timeout=0.6)

    def hash(self, addr, length, tag):
        """MIDI Screen v18 HASH: reply dict {"status", "hash"} (P.fnv_hash of those bytes). Only when fast_reads()."""
        self._req("hash", (addr, length), tag, tries=2, timeout=0.6)

    def poke(self, addr, data, tag, tries=2):
        """Write up to 32 bytes of the MPC's RAM (never flash). Only for code that checks allow_writes first.
        tries=1 for writes that must never land twice (a resend after a slow reply would repeat them)."""
        self._req("poke", (addr, list(data)), tag, tries=tries, timeout=0.6)

    # MIDI Screen v13: add / remove / move a note in the current sequence (seqtrack.py LiveSeq.edit_structure).
    # tries=1 on purpose: if the reply got lost, sending it again could add the note twice. A timeout = read again.
    def note_add(self, seq, ev, tag):
        self._req("note_add", (seq, bytes(ev)), tag, tries=1, timeout=2.0)

    def note_del(self, seq, idx, expected, tag):
        self._req("note_del", (seq, idx, bytes(expected)), tag, tries=1, timeout=2.0)

    def note_move(self, seq, idx, expected, tick, tag):
        self._req("note_move", (seq, idx, bytes(expected), tick), tag, tries=1, timeout=2.0)

    # MIDI Screen v14: new / copy / delete a whole sequence (seqtrack.py SeqTrackPage._seq_op). tries=1: never resend
    # (a lost reply + a second COPY could overwrite). The OS moves up to 1.6 MB of memory: allow 4 s.
    def seq_op(self, op, a, b, sel, tag):
        self._req("seq_op", (op, a, b, sel), tag, tries=1, timeout=4.0)

    # MIDI Screen v15: mute / solo one track, the MPC's solo switch, page redraw (seqtrack.py). Setting a bit to the
    # value it already has changes nothing in the OS, so one resend after a lost reply is harmless.
    def track_op(self, op, track, val, tag):
        self._req("track_op", (op, track, val), tag, tries=2, timeout=1.0)

    # MIDI Screen v16: LOAD page USB mode on / off without a cable pull. tries=1 for ENTER / EXIT: a second EXIT
    # after a lost reply is refused anyway (status 9), but never resend a card hand-over blindly. STATUS may resend.
    def usb_op(self, op, tag):
        self._req("usb_op", (op,), tag, tries=2 if op == P.UOP_STATUS else 1, timeout=3.0)

    @property
    def usb_ops(self):
        """True when MIDI Screen on the MPC knows USB_OP (v16)."""
        return (self.version or 0) >= P.USBOPS_VERSION

    @property
    def track_ops(self):
        """True when MIDI Screen on the MPC knows TRACK_OP (v15)."""
        return (self.version or 0) >= P.TRACKOPS_VERSION

    def _subscribe(self):
        """MIDI Screen v11 publishes pad names, mixer and memory only while an app asks CAPS now and then."""
        if self._quiet:
            return                             # MPC is recording: see `recording`
        if self.version is None:
            self._req("ping", (), "ping", tries=1, timeout=0.6)
        self._req("caps", (), "caps", tries=1, timeout=0.6)

    # ---- LEDs: the MPC does not send them, so follow our own presses (and the MPC's notes)
    def _track_leds(self, name, shift):
        if name in ("PLAY", "PLAY_START", "REC_PLAY", "OVERDUB_PLAY"):
            self.from_start = name == "PLAY_START"     # PLAY START glows only for playback it started (app presses)
        if name in ("PLAY", "PLAY_START"):
            self.playing = True
        elif name == "STOP":
            self.playing = self.rec = self.overdub = False
        elif name == "REC_PLAY":
            self.playing, self.rec, self.overdub = True, True, False
        elif name == "OVERDUB_PLAY":
            self.playing, self.overdub, self.rec = True, True, False
        elif name == "FULL_LEVEL" and not shift:
            self.full_level = not self.full_level
            self.levels12 = False if self.full_level else self.levels12
        elif name == "LEVELS_12" and not shift:
            self.levels12 = not self.levels12
            self.full_level = False if self.levels12 else self.full_level
        elif name == "QLINK_AFTER":
            self.qlink_after = not self.qlink_after
        elif name.startswith("BANK_"):
            self.bank = "ABCD".index(name[-1])
        self._update_quiet()
        self.state_changed.emit()

    # ---- incoming
    def _on_status(self, text, state):
        self.status.emit(text, state)

    def _on_message(self, d):
        t = d["type"]
        if not self.connected:
            self.connected = True
            self.status.emit("link up · MPC talking", "ok")
        if t == "display":
            if d["codes"] != self._lcd_last:
                self._lcd_last = list(d["codes"])
                self._lcd_at = time.time()
                self._lcd_checked = False
            for c in d["codes"]:
                if c < 32 and lcdfont.char_for_code(c)[1] and c not in self.seen_unknown:   # one list: lcdfont.CODE_MAP
                    self.seen_unknown.add(c)
                    self.lcd_unknown.emit(c)
            self.display.emit(d["codes"], d["cursor"])
        elif t == "mix":
            self.views_alive = time.time()
            changed = d["bank"] != self.bank or d["program"] != self.program
            self.bank = d["bank"]
            self.levels = list(d["levels"])
            if d["program"] != self.program:
                self.program = d["program"]
                self._read_note_map()
            if changed:
                self.state_changed.emit()
        elif t == "pads":
            if d["names"] != self.pad_names:
                self.pad_names = d["names"]
                self.state_changed.emit()
        self.message.emit(d)

    def _read_note_map(self):
        """pad -> note table of the current program (2 PEEKs: 32 + 16 bytes)."""
        if self.program is None:
            return
        base = P.PROG_BASE + self.program * P.PROG_STRIDE + P.PAD_TO_NOTE
        self.peek(base, 32, "notes0")
        self.peek(base + 32, 16, "notes1")

    def _on_reply(self, tag, d):
        if tag.startswith("dbg:"):
            self.dbg_reply.emit(tag, d)
            return
        if tag.startswith("usb:"):
            self.usb_reply.emit(tag, d)
            return
        if tag.startswith("seq"):               # "seq:" = SeqReader, "seqw:" = LiveSeq (seqtrack.py)
            self.peek_reply.emit(tag, d)
            return
        if tag.startswith("lvl:"):
            self._level_decide(tag[4:], d)
            return
        if tag == "leds":
            if not d.get("timeout"):
                self._on_leds(d.get("bytes") or [])
            return
        if tag == "track":
            if not d.get("timeout"):
                self._on_track(d.get("bytes") or [])
            return
        if tag == "nextseq":
            b = d.get("bytes") or []
            if not d.get("timeout") and len(b) >= 2:
                n = b[0] | b[1] << 8
                n = n if 1 <= n <= 99 else 0
                if n != self.mpc_next:
                    self.mpc_next = n
                    self.state_changed.emit()
            return
        if d.get("timeout"):
            if tag == "ping":
                self.status.emit("MPC is not answering requests: is MIDISCR.WAV (Open500 MIDI Screen) loaded?",
                                 "error")
            return
        if tag == "ping":
            self.version = d.get("version")
            self.connected = True
            self.status.emit(f"link up · MIDI Screen v{self.version}", "ok")
        elif tag in ("notes0", "notes1") and d.get("bytes"):
            off = 0 if tag == "notes0" else 32
            for k, v in enumerate(d["bytes"]):
                if off + k < 48 and 0 < v < 128:
                    self.note_map[off + k] = v
            self.note_map_real = True
            self.state_changed.emit()

    def _on_midi_in(self, status, a, b):
        kind, ch = status & 0xF0, status & 0x0F
        if kind in (0x90, 0x80):
            vel = b if kind == 0x90 else 0
            self.note_in.emit(a, vel, ch)
            if a in self.note_map:
                self.pad_hit.emit(self.note_map.index(a), vel)

    def pad_for_note(self, note):
        return self.note_map.index(note) if note in self.note_map else None


def nice(name):
    return {"LEVELS_12": "12 LEVELS", "QLINK_AFTER": "AFTER", "STEP_BACK": "LOCATE <", "STEP_FWD": "LOCATE >",
            "REC_PLAY": "REC + PLAY", "OVERDUB_PLAY": "OVERDUB + PLAY", "ERASE": "ERASE/UNDO",
            "CURSOR_UP": "CURSOR ▲", "CURSOR_DOWN": "CURSOR ▼", "CURSOR_LEFT": "CURSOR ◀",
            "CURSOR_RIGHT": "CURSOR ▶"}.get(name, name.replace("_", " "))
