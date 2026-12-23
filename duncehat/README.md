# duncehatOS

**The Akai MPC500 on your desktop: see and edit what's in your MPC, live, while it plays.**

duncehatOS is a desktop app (Python + Qt) that talks to a real MPC500 over a plain MIDI cable. It is built on
[Open500](https://github.com/M45K/open500) by M45K, which adds new pages to the MPC500 from WAV files, without a
hardware mod. Everything here lives in this `duncehat/` folder. The rest of the repo is Open500 as it is upstream.

The idea: sequences recorded the old-school way on the MPC, made visible and editable on a big screen. No
exporting or importing, and no copy of your project in the app. **The MPC is the boss**: the app reads its
memory and writes small, checked changes back into it.

> Work in progress by Rufus Frederiks. Every feature below has been tested on my own MPC500, but it's a hobby
> project: keep backups of your card.

## What it does

### MPC MODE
The MPC500's front panel, drawn after photos of my own unit. Every pad, button, cursor key and the DATA wheel is
clickable and drives the real MPC. The LCD is mirrored in the app.

### SEQ + TRACK (live)
The sequence that is selected on the MPC, read straight from its memory and kept in sync while it plays.

- **Sequences list:** all 99 sequences with name, bars, BPM and event count, the MPC's current one marked, and
  how full the sequence memory is.
- **Tracks:** every track with its program, mute and solo. Click a track and the MPC selects it too. Change
  track on the MPC and the app follows.
- **Grid:** every note on its pad row, with the MPC's playhead. Each track's notes use that track's own
  program, so they land on the right pads.
- **Edit notes:** velocity lane, length (drag the edge), move to another pad or time, add (double-click),
  remove (Del), box select, copy / paste, and move or copy notes to another track.
- **Sequence settings:** tempo, length in bars, and renaming the sequence and its tracks.
- **PADS panel:** sound settings of the current program, live (level, tune, attack, decay, filter, pan…).

### How changes stay safe
- **LIVE EDIT is off by default.** Until you switch it on, the app only watches.
- Every write is checked: the app reads the bytes first and compares them with what it expects. It writes only
  the bytes that change, then reads them back. If anything doesn't match, it stops and reads the sequence again.
- Adding, removing and reordering notes only happens while the MPC is stopped.
- While the MPC records, the app sends nothing in the background (the MPC would record it as SysEx).
- Changes go into the MPC's memory, **never into its flash**. Use SAVE on the MPC to keep them on the card.

## What you need

- An Akai MPC500 with Open500 installed (OS 1.31 patched with the
  [Open500 installer](https://github.com/M45K/open500): no hardware mod, fully reversible) and `HUB.WAV` loaded.
- **The duncehatOS version of MIDI Screen** (`MIDISCR.WAV`, v18). It is Open500's MIDI Screen plus a fix for
  audio crackle while playing (v12), commands to add, remove and move notes (v13), to make, copy and delete
  whole sequences (v14), to mute / solo tracks and redraw the MPC's screen with the OS's own routines (v15), the
  LOAD page's USB mode without pulling the cable (v16 / v17), and fast reads (v18: packed reads + a hash, so the app
  loads a sequence it has seen before in a moment; older versions still work, just slower). See
  [Building MIDI Screen](#building-midi-screen) below.
- A MIDI interface connected both ways (MPC MIDI OUT → PC, PC → MPC MIDI IN). I use a CME U2MIDI Pro.
- A computer with Python 3 (I use Windows; the app is plain Qt, so other systems should work but
  are untested).

## Getting started

```
git clone https://github.com/Rufus7787/duncehat_os.git
cd duncehat_os/duncehat/app
pip install PySide6 mido python-rtmidi
python duncehat.py --demo     # try it first with the virtual MPC, no hardware needed
python duncehat.py            # the real MPC
```

On the MPC: load `HUB.WAV` and the duncehatOS `MIDISCR.WAV` (how to load add-ons: see Open500's README). In the app, pick your MIDI ports in the
MIDI menu (top right). The status bar shows `link up · MIDI Screen v13` when everything is connected.

Only one program can use the MIDI port at a time: close Open500's `screen.html` or other MIDI tools first.

| Option | What it does |
|---|---|
| `--demo` | virtual MPC, no hardware |
| `--live-writes` | start with LIVE EDIT switched on |
| `--seq-debug` | print what the live sequence watch sees |
| `--led-debug` | print which MPC LEDs are lit |
| `--daw` | also show the parked DAW mode (see below) |

Keys: `Ctrl+1` MPC MODE, `Ctrl+2` SEQ + TRACK, `F11` full screen.

### Building MIDI Screen

`duncehat/build/` is not in git, so build the card file yourself from the source in `sdk/addons/`:

```
cd duncehat_os
python sdk/addons/wav_midiscreen.py
```

This writes `sdk/MIDISCR.WAV` first. After that the script runs its emulator tests, which need a patched
`mpc500_loader.bin` from the Open500 installer in `sdk/`. If you only want the WAV, you can ignore what happens
after it's written. Copy `MIDISCR.WAV` to the MPC's card and load it like any other Open500 add-on.

## Tests (no hardware needed)

```
cd duncehat/app
python test_live_edit.py
```

This runs the SEQ + TRACK page offscreen against the virtual MPC and checks the virtual memory byte for byte
after every edit.

## Folder layout

| Path | What |
|---|---|
| `duncehat/app/` | the desktop app (see `app/README.md` for how it talks to the MPC) |
| `duncehat/tools/` | read-only probe scripts used to find things in the MPC's memory (see `tools/README.md`) |
| `duncehat/notes/` | test results and findings |
| `sdk/addons/wav_midiscreen.py` | MIDI Screen, extended for duncehatOS (v12 crackle fix, v13 notes, v14 sequences, v15 mute / solo / redraw) |
| `firmware/` | local copies of the MPC500 OS: **never committed** (`*.bin` is in `.gitignore`) |

Main app files: `seqtrack.py` (SEQ + TRACK page and live editing), `seqread.py` (memory layout of a
sequence), `seqlist.py` (sequences list), `progedit.py` (PADS panel), `link.py` (MIDI link),
`protocol.py` (Open500 messages), `virtual_mpc.py` (the pretend MPC for `--demo` and the tests).

## Known limits / coming next

- Switching sequences from the app (click a row in the list) is the next step. For now, pick a sequence on the
  MPC and the app follows.
- No undo for live edits yet.
- If you press REC on the MPC while the app is busy, its SysEx messages can end up in the recording.
- The MPC screen draws pad and track numbers 10, 11 and 12 with special characters that the app doesn't show
  right yet.
- **DAW mode** (`--daw`) is parked: app-only patterns, MIDI import/export and project files. It comes back later
  as a separate mode for building things in the app and sending them to the MPC.

## Credits

- **JJ and JJOS**, the king. His alternative OS for the MPC1000 and MPC2500 (grid editor and all) showed
  what an MPC can become, and is the big inspiration for this project.
- [Open500](https://github.com/M45K/open500) by M45K: the loader, the SDK, the emulator and MIDI Screen. None
  of this would exist without it.
- LA-2500's [Open500-LA](https://github.com/LA-2500/Open500-LA) and [MPC Maid](https://github.com/cyriux/mpcmaid)
  helped confirm memory addresses and program/pad offsets.
- Built together with Claude (Anthropic); commits made together carry a `Co-Authored-By` line.

## For me: remotes and upstream

- `origin` = this fork on GitHub; `upstream` = M45K/open500.
- Pull Open500 updates into `main` with `git fetch upstream` + `git merge upstream/main`, then merge `main` into
  `duncehat-app` (the default branch, where duncehatOS lives).
- Sending a fix upstream: branch from `upstream/main` (not from my branches), commit only the fix, push it and
  open a pull request.

## License

GPL v3, like Open500 (see `LICENSE`). This repository contains no Akai code: you need your own copy of the
official MPC500 OS.
