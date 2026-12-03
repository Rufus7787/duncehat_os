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
