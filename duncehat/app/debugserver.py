"""
debugserver.py - a tiny remote control for the app, so a test tool (duncehat_mcp.py, i.e. Claude) can drive it.

    python duncehat.py --demo --debug-port 8765

OFF unless --debug-port is given. It only listens on 127.0.0.1 (this PC), never on the network.

Protocol: one JSON object per line, both ways (like a chat over a socket).
    -> {"id": 1, "cmd": "click", "target": "w12"}
    <- {"id": 1, "ok": true, "result": {...}}       or   {"id": 1, "ok": false, "error": "..."}

Commands (see the `cmd_*` methods below):
    ping, screenshot, widgets, click, drag, key, text, mode, state, log, history, dialog, quit, eval (demo only)

Widget ids: `widgets` walks the window and gives every visible widget an id ("w0", "w1", ...).
The ids are rebuilt on every `widgets` call, so call it again after the UI changed.
A target can be an id ("w12"), an objectName ("#remote") or a button text ("=PLAY").

How it works, in short:
    QTcpServer accepts a connection -> every line that arrives is parsed as JSON -> the matching cmd_* method runs
    ON THE QT THREAD (sockets in Qt call us back from the event loop) -> the answer is written back as one line.
    Because we run on the Qt thread, it is safe to touch widgets directly, no locks needed.
"""
import base64
import collections
import json
import re
import sys
import time
import traceback

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QPoint, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtNetwork import QHostAddress, QTcpServer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QLineEdit, QWidget, QComboBox, QSpinBox


def debug_port_from_argv(argv):
    """`--debug-port 8765` or `--debug-port=8765` -> 8765, else None (= no debug server)."""
    for i, a in enumerate(argv):
        if a == "--debug-port" and i + 1 < len(argv):
            return int(argv[i + 1])
        if a.startswith("--debug-port="):
            return int(a.split("=", 1)[1])
    return None


class DebugServer(QObject):
    def __init__(self, win, port):
        super().__init__(win)
        self.win = win
        self.ids = {}                                       # "w12" -> QWidget, from the last `widgets` call
        self.log = collections.deque(maxlen=2000)           # (time, kind, text): everything worth seeing
        self.t0 = time.time()
        self._hook_signals()
        self._hook_exceptions()
        self.server = QTcpServer(self)
        if not self.server.listen(QHostAddress.LocalHost, port):
            raise RuntimeError(f"debug server: can't listen on 127.0.0.1:{port}: {self.server.errorString()}")
        self.server.newConnection.connect(self._new_connection)
        self._add("info", f"debug server on 127.0.0.1:{port}")

    # ---------------------------------------------------------------- the log: what happened, in order
    def _add(self, kind, text):
        self.log.append((round(time.time() - self.t0, 3), kind, str(text)))

    def _hook_signals(self):
        """Listen to the Link's signals: what the app sent, status changes, LCD changes."""
        link = self.win.link
        link.sent.connect(lambda s: self._add("sent", s))
        link.status.connect(lambda text, state: self._add("status", f"{state}: {text}"))
        link.display.connect(self._on_lcd)
        link.lcd_unknown.connect(lambda c: self._add("lcd?", f"unknown LCD code 0x{c:02X}"))
        self._lcd = None

    def _on_lcd(self, codes, cursor):
        text = self.win.mirror.state.text() if hasattr(self.win, "mirror") else ""
        if text != self._lcd:                               # only log real changes, the LCD is sent often
            self._lcd = text
            self._add("lcd", f"{text[:16]!r} {text[16:]!r}")

    def _hook_exceptions(self):
        """Python errors inside Qt slots normally just print to the console. Keep them in our log too."""
        old = sys.excepthook

        def hook(kind, value, tb):
            self._add("error", "".join(traceback.format_exception(kind, value, tb)))
            old(kind, value, tb)
        sys.excepthook = hook

    # ---------------------------------------------------------------- the socket
    def _new_connection(self):
        sock = self.server.nextPendingConnection()
        sock.setProperty("buf", b"")
        sock.readyRead.connect(lambda s=sock: self._read(s))
        sock.disconnected.connect(sock.deleteLater)

    def _read(self, sock):
        buf = sock.property("buf") + bytes(sock.readAll())
        while b"\n" in buf:                                 # one JSON message per line
            line, buf = buf.split(b"\n", 1)
            if line.strip():
                sock.write(self._handle(line) + b"\n")
        sock.setProperty("buf", buf)

    def _handle(self, line):
        req = {}
        try:
            req = json.loads(line)
            fn = getattr(self, "cmd_" + req.get("cmd", ""), None)
            if fn is None:
                raise ValueError(f"unknown command {req.get('cmd')!r}")
            args = {k: v for k, v in req.items() if k not in ("id", "cmd")}
            res = {"id": req.get("id"), "ok": True, "result": fn(**args)}
        except Exception as e:                              # never let a bad request crash the app
            res = {"id": req.get("id"), "ok": False, "error": f"{type(e).__name__}: {e}"}
        return json.dumps(res, default=str).encode()

    # ---------------------------------------------------------------- helpers
    def _target(self, target):
        """Find a widget from an id, #objectName or =text."""
        if target is None:
            return self.win
        if target in self.ids:
            w = self.ids[target]
            if not _alive(w):
                raise ValueError(f"{target} is gone, call widgets again")
            return w
        if target.startswith("#"):
            w = self.win.findChild(QWidget, target[1:])
            if w is None:
                raise ValueError(f"no widget named {target}")
            return w
        if target.startswith("="):
            for w in self.win.findChildren(QAbstractButton):
                if w.isVisible() and w.text().replace("&", "") == target[1:]:
                    return w
            raise ValueError(f"no visible button with text {target[1:]!r}")
        raise ValueError(f"unknown target {target!r} (use w12, #name or =text)")

    @staticmethod
    def _png(widget, region=None):
        pix = widget.grab() if region is None else widget.grab(region)
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.WriteOnly)
        pix.save(buf, "PNG")
        return base64.b64encode(bytes(ba)).decode()

    @staticmethod
    def _later(fn):
        """Run an input action from the event loop, not inside this request: a click that opens a modal dialog
        (QMessageBox.exec, QMenu.exec) would otherwise block our answer until someone closes it."""
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, fn)

    @staticmethod
    def _popups():
        """Is a dialog or menu open now? (They are separate windows: not in a window screenshot.)"""
        out = {}
        m = QApplication.activeModalWidget()
        if m:
            out["dialog"] = m.windowTitle() or type(m).__name__
        p = QApplication.activePopupWidget()
        if p:
            out["popup"] = type(p).__name__
        return out

    def cmd_dialog(self, press=None):
        """The open dialog / menu: its text and buttons (or menu items). press = text of a button / item to click,
        or 'close'. Screenshot of it included."""
        from PySide6.QtWidgets import QMenu, QMessageBox
        w = QApplication.activeModalWidget() or QApplication.activePopupWidget()
        if w is None:
            return {"open": False}
        if isinstance(w, QMenu):
            items = [a.text() for a in w.actions() if not a.isSeparator()]
            if press == "close":
                self._later(w.close)
            elif press:
                act = next((a for a in w.actions() if a.text().replace("&", "") == press), None)
                if act is None:
                    raise ValueError(f"no menu item {press!r}: {items}")
                self._later(lambda: _alive(act) and act.trigger())
                self._later(lambda: _alive(w) and w.close())
            return {"open": True, "kind": "menu", "items": items, "png": self._png(w)}
        text = w.text() if isinstance(w, QMessageBox) else ""
        buttons = [b.text().replace("&", "") for b in w.findChildren(QAbstractButton) if b.isVisible()]
        if press == "close":
            self._later(w.close)
        elif press:
            b = next((b for b in w.findChildren(QAbstractButton) if b.isVisible() and b.text().replace("&", "") == press), None)
            if b is None:
                raise ValueError(f"no button {press!r}: {buttons}")
            self._later(lambda: _alive(b) and b.click())    # the dialog may be gone by then
        return {"open": True, "kind": "dialog", "title": w.windowTitle(), "text": text[:3000], "buttons": buttons,
                "png": self._png(w)}

    def _settle(self, ms=150):
        """Let Qt repaint / run timers for a moment, so the next screenshot shows the result."""
        end = time.time() + ms / 1000
        while time.time() < end:
            QApplication.processEvents()
            time.sleep(0.005)

    # ---------------------------------------------------------------- commands
    def cmd_ping(self):
        return {"pong": True, "demo": self.win.link.demo, "live_writes": self.win.link.allow_writes}

    def cmd_screenshot(self, target=None):
        w = self._target(target)
        return {"png": self._png(w), "w": w.width(), "h": w.height()}

    def cmd_widgets(self, filter=None, all=False):
        """Every visible widget: id, class, objectName, text, tooltip, position in the window."""
        self.ids = {}
        out = []
        for w in [self.win] + self.win.findChildren(QWidget):
            if not all and not w.isVisible():
                continue
            wid = f"w{len(self.ids)}"
            self.ids[wid] = w
            top_left = w.mapTo(self.win, QPoint(0, 0)) if w is not self.win else QPoint(0, 0)
            item = {"id": wid, "class": type(w).__name__, "name": w.objectName(),
                    "text": _text_of(w), "tip": w.toolTip()[:80],
                    "rect": [top_left.x(), top_left.y(), w.width(), w.height()],
                    "enabled": w.isEnabled()}
            if filter and filter.lower() not in json.dumps(item).lower():
                continue
            out.append({k: v for k, v in item.items() if v not in ("", None)})
        return out

    def cmd_click(self, target=None, x=None, y=None, button="left", double=False, modifiers=""):
        """Click a widget (in its middle, or at x, y inside it). modifiers: 'shift', 'ctrl', 'shift+ctrl'."""
        w = self._target(target)
        pos = QPoint(int(x), int(y)) if x is not None else w.rect().center()
        btn = {"left": Qt.LeftButton, "right": Qt.RightButton, "middle": Qt.MiddleButton}[button]
        mods = _mods(modifiers)
        if double:
            self._later(lambda: QTest.mouseDClick(w, btn, mods, pos))
        else:
            self._later(lambda: QTest.mouseClick(w, btn, mods, pos))
        if button == "right":                               # a real right-click also sends a context-menu event
            from PySide6.QtGui import QContextMenuEvent     # (QTest doesn't): that's what opens right-click menus
            self._later(lambda: _alive(w) and QApplication.sendEvent(
                w, QContextMenuEvent(QContextMenuEvent.Mouse, pos, w.mapToGlobal(pos), mods)))
        self._settle()
        return {"clicked": type(w).__name__, "at": [pos.x(), pos.y()], **self._popups()}

    def cmd_drag(self, target, x1, y1, x2, y2, button="left", modifiers=""):
        """Press at x1,y1, move in steps to x2,y2, release (inside one widget). For note drags in the grid."""
        w = self._target(target)
        btn = {"left": Qt.LeftButton, "right": Qt.RightButton}[button]
        mods = _mods(modifiers)
        QTest.mousePress(w, btn, mods, QPoint(x1, y1))
        for i in range(1, 11):
            QTest.mouseMove(w, QPoint(x1 + (x2 - x1) * i // 10, y1 + (y2 - y1) * i // 10), 10)
        QTest.mouseRelease(w, btn, mods, QPoint(x2, y2))
        self._settle()
        return {"dragged": [x1, y1, x2, y2]}

    def cmd_key(self, keys, target=None):
        """Key presses like 'Ctrl+2', 'Tab', 'Esc', 'Space'. Several: 'Ctrl+A, Del'."""
        w = self._target(target) if target else (QApplication.focusWidget() or self.win)
        for part in keys.split(","):
            seq = QKeySequence(part.strip())
            if seq.isEmpty():
                raise ValueError(f"can't read key {part!r}")
            combo = seq[0]
            self._later(lambda c=combo: QTest.keyClick(QApplication.activeModalWidget() or QApplication.activePopupWidget()
                                                       or w, c.key(), c.keyboardModifiers()))
        self._settle()
        return {"keys": keys, "to": type(w).__name__, **self._popups()}

    def cmd_text(self, text, target=None):
        """Type text into a field (the focused one, or target)."""
        w = self._target(target) if target else (QApplication.focusWidget() or self.win)
        QTest.keyClicks(w, text)
        self._settle()
        return {"typed": len(text)}

    def cmd_mode(self, i):
        """0 MPC MODE, 1 SEQ + TRACK, 2 SYNTH, 3 HISTORY (4 DAW with --daw)."""
        self.win.set_mode(int(i))
        self._settle()
        return {"mode": self.win.stack.currentIndex()}

    def cmd_state(self):
        """What the app knows right now, in one go."""
        win, link = self.win, self.win.link
        st = {
            "title": win.windowTitle(), "mode": win.stack.currentIndex(), "status": win.status.text(),
            "demo": link.demo, "connected": link.connected, "live_writes": link.allow_writes,
            "lcd": win.mirror.state.text() if hasattr(win, "mirror") else None,
            "playing": link.playing, "rec": link.rec, "overdub": link.overdub,
            "mpc_seq": link.mpc_seq, "mpc_track": link.mpc_track, "bank": link.bank,
            "program": link.program, "version": link.version,
            "focus": type(QApplication.focusWidget()).__name__ if QApplication.focusWidget() else None,
            "popup": type(QApplication.activePopupWidget()).__name__ if QApplication.activePopupWidget() else None,
            "modal": QApplication.activeModalWidget().windowTitle() if QApplication.activeModalWidget() else None,
        }
        live = getattr(win.seqpage, "live", None)
        seq = getattr(live, "seq", None)                   # the last full read of the MPC's sequence (LiveSeq)
        if isinstance(seq, dict):
            st["sequence"] = {"name": seq.get("name"), "bars": seq.get("bars"), "tempo": seq.get("tempo"),
                              "addr": hex(seq["addr"]) if seq.get("addr") else None,
                              "notes": len(seq.get("notes") or []), "tracks": len(seq.get("tracks") or []),
                              "skipped": seq.get("skipped")}
        return st

    def cmd_log(self, since=0.0, kinds=None, limit=200):
        """Recent log lines (time in s since start). kinds: e.g. ['error', 'sent']."""
        rows = [r for r in self.log if r[0] > since and (not kinds or r[1] in kinds)]
        return rows[-limit:]

    def cmd_history(self, limit=50):
        """The app's own HISTORY list (MPC actions and edits)."""
        es = self.win.project.history.entries[-limit:]
        return [{"label": e.label, "kind": e.kind, "applied": e.applied, "who": e.who,
                 "t": time.strftime("%H:%M:%S", time.localtime(e.time))} for e in es]

    def cmd_quit(self):
        """Close the window the normal way (closeEvent: notes off, piano roll restore, link stop), then exit."""
        from PySide6.QtCore import QTimer
        QTimer.singleShot(50, self.win.close)
        return {"closing": True}

    def cmd_eval(self, code):
        """Run Python inside the app (sees `win`, `link`, `app`). DEMO ONLY: never on the real MPC.
        One exception, read-only: "peek <addr> <n>" (n <= 256) reads the real MPC's RAM with PEEK and gives back
        the bytes as hex. Nothing else runs on the real MPC."""
        m = re.fullmatch(r"\s*peek\s+(0x[0-9a-fA-F]+|\d+)\s+(\d+)\s*", code)
        if m:
            return self._peek(int(m.group(1), 0), int(m.group(2)))
        if not self.win.link.demo:
            raise PermissionError("eval only works with --demo (the virtual MPC); on the real MPC only 'peek <addr> <n>'")
        env = {"win": self.win, "link": self.win.link, "app": QApplication.instance()}
        try:
            try:
                return repr(eval(code, env))                # an expression: give back its value
            except SyntaxError:
                exec(code, env)                             # statements: run them, `result = ...` is the answer
                return repr(env.get("result"))
        except Exception:                                   # the error as text, so the caller can read it
            return "ERROR:\n" + traceback.format_exc(limit=6)


    def _peek(self, addr, n):
        """Read-only PEEK through the app's own link, 32 bytes per request, waits up to 2 s for each part."""
        if not 0 < n <= 256:
            raise ValueError("peek: 1..256 bytes")
        link, out = self.win.link, b""
        got = {}
        def on(tag, d):
            if tag == "dbg:peek":
                got["d"] = d
        link.dbg_reply.connect(on)
        try:
            while len(out) < n:
                k = min(32, n - len(out))
                got.clear()
                link.peek(addr + len(out), k, "dbg:peek")
                end = time.time() + 2.0
                while "d" not in got and time.time() < end:
                    QApplication.processEvents()
                    time.sleep(0.002)
                d = got.get("d")
                if not d or d.get("timeout") or not d.get("bytes"):
                    raise TimeoutError("peek 0x%08X: no reply" % (addr + len(out)))
                out += bytes(d["bytes"][:k])
        finally:
            link.dbg_reply.disconnect(on)
        return out.hex()


# ---------------------------------------------------------------- small helpers
def _alive(w):
    try:
        w.objectName()
        return True
    except RuntimeError:                                    # the C++ widget was deleted
        return False


def _text_of(w):
    if isinstance(w, (QAbstractButton, QLabel, QLineEdit)):
        return w.text()[:80]
    if isinstance(w, QComboBox):
        return w.currentText()[:80]
    if isinstance(w, QSpinBox):
        return str(w.value())
    return ""


def _mods(s):
    m = Qt.NoModifier
    for part in (s or "").lower().replace(" ", "").split("+"):
        m |= {"shift": Qt.ShiftModifier, "ctrl": Qt.ControlModifier, "alt": Qt.AltModifier, "": Qt.NoModifier}[part]
    return m
