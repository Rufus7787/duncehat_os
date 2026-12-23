"""
usb_probe.py - test MIDI Screen v16 USB_OP on the real MPC (LOAD page USB mode on / off without pulling the cable).

    python usb_probe.py status     what the MPC says: USB on?, cable bit, LOAD page open?, LOAD function
    python usb_probe.py enter      LOAD page: Type -> USB (the card goes to the PC)
    python usb_probe.py exit       Type -> Load: USB stop + card back to the MPC.  EJECT THE DRIVE IN WINDOWS FIRST!

Close duncehat.py first (one MIDI user). Needs MIDISCR.WAV v16 on the MPC.
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from seq_probe import MidiPeek, P             # noqa: E402  (P = the app's protocol.py)


def ask(mpc, body, want, timeout=3.0):
    mpc.out.send(mpc.mido.Message("sysex", data=body))
    t_end = time.time() + timeout
    while time.time() < t_end:
        for m in mpc.inp.iter_pending():
            if m.type == "sysex":
                d = P.decode(m.data)
                if d and d.get("cmd") == want and d.get("id") == body[2]:
                    return d
        time.sleep(0.002)
    return None


def main():
    what = (sys.argv[1:] or ["status"])[0].lower()
    op = {"status": P.UOP_STATUS, "enter": P.UOP_ENTER, "exit": P.UOP_EXIT}.get(what)
    if op is None:
        sys.exit(__doc__)
    mpc = MidiPeek()
    pong = ask(mpc, P.encode_ping(1), P.PONG, 1.0)
    print("PING: " + (f"MIDI Screen v{pong['version']} answers on this page" if pong
                      else "no reply (MIDI Screen not running on this page?)"))
    if op == P.UOP_EXIT:
        if input("Did you eject the MPC drive in Windows (Safely remove)? Type yes: ").strip().lower() != "yes":
            sys.exit("Not sent.")
    d = ask(mpc, P.encode_usb_op(2, op), P.USB_OP_R)
    if not d:
        sys.exit("No USB_OP reply (MIDI Screen older than v16, or not running on this page).")
    f = d["flags"]
    mode = P.LS_MODES[d["mode"]] if d["mode"] < len(P.LS_MODES) else d["mode"]
    print(f"{what}: {P.USB_STATUS.get(d['status'], d['status'])}")
    print(f"  USB on: {bool(f & P.USB_F_ON)}   cable bit: {bool(f & P.USB_F_CABLE)}   "
          f"LOAD page open: {bool(f & P.USB_F_LOADPAGE)}   LOAD function: {mode}")


if __name__ == "__main__":
    main()
