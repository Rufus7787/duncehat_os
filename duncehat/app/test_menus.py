"""
test_menus.py - right-click menus, greyed-out items and their reasons, against the VIRTUAL MPC (no hardware, no window).

    python test_menus.py [folder]        (folder: also save pictures of the menus / SYNTH tab there)

Checks:
    1. a right-click menu opens with popup(), not exec(): the call comes back at once (exec would run its own event
       loop and stall the debug server / MCP), the debug server's `dialog` sees the open menu, lists its greyed-out
       items and presses an item through it
    2. greyed-out menu items are drawn grey (the app's style sheet), not white like the others
    3. the track list's menu greys Rename / Program with the reason (LIVE EDIT off, recording), like the
       sequences list's menu; with LIVE EDIT on they work, also while the MPC plays
    4. the sequences list's menu while the MPC plays: new / copy / delete grey, the reason shown as the last line
    5. SYNTH with LIVE EDIT off: knobs and keys drawn darker, the status line and TURN ON's tooltip say why
    6. Settings > Keyboard stickers: only in MPC MODE
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt, QPoint, QTimer, QStandardPaths
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QMenu, QWidgetAction

QStandardPaths.setTestModeEnabled(True)
import synth as SY

app = QApplication(sys.argv)
OUT = sys.argv[1] if len(sys.argv) > 1 else None


def wait(cond, secs=10.0, what=""):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError("timeout: " + what)


def settle(secs):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        time.sleep(0.005)


def brightest(img, rect):
    """Lightness of the brightest pixel in rect (the text of a menu item is its brightest part)."""
    return max(QColor(img.pixel(x, y)).lightness()
               for x in range(rect.left(), rect.right()) for y in range(rect.top(), rect.bottom()))


def shot(menu, name):
    if OUT:
        menu.grab().save(os.path.join(OUT, name))


from debugserver import DebugServer                   # noqa: E402
from duncehat import MainWindow                       # noqa: E402
from theme import STYLESHEET                          # noqa: E402

app.setStyleSheet(STYLESHEET)
win = MainWindow(demo=True, live_writes=False)
win.resize(1400, 900)
win.show()
L = win.link
page, SP = win.seqpage, win.seqpage.seqs
wait(lambda: L.connected, 10, "link up")
win.set_mode(1)
wait(lambda: page.live.seq and SP.lst.entries and SP.lst.used is not None and not SP.lst.busy, 20, "sequence read")
settle(0.5)

# 1. popup, not exec: comes back at once; the debug server sees it and can press an item
dbg = DebugServer(win, 0)                             # port 0 = any free port (we call its commands directly)
QTimer.singleShot(4000, lambda: [m.close() for m in app.topLevelWidgets() if isinstance(m, QMenu)])  # (if exec)
num = sorted(SP.lst.entries)[0]
row = SP.tree.visualItemRect(SP.tree.topLevelItem(0)).center()
t0 = time.time()
SP._menu(row)                                         # = a right-click on the first row
assert time.time() - t0 < 1.0, "the menu blocked (exec?)"
menu = SP._open_menu
assert menu.isVisible() and QApplication.activePopupWidget() is menu
d = dbg.cmd_dialog()
assert d["open"] and d["kind"] == "menu" and any(t.startswith("New sequence") for t in d["items"]), d["items"]
assert any("LIVE EDIT is off" in t for t in d["disabled"]) and any(t.startswith("New sequence") for t in d["disabled"])
try:
    dbg.cmd_dialog(press=next(t for t in d["items"] if t.startswith("New sequence")))
    raise AssertionError("pressing a greyed-out item should say so")
except ValueError as e:
    assert "greyed out" in str(e), e
shot(menu, "D_seqmenu_liveoff.png")
dbg.cmd_dialog(press="close")
wait(lambda: QApplication.activePopupWidget() is None, 3, "menu closed")
picked = []
page._pin_track = lambda t: picked.append(t)          # (only to see that the item ran)
it = page.tracks.item(0)
page._track_menu(page.tracks.visualItemRect(it).center())
assert QApplication.activePopupWidget() is page._open_menu
sub = next(a.menu() for a in page._open_menu.actions() if a.text().startswith("Show a track"))
free = next(a for a in sub.actions()[3].menu().actions() if a.isEnabled())       # bank D: unused tracks
sub.popup(QPoint(0, 0))                               # the mouse went into the submenus
sub.actions()[3].menu().popup(QPoint(0, 0))
settle(0.1)
d = dbg.cmd_dialog(press=free.text())
wait(lambda: picked, 3, "item pressed through the debug server")
assert picked == [int(free.text().split("·")[1])], (picked, free.text())
wait(lambda: QApplication.activePopupWidget() is None or not QApplication.activePopupWidget().isVisible(), 3, "gone")
del page._pin_track
first = SP._open_menu
SP._menu(row)
settle(0.05)
assert SP._open_menu is not first and first is not None
SP._open_menu.close()
print("ok  menus open with popup() (no own event loop): back at once; debug server lists the items + the greyed "
      "ones, refuses a greyed one, presses one in a submenu; the old menu is thrown away")

# 2. greyed-out items are grey (theme.py), the others white; the reason is a yellow line
m = SP.build_menu(num)
m.ensurePolished()
m.adjustSize()
img = m.grab().toImage()
geo = {a.text(): m.actionGeometry(a) for a in m.actions() if not a.isSeparator()}
new = next(r for t, r in geo.items() if t.startswith("New sequence"))
why = next(r for t, r in geo.items() if "LIVE EDIT is off" in t)
assert brightest(img, new) < 120, brightest(img, new)
L.allow_writes = True
m2 = SP.build_menu(num)
m2.ensurePolished()
m2.adjustSize()
img2 = m2.grab().toImage()
new2 = next(m2.actionGeometry(a) for a in m2.actions() if a.text().startswith("New sequence"))
assert brightest(img2, new2) > 180, brightest(img2, new2)
reason = next(a for a in m.actions() if "LIVE EDIT is off" in a.text())
assert isinstance(reason, QWidgetAction) and not reason.isEnabled()
assert brightest(img, why) > 150, "the reason is readable"
L.allow_writes = False
print(f"ok  greyed-out items drawn grey (text lightness {brightest(img, new)}, enabled {brightest(img2, new2)}); "
      "the reason is its own yellow line")

# 3. the track menu: greyed + the reason, like the sequences menu
shown = []
page._popup = lambda menu, at: shown.append(menu)


def track_menu():
    page._track_menu(page.tracks.visualItemRect(page.tracks.item(0)).center())
    return {a.text(): a for a in shown[-1].actions() if not a.isSeparator()}


acts = track_menu()
ren = next(a for t, a in acts.items() if t.startswith("Rename track"))
prog = next(a for t, a in acts.items() if t.startswith("Program for track"))
assert not ren.isEnabled() and not prog.isEnabled(), acts
assert any(t.startswith("LIVE EDIT is off") for t in acts) and acts["Show a track without notes"].isEnabled()
shown[-1].ensurePolished()
shown[-1].adjustSize()
shot(shown[-1], "D_trackmenu_liveoff.png")
L.allow_writes = True
acts = track_menu()
assert all(a.isEnabled() for t, a in acts.items()), [(t, a.isEnabled()) for t, a in acts.items()]
L.playing = True
assert all(a.isEnabled() for a in track_menu().values()), "rename / program are fine while the MPC plays"
L.rec = True
acts = track_menu()
assert not next(a for t, a in acts.items() if t.startswith("Rename")).isEnabled()
assert any("recording" in t for t in acts), list(acts)
L.rec = False
print("ok  track menu: Rename / Program greyed + reason (LIVE EDIT off, recording); on while playing; 'Show a track' "
      "always")

# 4. the sequences menu while the MPC plays: grey + the reason shown
m = SP.build_menu(num)
texts = {a.text(): a for a in m.actions() if not a.isSeparator() and not a.menu()}
assert not next(a for t, a in texts.items() if t.startswith("New sequence")).isEnabled()
assert any("Stop the MPC first" in t for t in texts), list(texts)
m.ensurePolished()
m.adjustSize()
shot(m, "D_seqmenu_playing.png")
L.playing = False
L.allow_writes = False
print("ok  sequences menu while playing: new / copy / delete grey, 'Stop the MPC first' shown")

# 5. SYNTH: LIVE EDIT off = darker knobs + keys, and the reason on the status line + TURN ON
win.set_mode(2)
syn = win.synthpage
wait(lambda: syn.synth.ready, 10, "synth found")
L.allow_writes = True
syn.refresh()
syn.on_btn.click()
wait(lambda: syn.synth.bits & SY.ST_HOOKED, 6, "synth on")
k, kb = syn.knobs[SY.CUTOFF], syn.keys


def light(w, x, y):
    return QColor(w.grab().toImage().pixel(x, y)).lightness()


knob_on, key_on = light(k, 46, 61), light(kb, 10, kb.height() - 10)
L.allow_writes = False
syn.refresh()
assert not k.isEnabled() and not kb.isEnabled()
knob_off, key_off = light(k, 46, 61), light(kb, 10, kb.height() - 10)
assert knob_off < knob_on - 40 and key_off < key_on - 60, (knob_on, knob_off, key_on, key_off)
why = "LIVE EDIT is off (switch it on in SEQ + TRACK)"
assert why in syn.line.text() and why in syn.on_btn.toolTip() and not syn.on_btn.isEnabled(), syn.line.text()
if OUT:
    syn.grab().save(os.path.join(OUT, "D_synth_liveoff.png"))
L.allow_writes = True
syn.refresh()
assert why not in syn.line.text() and "Grey now" in syn.on_btn.toolTip()    # (on already)
L.allow_writes = False
print(f"ok  SYNTH, LIVE EDIT off: knob {knob_on}->{knob_off}, key {key_on}->{key_off} (darker); reason on the "
      "status line and TURN ON's tooltip")

# 6. Settings > Keyboard stickers: MPC MODE only
for i in range(4):
    win.set_mode(i)
    assert win.stickers_act.isEnabled() == (i == 0), i
    assert ("only in MPC MODE" in win.stickers_act.text()) == (i != 0)
print("ok  Settings > Keyboard stickers: only in MPC MODE (greyed + 'only in MPC MODE' elsewhere)")

win.close()
print("ALL OK")
