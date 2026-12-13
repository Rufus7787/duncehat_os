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

