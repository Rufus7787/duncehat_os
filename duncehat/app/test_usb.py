"""
test_usb.py - the "Card → PC / Card → MPC" button (usb.py) against the VIRTUAL MPC (no hardware, no window).

    python test_usb.py

Checks: 1. Card → PC from the main page: the app goes to LOAD (MODE + PAD 2), then ENTER; the (fake) drive shows up
        2. Card → MPC: the drive is locked + dismounted FIRST, EXIT only after that, the lock released after the reply
        3. Windows refuses the lock (a file open): no EXIT at all, the MPC keeps the USB mode
        4. no drive mounted on this PC: EXIT straight away
        5. refused: MIDI Screen older than v16, recording; nothing sent
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QStandardPaths
from PySide6.QtWidgets import QApplication

QStandardPaths.setTestModeEnabled(True)
import link as LK
import protocol as P
import usb as U

app = QApplication(sys.argv)
made, usbops = [], []
_orig = LK.VirtualTransport


class Spy(_orig):
    def __init__(self):
        super().__init__()
        made.append(self.mpc)

    def send_sysex(self, body):
        if body[1] == P.USB_OP:
            usbops.append(body[3])
        super().send_sysex(body)


LK.VirtualTransport = Spy


def wait(cond, what, secs=8.0):
    end = time.time() + secs
    while time.time() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError("timeout: " + what)


from duncehat import MainWindow                      # noqa: E402
from theme import STYLESHEET                         # noqa: E402

app.setStyleSheet(STYLESHEET)
win = MainWindow(demo=True)
win.show()
wait(lambda: win.link.connected and made and win.link.version, "link up")
mpc, ctl, btn = made[-1], win.usb, win.usb_btn
said = []
ctl.say.connect(said.append)
assert btn.text() == "Card → PC" and mpc.page == "MAIN"

# 1. Card -> PC from the main page
btn.click()
wait(lambda: not ctl.busy, "card to PC")
assert mpc.page == "LOAD" and mpc.usb_on and mpc.ls_mode == 3, (mpc.page, mpc.usb_on)
assert usbops[0] == P.UOP_STATUS and usbops[-1] == P.UOP_ENTER and set(usbops[1:-1]) == {P.UOP_STATUS}, usbops
assert ctl.on and ctl.fake_drive and btn.text() == "Card → MPC" and "drive X:" in said[-1], said
print("ok 1 Card → PC: MODE + PAD 2 to LOAD, ENTER, drive seen")

# 2. Card -> MPC: lock + dismount first, EXIT after, release after the reply
order = []
real_lock, real_unlock = ctl._lock, ctl._unlock
ctl._lock = lambda root: (order.append(("lock", list(usbops))), real_lock(root))[1]
ctl._unlock = lambda: (order.append(("unlock", list(usbops))), real_unlock())[1]
del usbops[:]
btn.click()
wait(lambda: not ctl.busy, "card to MPC")
assert order[0] == ("lock", [P.UOP_STATUS]) and order[-1] == ("unlock", [P.UOP_STATUS, P.UOP_EXIT]), order
assert usbops == [P.UOP_STATUS, P.UOP_EXIT], usbops
assert not mpc.usb_on and mpc.ls_mode == 0 and not ctl.on and btn.text() == "Card → PC"
print("ok 2 Card → MPC: drive locked + dismounted first, EXIT after, lock released after the reply")

# 3. Windows refuses the lock: no EXIT
btn.click(); wait(lambda: not ctl.busy, "to PC again")
assert mpc.usb_on
del usbops[:]
ctl.LOCK_WAIT = 1.0
ctl.demo_lock_fails = True
btn.click(); wait(lambda: not ctl.busy, "refused lock")
assert usbops == [P.UOP_STATUS] and mpc.usb_on and "wouldn't let go" in said[-1], (usbops, said[-1])
ctl.demo_lock_fails = False
print("ok 3 lock refused (file open): no EXIT, the MPC keeps USB mode")

# 4. no drive on this PC: EXIT straight away
ctl.fake_drive = False
del usbops[:]
btn.click(); wait(lambda: not ctl.busy, "exit without drive")
assert usbops == [P.UOP_STATUS, P.UOP_EXIT] and not mpc.usb_on
print("ok 4 no drive mounted here: EXIT at once")

# 5. refusals: nothing sent
del usbops[:]
v = win.link.version
win.link.version = 15
btn.click(); app.processEvents()
assert not usbops and not ctl.busy and "v17" in said[-1], said[-1]
win.link.version = v
win.link.rec = True
btn.click(); app.processEvents()
assert not usbops and not ctl.busy and "recording" in said[-1]
win.link.rec = False
print("ok 5 refused without sending: MIDI Screen older than v17, recording")
win.close()
print("ALL OK")
