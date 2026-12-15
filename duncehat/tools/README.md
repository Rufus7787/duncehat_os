# Tools

Python scripts for duncehatOS. Install deps: `pip install mido python-rtmidi`

- `track_select_probe.py` (READ-ONLY): pick tracks on the MPC, type their numbers; lists the memory spots that follow
  the current track (u8 / u16 / u32, incl. pointers to the 0x30-byte track records). `--again` re-analyses the saved
  `track_select_log.json` (git-ignored), `--window ADDR:LEN` watches extra memory, `--demo` = pretend MPC.
