"""
duncehat_mcp.py - an MCP server so Claude can start, look at and click through the duncehat app, and run its tests.

The Claude desktop app starts this file (see duncehat/mcp/README.md for the config). It then:
    1. starts `duncehat.py --demo --debug-port <port>` as a child process (the window shows up as usual),
    2. talks to the app's debug server (debugserver.py) over a local socket,
    3. offers that as MCP tools: start_app, screenshot, widgets, click, key, state, log, run_tests, ...

SAFETY (Rufus' rules, built in):
    * The virtual MPC (--demo) is the default. The REAL MPC only when DUNCEHAT_ALLOW_REAL_MPC=1 in the config.
    * --live-writes (POKEs into the MPC's RAM) only when DUNCEHAT_ALLOW_LIVE_WRITES=1 as well, or in demo.
    * `eval` (Python inside the app) only works in demo; the app itself refuses it otherwise.
    * Nothing here can write the MPC's flash: the app has no command for that, and neither does this file.

    pip install mcp PySide6 mido python-rtmidi
"""
import base64
import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

try:                                                # mcp 2.x renamed FastMCP to MCPServer
    from mcp.server.mcpserver import MCPServer as FastMCP, Image
except ImportError:                                 # mcp 1.x
    from mcp.server.fastmcp import FastMCP, Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from debugclient import DebugClient, wait_for as _wait_for      # the socket protocol (request ids), no MCP code

APP_DIR = HERE.parent / "app"                       # duncehat/app
PORT = int(os.environ.get("DUNCEHAT_DEBUG_PORT", "8765"))
ALLOW_REAL = os.environ.get("DUNCEHAT_ALLOW_REAL_MPC") == "1"
ALLOW_WRITES = os.environ.get("DUNCEHAT_ALLOW_LIVE_WRITES") == "1"
PYTHON = os.environ.get("DUNCEHAT_PYTHON", sys.executable)

mcp = FastMCP("duncehat")

import functools
import inspect
import traceback

_tool = mcp.tool


def _readable(fn):
    """The Claude app shows a failing tool only as "Error executing tool": give the reason back as data."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}", "where": traceback.format_exc(limit=3)[-600:],
                    "console_tail": list(app.out)[-15:] if "app" in globals() else []}
    wrapper.__signature__ = inspect.signature(fn)
    wrapper.__annotations__ = {k: v for k, v in fn.__annotations__.items() if k != "return"}
    return wrapper


def tool(name=None):
    return lambda fn: _tool(name=name)(_readable(fn))


mcp.tool = tool


class App:
    """The running app (child process) + a socket to its debug server (debugclient.DebugClient)."""

    def __init__(self):
        self.proc = None
        self.conn = DebugClient(PORT, timeout=30)
        self.out = deque(maxlen=400)                # the app's console output (prints, tracebacks)
        self.lock = threading.Lock()

    def running(self):
        if self.proc is None:
            return self.conn.connected              # adopted: an app this server didn't start itself
        return self.proc.poll() is None

    def _try_adopt(self):
        """An app from an earlier MCP session still holds the port (Claude restarted, the window stayed open):
        talk to that one instead of failing to start a second. Returns its ping, or None."""
        try:
            self.conn.connect(timeout=1)
        except OSError:
            self.conn.close()
            return None
        self.proc = None
        try:
            r = self.call("ping", _timeout=5)
        except Exception:
            self.conn.close()
            return None
        self.out.append(f"(took over the app that was already running on port {PORT})")
        return dict(r, adopted=True)

    def start(self, demo=True, live_writes=False, extra=(), hidden=False, chaos=""):
        if self.running():
            raise RuntimeError("the app is already running (stop_app first)")
        old = self._try_adopt()
        if old:
            if old.get("demo") != demo or (live_writes and not old.get("live_writes")):
                self.stop()                         # wrong mode: close it, then start the right one below
                time.sleep(1.0)
            else:
                return old
        cmd = [PYTHON, "-u", str(APP_DIR / "duncehat.py"), "--debug-port", str(PORT)]
        if demo:
            cmd.append("--demo")
        if live_writes:
            cmd.append("--live-writes")
        cmd += list(extra)
        env = dict(os.environ, PYTHONIOENCODING="utf-8")    # piped output: no cp1252 crash on → − ▸
        if hidden:
            env["QT_QPA_PLATFORM"] = "offscreen"    # no window on screen, screenshots still work
        env["DUNCEHAT_CHAOS"] = chaos if demo else ""   # chaos.py: only ever for the virtual MPC
        self.out.clear()
        self.proc = subprocess.Popen(cmd, cwd=APP_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding="utf-8", errors="replace",
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        threading.Thread(target=self._pump, daemon=True).start()
        end = time.time() + 20                      # wait for the debug server to come up
        while time.time() < end:
            if not self.running():
                raise RuntimeError("the app stopped while starting:\n" + "\n".join(self.out))
            try:
                self.conn.connect(timeout=1)
                return self.call("ping")
            except OSError:
                time.sleep(0.3)
        self.stop()
        raise RuntimeError("no answer from the app's debug server:\n" + "\n".join(self.out))

    def _pump(self):
        for line in self.proc.stdout:               # runs in a background thread until the app exits
            if "propagateSizeHints" not in line:    # Qt offscreen noise
                self.out.append(line.rstrip())

    def stop(self):
        if self.running() and self.conn.connected:
            try:
                self.call("quit")                   # close the window the normal way: closeEvent runs
                if self.proc:                       # (all notes off, piano roll pad put back, link stop)
                    self.proc.wait(10)
                else:
                    time.sleep(1.5)                 # adopted app: no handle to wait on
            except Exception:
                pass
        self.conn.close()
        if self.running():
            self.proc.kill()                        # last resort: it didn't close by itself
        code = self.proc.returncode if self.proc else None
        self.proc = None
        return code

    def _wait_closed(self):
        pass

    def call(self, cmd, _timeout=None, **args):
        """Send one command, wait for ITS answer (request ids: a late answer to an earlier call is thrown away)."""
        if not self.running() or not self.conn.connected:
            raise RuntimeError("the app isn't running: call start_app first")
        with self.lock:
            try:
                return self.conn.call(cmd, _timeout=_timeout, **args)
            except TimeoutError as e:               # the connection is marked dirty: the next call starts clean
                raise TimeoutError(f"{e}. A late answer to it will be thrown away.") from None
            except (ConnectionError, OSError) as e:
                self.conn.close()
                raise RuntimeError(f"lost the connection to the app ({e}):\n" + "\n".join(list(self.out)[-30:]))


app = App()


# ---------------------------------------------------------------- tools
TARGETS = """Targets: 'w12' (id from `widgets`; an id stays with its widget and is never given to another one, a rebuilt
    widget gets a new id), '#objectName', '=exact button text', '~part of a text or tooltip' (any case, '~play@1' =
    the 2nd match), 'class:QListWidget@1' (2nd visible one of that class, Python classes too), a path from
    `widgets` like '/QStackedWidget[0]/SeqTrackPage[0]/#seqs' (stable across rebuilds), and 'A > B' = B inside A."""


def _targets(fn):
    fn.__doc__ = inspect.cleandoc(fn.__doc__) + "\n" + inspect.cleandoc(TARGETS)
    return fn


@mcp.tool()
def start_app(demo: bool = True, live_writes: bool = False, hidden: bool = False, extra_args: list[str] = [],
              chaos: str = "") -> dict:
    """Start the duncehat app. demo=True = virtual MPC (default, always safe). demo=False = the real MPC over the
    U2MIDI cable, only if Rufus allowed it in the config. live_writes = app may POKE into the MPC's RAM.
    hidden = no window on screen (offscreen). extra_args e.g. ["--seq-debug"].
    chaos (demo only) = a badly behaved virtual MPC, see app/chaos.py: "1" = defaults, or e.g.
    "lat=10-120,drop=0.03,dup=0.01,baud=1,move=0.05,mpcnote=0.05,seed=7". "[chaos]" lines land in the console log."""
    if not demo and not ALLOW_REAL:
        raise PermissionError("real MPC not allowed: Rufus must set DUNCEHAT_ALLOW_REAL_MPC=1 in the MCP config")
    if live_writes and not demo and not ALLOW_WRITES:
        raise PermissionError("live writes to the real MPC not allowed: needs DUNCEHAT_ALLOW_LIVE_WRITES=1")
    bad = [a for a in extra_args if a in ("--debug-port", "--demo", "--live-writes")]
    if bad:
        raise ValueError(f"use the parameters instead of {bad}")
    return app.start(demo=demo, live_writes=live_writes, extra=extra_args, hidden=hidden, chaos=chaos)


@mcp.tool()
def stop_app() -> dict:
    """Close the app (like closing its window). Returns the exit code and the last console lines."""
    code = app.stop()
    return {"exit_code": code, "console_tail": list(app.out)[-40:]}


@mcp.tool()
@_targets
def screenshot(target: str | None = None) -> Image:
    """Picture of the whole window, or of one widget (target)."""
    r = app.call("screenshot", target=target)
    return Image(data=base64.b64decode(r["png"]), format="png")


@mcp.tool()
@_targets
def widgets(filter: str | None = None) -> list:
    """List visible widgets: id, class, name (objectName), text, tip, path and rect [x, y, w, h] in the window.
    filter = only rows containing this text. For scripts aim with the path or a text / class selector, not with
    an id you got before a rebuild (that one then says "gone")."""
    return app.call("widgets", filter=filter)


@mcp.tool()
@_targets
def click(target: str | None = None, x: int | None = None, y: int | None = None, button: str = "left",
          double: bool = False, modifiers: str = "") -> dict:
    """Click a widget (its middle, or x/y inside it, for painted things like the grid and pads).
    button left/right/middle, modifiers 'shift', 'ctrl', 'ctrl+shift'. The answer says if a dialog / menu opened
    (then use `dialog`), and has `t` (log clock) for wait_for(since=...)."""
    return app.call("click", target=target, x=x, y=y, button=button, double=double, modifiers=modifiers)


@mcp.tool()
@_targets
def drag(target: str, x1: int, y1: int, x2: int, y2: int, button: str = "left", modifiers: str = "") -> dict:
    """Mouse drag inside one widget (e.g. move a note in the grid)."""
    return app.call("drag", target=target, x1=x1, y1=y1, x2=x2, y2=y2, button=button, modifiers=modifiers)


@mcp.tool()
@_targets
def key(keys: str, target: str | None = None) -> dict:
    """Press keys: 'Ctrl+2', 'Tab', 'Esc', 'Ctrl+A, Del'. Goes to an open menu / dialog first, else the focused
    widget unless target is given."""
    return app.call("key", keys=keys, target=target)


@mcp.tool()
@_targets
def type_text(text: str, target: str | None = None) -> dict:
    """Type text into the focused field (or target)."""
    return app.call("text", text=text, target=target)


@mcp.tool()
def set_mode(i: int) -> dict:
    """Switch tab: 0 MPC MODE, 1 SEQ + TRACK, 2 SYNTH, 3 HISTORY."""
    return app.call("mode", i=i)


@mcp.tool()
def state() -> dict:
    """The app's state: mode, status, LCD text, playing/rec, MPC sequence/track, sequence summary, open popups
    (popup, modal), busy (midi, read, writing, grid, seq_select, track_select) + idle, t (log clock now)."""
    return app.call("state")


@mcp.tool()
def log(since: float = 0.0, kinds: list[str] | None = None, limit: int = 200) -> dict:
    """App log (sent MPC actions, status, LCD changes, Python errors) + the console output.
    kinds: any of sent, status, lcd, lcd?, error, info. since = seconds since app start."""
    return {"log": app.call("log", since=since, kinds=kinds, limit=limit), "console_tail": list(app.out)[-60:]}


@mcp.tool()
def dialog(press: str | None = None, value: str | None = None) -> list:
    """The open dialog or menu (they are separate windows, not in `screenshot`): title, text, buttons or menu items
    (+ submenus, disabled), the input of a QInputDialog, and a picture. Works while the dialog / menu is open
    (QMessageBox, QInputDialog, QMenu from exec() or popup()).
    press = a button / item text to click ('~part' = contains, any case), or 'close'. Submenu item: 'Move 2 notes
    to track > ~A1 – A12 > ~A3'. value = put this in the input first (text, number or list item), e.g.
    dialog(press='OK', value='NEWNAME'). After a press the answer has `after` = what is open now."""
    r = app.call("dialog", press=press, value=value)
    if not r.get("open"):
        return [{"open": False}]
    png = r.pop("png")
    return [r, Image(data=base64.b64decode(png), format="png")]


@mcp.tool()
def wait_for(status: str | None = None, lcd: str | None = None, log: str | None = None,
             log_kinds: list[str] | None = None, since: float | None = None, idle: bool | None = None,
             dialog: bool | None = None, mode: int | None = None, fields: dict | None = None,
             timeout_s: float = 10.0) -> dict:
    """Wait (instead of sleeping) until ALL given conditions hold, or timeout_s (max 120) passes:
    status = text in the status bar, lcd = text on the LCD, log = text in a log line (log_kinds e.g. ['sent']) newer
    than `since` (the `t` from a click / key answer or from state(); default: from when wait_for starts),
    idle = True: no MIDI request, sequence read or write job busy, dialog = True/False: a dialog or menu is (not)
    open, mode = tab index, fields = other state() values by path, e.g. {"sequence.name": "DemoSeq01",
    "playing": True, "sequence": True} (True/False = there/not, text = contains, else equal).
    Texts: any case, part is enough, 're:...' = regular expression. idle=True alone can be true BEFORE a job
    started: wait for its result (fields / status / log) instead where you can.
    Returns met (True/False), after_s, the last state and the matching log line."""
    if all(v is None for v in (status, lcd, log, idle, dialog, mode)) and not fields:
        raise ValueError("give at least one condition: status, lcd, log, idle, dialog, mode or fields")
    return _wait_for(app.call, status=status, lcd=lcd, log=log, log_kinds=log_kinds, since=since, idle=idle,
                     dialog=dialog, mode=mode, fields=fields, timeout_s=max(0.0, min(float(timeout_s), 120.0)))


@mcp.tool()
def history(limit: int = 50) -> list:
    """The app's HISTORY list (MPC actions and edits)."""
    return app.call("history", limit=limit)


@mcp.tool()
def eval_in_app(code: str) -> str:
    """Run Python inside the app (sees win, link, app). Demo only. Expressions return their repr;
    for statements set `result = ...`. Use for reading internals, e.g. 'win.seqpage.grid.selected'."""
    return app.call("eval", code=code)


@mcp.tool()
def run_tests(names: list[str] | None = None, timeout_s: int = 300) -> dict:
    """Run the app's test files (test_*.py in duncehat/app, virtual MPC, no window). names = e.g.
    ['test_note_select']; empty = all. Returns pass/fail and the output tail per file."""
    files = sorted(APP_DIR.glob("test_*.py"))
    if names:
        files = [f for f in files if f.stem in names or f.name in names]
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    results = {}
    for f in files:
        try:
            p = subprocess.run([PYTHON, "-u", f.name], cwd=APP_DIR, env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout_s,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = [l for l in (p.stdout + p.stderr).strip().splitlines() if "propagateSizeHints" not in l]
            results[f.stem] = {"passed": p.returncode == 0, "all_ok_printed": "ALL OK" in p.stdout, "code": p.returncode,
                               "tail": out[-25:]}
        except subprocess.TimeoutExpired:
            results[f.stem] = {"passed": False, "code": None, "tail": [f"timed out after {timeout_s} s"]}
    return results


# ---------------------------------------------------------------- one tool for everything
# Every MCP tool needs its own "Always allow" in the Claude app. This one does what all the tools above do, so one
# approval covers a whole test session. Same safety rules: it just calls the functions above.
COMMANDS = {"start_app": start_app, "stop_app": stop_app, "screenshot": screenshot, "widgets": widgets,
            "click": click, "drag": drag, "key": key, "type_text": type_text, "set_mode": set_mode, "state": state,
            "log": log, "history": history, "dialog": dialog, "eval_in_app": eval_in_app, "run_tests": run_tests,
            "wait_for": wait_for}


@mcp.tool(name="app")
def app_command(command: str, args: dict = {}):     # NOT named `app`: that is the running App() above
    """Everything in one tool: command = start_app, stop_app, screenshot, widgets, click, drag, key, type_text,
    set_mode, state, log, history, dialog, wait_for, eval_in_app or run_tests; args = that tool's arguments, e.g.
    app("click", {"target": "=PLAY"}), app("set_mode", {"i": 1}), app("eval_in_app", {"code": "win.stack.count()"})."""
    fn = COMMANDS.get(command)
    if fn is None:
        raise ValueError(f"unknown command {command!r}: {', '.join(COMMANDS)}")
    return fn(**args)


if __name__ == "__main__":
    mcp.run()                                       # stdio: the Claude desktop app talks to us over stdin/stdout
