"""
debugserver.py - a tiny remote control for the app, so a test tool (duncehat_mcp.py, i.e. Claude) can drive it.

    python duncehat.py --demo --debug-port 8765

OFF unless --debug-port is given. It only listens on 127.0.0.1 (this PC), never on the network.

Protocol: one JSON object per line, both ways (like a chat over a socket).
    -> {"id": 1, "cmd": "click", "target": "w12"}
    <- {"id": 1, "ok": true, "result": {...}}       or   {"id": 1, "ok": false, "error": "..."}
The answer always carries the request's id: a client that gave up waiting (timeout) can tell a late answer from the
one it waits for now (mcp/debugclient.py throws late ones away).

Commands (see the `cmd_*` methods below):
    ping, screenshot, widgets, click, drag, key, text, mode, state, log, history, dialog, quit, eval (demo only)

Targets (where a click / key / screenshot goes):
    w12                 an id from `widgets`. An id stays with its widget: it never moves to another widget, and a
                        widget that was rebuilt gets a NEW id (the old one then says "gone")
    #remote             objectName
    =PLAY               a visible button with exactly this text
    ~play               the first visible widget whose text or tooltip contains this (any case); ~play@1 = the 2nd
    class:QListWidget@1 the 2nd visible widget of that class (Python class names too: class:LiveGrid)
    /QStackedWidget[0]/SeqTrackPage[0]/#seqs   a path from `widgets` ("path"): objectNames where they are set, else
                        class[index among the parent's children of that class]. Survives rebuilds that recreate the
                        same widgets in the same order.
    A > B               B searched only inside A, e.g. "class:SeqTrackPage > ~LIVE EDIT"

How it works, in short:
    QTcpServer accepts a connection -> the bytes are collected in readyRead, and every complete line is handled from
    a zero timer -> the matching cmd_* method runs ON THE QT THREAD -> the answer is written back as one line.
    Because we run on the Qt thread, it is safe to touch widgets directly, no locks needed.
    Modal dialogs and menus (QMessageBox / QInputDialog / QMenu .exec) run a NESTED event loop. Two things keep us
    answering while one is open:
      * input actions (click, key, ...) run from a timer AFTER the request was handled, and the answer comes from
        another timer ~150 ms later: timers also fire inside the nested loop, so the answer goes out with the dialog
        open (it was written only after the dialog closed before);
      * lines are handled from a timer, not inside readyRead: Qt never emits readyRead again while one of its
        readyRead slots is still running, so a dialog opened inside that slot froze the connection.
"""
import base64
import collections
import json
import re
import sys
import time
import traceback

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QKeySequence
from PySide6.QtNetwork import QHostAddress, QTcpServer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QAbstractButton, QApplication, QLabel, QLineEdit, QWidget, QComboBox, QSpinBox,
                               QDoubleSpinBox)


def debug_port_from_argv(argv):
    """`--debug-port 8765` or `--debug-port=8765` -> 8765, else None (= no debug server)."""
    for i, a in enumerate(argv):
        if a == "--debug-port" and i + 1 < len(argv):
            return int(argv[i + 1])
        if a.startswith("--debug-port="):
            return int(a.split("=", 1)[1])
    return None


class _Later:
    """A command's answer that is made `ms` milliseconds later, from a timer (see the top of this file). The input
    action runs first; if it opens a dialog or menu, the timer fires inside that dialog's loop and we still answer."""
    def __init__(self, ms, fn):
        self.ms, self.fn = ms, fn


class DebugServer(QObject):
    def __init__(self, win, port):
        super().__init__(win)
        self.win = win
        self.ids = {}                                       # "w12" -> QWidget: every id ever given out (live ones)
        self.next_wid = 0                                   # ids are never reused for another widget
        self._bufs = {}                                     # socket -> bytes received, not handled yet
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
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            self._bufs[sock] = b""
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(lambda s=sock: self._gone(s))

    def _gone(self, sock):
        self._bufs.pop(sock, None)                          # answers still coming for it are dropped (_send)
        sock.deleteLater()

    def _read(self, sock):
        """Only collect the bytes here; the lines are handled from a zero timer (see the top of this file: Qt doesn't
        emit readyRead again while we're inside it, so a dialog opened in here would freeze the connection)."""
        if sock not in self._bufs:
            return
        self._bufs[sock] += bytes(sock.readAll())
        QTimer.singleShot(0, lambda s=sock: self._process(s))

    def _process(self, sock):
        while b"\n" in self._bufs.get(sock, b""):         # one JSON message per line
            line, self._bufs[sock] = self._bufs[sock].split(b"\n", 1)    # take it out first: a command that
            if line.strip():                                # opens a nested loop may get us called again
                self._handle(sock, line)

    def _handle(self, sock, line):
        req = {}
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                req = {}
                raise ValueError("a request is one JSON object")
            fn = getattr(self, "cmd_" + str(req.get("cmd", "")), None)
            if fn is None:
                raise ValueError(f"unknown command {req.get('cmd')!r}")
            args = {k: v for k, v in req.items() if k not in ("id", "cmd")}
            result = fn(**args)
        except Exception as e:                              # never let a bad request crash the app
            self._send(sock, {"id": req.get("id"), "ok": False, "error": f"{type(e).__name__}: {e}"})
            return
        if isinstance(result, _Later):                      # the answer comes later, from a timer
            QTimer.singleShot(result.ms, lambda: self._finish(sock, req.get("id"), result.fn))
        else:
            self._send(sock, {"id": req.get("id"), "ok": True, "result": result})

    def _finish(self, sock, rid, fn):
        try:
            res = {"id": rid, "ok": True, "result": fn()}
        except Exception as e:
            res = {"id": rid, "ok": False, "error": f"{type(e).__name__}: {e}"}
        self._send(sock, res)

    def _send(self, sock, res):
        if sock not in self._bufs or not _alive(sock):
            return                                          # the client went away meanwhile
        sock.write(json.dumps(res, default=str).encode() + b"\n")

    # ---------------------------------------------------------------- helpers
    def _target(self, target):
        """Find a widget from a target (see the top of this file): w12, #name, =text, ~text, class:Name@n, a /path,
        or 'A > B' (B inside A)."""
        if target is None:
            return self.win
        scope = self.win
        for part in str(target).split(" > "):
            scope = self._find(part.strip(), scope)
        return scope

    def _find(self, target, scope):
        if target in self.ids:
            w = self.ids[target]
            if not _alive(w):
                raise ValueError(f"{target} is gone (that widget was closed or rebuilt), call widgets again")
            return w
        if re.fullmatch(r"w\d+", target):
            if int(target[1:]) < self.next_wid:            # given out before, its widget is deleted since
                raise ValueError(f"{target} is gone (that widget was closed or rebuilt), call widgets again")
            raise ValueError(f"no widget {target}: ids come from `widgets`")
        if target.startswith("/"):
            return self._from_path(target)
        if target.startswith("#"):
            w = scope.findChild(QWidget, target[1:])
            if w is None:
                raise ValueError(f"no widget named {target}")
            return w
        if target.startswith("="):
            for w in scope.findChildren(QAbstractButton):
                if w.isVisible() and w.text().replace("&", "") == target[1:]:
                    return w
            raise ValueError(f"no visible button with text {target[1:]!r}")
        if target.startswith("~") or target.startswith("class:"):
            what, n = target, 0
            m = re.fullmatch(r"(.*)@(\d+)", target)
            if m:
                what, n = m.group(1), int(m.group(2))
            if what.startswith("~"):
                needle = what[1:].lower()
                ok = lambda w: needle in _text_of(w).replace("&", "").lower() or needle in w.toolTip().lower()
            else:
                cls = what[len("class:"):]
                ok = lambda w: any(c.__name__ == cls for c in type(w).__mro__)
            hits = [w for w in scope.findChildren(QWidget) if w.isVisible() and ok(w)]
            if n >= len(hits):
                raise ValueError(f"no visible widget for {target!r} ({len(hits)} found)")
            return hits[n]
        raise ValueError(f"unknown target {target!r} (use w12, #name, =text, ~text, class:Name@n or a /path)")

    def _wid(self, w):
        """The widget's id: given once, kept as long as the widget lives (a property on the widget itself)."""
        wid = w.property("_dbg_id")
        if not wid or self.ids.get(wid) is not w:
            wid = f"w{self.next_wid}"
            self.next_wid += 1
            w.setProperty("_dbg_id", wid)
            self.ids[wid] = w
        return wid

    def _path(self, w):
        """A path like /QStackedWidget[0]/SeqTrackPage[0]/#seqs: from the window down, each step = the objectName
        (if its siblings don't share it) or class[index among the parent's child widgets of that class]."""
        steps = []
        while w is not None and w is not self.win:
            parent = w.parentWidget()
            if parent is None:                              # a separate window (no parent): can't be walked to
                return None
            sibs = [c for c in parent.children() if isinstance(c, QWidget)]
            name = w.objectName()
            if name and sum(1 for c in sibs if c.objectName() == name) == 1:
                steps.append("#" + name)
            else:
                cls = type(w).__name__
                same = [c for c in sibs if type(c).__name__ == cls]
                steps.append(f"{cls}[{same.index(w)}]")
            w = parent
        return "/" + "/".join(reversed(steps))

    def _from_path(self, path):
        w = self.win
        for step in [p for p in path.split("/") if p]:
            sibs = [c for c in w.children() if isinstance(c, QWidget)]
            m = re.fullmatch(r"(#?)([^\[\]]+)(?:\[(\d+)\])?", step)
            if not m:
                raise ValueError(f"bad path step {step!r} in {path}")
            named, key, i = m.group(1), m.group(2), int(m.group(3) or 0)
            same = [c for c in sibs if (c.objectName() if named else type(c).__name__) == key]
            if i >= len(same):
                raise ValueError(f"path {path}: no {step!r} under {type(w).__name__}")
            w = same[i]
        return w

    @staticmethod
    def _png(widget, region=None):
        pix = widget.grab() if region is None else widget.grab(region)
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.WriteOnly)
        pix.save(buf, "PNG")
        return base64.b64encode(bytes(ba)).decode()

    @staticmethod
    def _later(fn, *keep):
        """Run an input action from the event loop, not inside this request: a click that opens a modal dialog
        (QMessageBox.exec, QMenu.exec) would otherwise block our answer until someone closes it.
        keep = widgets to hold on to until then. A dialog that Qt made itself (QMessageBox.question,
        QInputDialog.getText) only has a PySide wrapper while Python points at it, and when that wrapper goes, the
        wrappers of its buttons go "already deleted" too: a press via `dialog` then silently did nothing."""
        QTimer.singleShot(0, lambda keep=keep: fn())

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

    def cmd_dialog(self, press=None, value=None):
        """The open dialog / menu: its text and buttons (or menu items). A menu wins over a dialog (it is on top).
        press = text of a button / item to click ('~part' = contains), or 'close'. A submenu item:
        'Pads send > ~event only'. value = put this in the dialog's input first (QInputDialog text / number / item,
        or the first field of another dialog), then press e.g. 'OK'. Screenshot of it included."""
        from PySide6.QtWidgets import QInputDialog, QMenu, QMessageBox
        w = QApplication.activePopupWidget() or QApplication.activeModalWidget()
        if w is None:
            return {"open": False}
        if isinstance(w, QMenu):
            acts = [a for a in w.actions() if not a.isSeparator() and a.text()]
            info = {"open": True, "kind": "menu", "items": [a.text() for a in acts],
                    "submenus": [a.text() for a in acts if a.menu()],
                    "disabled": [a.text() for a in acts if not a.isEnabled()], "png": self._png(w)}
            if press == "close":
                self._later(lambda: _alive(w) and w.close(), w)
            elif press:
                chain, menu = [], w
                for step in press.split(" > "):
                    if menu is None:
                        raise ValueError(f"{chain[-1].text()!r} has no submenu")
                    items = [a for a in menu.actions() if not a.isSeparator() and a.text()]
                    act = _match(items, step.strip(), lambda a: a.text())
                    if act is None:
                        raise ValueError(f"no menu item {step!r}: {[a.text() for a in items]}")
                    chain.append(act)
                    menu = act.menu()
                if not chain[-1].isEnabled():
                    raise ValueError(f"menu item {chain[-1].text()!r} is greyed out: {chain[-1].toolTip()}")
                if chain[-1].menu():
                    raise ValueError(f"{chain[-1].text()!r} is a submenu: add ' > item'")
                self._later(lambda: self._pick(w, chain))
            else:
                return info
            return _Later(150, lambda: dict(info, pressed=press, after=self._popups()))
        text = w.text() if isinstance(w, QMessageBox) else ""
        if isinstance(w, QMessageBox) and w.informativeText():
            text += "\n" + w.informativeText()
        info = {"open": True, "kind": "dialog", "class": type(w).__name__, "title": w.windowTitle()}
        if isinstance(w, QInputDialog):
            mode = {QInputDialog.TextInput: "text", QInputDialog.IntInput: "int",
                    QInputDialog.DoubleInput: "double"}.get(w.inputMode(), "text")
            if value is not None:
                {"int": lambda: w.setIntValue(int(value)), "double": lambda: w.setDoubleValue(float(value)),
                 "text": lambda: w.setTextValue(str(value))}[mode]()
            info["input"] = {"label": w.labelText(), "mode": mode,
                             "value": {"int": w.intValue, "double": w.doubleValue, "text": w.textValue}[mode]()}
            if w.comboBoxItems():
                info["input"]["items"] = w.comboBoxItems()
        else:
            if not text:                                    # another dialog: its labels
                text = "\n".join(l.text() for l in w.findChildren(QLabel) if l.isVisible() and l.text())
            fields = [f for f in w.findChildren(QWidget) if f.isVisible()
                      and isinstance(f, (QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox))
                      and not isinstance(f.parentWidget(), (QSpinBox, QDoubleSpinBox, QComboBox))]
            if value is not None:
                if not fields:
                    raise ValueError("this dialog has no input field for value")
                _set_value(fields[0], value)
            if fields:
                info["fields"] = [{"class": type(f).__name__, "value": _text_of(f)} for f in fields]
        btns = [b for b in w.findChildren(QAbstractButton) if b.isVisible()]
        info.update(text=text[:3000], buttons=[b.text().replace("&", "") for b in btns], png=self._png(w))
        if press == "close":
            self._later(lambda: _alive(w) and w.close(), w)
        elif press:
            b = _match(btns, press, lambda b: b.text())
            if b is None:
                raise ValueError(f"no button {press!r}: {info['buttons']}")
            if not b.isEnabled():
                raise ValueError(f"button {press!r} is greyed out")
            self._later(lambda: _alive(b) and b.click(), w)     # the dialog may be gone by then
        else:
            return info
        return _Later(150, lambda: dict(info, pressed=press, after=self._popups()))

    @staticmethod
    def _pick(top, chain):
        """Choose a menu item the way the keyboard does (item active + Return): then QMenu.exec() also returns it,
        like after a real click. A submenu is opened with the Right key first. If that didn't trigger it (menu
        already gone, odd style): trigger the item directly and close the menu."""
        from PySide6.QtWidgets import QMenu
        leaf, hit = chain[-1], []

        def seen(*_):
            hit.append(1)
        leaf.triggered.connect(seen)
        menu = top
        try:
            for act in chain[:-1]:
                menu.setActiveAction(act)
                QTest.keyClick(menu, Qt.Key_Right)          # opens act.menu()
                menu = act.menu()
            if isinstance(menu, QMenu) and menu.isVisible():
                menu.setActiveAction(leaf)
                QTest.keyClick(menu, Qt.Key_Return)
        except RuntimeError:                                # a menu was deleted under us
            pass
        if not _alive(leaf):
            return
        leaf.triggered.disconnect(seen)
        if not hit:
            leaf.trigger()
            if _alive(top):
                top.close()
        for _ in range(10):         # like a real click: menus this one hangs on close too (also when they were opened
            p = QApplication.activePopupWidget()            # one by one with popup(), so Qt doesn't chain them)
            if not isinstance(p, QMenu):
                break
            p.close()

    # ---------------------------------------------------------------- commands
    def cmd_ping(self):
        return {"pong": True, "demo": self.win.link.demo, "live_writes": self.win.link.allow_writes}

    def cmd_screenshot(self, target=None):
        w = self._target(target)
        return {"png": self._png(w), "w": w.width(), "h": w.height()}

    def cmd_widgets(self, filter=None, all=False):
        """Every visible widget: id, class, objectName, text, tooltip, position in the window, and its path.
        An id stays with its widget (see the top of this file); the path is the stable way to aim at one."""
        for wid, w in list(self.ids.items()):               # forget the ids of widgets that are gone
            if not _alive(w):
                del self.ids[wid]
        out = []
        for w in [self.win] + self.win.findChildren(QWidget):
            if not all and not w.isVisible():
                continue
            top_left = w.mapTo(self.win, QPoint(0, 0)) if w is not self.win else QPoint(0, 0)
            item = {"id": self._wid(w), "class": type(w).__name__, "name": w.objectName(),
                    "text": _text_of(w), "tip": w.toolTip()[:80], "path": self._path(w),
                    "rect": [top_left.x(), top_left.y(), w.width(), w.height()],
                    "enabled": w.isEnabled()}
            if filter and filter.lower() not in json.dumps(item).lower():
                continue
            out.append({k: v for k, v in item.items() if v not in ("", None)})
        return out

    def cmd_click(self, target=None, x=None, y=None, button="left", double=False, modifiers=""):
        """Click a widget (in its middle, or at x, y inside it). modifiers: 'shift', 'ctrl', 'shift+ctrl'.
        The answer comes ~150 ms after the click, also when the click opened a dialog or menu (then it says so)."""
        w = self._target(target)
        t = self._now()
        pos = QPoint(int(x), int(y)) if x is not None else w.rect().center()
        btn = {"left": Qt.LeftButton, "right": Qt.RightButton, "middle": Qt.MiddleButton}[button]
        mods = _mods(modifiers)
        top = w.window()                                    # (keep: see _later)
        if double:
            self._later(lambda: _alive(w) and QTest.mouseDClick(w, btn, mods, pos), top)
        else:
            self._later(lambda: _alive(w) and QTest.mouseClick(w, btn, mods, pos), top)
        if button == "right":                               # a real right-click also sends a context-menu event
            from PySide6.QtGui import QContextMenuEvent     # (QTest doesn't): that's what opens right-click menus
            self._later(lambda: _alive(w) and QApplication.sendEvent(
                w, QContextMenuEvent(QContextMenuEvent.Mouse, pos, w.mapToGlobal(pos), mods)), top)
        name = type(w).__name__
        return _Later(150, lambda: {"clicked": name, "at": [pos.x(), pos.y()], "t": t, **self._popups()})

    def cmd_drag(self, target, x1, y1, x2, y2, button="left", modifiers=""):
        """Press at x1,y1, move in steps to x2,y2, release (inside one widget). For note drags in the grid."""
        w = self._target(target)
        t = self._now()
        btn = {"left": Qt.LeftButton, "right": Qt.RightButton}[button]
        mods = _mods(modifiers)

        def go():
            QTest.mousePress(w, btn, mods, QPoint(x1, y1))
            for i in range(1, 11):
                QTest.mouseMove(w, QPoint(x1 + (x2 - x1) * i // 10, y1 + (y2 - y1) * i // 10), 10)
            QTest.mouseRelease(w, btn, mods, QPoint(x2, y2))
        self._later(lambda: _alive(w) and go(), w.window())
        return _Later(300, lambda: {"dragged": [x1, y1, x2, y2], "t": t, **self._popups()})

    def cmd_key(self, keys, target=None):
        """Key presses like 'Ctrl+2', 'Tab', 'Esc', 'Space'. Several: 'Ctrl+A, Del'. An open menu or dialog gets
        them first."""
        w = self._target(target) if target else (QApplication.focusWidget() or self.win)
        t = self._now()
        for part in keys.split(","):
            seq = QKeySequence(part.strip())
            if seq.isEmpty():
                raise ValueError(f"can't read key {part!r}")
            combo = seq[0]
            self._later(lambda c=combo: QTest.keyClick(QApplication.activePopupWidget() or QApplication.activeModalWidget()
                                                       or w, c.key(), c.keyboardModifiers()), w.window())
        name = type(w).__name__
        return _Later(150, lambda: {"keys": keys, "to": name, "t": t, **self._popups()})

    def cmd_text(self, text, target=None):
        """Type text into a field (the focused one, or target)."""
        w = self._target(target) if target else (QApplication.focusWidget() or self.win)
        t = self._now()
        self._later(lambda: _alive(w) and QTest.keyClicks(w, text), w.window())
        return _Later(150, lambda: {"typed": len(text), "t": t, **self._popups()})

    def cmd_mode(self, i):
        """0 MPC MODE, 1 SEQ + TRACK, 2 SYNTH, 3 HISTORY (4 DAW with --daw)."""
        t = self._now()
        self._later(lambda: self.win.set_mode(int(i)))
        return _Later(150, lambda: {"mode": self.win.stack.currentIndex(), "t": t, **self._popups()})

    def _now(self):
        """The log's clock (s since start): give it to wait_for / log as `since`."""
        return round(time.time() - self.t0, 3)

    def _busy(self):
        """What is still running: MIDI requests in flight, a sequence read, a write job, a seq/track select."""
        win, link = self.win, self.win.link
        page = getattr(win, "seqpage", None)
        live = getattr(page, "live", None)
        wk = getattr(link, "worker", None)
        out = {"midi": bool(wk and (wk.pending or wk.reqs)),
               "read": bool(getattr(getattr(live, "reader", None), "busy", False)),
               "writing": bool(live and live._busy_writing()) if hasattr(live, "_busy_writing") else False,
               "grid": bool(getattr(getattr(page, "grid", None), "busy", False)),
               "seq_select": bool(getattr(getattr(page, "seqsel", None), "busy", False)),
               "track_select": bool(getattr(getattr(page, "sel", None), "busy", False))}
        return out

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
            "modal": self._popups().get("dialog"),
            "t": self._now(),                               # the log's clock now (for log / wait_for `since`)
        }
        st["busy"] = self._busy()
        st["idle"] = not any(st["busy"].values())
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
    if isinstance(w, (QSpinBox, QDoubleSpinBox)):
        return str(w.value())
    return ""


def _match(items, want, text_of):
    """The item whose text is `want` (without the & of shortcuts; any case if no exact one), '~part' = contains."""
    clean = lambda x: text_of(x).replace("&", "")
    if want.startswith("~"):
        return next((x for x in items if want[1:].lower() in clean(x).lower()), None)
    return (next((x for x in items if clean(x) == want), None)
            or next((x for x in items if clean(x).lower() == want.lower()), None))


def _set_value(f, value):
    """Put a value in a dialog's field."""
    if isinstance(f, QLineEdit):
        f.setText(str(value))
    elif isinstance(f, QSpinBox):
        f.setValue(int(value))
    elif isinstance(f, QDoubleSpinBox):
        f.setValue(float(value))
    elif isinstance(f, QComboBox):
        i = f.findText(str(value))
        if i < 0:
            raise ValueError(f"{value!r} is not in that list: {[f.itemText(k) for k in range(f.count())]}")
        f.setCurrentIndex(i)


def _mods(s):
    m = Qt.NoModifier
    for part in (s or "").lower().replace(" ", "").split("+"):
        m |= {"shift": Qt.ShiftModifier, "ctrl": Qt.ControlModifier, "alt": Qt.AltModifier, "": Qt.NoModifier}[part]
    return m
