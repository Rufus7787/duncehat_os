"""
protocol.py - decoder for the Open500 link messages (SysEx F0 7D ...).

Pure Python, no MIDI and no GUI: give it msg.data from mido (F0/F7 already stripped)
and it returns a dict, or None if it's not something we understand yet.
Source: Open500 docs/PROTOCOL.md, section 3 ("legacy" messages, tested on hardware).

    data[0] = 0x7D  Open500's manufacturer ID ("non-commercial")
    data[1] = command
"""

OPEN500 = 0x7D
DISPLAY, WAVE, TRIM = 0x01, 0x02, 0x03


def num7(data, i, n):
    """Number spread over n bytes of 7 bits, little-endian (lowest byte first).
    MIDI data bytes only have 7 bits, so big numbers get chopped into 7-bit pieces."""
    v = 0
    for k in range(n - 1, -1, -1):
        v = v * 128 + data[i + k]
    return v


def lcd_text(codes):
    """MPC character codes -> text. Codes outside normal ASCII become '?' (to be mapped later, e.g. the tempo note)."""
    return "".join(chr(b) if 32 <= b < 127 else "?" for b in codes)


def decode(data):
    if len(data) < 2 or data[0] != OPEN500:
        return None
    cmd, n = data[1], len(data)

    # F0 7D 01 seq cursor+1 <32 chars> F7
    if cmd == DISPLAY and n == 36:
        return {"type": "display", "seq": data[2], "cursor": data[3] - 1,
                "codes": list(data[4:36]), "text": lcd_text(data[4:36])}

    # F0 7D 02 sig chunk <32 peaks> F7   -> 8 chunks x 32 = 256 waveform columns, peak 0..127
    if cmd == WAVE and n == 36:
        return {"type": "wave", "sig": data[2], "chunk": data[3], "peaks": list(data[4:36])}

    # F0 7D 03 sig len(5) start(5) end(5) F7   -> positions in sample frames
    if cmd == TRIM and n == 18:
        return {"type": "trim", "sig": data[2],
                "length": num7(data, 3, 5), "start": num7(data, 8, 5), "end": num7(data, 13, 5)}

    return None
