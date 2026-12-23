"""
test_debugserver.py - the debug server (debugserver.py) and its client (../mcp/debugclient.py, used by the MCP
server duncehat_mcp.py): starts the app in demo mode (virtual MPC, no window) with --debug-port and drives it.

    python test_debugserver.py

Checks: 1. request ids: a late answer (after a timeout) is thrown away, the next call gets ITS answer; an old app
           that sends no ids still works (both against a small fake server, so the timing is exact)
        2. the same with the real app: a slow eval times out, the next calls stay in sync
        3. widgets: ids stay with their widget, a rebuilt widget gets a new id (the old one says "gone");
           every widget has a path, and the path / ~text / class:Name@n / 'A > B' targets find the right widget
        4. a click that opens a modal QMessageBox (the ? button) answers at once; while it is open state, widgets and
           screenshot still answer; dialog() sees it and presses OK
        5. New project's QMessageBox.question -> key Esc goes to it; menus: Settings (QToolButton popup) -> submenu item
           ("Pads send > ~only (like the panel"); a menu from QMenu.exec() returns the picked item
        6. QInputDialog: track list right-click -> "Rename track 01…" -> name typed with value= -> OK -> the virtual
           MPC's track is renamed
        7. wait_for: status text that comes later, a timeout that says met=False, fields, dialog=True
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "mcp"))
from debugclient import DebugClient, wait_for      # noqa: E402


def ok(cond, what):
    if not cond:
        raise AssertionError(what)
    print("ok ", what)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------- 1. the protocol against a fake server
def fake_server(port, with_ids, delay_first):
    """Answers {"echo": cmd}; the first answer only after delay_first s. with_ids=False = an old app (no ids)."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        buf, n = b"", 0
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                req = json.loads(line)
                n += 1
                if n == 1:
                    time.sleep(delay_first)
                res = {"ok": True, "result": {"echo": req["cmd"]}}
                if with_ids:
                    res["id"] = req["id"]
                conn.sendall(json.dumps(res).encode() + b"\n")
        conn.close()
        srv.close()
    threading.Thread(target=run, daemon=True).start()


port = free_port()
fake_server(port, with_ids=True, delay_first=0.6)
c = DebugClient(port, timeout=5).connect()
try:
    c.call("slow", _timeout=0.2)
    ok(False, "fake: the slow call should time out")
except TimeoutError:
    ok(c.dirty, "fake: timeout -> connection marked dirty")
r = c.call("next")                                  # the late answer to "slow" arrives first: thrown away by id
ok(r == {"echo": "next"} and c.stale == 1, f"fake: next call gets its own answer, late one dropped ({r}, {c.stale})")
ok(c.call("third") == {"echo": "third"} and not c.dirty, "fake: and the one after that too")
c.close()

port = free_port()
fake_server(port, with_ids=False, delay_first=0.0)
c = DebugClient(port, timeout=5).connect()
ok(c.call("ping") == {"echo": "ping"} and c.call("x") == {"echo": "x"}, "fake: an old app without ids still works")
c.close()


# ---------------------------------------------------------------- start the app (demo, offscreen, test paths)
port = free_port()
boot = ("import sys, runpy; from PySide6.QtCore import QStandardPaths; QStandardPaths.setTestModeEnabled(True); "
        "sys.argv = ['duncehat.py'] + sys.argv[1:]; sys.path.insert(0, '.'); "
        "runpy.run_path('duncehat.py', run_name='__main__')")
env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8", DUNCEHAT_CHAOS="")
out_path = os.path.join(HERE, f".test_debugserver_{port}.log")
out = open(out_path, "w", encoding="utf-8")
proc = subprocess.Popen([sys.executable, "-u", "-c", boot, "--demo", "--live-writes", "--debug-port", str(port)],
                        cwd=HERE, env=env, stdout=out, stderr=subprocess.STDOUT)
c = DebugClient(port, timeout=20)
end = time.time() + 30
while True:
    try:
        c.connect()
        break
    except OSError:
        if proc.poll() is not None or time.time() > end:
            out.close()
            print(open(out_path, encoding="utf-8").read())
            raise SystemExit("the app didn't start")
        time.sleep(0.3)


def dialog(**k):
    r = c.call("dialog", **k)
    r.pop("png", None)
    return r


try:
    # ------------------------------------------------------------ 2. ids with the real app
    p = c.call("ping")
    ok(p.get("pong") and p.get("demo"), "app: ping (demo)")
    first = c.next_id
    try:
        c.call("eval", code="import time; time.sleep(1.0)", _timeout=0.3)
        ok(False, "app: the slow eval should time out")
    except TimeoutError:
        ok(c.dirty, "app: slow eval timed out")
    p = c.call("ping")                              # the app answers the eval first, then this
    ok(p.get("pong") is True and c.stale >= 1, f"app: next call gets the ping answer, not the eval's ({c.stale} stale)")
    st = c.call("state")
    ok("mode" in st and "busy" in st and isinstance(st.get("idle"), bool) and c.next_id == first + 3,
       "app: state after that is in sync, ids count up")
    try:
        c.call("nonsense")
        ok(False, "unknown command should fail")
    except RuntimeError as e:
        ok("unknown command" in str(e), "app: an error answer carries the right id too")
    ok(c.call("ping").get("pong"), "app: still in sync after an error")

    # ------------------------------------------------------------ 3. widgets: stable ids, paths, selectors
    ws = c.call("widgets")
    ws2 = c.call("widgets")
    ok([w["id"] for w in ws] == [w["id"] for w in ws2], f"widgets: same ids on a second call ({len(ws)} widgets)")
    ok(all(w.get("path", "").startswith("/") for w in ws), "widgets: every widget has a path")
    ok(any(w.get("name") == "usbBtn" for w in ws), "widgets: objectName listed")
    sample = ws
    same = c.call("eval", code="result = [win.debug_server._target(p) is win.debug_server.ids[i] for p, i in %r]"
                  % [(w["path"], w["id"]) for w in sample])
    ok(same == repr([True] * len(sample)), f"widgets: {len(sample)} paths lead back to their own widget")
    settings = next(w for w in ws if w.get("text") == "Settings")
    nth = [w["id"] for w in ws if w["class"] == "QToolButton"].index(settings["id"])
    for t in ("=Settings", "~settinGS", settings["path"], f"class:QToolButton@{nth}",
              settings["path"].rsplit("/", 1)[0] + " > ~Settings"):
        got = c.call("eval", code=f"win.debug_server._target({t!r}) is win.debug_server.ids[{settings['id']!r}]")
        ok(got == "True", f"target {t!r} -> the Settings button")
    for bad in ("~no such text anywhere", "class:QListWidget@99", "/QWidget[0]/Nope[3]", "w99999"):
        try:
            c.call("screenshot", target=bad)
            ok(False, f"bad target {bad!r} should fail")
        except RuntimeError as e:
            ok(True, f"bad target {bad!r} -> error ({str(e)[:50]})")
    c.call("eval", code="from PySide6.QtWidgets import QLabel\nwin._tmp = QLabel('dbgtest-label', win)\nwin._tmp.show()")
    old = [w for w in c.call("widgets", filter="dbgtest-label") if w["class"] == "QLabel"]
    c.call("eval", code="from PySide6.QtWidgets import QLabel\nwin._tmp.deleteLater()\n"
                        "win._tmp = QLabel('dbgtest-label', win)\nwin._tmp.show()")
    time.sleep(0.2)
    new = [w for w in c.call("widgets", filter="dbgtest-label") if w["class"] == "QLabel"]
    ok(len(old) == len(new) == 1 and old[0]["id"] != new[0]["id"] and old[0]["path"] == new[0]["path"],
       f"rebuilt widget: new id ({old[0]['id']} -> {new[0]['id']}), same path {new[0]['path']}")
    try:
        c.call("screenshot", target=old[0]["id"])
        ok(False, "the old id should be gone")
    except RuntimeError as e:
        ok("gone" in str(e), "the old id says gone (never points at another widget)")
    ok(c.call("screenshot", target=new[0]["path"])["w"] > 0, "screenshot by path")
    c.call("eval", code="win._tmp.deleteLater()")

    # ------------------------------------------------------------ 4. a click that opens a modal QMessageBox
    t0 = time.time()
    r = c.call("click", target="=?", _timeout=5)
    ok(r.get("dialog") and time.time() - t0 < 3, f"click on ? answers while its QMessageBox is open ({r})")
    st = c.call("state", _timeout=5)
    ok(st["modal"], f"state answers with the dialog open (modal={st['modal']!r})")
    ok(len(c.call("widgets", _timeout=5)) > 5 and c.call("screenshot", _timeout=5)["w"] > 0,
       "widgets + screenshot answer with the dialog open")
    d = dialog()
    ok(d["kind"] == "dialog" and d["class"] == "QMessageBox" and "MPC MODE" in d["text"] and "OK" in d["buttons"],
       "dialog() reads the QMessageBox (text, OK button)")
    d = dialog(press="ok")
    ok(d["pressed"] == "ok" and not d["after"], f"dialog(press='ok') closes it (after={d['after']})")
    ok(not c.call("state")["modal"], "no modal any more")

    # ------------------------------------------------------------ 5. menus
    c.call("eval", code="from PySide6.QtCore import QTimer\nQTimer.singleShot(0, win.new_project)")  # File > New
    ok(wait_for(c.call, dialog=True, timeout_s=3)["met"], "New project: its question box is open")
    d = dialog()
    ok(d["class"] == "QMessageBox" and "new project" in d["text"].lower() and "No" in d["buttons"], "the question")
    r = c.call("key", keys="Esc", _timeout=5)
    ok(not r.get("dialog") and not c.call("state")["modal"], "key Esc goes to the open dialog: closed (= No)")
    before = c.call("eval", code="link.pad_route")
    c.call("click", target="=Settings")
    d = dialog()
    ok("Pads send" in d["submenus"], "Settings menu: 'Pads send' is a submenu")
    d = dialog(press="Pads send > ~only (like the panel")
    ok(not d["after"], "submenu item picked, menus closed")
    ok(c.call("eval", code="link.pad_route") == "'event'", f"pad route changed ({before} -> 'event')")
    c.call("click", target="=Settings")
    dialog(press="Pads send > ~(default)")
    ok(c.call("eval", code="link.pad_route") == "'event+note'", "and back to the default")
    c.call("eval", code="""from PySide6.QtCore import QTimer, QPoint
from PySide6.QtWidgets import QMenu
win._got = []
def go():
    m = QMenu(win)
    m.addAction('Alpha')
    sub = m.addMenu('Sub')
    sub.addAction('Beta').triggered.connect(lambda: win._got.append('triggered'))
    a = m.exec(QPoint(300, 300))
    win._got.append(a.text() if a else None)
QTimer.singleShot(0, go)""")
    ok(wait_for(c.call, dialog=True, timeout_s=3)["met"], "QMenu.exec menu open")
    d = dialog(press="Sub > Beta")
    got = c.call("eval", code="win._got")
    ok(got == "['triggered', 'Beta']", f"exec() returns the picked submenu item, its signal fired ({got})")
    ok(dialog(press="nothing") == {"open": False}, "dialog() with nothing open: open False")

    # ------------------------------------------------------------ 6. QInputDialog through the real track menu
    c.call("mode", i=1)
    w = wait_for(c.call, fields={"sequence": True, "mode": 1}, timeout_s=20)
    ok(w["met"], f"SEQ + TRACK: the sequence is read ({w['after_s']} s)")
    ok(wait_for(c.call, idle=True, timeout_s=10)["met"], "and the app is idle")
    n = c.call("eval", code="from PySide6.QtWidgets import QListWidget\nresult = [w for w in "
                            "win.seqpage.findChildren(QListWidget) if w.isVisible()].index(win.seqpage.tracks)")
    target = f"class:SeqTrackPage > class:QListWidget@{n} > #qt_scrollarea_viewport"
    rect = c.call("eval", code="lst = win.debug_server._target(%r).parentWidget()\n"
                               "r = lst.visualItemRect(lst.item(0))\nresult = (r.center().x(), r.center().y(), "
                               "lst.item(0).data(256), lst is win.seqpage.tracks)" % target)
    x, y, num, is_tracks = eval(rect)
    ok(is_tracks, f"'{target}' = the track list")
    r = c.call("click", target=target, x=x, y=y, button="right", _timeout=5)
    ok(r.get("popup") == "QMenu", "right-click on track %02d: its menu is open" % num)
    d = dialog(press=f"Rename track {num:02d}…", _timeout=5)
    ok(d["after"].get("dialog"), f"rename -> QInputDialog open ({d['after']})")
    d = dialog()
    ok(d["class"] == "QInputDialog" and d["input"]["mode"] == "text", f"dialog() reads the input ({d['input']})")
    d = dialog(press="OK", value="DBGTRK")
    ok(d["input"]["value"] == "DBGTRK" and not d["after"], "value typed, OK pressed, dialog closed")
    w = wait_for(c.call, idle=True, timeout_s=10)
    name = c.call("eval", code=f"win.seqpage.live.seq['tracks'][{num}]['name']")
    ok(w["met"] and "DBGTRK" in name, f"the track is renamed (live edit on the virtual MPC: {name})")

    # ------------------------------------------------------------ 7. wait_for
    c.call("eval", code="from PySide6.QtCore import QTimer\n"
                        "QTimer.singleShot(400, lambda: win.status.setText('dbgtest: later text'))")
    w = wait_for(c.call, status="LATER text", timeout_s=5)
    ok(w["met"] and 0.2 < w["after_s"] < 4, f"wait_for status: met after {w['after_s']} s")
    w = wait_for(c.call, lcd="text that is never on the LCD", timeout_s=0.5)
    ok(not w["met"] and w["after_s"] >= 0.5, "wait_for timeout: met False")
    w = wait_for(c.call, status="re:dbgtest: \\w+ text", fields={"demo": True, "mode": 1}, timeout_s=1)
    ok(w["met"], "wait_for regular expression + fields")
    t = c.call("state")["t"]
    c.call("eval", code="from PySide6.QtCore import QTimer\n"
                        "QTimer.singleShot(300, lambda: win.debug_server._add('info', 'dbgtest log line'))")
    w = wait_for(c.call, log="dbgtest log", log_kinds=["info"], since=t, timeout_s=5)
    ok(w["met"] and w["log_hit"][2] == "dbgtest log line", "wait_for log line (since)")
    ok(not c.call("log", kinds=["error"]), "no Python errors in the app's log")

    c.call("quit")
    proc.wait(15)
    ok(proc.returncode == 0, "quit: the app closed normally")
except BaseException:
    out.flush()
    print("---- the app's console (tail):")
    print("".join([l for l in open(out_path, encoding="utf-8", errors="replace") if "propagateSizeHints" not in l
                   and "This plugin does not support" not in l][-30:]))
    raise
finally:
    c.close()
    if proc.poll() is None:
        proc.kill()
    out.close()
    if os.path.exists(out_path):
        os.remove(out_path)

print("ALL OK")
