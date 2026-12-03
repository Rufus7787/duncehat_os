"""
MPC500 MIDI test tool (duncehatOS, step 1)

Install once:   pip install mido python-rtmidi

Usage:
  python midi_test.py list                 show MIDI ports
  python midi_test.py monitor              print everything the MPC sends (Ctrl+C to stop)
  python midi_test.py identity             send Identity Request, wait 3 s for a reply
  python midi_test.py note CH NOTE         play a note on channel CH (1-16), e.g. note 2 37
                                           (soft thru bug test: receive ch 1, send on ch 2)

Port: by default the first port with "U2MIDI" in its name; override with --port "name".
"""
import sys
import time
import mido


def pick(names, wanted):
    if wanted:
        for n in names:
            if wanted.lower() in n.lower():
                return n
        sys.exit(f"Port '{wanted}' not found. Ports: {names}")
    for n in names:
        if "u2midi" in n.lower():
            return n
    if not names:
        sys.exit("No MIDI ports found. Is the cable plugged in?")
    return names[0]


def fmt(msg):
    if msg.type == "sysex":
        return "SysEx: F0 " + " ".join(f"{b:02X}" for b in msg.data) + " F7"
    if msg.type in ("note_on", "note_off"):
        return f"{msg.type:8} ch {msg.channel + 1:2}  note {msg.note:3}  vel {msg.velocity}"
    return str(msg)


def main():
    args = sys.argv[1:]
    port = None
    if "--port" in args:
        i = args.index("--port")
        port = args[i + 1]
        del args[i:i + 2]
    cmd = args[0] if args else "list"

    if cmd == "list":
        print("Inputs: ", mido.get_input_names())
        print("Outputs:", mido.get_output_names())
        return

    if cmd == "monitor":
        name = pick(mido.get_input_names(), port)
        print(f"Listening on {name} (Ctrl+C to stop). Hit some pads!")
        with mido.open_input(name) as inp:
            try:
                # poll instead of a blocking read: on Windows a blocking read ignores Ctrl+C
                while True:
                    for msg in inp.iter_pending():
                        if msg.type == "clock":
                            continue  # F8 floods the screen; remove this line to see clock
                        print(fmt(msg))
                    time.sleep(0.005)
            except KeyboardInterrupt:
                print("Stopped.")

    elif cmd == "identity":
        iname = pick(mido.get_input_names(), port)
        oname = pick(mido.get_output_names(), port)
        with mido.open_input(iname) as inp, mido.open_output(oname) as out:
            out.send(mido.Message("sysex", data=[0x7E, 0x7F, 0x06, 0x01]))
            print("Sent F0 7E 7F 06 01 F7, waiting 3 s...")
            end, got = time.time() + 3, False
            while time.time() < end:
                for msg in inp.iter_pending():
                    if msg.type == "sysex":
                        print("Reply:", fmt(msg))
                        got = True
                time.sleep(0.01)
            if not got:
                print("No reply: the MPC has no Identity handler (useful to know!).")

    elif cmd == "note":
        ch, note = int(args[1]), int(args[2])
        oname = pick(mido.get_output_names(), port)
        with mido.open_output(oname) as out:
            out.send(mido.Message("note_on", channel=ch - 1, note=note, velocity=100))
            time.sleep(0.3)
            out.send(mido.Message("note_off", channel=ch - 1, note=note))
        print(f"Sent note {note} on channel {ch}")

    else:
        print(__doc__)


if __name__ == "__main__":
    main()
