# duncehatOS

Rufus Frederiks' fork of [Open500](https://github.com/M45K/open500) (GPL v3) for the Akai MPC500.
Everything upstream stays where it is; my own work lives in this `duncehat/` folder.

## Layout
| Path | What |
|---|---|
| `duncehat/tools/` | my scripts: `midi_test.py` (MIDI/SysEx tests), `mpc500fw.py` (OS info/split/CRC fix) |
| `duncehat/notes/` | test results and findings |
| `firmware/` | local copies of `mpc500.bin` — **never committed** (`*.bin` is in `.gitignore`) |

## Remotes
- `origin` = my fork on GitHub
- `upstream` = M45K/open500 — pull their updates with `git fetch upstream` + `git merge upstream/main`

## Sending fixes upstream
Make a branch from `upstream/main` (not from my `main`, which contains my own stuff), commit only the fix, push it and open a PR.
