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
