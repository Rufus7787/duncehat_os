# duncehat MCP: let Claude test the app

`duncehat_mcp.py` is an MCP server. The Claude desktop app starts it, and Claude can then start the duncehat
app, take screenshots, click and type in it, read its state and log, and run the `test_*.py` files.
It talks to `app/debugserver.py`, which only runs when the app is started with `--debug-port`.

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
| `widgets(filter)` | visible widgets with ids `w0…`, class, text, rect |
| `click`, `drag`, `key`, `type_text` | mouse and keyboard (x/y inside a widget for the painted grid/pads) |
| `set_mode(i)` | 0 MPC MODE · 1 SEQ + TRACK · 2 SYNTH · 3 HISTORY |
| `state()` | mode, status, LCD, transport, MPC seq/track, sequence summary, open popups/dialogs |
| `log(since, kinds)` | sent actions, status, LCD changes, Python errors + console output |
| `history()` | the app's HISTORY list |
| `eval_in_app(code)` | Python inside the app: **demo only** |
| `run_tests(names)` | runs `app/test_*.py` offscreen, pass/fail + output tail |

## Safety

- Demo (virtual MPC) is the default. The real MPC only when `DUNCEHAT_ALLOW_REAL_MPC` is `"1"`.
- Live writes to the real MPC need `DUNCEHAT_ALLOW_LIVE_WRITES` = `"1"` as well.
- `eval_in_app` is refused by the app itself unless it runs with `--demo`.
- The debug server only listens on 127.0.0.1, and only with `--debug-port`.
- Nothing here can write the MPC's flash.

Other settings: `DUNCEHAT_DEBUG_PORT` (default 8765), `DUNCEHAT_PYTHON` (Python for the app/tests, default: the one running this server).
