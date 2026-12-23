"""
usb.py - the MPC's card over USB without pulling the cable (MIDI Screen v16 USB_OP).

One button in the top bar:
    "Card → PC"   the MPC goes to LOAD, its Type field to USB: the card shows up as a drive in Windows
    "Card → MPC"  the app releases that drive in Windows FIRST (flush, lock, dismount: the lock fails while a file
                  is open), and only then tells the MPC to take the card back (USB stop, card remount, file list).
                  The cable stays in.

Why the release first: if the MPC took the card back while Windows still had it mounted, both could write to it and
the card could get damaged. So the app never sends EXIT while the drive is still there.

How it talks to the MPC (protocol.py / link.py):
    link.usb_op(P.UOP_STATUS / UOP_ENTER / UOP_EXIT, "usb:<step>")  ->  link.usb_reply(tag, reply)
    reply["flags"]: P.USB_F_ON (USB mode on), P.USB_F_CABLE (cable bit), P.USB_F_LOADPAGE (MPC is on LOAD)
No background polling: every SysEx we send while the MPC records ends up in the take, so we only ask when you click.

The steps run one after another from Qt timers (never a blocking wait, so the window keeps drawing):
    to PC:  STATUS -> (not on LOAD: MODE + PAD 2, wait, STATUS again) -> ENTER -> wait for the drive letter
    to MPC: find the drive -> lock + dismount it (retry up to LOCK_WAIT) -> EXIT -> release the lock
"""
import os
import string
import sys

from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtWidgets import QPushButton

import protocol as P


# ------------------------------------------------------------------ Windows side: find / eject the MPC's drive
def _is_removable(root):
    if sys.platform != "win32":
        return False
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(root) == 2        # DRIVE_REMOVABLE


def looks_like_mpc_card(root):
    """An MPC card with duncehatOS on it: HUB.WAV in the root, or an Autoload folder."""
    try:
        names = {n.upper() for n in os.listdir(root)}
    except OSError:
        return False
    return "HUB.WAV" in names or "AUTOLOAD" in names


def find_mpc_drive():
    """'D:\\' for the removable drive that holds the MPC's card, else None (Windows only)."""
    if sys.platform != "win32":
        return None
    for letter in string.ascii_uppercase[2:]:                     # C: is never it
        root = f"{letter}:\\"
        if os.path.exists(root) and _is_removable(root) and looks_like_mpc_card(root):
            return root
    return None


def lock_and_dismount(root):
    """Flush, LOCK and DISMOUNT the drive (Windows). Returns (handle, 0) or (None, Windows error code).
    The lock fails while any file on the drive is open (error 5 / 32): then nothing changed. Keep the handle until
    the MPC has the card back (release()): while we hold the lock nothing on this PC can touch the drive.
    Not the Explorer 'Eject': that marks the media as removed, and Windows then never mounts it again when the MPC
    goes back to USB mode (HW 2026-12-23: the 2nd 'Card → PC' showed no drive until the cable was replugged)."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                              wintypes.DWORD, wintypes.HANDLE]
    k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.CreateFileW("\\\\.\\" + root[:2], 0xC0000000, 3, None, 3, 0, None)   # \\.\D: read+write, share r+w
    if h is None or h == ctypes.c_void_p(-1).value:
        return None, ctypes.get_last_error()
    out = wintypes.DWORD()
    k.FlushFileBuffers(h)
    for code in (0x00090018, 0x00090020):          # FSCTL_LOCK_VOLUME, FSCTL_DISMOUNT_VOLUME
        if not k.DeviceIoControl(h, code, None, 0, None, 0, ctypes.byref(out), None):
            err = ctypes.get_last_error()
            k.CloseHandle(h)
            return None, err
    return h, 0


def release(h):
    if h:
        import ctypes
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(h))


# ------------------------------------------------------------------ the controller + its button
class UsbController(QObject):
    say = Signal(str)                 # status bar text
    logged = Signal(str)              # history line
    changed = Signal()                # button text / state

    DRIVE_WAIT = 20.0                 # s: Windows can take a while to mount the card
    LOCK_WAIT = 6.0                   # s: keep trying the lock (Explorer / indexer let go after a moment)
    POLL_MS = 400

    def __init__(self, link, parent=None):
        super().__init__(parent)
        self.link = link
        self.on = None                # USB mode on the MPC: None = not asked yet
        self.busy = False
        self.drive = None
        self._step = None
        self._t = 0.0
        self._tried_load = 0
        self.fake_drive = False       # demo: pretend Windows mounted the card
        self.demo_lock_fails = False  # demo: pretend a file on the drive is open
        self._h, self._err = None, 0
        link.usb_reply.connect(self._reply)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)

    # ---- what the button shows
    def label(self):
        if self.busy:
            return "USB …"
        if self.on:
            return "Card → MPC"
        return "Card → PC"

    def tip(self):
        return ("Card → PC: the MPC goes to LOAD → Type: USB and its card shows up as a drive in Windows.\n"
                "Card → MPC: the app releases that drive in Windows first, then the MPC takes the card back.\n"
                "The USB cable stays in. Needs MIDI Screen v16 on the MPC.")

    # ---- drive helpers (demo fakes them)
    def _drive(self):
        if self.link.demo:
            return "X:\\" if self.fake_drive else None
        return find_mpc_drive()

    def _lock(self, root):
        """True when the drive is locked + dismounted (handle kept in self._h until the MPC has the card)."""
        if self.link.demo:
            if self.demo_lock_fails:
                return False
            self.fake_drive = False
            return True
        h, err = lock_and_dismount(root)
        self._h, self._err = h, err
        return h is not None

    def _unlock(self):
        release(self._h)
        self._h = None

    # ---- the click
    def click(self):
        if self.busy:
            return
        if not self.link.connected:
            self.say.emit("USB: the MPC is not connected")
            return
        if not self.link.usb_ops:
            self.say.emit(f"USB: needs MIDI Screen v{P.USBOPS_VERSION} on the MPC "
                          f"(it runs v{self.link.version}): copy duncehat/build/MIDISCR.WAV to the card")
            return
        if self.link.recording:
            self.say.emit("USB: the MPC is recording, stop it first")
            return
        self.busy = True
        self._tried_load = 0
        self.changed.emit()
        self.link.usb_op(P.UOP_STATUS, "usb:status")

    def _done(self, text, ok=True):
        self.busy = False
        self._step = None
        self.timer.stop()
        self.say.emit(text)
        if ok:
            self.logged.emit(text)
        self.changed.emit()

    def _reply(self, tag, d):
        if tag == "usb:exit":
            self._unlock()                             # the MPC has the card (or refused): let Windows have it back
        if d.get("timeout"):
            self._done("USB: no answer from the MPC (is MIDI Screen v16 loaded?)", ok=False)
            return
        st, flags = d.get("status"), d.get("flags", 0)
        on = bool(flags & P.USB_F_ON)
        if tag == "usb:status":
            self.on = on
            if on:
                self._to_mpc()
            elif not flags & P.USB_F_LOADPAGE:
                # the MPC needs 0.1 .. 1.5 s to show LOAD (HW 2026-12-23): ask again every 0.5 s, up to 4 s
                if self._tried_load >= 8:
                    self._done("USB: the MPC didn't go to the LOAD page (is a popup open? press CANCEL)", ok=False)
                    return
                if not self._tried_load:
                    self.link.select_mode(1)               # MODE + PAD 2 = LOAD
                    self.link.sent.emit("MODE + PAD 2 (LOAD)")
                self._tried_load += 1
                QTimer.singleShot(500, lambda: self.link.usb_op(P.UOP_STATUS, "usb:status"))
            else:
                self.link.usb_op(P.UOP_ENTER, "usb:enter")
        elif tag == "usb:enter":
            if st != 0:
                self._done("USB: " + P.USB_STATUS.get(st, f"status {st}"), ok=False)
                return
            self.on = True
            self.fake_drive = self.link.demo
            self._wait("mount")
        elif tag == "usb:exit":
            if st != 0:
                self._done("USB: " + P.USB_STATUS.get(st, f"status {st}"), ok=False)
                return
            self.on = False
            self._done("USB: card back on the MPC (LOAD page, cable still in)")

    def _to_mpc(self):
        self.drive = self._drive()
        if self.drive:
            self.say.emit(f"USB: releasing {self.drive[:2]} in Windows…")
            self._wait("lock")                         # try the lock now and every POLL_MS (Explorer lets go late)
            self._poll()
        else:                                          # nothing mounted on this PC: safe to give the card back
            self.link.usb_op(P.UOP_EXIT, "usb:exit")

    def _wait(self, step):
        self._step = step
        self._t = 0.0
        self.timer.start(self.POLL_MS)

    def _poll(self):
        self._t += self.POLL_MS / 1000
        drive = self._drive()
        if self._step == "mount":
            if drive:
                self.drive = drive
                self._done(f"USB: the MPC's card is drive {drive[:2]} on this PC")
            elif self._t > self.DRIVE_WAIT:
                self._done("USB: the MPC is in USB mode, but no drive showed up in Windows (cable in?)", ok=False)
        elif self._step == "lock":
            if self._lock(self.drive):                 # locked + dismounted: nothing here can write to it now
                self.timer.stop()
                self._step = None
                self.link.usb_op(P.UOP_EXIT, "usb:exit")
            elif self._t > self.LOCK_WAIT:
                self._done(f"USB: Windows wouldn't let go of {self.drive[:2]} (a file still open on it? "
                           f"error {self._err}). The MPC keeps the USB mode, nothing changed.", ok=False)


class UsbButton(QPushButton):
    def __init__(self, ctl):
        super().__init__(ctl.label())
        self.ctl = ctl
        self.setObjectName("usbBtn")
        self.setFocusPolicy(Qt.NoFocus)
        self.setToolTip(ctl.tip())
        self.clicked.connect(ctl.click)
        ctl.changed.connect(lambda: self.setText(ctl.label()))
