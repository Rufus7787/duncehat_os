"""
lcd_mirror.py - duncehatOS GUI, step 1: show the MPC500's LCD in the terminal.

Needs Open500 with MIDISCR.WAV loaded (MIDI Screen ON) on the MPC.
Close the browser screen page first: only one program can use the MIDI port.

    python lcd_mirror.py            Ctrl+C to stop
    python lcd_mirror.py --raw      also print the raw bytes of every DISPLAY message
    python lcd_mirror.py --fast     skip the boot animation

Message (Open500 docs/PROTOCOL.md, cmd 01 DISPLAY):
    F0 7D 01 seq cursor+1 <32 characters> F7
    7D     = "non-commercial" manufacturer ID, used by Open500
    01     = DISPLAY
    seq    = counter, goes up with every message
    cursor = position of the blinking cursor + 1 (0 = no cursor)
    32 characters = line 1 (16) + line 2 (16)
mido strips F0 and F7, so msg.data = [7D, 01, seq, cursor+1, 32 chars] = 36 bytes.
"""
import os
import sys
import time
import mido

PORT_HINT = "u2midi"


def decode_display(data):
    """Return (seq, cursor, line1, line2) or None if this isn't a DISPLAY message."""
    if len(data) != 36 or data[0] != 0x7D or data[1] != 0x01:
        return None
    seq = data[2]
    cursor = data[3] - 1                      # -1 = no cursor
    chars = "".join(chr(b) if 32 <= b < 127 else "?" for b in data[4:36])
    return seq, cursor, chars[:16], chars[16:]


def draw(line1, line2, cursor, seq):
    # show the cursor position by wrapping that character in [ ]
    def mark(line, offset):
        if offset <= cursor < offset + 16:
            i = cursor - offset
            return line[:i] + "[" + line[i] + "]" + line[i + 1:]
        return line + "  "
    sys.stdout.write("\x1b[H\x1b[2J")          # clear screen, cursor home
    print("+" + "-" * 20 + "+")
    print("| " + mark(line1, 0)[:18].ljust(18) + " |")
    print("| " + mark(line2, 16)[:18].ljust(18) + " |")
    print("+" + "-" * 20 + "+")
    print(f"seq {seq:3}   (Ctrl+C to stop)")
    sys.stdout.flush()


# ---------------------------------------------------------------- boot sequence
ORANGE, GREEN, RED, DIM, BOLD, RESET = ("\x1b[38;5;208m", "\x1b[32m", "\x1b[31m",
                                        "\x1b[2m", "\x1b[1m", "\x1b[0m")

HAT = r"""
            /\
           /  \
          / D  \
         /  U   \
        /   N    \
       /    C     \
      /     E      \
     /______________\
"""

LOGO = [
    "     _                       _           _   ___  ___ ",
    "  __| |_  _ _ _  __ ___ ___ | |_  __ _ | |_/ _ \\/ __|",
    " / _` | || | ' \\/ _/ -_)___|| ' \\/ _` ||  _| (_) \\__ \\",
    " \\__,_|\\_,_|_||_\\__\\___|    |_||_\\__,_| \\__|\\___/|___/",
]


def slow(text, delay=0.012):
    for ch in text:
        sys.stdout.write(ch)
        sys.stdout.flush()
        time.sleep(delay)
    sys.stdout.write("\n")


def step(label, fast):
    """Print '  label ....' and leave the line open for ok()/fail()."""
    sys.stdout.write(f"  {label} ".ljust(46, "."))
    sys.stdout.flush()
    if not fast:
        time.sleep(0.35)


def ok(extra=""):
    print(f" {GREEN}[ OK ]{RESET} {DIM}{extra}{RESET}")


def fail(extra=""):
    print(f" {RED}[FAIL]{RESET} {extra}")


def boot(fast):
    """Real checks, dressed up. Returns the open input port."""
    os.system("")                              # switches on ANSI colours in older Windows consoles
    sys.stdout.write("\x1b[H\x1b[2J")
    print(ORANGE + HAT + RESET)
    for line in LOGO:
        print(BOLD + ORANGE + line + RESET)
        if not fast:
            time.sleep(0.08)
    print()
    slow(f"{DIM}  duncehatOS link v0.1 :: MPC500 + Open500 :: (c) Rufus Frederiks{RESET}", 0 if fast else 0.01)
    print()

    step("probing MIDI ports", fast)
    names = mido.get_input_names()
    name = next((n for n in names if PORT_HINT in n.lower()), None)
    if not name:
        fail(f"no U2MIDI in {names}")
        sys.exit(1)
    ok(name)

    step("opening port", fast)
    try:
        inp = mido.open_input(name)
    except Exception as e:                    # usually: the browser screen page still has the port
        fail("busy? close screen.html / other MIDI apps")
        sys.exit(f"  {e}")
    ok()

    step("waiting for MPC500 (MIDI Screen ON?)", fast)
    spin, i, t0 = "|/-\\", 0, time.time()
    while True:
        for msg in inp.iter_pending():
            if msg.type == "sysex" and decode_display(msg.data):
                ok(f"link up after {time.time() - t0:.1f} s")
                if not fast:
                    time.sleep(0.4)
                    slow(f"\n  {GREEN}{BOLD}>>> duncehatOS ready. put the hat on.{RESET}", 0.03)
                    time.sleep(1.0)
                inp.pending_first = msg       # don't lose the first screen
                return inp
        sys.stdout.write(spin[i % 4] + "\b")
        sys.stdout.flush()
        i += 1
        time.sleep(0.1)


def main():
    raw = "--raw" in sys.argv
    fast = "--fast" in sys.argv
    inp = boot(fast)

    def show(msg):
        d = decode_display(msg.data)
        if d is None:
            return                              # WAVE, TRIM, VIEW...: later steps
        seq, cursor, l1, l2 = d
        if raw:
            print(" ".join(f"{b:02X}" for b in msg.bytes()))
        else:
            draw(l1, l2, cursor, seq)

    try:
        show(inp.pending_first)
        while True:
            for msg in inp.iter_pending():
                if msg.type == "sysex":
                    show(msg)
            time.sleep(0.005)
    except KeyboardInterrupt:
        print("\nStopped. hat off.")
    finally:
        inp.close()


if __name__ == "__main__":
    main()
