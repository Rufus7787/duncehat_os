# duncehat MCP: let Claude test the app

`duncehat_mcp.py` is an MCP server. The Claude desktop app starts it, and Claude can then start the duncehat
app, take screenshots, click and type in it, read its state and log, and run the `test_*.py` files.
It talks to `app/debugserver.py`, which only runs when the app is started with `--debug-port`.
The socket part (one JSON line per request, with request ids) is in `debugclient.py`, which needs no `mcp` package.

## Setup (once)

1. `pip install mcp` (in the same Python that runs the app: PySide6, mido, python-rtmidi).
2. Open `%APPDATA%\Claude\claude_desktop_config.json` (Claude desktop app: Settings → Developer → Edit Config) and add:

```json
{
  "mcpServers": {
    "duncehat": {
      "command": "python",
      "args": ["C:\\git\\duncehat_os\\duncehat\\mcp\\duncehat_mcp.py"],
      "env": {
        "DUNCEHAT_ALLOW_REAL_MPC": "0",
        "DUNCEHAT_ALLOW_LIVE_WRITES": "0"
      }
    }
  }
}
```

   If `python` isn't on PATH (or you use a venv), put the full path to `python.exe` in `command`.
3. Restart the Claude desktop app.

## Tools

| Tool | What it does |
|---|---|
| `start_app(demo=True, live_writes=False, hidden=False, extra_args=[])` | starts `duncehat.py --debug-port 8765` (+ `--demo`) |
| `stop_app()` | closes the window the normal way (closeEvent runs) |
| `screenshot(target)` | PNG of the window or one widget |
| `widgets(filter)` | visible widgets: id `w…`, class, objectName, text, tooltip, **path**, rect |
| `click`, `drag`, `key`, `type_text` | mouse and keyboard (x/y inside a widget for the painted grid/pads); the answer says if a dialog/menu opened, and has `t` (log clock) |
| `set_mode(i)` | 0 MPC MODE · 1 SEQ + TRACK · 2 SYNTH · 3 HISTORY |
| `state()` | mode, status, LCD, transport, MPC seq/track, sequence summary, open popups/dialogs, `busy` + `idle`, `t` |
| `dialog(press, value)` | the open QMessageBox / QInputDialog / QMenu: text, buttons or items; press a button or (sub)menu item, fill in a value |
| `wait_for(...)` | wait until status / LCD / log text, idle, a dialog, a mode or other state fields hold (instead of sleeps) |
| `log(since, kinds)` | sent actions, status, LCD changes, Python errors + console output |
| `history()` | the app's HISTORY list |
| `eval_in_app(code)` | Python inside the app: **demo only** |
| `run_tests(names)` | runs `app/test_*.py` offscreen, pass/fail + output tail |

## Targets (where a click, key or screenshot goes)

| Target | Means |
|---|---|
| `w12` | an id from `widgets`. It stays with its widget; a widget that is rebuilt gets a NEW id and the old one answers "gone" (it never points at another widget) |
| `#remote` | objectName |
| `=PLAY` | a visible button with exactly this text |
| `~play` | the first visible widget whose text or tooltip contains this (any case); `~play@1` = the second |
| `class:QListWidget@1` | the second visible widget of that class (Python classes too: `class:LiveGrid`) |
| `/QWidget[0]/QStackedWidget[0]/SeqTrackPage[0]` | a `path` from `widgets`: objectName where it is set (and unique among its siblings), else class + index among the parent's children of that class. Survives rebuilds that make the same widgets in the same order: use this in scripts |
| `A > B` | B looked for inside A, e.g. `class:SeqTrackPage > class:QListWidget@0 > #qt_scrollarea_viewport` |

Dialogs and menus: `click` answers ~150 ms after the click even when it opened a modal dialog or a menu
(`"dialog": ...` / `"popup": "QMenu"` in the answer); everything else keeps answering while it is open. Then
`dialog()` shows it, `dialog(press="OK")`, `dialog(press="Pads send > ~event only")` (submenu, `~` = contains),
`dialog(press="OK", value="NEWNAME")` (QInputDialog).

`wait_for` examples: `wait_for(status="saved")`, `wait_for(lcd="Sequence02")`, `wait_for(idle=True)`,
`wait_for(fields={"sequence.name": "DemoSeq01"})`, `wait_for(log="PLAY", log_kinds=["sent"], since=<t from the click>)`.
All given conditions must hold; `met` says if they did before `timeout_s`. `idle=True` alone can already be true
before a job has started: wait for its result where you can.

## When a call times out

Every request has an id and the app echoes it. A call that times out (default 30 s) marks the connection dirty;
its answer, if it still comes, is thrown away, and the next call gets its own answer (before, all answers after a
timeout were one behind). `app/test_debugserver.py` tests this (and the dialogs, menus, targets and `wait_for`):
`QT_QPA_PLATFORM=offscreen python test_debugserver.py` in `duncehat/app`, or `run_tests(["test_debugserver"])`.

## Safety

- Demo (virtual MPC) is the default. The real MPC only when `DUNCEHAT_ALLOW_REAL_MPC` is `"1"`.
- Live writes to the real MPC need `DUNCEHAT_ALLOW_LIVE_WRITES` = `"1"` as well.
- `eval_in_app` is refused by the app itself unless it runs with `--demo`.
- The debug server only listens on 127.0.0.1, and only with `--debug-port`.
- Nothing here can write the MPC's flash.

Other settings: `DUNCEHAT_DEBUG_PORT` (default 8765), `DUNCEHAT_PYTHON` (Python for the app/tests, default: the one running this server).
