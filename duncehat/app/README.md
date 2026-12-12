# duncehatOS app

The MPC500 on your desktop. Two modes, and one parked:

- **MPC MODE**: the front panel, drawn after photos of my own MPC500. Every pad, button, cursor key and the DATA
  wheel is clickable and drives the real MPC through Open500 (exactly as if you pressed it on the hardware).
- **SEQ + TRACK** (live): the sequence that is selected on the MPC, straight from its memory: tracks with their
  program and mute, every note in a grid, the MPC's playhead. The MPC is the boss: nothing is copied or saved
  in the app. It keeps following the MPC (another sequence, new notes, mutes). Side panel: LCD mirror, mini
  remote, history. Mute/unmute on the MPC is built but only switched on with `--live-writes`.
- **DAW** (parked, `--daw`): the old ADVANCED grid with app-only patterns, MIDI import/export and project files.
  Comes back later as DAW mode: build things in the app, bounce them to the MPC over USB.

## Run

```
pip install PySide6 mido python-rtmidi
python duncehat.py            # real MPC (U2MIDI cable, Open500 + MIDISCR.WAV loaded)
python duncehat.py --demo     # virtual MPC, no hardware
python duncehat.py --live-writes   # SEQ + TRACK may write into the MPC's RAM (mute/unmute), not flash
python duncehat.py --daw      # also show the parked DAW mode (Ctrl+3)
python duncehat.py --seq-debug   # print what the SEQ + TRACK watch sees (in the PowerShell window)
```

Close `screen.html` / `lcd_mirror.py` / `duncehat_gui.py` first: only one program can use the MIDI port.
The MIDI menu (top right) lists the ports and switches between the real and the virtual MPC.

## How it talks to the MPC

All through Open500's MIDI Screen protocol (`docs/PROTOCOL.md`), SysEx `F0 7D … F7`:

| What | Message |
|---|---|
| buttons | `EVENT` 0x16: type 2 press / 3 release, key code from `sdk/mpcmod.py` EVCODE (confirmed on HW by Open500) |
| SHIFT + key | the key code OR 0x40 (`EV_SHIFT`), as the OS does itself |
| REC + PLAY, OVERDUB + PLAY | their own codes 0x1E / 0x1F |
| DATA wheel | `EVENT` type 6, data = steps (fast turns are summed into one message) |
| pads | `EVENT` type 0x38 (pad 0–11, velocity) **and** the pad's MIDI note (Settings → Pads send) |
| pad names, bank, program | system views PADS / MIX (sent while the app asks CAPS every 4 s) |
| pad → note map | `PEEK` of the current program (+0x1ED8), re-read when the program changes |
| LCD, waveform, trim | DISPLAY / WAVE / TRIM, as before |
| LEDs | `PEEK` of the OS's button object every 250 ms (paused while the MPC records, see below) |
| the MPC's sequence | `PEEK` only, step by step (`seqread.py`): grid → **⬇ Read from MPC** |

**While the MPC records (REC / OVERDUB LED on) the app sends no background messages.** The MPC records every
SysEx that comes in on MIDI IN into the sequence (found 2026-12-12: our LED poll ended up as ~60 events in a
track). Your own presses still go out (and get recorded as SysEx: the reader skips them); after a press the app
reads the LEDs once, so a STOP on the MPC itself is noticed as soon as you touch the app.

Requests go one at a time and wait for the MPC's reply (like `o5link.js`). Key presses are never retried,
so a lost reply can't press a button twice.

## Files

| File | What |
|---|---|
| `duncehat.py` | main window, mode switch, menus, project save/autosave |
| `mpc_panel.py` | MPC MODE panel: layout in photo units, drawing, mouse/keyboard |
| `link.py` | MIDI worker thread + `Link` (what the GUI calls) |
| `protocol.py` | Open500 encode/decode, key codes (run it: self-test) |
| `virtual_mpc.py` | pretend MPC for `--demo` (made-up screens, real protocol) |
| `grid.py` | grid editor + playback thread + MIDI import/export + Read from MPC |
| `seqread.py` | reads the MPC's current sequence (layout notes at the top of the file) |
| `seqtrack.py` | SEQ + TRACK mode: `LiveSeq` (watch, re-read, playhead, guarded mute write) + the page |
| `model.py` | patterns, notes, actions with do/undo, history, project files |
| `history_panel.py` | the history list |
| `lcd.py`, `lcdfont.py` | the 2×16 LCD (shared by both modes) |
| `theme.py` | colours sampled from photos of my MPC500 |

Projects autosave every minute to `Documents/duncehatOS/autosave.dhat.json`.

## First test on the real MPC (2026-12)

Tick these off in `../notes/tests.md`:

1. Status bar says `link up · MIDI Screen v…` and the LCD in the app follows the MPC.
2. A button: SEQUENCE / MODE / TRACK open the same pages as on the hardware. CURSOR keys move.
3. DATA wheel: scroll on the wheel or the LCD changes a value, one step per detent.
4. **Pads (the big unknown):** click PAD 1 on the main screen.
   - Sound once? Good (default *event + note*).
   - Sound twice / double in a recording? → Settings → Pads send → *Pad event only*.
   - No sound but menus work? → keep *event + note*.
   - MODE then PAD 2 must open LOAD (that needs the pad event).
5. MODE then a pad opens that mode (MODE stays held until the pad: the OS closes the MODE screen if MODE is
   released first, found 2026-12-05). SHIFT then a key; REC then PLAY = record; OVERDUB then PLAY = overdub.
6. LOAD / SAVE: MODE → PAD 2/3, wheel to a file, DO IT (12 LEVELS) / CANCEL (FULL LEVEL).
7. Pad names on the pads in MPC mode and in the grid (needs MIDI Screen v11 system views).
8. Grid: ▶ plays the pattern on the MPC's sounds. ● + hit the real pads = notes in the grid.
9. Note any LCD character the app reports as unknown (status bar): that's the ♩ byte we're still missing.

## Known limits

- MAIN VOLUME / REC GAIN are analog and the Q-link slider has no Open500 message yet: shown, not remote-controllable.
- SEQ + TRACK doesn't see an in-place change made on the MPC that keeps the sequence size (e.g. a step-edited
  velocity): press ↻ Read again. Mute writes are untested on the hardware (hence `--live-writes`).
- DAW's Read from MPC copies the sequence into the app; editing that copy does **not** change the MPC.
  Notes go to the pad that plays them in the *current* program; tracks with another program may land on the
  wrong rows. 12 LEVELS notes show as `L1`…`L12` but play back as the plain pad. Tempo (+0x1A) is a guess.
- Holding ERASE or NOTE REPEAT while playing pads is sent as press … pads … release; whether the OS treats
  that like a real hold still has to be tested.
