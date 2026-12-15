# Test log

## 2026-12-03 — first cable test (CME U2MIDI Pro, stock OS 1.31)

Setup: MIDI/SYNC (MODE + PAD 7): Receive channel ALL, Soft thru Off, Pad to sampler On, Sync Off.
Track PARAMS: MIDI channel 1 on the selected track (pads go out on the *selected* track's channel).
Windows ports: input `U2MIDI Pro 0`, output `U2MIDI Pro 1`.

| Test | Result |
|---|---|
| `list` | cable visible on both sides |
| `monitor` (MPC → PC) | OK after swapping the DIN plugs. Pads send notes 36, 42, 38, 46; velocity works; release = note_on vel 0 |
| `note 1 46` (PC → MPC) | OK, plays the kick pad |
| `identity` | no reply: stock OS 1.31 has no Universal Identity handler (expected; remote control goes through Open500 `F0 7D …`) |

Tips:
- Nothing in `monitor`? Swap the DIN plugs first: the cable's "IN" plug goes into the MPC's MIDI OUT.
- Ctrl+C didn't stop `monitor` on Windows (blocking read) → fixed by polling with `iter_pending()`.

## 2026-12-03 — Open500 v0.2 on hardware (CME U2MIDI Pro over 5-pin DIN)

Firmware: `firmware/open500/MPC500.bin`, built with Open500's own `docs/patcher.js` from stock OS 1.31;
CRC32 3413341323 = `result_crc32` in `docs/patch.js` (identical to the hardware-tested build).
Flashed with SHIFT at power on → REC. Add-ons: HUB.WAV, MIDISCR.WAV (no USBMIDI.WAV: DIN only).

| Test | Result |
|---|---|
| Flash + LOAD HUB.WAV | OK, OPEN 500 splash shown |
| MIDI Screen, MPC → PC (screen.html in **Brave**, Web MIDI SysEx) | OK: LCD mirror, pad names, waveform, mixer. Status bar: 24536 bytes, **548 packets ok / 0 bad** |
| MIDI Screen, PC → MPC (mixer fader drag) | **OK**: pad level follows the fader (tested on a pad with HUB.WAV loaded as a sample) |

Notes:
- The OS flash wipes memory; program pad names can remain while their samples are gone → load a program/sample before testing levels.
- Brave works for screen.html (no Chrome needed).
- This confirms the MIDI IN path over a real DIN interface, which the Open500 author could not verify (clone cable).

## 2026-12-03 — own GUI, step 1: `lcd_mirror.py` (terminal)
- Decodes DISPLAY (`F0 7D 01 seq cursor+1 <32 chars> F7`) ourselves, draws the 2×16 LCD in the terminal. Works on hardware.
- Boot sequence with real checks (port probe, open, wait for first DISPLAY). `--fast` skips it, `--raw` shows the bytes.
- **seq behaviour (observed):** counts every send, not only screen changes. Ticks slowly when idle (periodic resends,
  so a late receiver catches up) and faster while navigating (every change is sent at once).
  → GUI can skip redraws when the text is unchanged. Idle resend rate: not measured yet.

## 2026-12-03 — own GUI, step 2: `duncehat_gui.py` (PySide6) on hardware
- LCD (DISPLAY), waveform (WAVE, 8×32 peaks) and start/end markers (TRIM, `num7` 5×7-bit numbers) all work with the real MPC.
- Decoding lives in `protocol.py` (no MIDI/GUI), 5×7 dot font in `lcdfont.py`, look styled after the MPC500 (cyan LCD, dark-blue dots).
- `--demo` runs on fake data (second LCD line reads `** DEMO  MODE **`).
- Still open: the tempo-note byte (shows `?`), editing start/end from the PC (step 3).

## 2026-12-05 — app v1 (`duncehat/app/duncehat.py`): MPC mode + advanced mode on hardware
- Full front panel (MPC mode) drives the real MPC through Open500 EVENT messages; link, LCD mirror and buttons work.
- **Bug: MODE + PAD did not open the mode.** First the MODE screen closed at once (the app sent press + release; the OS
  posts "MODE released" only when MODE is switched off, and closes the screen on it). Then the screen stayed but the pad
  did nothing: while MODE is on, the OS's pad scanner sends pads as **key events 0x21 + pad**, not as pad events (0x38).
  Found in the firmware (pad input function, file offset 0x534E4; MODE toggle 0x53A96). Fixed: MODE + PAD n now sends
  `{2,0x0F} {2,0x20+n} {3,0x20+n} {3,0x0F}`, exactly what the MPC does itself. **Confirmed on hardware: works.**
- Not tested yet: NUMERIC + pad (character events 4/5), LOAD/SAVE with DO IT, REC/OVERDUB + PLAY, grid playback and
  recording from the pads, pad double-trigger question (Settings → Pads send), the tempo-note byte.

## 2026-12-12 — hardware test, continued (app v1)
| Test | Result |
|---|---|
| 0. PAD 1 in MPC mode | **OK**: plays once, works flawlessly |
| 1. LOAD + CANCEL | **FAIL**: CANCEL does nothing |
| 1. LOAD + DO IT on a program | **FAIL**: MPC tries to load a sample instead of the program |

Likely cause (not fixed yet, collecting bugs first): the app sends DO IT / CANCEL as the raw keys 12 LEVELS (0x06) /
FULL LEVEL (0x05). On the hardware the OS's key-input object turns those into **DO IT (0x2E) / CANCEL (0x2D)** only
when the page has them enabled (INPUT_OBJ 0x88483FDC, +0x9C / +0x98; see `sdk/pages.py` lines 36-45). Our EVENT goes
straight into the event queue and skips that step, so pages get "12 LEVELS"/"FULL LEVEL", not DO IT/CANCEL.
Fix idea: DO IT / CANCEL buttons send {2,0x2E} / {2,0x2D}. Panel FULL LEVEL / 12 LEVELS: maybe PEEK the enable flags
and pick DO IT/CANCEL vs the level key, as the OS does.

Update after more testing (same day):
- **Confirmed by Rufus:** the app's DO IT opens the 12 LEVELS setup screen (LCD `Pad:A3` / `Type:Velo`) and never
  reaches the DO IT function. Matches the cause above (raw 0x06 instead of DO IT 0x2E).

| Test | Result |
|---|---|
| 2. SAVE | **FAIL**: same DO IT bug (opens 12 LEVELS instead of confirming) |
| 3. REC + PLAY / OVERDUB + PLAY | **OK**: recorded a sequence from the app only (MPC mode); recording works |
| 3. LEDs | **BUG**: OVERDUB light and some other LEDs in the app don't match the real MPC |
| 4. NUMERIC + pad | to discuss separately |
| 5. Grid playback / recording from pads | to discuss separately |

LED cause: the MPC doesn't send its LED states, so `link.py` (`_track_leds`) guesses them from the app's own presses.
Anything pressed on the MPC itself, or state the OS changes by itself (e.g. OVERDUB after REC stops, a toggle that
didn't toggle), puts the app out of sync. Fix ideas: PEEK the OS's LED/key-object state, or have an add-on report it.
- **4. NUMERIC + pad: OK.** BPM changed with NUMERIC (latched in the app) + pads; the new value stayed on the MPC
  and shows in the app's LCD mirror. Character events {4/5, char} confirmed on hardware.
- **5. Grid playback (painted notes): OK**, plays perfectly through the MPC.
- **5. Grid recording from the MPC's real pads: FAIL**, nothing gets recorded. Under investigation:
  `grid.py _note_in` only records while the grid is recording AND playing (`self.recording and self.player`), and
  only for notes found in `link.note_map`. Check: does the pad row flash on a real pad hit (= notes arrive)?
  Result: **no flash at all** on real pad hits (stopped, and with Play + Rec) → pad notes from the MPC don't reach the
  app. Not the app's note map (playback uses the same map and sounds right); cable MIDI IN path worked on 2026-12-03
  (pad hits seen with midi_test.py). Suspect: the MPC isn't sending pad notes to MIDI OUT, most likely because the
  current track's MIDI out channel is Off (TRACK → PARAMS). To verify. App improvement: tiny MIDI-in monitor in the
  status bar, so "notes arriving or not" is visible without guessing.
  **Confirmed + solved (setting, not a code bug):** the track's MIDI out channel was Off. Set to 1 (TRACK → PARAMS)
  → grid rows flash on real pad hits and **recording into the grid works**. Test 5 = OK.
  App ideas: MIDI-in indicator in the status bar; warn "track MIDI out is Off" when the grid records and no notes arrive.

### Bug list after this round (to fix in one go)
1. DO IT / CANCEL send raw 12 LEVELS / FULL LEVEL (0x06/0x05) instead of DO IT / CANCEL (0x2E/0x2D) → breaks LOAD, SAVE
   and every confirm. Panel FULL LEVEL / 12 LEVELS keys must still work as level keys outside menus.
2. LEDs (OVERDUB and others) out of sync with the real MPC: app guesses them from its own presses.
3. (nice to have) MIDI-in indicator + "track MIDI out is Off" hint in grid recording.

## 2026-12-12 — fixes for this round (not yet tested on hardware)
- **DO IT / CANCEL (bug 1).** Firmware RE: the OS's button object (INPUT_OBJ 0x88483FDC; functions 0x884E84CC FULL LEVEL,
  0x884E8552 12 LEVELS, caller 0x884E82AC) turns the keys into DO IT 0x2E / CANCEL 0x2D (press AND release) when
  +0x9C / +0x98 is set; with +0x94 (one-shot) the press also clears both flags; if only the other flag is set the OS
  posts nothing. The app now does the same: on FULL LEVEL / 12 LEVELS it PEEKs +0x94..+0xA3 first, then sends DO IT /
  CANCEL / the raw key (POKE clears the flags for one-shot pages). Timeout → raw key + status message.
  SHIFT + FULL LEVEL / 12 LEVELS stay raw. Known gap: on one-shot pages the MPC's own LEDs 7/10 aren't switched off
  by us (we can't call the OS's LED function); cosmetic.
- **LEDs (bug 2, part 1).** LED states are bits in the same object: mask table +0xB5, arrays +0xB8 and +0xBD
  (index led//3, mask led%3). The app PEEKs 13 bytes every 250 ms when idle. FULL LEVEL (7) and 12 LEVELS (10) now
  come from the MPC. Other LEDs: calibrate with `python duncehat.py --led-debug` (prints lit indices).
- **MIDI IN light** in the bottom bar; grid recording warns after 4 s without notes (track MIDI out Off?).
- Tested headless against the virtual MPC (demo), incl. fast click (release before the flags arrive), SHIFT, one-shot.
- HW retest 14:00: **DO IT works** (LOAD → program → "Load:With sample / Clear memory:NO"). Flags read: +94=1 +98=0
  +9C=1 → sent 0x2E. CANCEL in the next window still failed: LED 7 lit, then off again. Cause: we also sent the DO IT
  release, which the real OS never posts for a normal click (debounce fn 0x884E869A, 300 ticks) → it hit the new
  window. Fix: DO IT / CANCEL send the press only.
- HW retest 14:06: **CANCEL works.** In "Load a Program" flags +98=1 → sent 0x2D. Back in the file list +98=0, so
  further FULL LEVEL presses are ignored, same as the real button there. **Test 1 (LOAD) = OK.**
- **SAVE (test 2) = OK**: DO IT and CANCEL work.
- **LED map confirmed** (`--led-debug`, Rufus pressed REC ×2, OVERDUB, STOP, PLAY, REC+PLAY): array A (+0xB8) = ON:
  REC 0, OVERDUB 3, PLAY 9 (REC+PLAY → [0, 9]); array B (+0xBD) = BLINKING: FULL LEVEL 7 / 12 LEVELS 10 blink on
  DO IT / CANCEL pages. App now takes REC, OVERDUB, PLAY, FULL LEVEL, 12 LEVELS from the MPC and animates blinking.
  Q-LINK AFTER still inferred (index unknown).

## 2026-12-12 evening: SEQ + TRACK mode (live) — to test on hardware
Built while Rufus was out; tested only against the virtual MPC (incl. his Sequence14 rebuilt from the probe dump).
Advanced mode is parked behind `--daw`. Start normally first (read-only):
1. `python duncehat.py` → switch to **SEQ + TRACK** (Ctrl+2). Sequence14 should load by itself (~10 s):
   title "Sequence14 · 8 bars · 100.0 bpm", 22 tracks, red M on 3 4 5 7 8 10 11 13 14 15 16 17 19.
   Is 100.0 bpm right? (tempo field +0x1A is still a guess)
2. Notes on the right pad rows? Click a few notes: the line under the grid says track, pad, position, length.
3. PLAY on the MPC → red playhead follows within a beat or so; STOP → it stops.
4. Select another sequence on the MPC → the app reads that one by itself within a few seconds.
5. Mute/unmute a track **on the MPC** (TRACK MUTE) → the M in the app follows within ~5 s.
6. REC + PLAY on the MPC, play a few pads, STOP → status says "live view paused" while recording;
   afterwards check with `tools/seq_probe.py` (app closed) that there are **no 0xF0 events** in the new take.
7. Only then, with the AUTOLOAD backup at hand: `python duncehat.py --live-writes` → click M on a track while the
   sequence plays → the MPC should mute/unmute that track (check on the MPC's TRACK MUTE page too).
   If the MPC ignores it until STOP/PLAY, note that: the OS may keep a copy of the mutes elsewhere.

### Results 2026-12-12 (Rufus)
- Steps 1-6 OK after fixes (auto-load, tempo 160.8 from +0x20, playhead, sequence switching, MPC-side mutes,
  STOP on the unit ends quiet mode). Ctrl+2 does nothing on this PC (not needed).
- **Step 7 OK: mute/unmute from the app with --live-writes works while playing, instantly, no glitches.**
  First live write into the MPC's sequence memory confirmed: track record +0x29 bit 7 is the real mute state
  (the OS keeps no second copy).

## 2026-12-12 late: PADS panel (live program edits) — results (Rufus)
1. Filter freq slider while playing: sound changes live ✔
2. Pan: moves the pad left/right ✔
3. Voice Poly -> Mono: works ✔
4. Layer tune: L1/L2 switch works; no layered samples to hear it yet (test later)
5. The MPC's own PROGRAM screen shows the new value only after leaving and re-entering the page ✘
   (MPC mode updates live because it presses the MPC's own buttons; the panel writes memory directly and the
   OS doesn't know it has to redraw. Fix idea: make the OS redraw the page after a write.)
6. Change on the MPC -> panel follows ✔
7. History: one entry per drag (the last value), most changes listed
- Trap found: the panel edits the program SELECTED on the MPC; listening to a track with another program = no
  audible change. To do: show/warn which program the panel edits vs. the track's program, or follow the track.
- **Crackling on the MPC with SEQ + TRACK open** (bad while dragging pad sliders, slight with LIVE EDIT off):
  the app sent ~17 requests/s while playing (MPC MODE: 4). Traffic budget added: playhead 400 ms (interpolated),
  sequence check every 3 s while playing, mutes 2 per check round-robin (no 22-PEEK burst), pad re-read 8 s while
  playing / 3 s stopped, LED poll 500 ms in SEQ + TRACK. Measured on the virtual MPC: playing 16.8 -> ~7 req/s,
  stopped 10.5 -> ~8. To retest: is the crackle gone? (the bottom-right counters show the traffic)
- 2026-12-13 01:27: **crackle still present after the traffic budget** (~7 req/s while playing). Sounds like a
  "too low sample rate" crackle, from the MPC itself. Quantity alone doesn't explain it. Isolation test to do
  (same sequence, ~20 s each): A app closed (Open500 loaded) / B app in MPC MODE / C SEQ + TRACK with follow MPC off
  / D SEQ + TRACK everything on. A crackles -> Open500/MIDI Screen itself; A clean + B crackles -> any request
  traffic (MIDI Screen's request handling, add-on work); B clean + C/D crackle -> a specific SEQ + TRACK part
  (playhead / pad panel / mute checks: switch off one by one).
- Live pad recording got 2 SysEx events (REC pressed on the unit: the app notices only at the next LED read).
  Plan for the real fix (OS never sees F0 7D): project doc claude/next-invisible-link.md.

- 2026-12-13 ~14:30: **A-D test** (Sequence 27, 160.8 bpm, LIVE EDIT off): A app closed clean / B MPC MODE clean /
  C SEQ + TRACK follow off: clear crackle while loading, slight after / D all on: audible crackle.
  -> not Open500 itself, not request traffic in general: bursts of back-to-back PEEKs (loading, watch tick).
- 2026-12-13 ~15:00: **tools/burst_probe.py** (read-only, app closed, Sequence 27 playing, 15 s per phase):
  idle 0 req/s, MPC OUT 8% of the line: clean / ping 185 req/s, 43%: clean / peek1 125 req/s, 39%: clean /
  peek32 35 req/s, 85%: clear crackle / paced (peek32 at 14.5 req/s) 40%: slight / seq32 85%: clear crackle.
  -> number of requests is NOT the cost (185/s clean). Big replies are: 70-byte PEEK replies crackle, also at the
  same line load (40%) where 6-byte replies are clean. Which memory is read doesn't matter (peek32 = seq32).
  Suspects: (a) MIDI Screen copies a reply into the OS TX queue with interrupts blocked, uncached: long block per
  big reply; (b) the 128 B TX queue is often too full for the OS's own MIDI OUT notes and the OS waits for room.
- 2026-12-13 ~15:20: **burst_probe --sweep** (back-to-back PEEKs, Sequence 27 playing): peek4 52% line, peek8 62%,
  peek12 70%, peek16 74%, peek24 80% (54 B replies): all clean / peek32 85% (70 B replies): crackle.
  -> line load up to 80% is fine; the limit is reply size between 54 and 70 B. Fits the firmware finding: OS MIDI OUT
  put-byte 0x884BFFEA busy-waits while the 128 B TX queue is full (70 B reply + 38 B LCD packet leaves ~20 B).
  Details: project doc claude/crackle-findings-2026-12-13.md.
- 2026-12-13 15:34: **tools/track_learn.py** (track 1 of Sequence 27): track record **+0x25 = MIDI channel** (0 = OFF,
  1..16) and **+0x24 = track type** (0 = DRUM, 1 = MIDI). Track 1 had MIDI channel OFF. To check: does any track of
  Sequence 27 send to MIDI OUT at all (track_learn.py --all)? If none, the crackle is not the OS waiting for room for
  sequencer notes, but more likely MIDI Screen's long interrupts-off copy of big packets (or OS clock out).
- 2026-12-13 15:41: track_learn.py --all on Sequence 27: all 48 tracks DRUM, MIDI channel OFF; MIDI/SYNC Sync OFF, Soft thru
  OFF. The OS sends nothing to MIDI OUT during the test -> not the OS waiting for room. New lead: MIDI Screen runs once
  per audio block (fire = 128 frames, ~344/s); a 32-byte PEEK reply is too much work for one fire (24 is fine).
  Plan: measure work per fire in the emulator, packed-7 PEEK, split over fires if needed (crackle-findings doc).
- 2026-12-13 ~16:30: **cause found in the emulator** (tools/ms_mask.py): longest stretch with interrupts blocked by MIDI
  Screen: app closed 317 instr, app connected (views) 463, PEEK 24 463 (all clean on HW), **PEEK 32 575 (crackle)**.
  Work per fire is NOT it (MPC MODE has fires of 16k instructions and is clean). ms_dinsend copied the whole packet
  with interrupts blocked. **MIDI Screen v12** (sdk/addons/wav_midiscreen.py): copy in pieces of 16 B, blocked per
  piece only, write pointer moved at the end, gives up + retries if the OS wrote into the queue meanwhile. Emulator:
  every stretch <= 168 instr; all v11 tests + 2 new (load: 58 PEEK 32 correct; race with OS F8 bytes: never inside a
  packet). Built: duncehat/build/MIDISCR.WAV. **HW test to do**: load it, burst_probe --only idle,peek32,seq32 on
  Sequence 27 = clean? then the app's SEQ + TRACK load.
- 2026-12-13 16:10: **MIDI Screen v12 on HW ✔** (app status: "MIDI Screen v12"). burst_probe --only idle,peek32,seq32
  on Sequence 27 playing: peek32 / seq32 34 req/s, 85% of the line: **no crackle** (v11: clear crackle). App SEQ + TRACK:
  Sequence 27 loads without crackle; playhead (red bar) much less jittery; live editing still works. Old v11 kept as
  duncehat/build/MIDISCR_old.wav. Crackle hunt closed.
- 2026-12-13 ~17:00: **live grid editing v1, step 1: velocity** (seqtrack.py LiveSeq.write_notes + LiveGrid velocity lane).
  Each note knows its event number (seqread 'idx', Note.ev). LIVE EDIT on: drag in the velocity lane (visible notes,
  focused track only, selected first) -> on release per note: check pointer -> read the 16-byte event, compare with
  the app's copy -> POKE only the velocity byte (+7) -> read back. Mismatch = stop + re-read. Virtual MPC
  (app/test_live_edit.py, offscreen): ALL OK (one byte changes; refused with LIVE EDIT off; changed-on-MPC = nothing
  written; multi-note drag). **HW test to do.**
- 2026-12-13 17:58: **velocity lane on HW ✔** (Sequence33, track 27, pad A11, Velocity -> level 100): dragged one note
  127 -> 1 while playing: history 'Velocity 127 -> 1 · Track 27 pad A11 ...', that note no longer sounds. All notes were
  127 (recorded with FULL LEVEL). PADS 'Velocity -> level' = how much a pad reacts to velocity (0 = always full).
- 2026-12-13 18:01: **multi-note velocity drags on HW ✔** (Sequence33, ~20 drags of 2-7 notes in a row, all written);
  the MPC kept the velocities after closing the app (= really in the MPC's memory).
- 2026-12-13 ~18:30: **live grid editing step 2: length** + **velocity lane scope**. LIVE EDIT on: drag a note's right
  edge (cursor <->) = length (snaps; Shift = free; not past the sequence end; selected notes together), written as the
  2 length bytes (+8) with the same guarded job. Velocity lane: its own bars = clicked pad row (note or pad name) and
  focused track; the rest = faint hairlines, not editable; click empty / Esc = all again. Virtual MPC:
  test_live_edit.py 8/8 OK. **HW test to do.**
- 2026-12-14 23:50: **length on HW ✔** (Rufus: length changing clearly works). Shift = free 'didn't seem to work': at 8
  bars on screen 1 px ~ 3.5 ticks, so snap (24-tick steps) and free look the same, and Shift-press on a selected note
  toggled the selection. Now: label at the note while dragging ('404 ticks · free' red / 'snap 1/16 · Shift = free'),
  Shift can be pressed/released mid-drag, Shift on an edge doesn't change the selection. test_live_edit.py 9/9 OK.
- 2026-12-15 ~00:30: **live grid editing steps 3 + 4: move** (pad + small time nudges). LIVE EDIT on: drag a note's
  middle: up/down = other pad (writes the note byte +6 = that pad's note in the current program), left/right = time
  (writes the tick +0..3; snaps, Shift = free; straight up/down never changes the time). Time is limited to the ticks
  of the neighbouring events in memory (all events count: other tracks, SysEx), so the order stays sorted; label
  'can't pass the next note'. Click without moving = select only. Demo sequence fixed (its SysEx was out of order).
  Virtual MPC: test_live_edit.py 13/13 OK. **HW test to do.**
- 2026-12-15 00:18: move on HW: works, but in a busy sequence (Sequence33) a note can only move a few ticks before
  'can't pass the next note' (the neighbours in memory are notes of ALL tracks, muted/hidden too) -> big time moves
  need reordering in the MPC: planned as MIDI Screen v13 (add / remove / move commands).
- 2026-12-15 00:19: **pad move on HW ✔** (drag a note up/down to another pad row: plays the other pad).
- 2026-12-15 ~01:30: **MIDI Screen v13: NOTE_ADD / NOTE_DEL / NOTE_MOVE** (sdk/addons/wav_midiscreen.py `note_subs`,
  card file duncehat/build/MIDISCR.WAV, v12 kept as MIDISCR_v12.WAV). Only while the MPC is stopped (PLAY LED off;
  status 5 otherwise). Same memory moves as Grid Seq (gd_insert / gd_remove); every request carries the sequence
  address, a chk and (DEL/MOVE) the 16 bytes the app expects. Emulator suite (wav_midiscreen.py): all OK, incl. ADD +
  DEL = arena byte for byte, MOVE later / earlier / same place, play pointer, refusals 1-5. Interrupts blocked
  ~2000 instructions per KB moved (ADD/DEL shift everything up to the arena end; fine while stopped).
  App (seqtrack.py LiveSeq.edit_structure + LiveGrid): MPC stopped + LIVE EDIT: double-click empty = add (picked
  track, snapped, velocity of the last clicked note, length = snap), double-click note / Del = remove, drag far =
  NOTE_MOVE (passes other notes; while playing still bounded), Ctrl+C / click a spot / Ctrl+V = paste. The app's copy
  follows every change (no re-read). Virtual MPC answers v13. test_live_edit.py 22/22 OK. **HW test to do.**
