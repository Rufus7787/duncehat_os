"""
duncehat_gui.py - duncehatOS desktop app, step 2: LCD + waveform in a real window.

    pip install PySide6 mido python-rtmidi
    python duncehat_gui.py
    python duncehat_gui.py --demo     no MPC needed: fake data, to play with the look

Read-only for now: it listens to Open500's MIDI Screen (DISPLAY, WAVE, TRIM).
Close screen.html / lcd_mirror.py first: only one program can use the MIDI port.
Look: styled after the MPC500 hardware (black chassis, blue backlit 5x7 LCD, white/yellow panel labels).
"""
import sys
import math
import time

from PySide6.QtCore import Qt, QThread, Signal, QRectF, QPointF, QTimer
from PySide6.QtGui import QPainter, QColor, QFont, QPen, QLinearGradient, QBrush
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QHBoxLayout, QMainWindow

import protocol
import lcdfont

PORT_HINT = "u2midi"

# ------------------------------------------------------------------ colours, taken from the hardware
C = {
    "body":       "#0b0c10",   # chassis: black with a cold blue sheen
    "body_hi":    "#161a24",
    "bezel":      "#04050a",   # frame around the LCD
    "edge":       "#252a36",
    "lcd_top":    "#a4f4ff",   # cyan backlight, gradient
    "lcd_bot":    "#74d9f6",
    "dot_on":     "#1830c6",   # lit pixel = dark blue
    "dot_off":    "#8fe6fb",   # unlit pixel, just visible on the glass
    "dot_dim":    "#5f8fe4",   # half-lit (waveform outside start/end)
    "label":      "#ececec",   # white panel print
    "label_fn":   "#e6c84a",   # yellow function print (TRIM, LOAD, MODE...)
    "label_num":  "#6cbf3c",   # small green numbers / NUMERIC
    "silver_hi":  "#f2f2f2",   # logo
    "silver_lo":  "#9a9ca3",
    "led_on":     "#b6ff3c",   # PLAY LED yellow-green
    "led_off":    "#26301c",
    "led_red":    "#ff3326",   # REC LED
    "grey":       "#8d909a",
}


def panel_font(size, bold=True):
    """Small sans-serif caps, like the print on the MPC."""
    f = QFont("Arial Narrow")
    f.setStyleHint(QFont.SansSerif)
    f.setPixelSize(size)
    f.setBold(bold)
    f.setStretch(QFont.SemiCondensed)
    f.setLetterSpacing(QFont.AbsoluteSpacing, 0.3)
    return f


def draw_lcd_glass(p, r):
    """Black bezel + blue backlit glass. Returns the glass rect."""
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(C["bezel"]))
    p.drawRoundedRect(r, 6, 6)
    g = r.adjusted(10, 10, -10, -10)
    grad = QLinearGradient(g.topLeft(), g.bottomLeft())
    grad.setColorAt(0, QColor(C["lcd_top"]))
    grad.setColorAt(1, QColor(C["lcd_bot"]))
    p.setBrush(QBrush(grad))
    p.drawRect(g)
    return g


def draw_dot_text(p, text, x, y, dot, colour_on, colour_off=None, gap=None):
    """Draw text in the 5x7 font. dot = size of one pixel. Returns the x after the text."""
    gap = dot * 0.18 if gap is None else gap
    for ch in text:
        rows = lcdfont.glyph(ch)
        for ry in range(7):
            for rx in range(5):
                on = rows[ry] >> (4 - rx) & 1
                if on or colour_off:
                    p.fillRect(QRectF(x + rx * dot, y + ry * dot, dot - gap, dot - gap),
                               QColor(colour_on if on else colour_off))
        x += 6 * dot
    return x


# ------------------------------------------------------------------ MIDI in a background thread
class MidiReader(QThread):
    """Polls the MIDI port and sends every decoded Open500 message to the GUI thread."""
    message = Signal(dict)
    status = Signal(str)

    def run(self):
        import mido
        names = mido.get_input_names()
        name = next((n for n in names if PORT_HINT in n.lower()), None)
        if not name:
            self.status.emit(f"no U2MIDI found ({names})")
            return
        try:
            inp = mido.open_input(name)
        except Exception as e:
            self.status.emit(f"{name} busy? close screen.html / lcd_mirror.py ({e})")
            return
        self.status.emit(f"{name} · waiting for MPC500...")
        with inp:
            while not self.isInterruptionRequested():
                for msg in inp.iter_pending():
                    if msg.type == "sysex":
                        d = protocol.decode(msg.data)
                        if d:
                            self.message.emit(d)
                time.sleep(0.003)


class DemoReader(QThread):
    """Fake MPC: lets you work on the look without the hardware."""
    message = Signal(dict)
    status = Signal(str)

    def run(self):
        self.status.emit("DEMO mode · fake data")
        seq, t = 0, 0.0
        peaks = [int(min(127, abs(math.sin(i / 7.0)) * 120 * math.exp(-i / 140) + 6)) for i in range(256)]
        for c in range(8):
            self.message.emit({"type": "wave", "sig": 1, "chunk": c, "peaks": peaks[c * 32:(c + 1) * 32]})
            time.sleep(0.15)
        while not self.isInterruptionRequested():
            t += 0.1
            seq = (seq + 1) % 128
            bar = 1 + int(t) % 8
            text = f"{bar:03d}.03 \u2669:160.8 A" + "Sq:1 -Sequence14"
            self.message.emit({"type": "display", "seq": seq, "cursor": 16 + 4,
                               "codes": [ord(c) for c in text[:32]], "text": text[:32]})
            s = int(800 + 600 * math.sin(t / 2))
            self.message.emit({"type": "trim", "sig": 1, "length": 5487, "start": max(0, s), "end": 4600})
            time.sleep(0.1)


# ------------------------------------------------------------------ widgets
class Lcd(QWidget):
    """The 2x16 character display: every character is a 5x7 grid of dots, like the real one."""

    def __init__(self):
        super().__init__()
        self.text = "  duncehatOS    " + "  waiting...    "
        self.cursor = -1
        self.blink = True
        self.setMinimumHeight(150)
        t = QTimer(self)
        t.timeout.connect(self._blink)
        t.start(500)

    def _blink(self):
        if self.cursor >= 0:
            self.blink = not self.blink
            self.update()

    def set_display(self, text, cursor):
        if text == self.text and cursor == self.cursor:
            return                              # resend with no change (see seq notes): no redraw
        self.text, self.cursor, self.blink = text, cursor, True
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        g = draw_lcd_glass(p, QRectF(self.rect()).adjusted(2, 2, -2, -2))
        p.setRenderHint(QPainter.Antialiasing, False)

        # 16 cells of 5 dots + 1 dot gap = 96 dots wide; 2 rows of 7 + 2 gap = 16 dots high
        dot = min((g.width() - 24) / 96, (g.height() - 20) / 16)
        x0 = g.left() + (g.width() - 96 * dot) / 2
        y0 = g.top() + (g.height() - 16 * dot) / 2
        for row in range(2):
            for col in range(16):
                i = row * 16 + col
                ch = self.text[i] if i < len(self.text) else " "
                x, y = x0 + col * 6 * dot, y0 + row * 9 * dot
                if i == self.cursor and self.blink:      # block cursor: all 35 dots lit, like the real one
                    for ry in range(7):
                        for rx in range(5):
                            p.fillRect(QRectF(x + rx * dot, y + ry * dot, dot * 0.82, dot * 0.82), QColor(C["dot_on"]))
                else:
                    draw_dot_text(p, ch, x, y, dot, C["dot_on"], C["dot_off"])


class SampleScreen(QWidget):
    """Waveform on a second 'LCD': 256 columns from WAVE, start/end from TRIM."""

    def __init__(self):
        super().__init__()
        self.sig = None
        self.peaks = [0] * 256
        self.have = [False] * 8
        self.trim = None
        self.setMinimumHeight(250)

    def _new_sample(self, sig):
        if sig != self.sig:                     # other sample selected: forget the old one
            self.sig, self.peaks, self.have, self.trim = sig, [0] * 256, [False] * 8, None

    def on_wave(self, d):
        self._new_sample(d["sig"])
        c = d["chunk"]
        if 0 <= c < 8:
            self.peaks[c * 32:(c + 1) * 32] = d["peaks"]
            self.have[c] = True
        self.update()

    def on_trim(self, d):
        self._new_sample(d["sig"])
        self.trim = d
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        g = draw_lcd_glass(p, QRectF(self.rect()).adjusted(2, 2, -2, -2))
        p.setRenderHint(QPainter.Antialiasing, False)

        small = max(2.0, g.height() / 90)       # dot size of the small text rows
        text_h = 7 * small
        wave = g.adjusted(14, 14 + text_h + 8, -14, -(14 + text_h + 8))
        mid = wave.center().y()
        col_w = wave.width() / 256
        seg = max(3.0, col_w)                   # vertical pixel steps, so bars look like LCD pixels

        x0 = x1 = None
        if self.trim and self.trim["length"]:
            L = self.trim["length"]
            x0 = wave.left() + wave.width() * self.trim["start"] / L
            x1 = wave.left() + wave.width() * self.trim["end"] / L

        half = wave.height() / 2
        for c in range(256):
            x = wave.left() + c * col_w
            if not self.have[c // 32]:
                p.fillRect(QRectF(x, mid - 1, col_w * 0.7, 2), QColor(C["dot_off"]))
                continue
            steps = int(self.peaks[c] / 127 * half / seg)
            inside = x0 is None or x0 <= x <= x1
            colour = QColor(C["dot_on"] if inside else C["dot_dim"])
            for k in range(-steps, steps + 1):
                p.fillRect(QRectF(x, mid + k * seg - seg / 2, col_w * 0.72, seg * 0.75), colour)

        # start / end markers: dotted lines, labels in the dot font
        if x0 is not None:
            for x, label in ((x0, "START"), (x1, "END")):
                yy = wave.top()
                while yy < wave.bottom():
                    p.fillRect(QRectF(x, yy, max(2.0, small * 0.8), small * 0.8), QColor(C["dot_on"]))
                    yy += small * 2
                lx = x + small * 2 if label == "START" else x - small * 2 - len(label) * 6 * small
                draw_dot_text(p, label, lx, g.top() + 12, small, C["dot_on"])

        # bottom row: numbers, like an MPC parameter line
        if self.trim:
            t = self.trim
            line = f"St:{t['start']:<7} End:{t['end']:<7} Len:{t['length']}"
        else:
            line = "No sample data"
        draw_dot_text(p, line, g.left() + 14, g.bottom() - 12 - text_h, small, C["dot_on"])


class PanelLabel(QWidget):
    """'PAD 5  TRIM' style heading: white print, yellow function name, small green number."""

    def __init__(self, white, yellow="", green=""):
        super().__init__()
        self.white, self.yellow, self.green = white, yellow, green
        self.setFixedHeight(20)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setFont(panel_font(11))
        x = 4
        for text, colour in ((self.white, C["label"]), (self.yellow, C["label_fn"]), (self.green, C["label_num"])):
            if not text:
                continue
            p.setPen(QColor(colour))
            p.drawText(QPointF(x, 15), text)
            x += p.fontMetrics().horizontalAdvance(text) + 10


class StatusBar(QWidget):
    """LED + small grey print at the bottom, like the indicator LEDs on the MPC."""

    def __init__(self):
        super().__init__()
        self.text, self.state = "starting", "off"     # off / on / error
        self.setFixedHeight(24)

    def set(self, text, state=None):
        self.text = text
        if state:
            self.state = state
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        colour = {"on": C["led_on"], "error": C["led_red"]}.get(self.state, C["led_off"])
        if self.state == "on":                         # soft glow
            glow = QColor(colour)
            glow.setAlpha(70)
            p.setBrush(glow)
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(12, 12), 8, 8)
        p.setBrush(QColor(colour))
        p.setPen(QPen(QColor("#000"), 1))
        p.drawEllipse(QPointF(12, 12), 4.5, 4.5)
        p.setPen(QColor(C["grey"]))
        p.setFont(panel_font(10))
        p.drawText(QPointF(26, 16), self.text.upper())


class Chassis(QWidget):
    """Black body with a cold top-light, and the duncehatOS logo in the bottom-left corner."""

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        grad = QLinearGradient(0, 0, 0, self.height())
        grad.setColorAt(0, QColor(C["body_hi"]))
        grad.setColorAt(0.35, QColor(C["body"]))
        grad.setColorAt(1, QColor(C["body"]))
        p.setBrush(QBrush(grad))
        p.setPen(QPen(QColor(C["edge"]), 2))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 14, 14)
        draw_logo(p, 30, self.height() - 16)


def draw_logo(p, x, base):
    """duncehatOS logo: heavy silver word + small boxed 'os' badge with a hat on it.
    Same idea as a classic hardware brand mark (bold word over a boxed sub-word), our own design."""
    word = QFont("Arial Black")
    word.setStyleHint(QFont.SansSerif)
    word.setWeight(QFont.Black)
    word.setPixelSize(30)
    word.setLetterSpacing(QFont.AbsoluteSpacing, -0.5)
    p.setFont(word)
    fm = p.fontMetrics()
    w = fm.horizontalAdvance("DUNCEHAT")
    top = base - 34 - fm.ascent()

    silver = QLinearGradient(0, top, 0, top + fm.ascent())
    silver.setColorAt(0, QColor(C["silver_hi"]))
    silver.setColorAt(0.55, QColor("#d0d1d5"))
    silver.setColorAt(1, QColor(C["silver_lo"]))
    p.setPen(QPen(QBrush(silver), 1))
    p.drawText(QPointF(x, top + fm.ascent()), "DUNCEHAT")

    # badge under the word, right-aligned: rounded box with 'os', a little cone (the hat) sitting on it
    badge_font = panel_font(15)
    p.setFont(badge_font)
    bw = p.fontMetrics().horizontalAdvance("os") + 22
    bx, by, bh = x + w - bw, top + fm.ascent() + 14, 20
    p.setPen(QPen(QColor(C["silver_lo"]), 1.5))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(QRectF(bx, by, bw, bh), 4, 4)
    p.setPen(QColor(C["silver_hi"]))
    p.drawText(QRectF(bx, by - 1, bw, bh), Qt.AlignCenter, "os")
    hat_x = bx + 9
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(C["label_fn"]))
    from PySide6.QtGui import QPolygonF
    p.drawPolygon(QPolygonF([QPointF(hat_x - 6, by + 1), QPointF(hat_x + 6, by + 1), QPointF(hat_x + 1, by - 11)]))
    p.setBrush(QColor(C["silver_hi"]))
    p.drawEllipse(QPointF(hat_x + 1, by - 11), 1.8, 1.8)

    # thin rule + small print to the left of the badge
    p.setPen(QPen(QColor(C["silver_lo"]), 1))
    p.drawLine(QPointF(x + 2, by + bh / 2), QPointF(bx - 8, by + bh / 2))
    p.setPen(QColor(C["grey"]))
    p.setFont(panel_font(9))
    p.drawText(QPointF(x + 2, by + bh + 12), "MIDI REMOTE LINK")


# ------------------------------------------------------------------ main window
class MainWindow(QMainWindow):
    def __init__(self, demo=False):
        super().__init__()
        self.setWindowTitle("duncehatOS")
        self.resize(1000, 680)
        self.setStyleSheet("QMainWindow { background: #0b0b0b; }")

        self.lcd = Lcd()
        self.sample = SampleScreen()
        self.status = StatusBar()

        body = Chassis()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(26, 24, 26, 92)
        lay.setSpacing(6)
        lay.addWidget(PanelLabel("DISPLAY"))
        row = QHBoxLayout()
        row.addWidget(self.lcd, 3)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addSpacing(10)
        lay.addWidget(PanelLabel("PAD 5", "TRIM", "5"))
        lay.addWidget(self.sample, 1)
        lay.addWidget(self.status)

        outer = QWidget()
        o = QVBoxLayout(outer)
        o.setContentsMargins(12, 12, 12, 12)
        o.addWidget(body)
        self.setCentralWidget(outer)

        self.count = 0
        self.reader = DemoReader() if demo else MidiReader()
        self.reader.message.connect(self.on_message)
        self.reader.status.connect(self.on_status)
        self.reader.start()

    def on_status(self, text):
        bad = any(w in text for w in ("no U2MIDI", "busy"))
        self.status.set(text, "error" if bad else "off")

    def on_message(self, d):
        self.count += 1
        if d["type"] == "display":
            self.lcd.set_display(d["text"], d["cursor"])
            self.status.set(f"link up  ·  {self.count} messages  ·  seq {d['seq']}", "on")
        elif d["type"] == "wave":
            self.sample.on_wave(d)
        elif d["type"] == "trim":
            self.sample.on_trim(d)

    def closeEvent(self, e):
        self.reader.requestInterruption()
        self.reader.wait(1000)
        super().closeEvent(e)


def main():
    app = QApplication(sys.argv)
    win = MainWindow(demo="--demo" in sys.argv)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
