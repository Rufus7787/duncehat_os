"""
lcdfont.py - 5x7 dot-matrix font, in the style of character LCDs like the MPC500's.

Each glyph is 7 rows; every row is a 5-bit number, bit 4 = leftmost dot.
Example 'A':  0E = .###.   11 = #...#   1F = #####
"""

_RAW = {
    " ": "00 00 00 00 00 00 00", "!": "04 04 04 04 04 00 04", '"': "0A 0A 0A 00 00 00 00",
    "#": "0A 0A 1F 0A 1F 0A 0A", "$": "04 0F 14 0E 05 1E 04", "%": "18 19 02 04 08 13 03",
    "&": "0C 12 14 08 15 12 0D", "'": "0C 04 08 00 00 00 00", "(": "02 04 08 08 08 04 02",
    ")": "08 04 02 02 02 04 08", "*": "00 04 15 0E 15 04 00", "+": "00 04 04 1F 04 04 00",
    ",": "00 00 00 00 0C 04 08", "-": "00 00 00 1F 00 00 00", ".": "00 00 00 00 00 0C 0C",
    "/": "00 01 02 04 08 10 00",
    "0": "0E 11 13 15 19 11 0E", "1": "04 0C 04 04 04 04 0E", "2": "0E 11 01 02 04 08 1F",
    "3": "1F 02 04 02 01 11 0E", "4": "02 06 0A 12 1F 02 02", "5": "1F 10 1E 01 01 11 0E",
    "6": "06 08 10 1E 11 11 0E", "7": "1F 01 02 04 08 08 08", "8": "0E 11 11 0E 11 11 0E",
    "9": "0E 11 11 0F 01 02 0C",
    ":": "00 0C 0C 00 0C 0C 00", ";": "00 0C 0C 00 0C 04 08", "<": "02 04 08 10 08 04 02",
    "=": "00 00 1F 00 1F 00 00", ">": "08 04 02 01 02 04 08", "?": "0E 11 01 02 04 00 04",
    "@": "0E 11 01 0D 15 15 0E",
    "A": "0E 11 11 11 1F 11 11", "B": "1E 11 11 1E 11 11 1E", "C": "0E 11 10 10 10 11 0E",
    "D": "1C 12 11 11 11 12 1C", "E": "1F 10 10 1E 10 10 1F", "F": "1F 10 10 1E 10 10 10",
    "G": "0E 11 10 17 11 11 0F", "H": "11 11 11 1F 11 11 11", "I": "0E 04 04 04 04 04 0E",
    "J": "07 02 02 02 02 12 0C", "K": "11 12 14 18 14 12 11", "L": "10 10 10 10 10 10 1F",
    "M": "11 1B 15 15 11 11 11", "N": "11 11 19 15 13 11 11", "O": "0E 11 11 11 11 11 0E",
    "P": "1E 11 11 1E 10 10 10", "Q": "0E 11 11 11 15 12 0D", "R": "1E 11 11 1E 14 12 11",
    "S": "0F 10 10 0E 01 01 1E", "T": "1F 04 04 04 04 04 04", "U": "11 11 11 11 11 11 0E",
    "V": "11 11 11 11 11 0A 04", "W": "11 11 11 15 15 15 0A", "X": "11 11 0A 04 0A 11 11",
    "Y": "11 11 11 0A 04 04 04", "Z": "1F 01 02 04 08 10 1F",
    "[": "0E 08 08 08 08 08 0E", "\\": "00 10 08 04 02 01 00", "]": "0E 02 02 02 02 02 0E",
    "^": "04 0A 11 00 00 00 00", "_": "00 00 00 00 00 00 1F", "`": "08 04 02 00 00 00 00",
    "a": "00 00 0E 01 0F 11 0F", "b": "10 10 16 19 11 11 1E", "c": "00 00 0E 10 10 11 0E",
    "d": "01 01 0D 13 11 11 0F", "e": "00 00 0E 11 1F 10 0E", "f": "06 09 08 1C 08 08 08",
    "g": "00 0F 11 11 0F 01 0E", "h": "10 10 16 19 11 11 11", "i": "04 00 0C 04 04 04 0E",
    "j": "02 00 06 02 02 12 0C", "k": "10 10 12 14 18 14 12", "l": "0C 04 04 04 04 04 0E",
    "m": "00 00 1A 15 15 11 11", "n": "00 00 16 19 11 11 11", "o": "00 00 0E 11 11 11 0E",
    "p": "00 00 1E 11 1E 10 10", "q": "00 00 0D 13 0F 01 01", "r": "00 00 16 19 10 10 10",
    "s": "00 00 0E 10 0E 01 1E", "t": "08 08 1C 08 08 09 06", "u": "00 00 11 11 11 13 0D",
    "v": "00 00 11 11 11 0A 04", "w": "00 00 11 11 15 15 0A", "x": "00 00 11 0A 04 0A 11",
    "y": "00 00 11 11 0F 01 0E", "z": "00 00 1F 02 04 08 1F",
    "{": "02 04 04 08 04 04 02", "|": "04 04 04 04 04 04 04", "}": "08 04 04 02 04 04 08",
    "~": "00 00 08 15 02 00 00",
    "♩": "02 02 02 02 0E 1E 0C",   # quarter note: the MPC's tempo symbol (custom CGRAM character)
    "█": "1F 1F 1F 1F 1F 1F 1F",   # 0xFF in the HD44780 ROM: full block (Grid Seq hits, cursor)
    "→": "00 04 02 1F 02 04 00",   # 0x7E in the HD44780 A00 ROM
    "←": "00 04 08 1F 08 04 00",   # 0x7F
    "▫": "1F 11 11 11 11 11 1F",   # outline box (Grid Seq cursor on an empty step, CGRAM 6)
    "▪": "00 0E 0E 0E 0E 0E 00",   # small block (Grid Seq hit, CGRAM 7)
}

GLYPHS = {ch: [int(h, 16) for h in rows.split()] for ch, rows in _RAW.items()}


def glyph(ch):
    """7 row-bitmasks for a character; unknown characters show as '?'."""
    return GLYPHS.get(ch, GLYPHS["?"])


# MPC character codes -> glyph. ASCII is ASCII; the rest comes from the HD44780 ROM and the OS's custom characters.
# Codes below 0x20 are CGRAM characters the OS draws itself. 0x01 = the tempo note on the MAIN screen
# (HW 2026-12-23: real MPC, '001.01 ♩:120.0 A'). Any other unknown low code is drawn as '?' and reported once.
CODE_MAP = {0x01: "♩", 0x7E: "→", 0x7F: "←", 0xFF: "█", 0x06: "▫", 0x07: "▪", 0x0E: "▪", 0x16: "▫"}


def char_for_code(code):
    """MPC LCD code -> character for the dot font (and whether the code is unconfirmed)."""
    if code in CODE_MAP:
        return CODE_MAP[code], False
    if 32 <= code < 127:
        return chr(code), False
    if code < 32:
        return "?", True
    return "?", True
