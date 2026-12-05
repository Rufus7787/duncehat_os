"""
lcd.py - the 2x16 character LCD: cyan backlight, navy 5x7 dots, faint unlit dots, solid block cursor.
Used by the MPC-mode panel and by the mirror in advanced mode.
"""
from PySide6.QtCore import Qt, QRectF, QTimer, Signal
from PySide6.QtGui import QPainter, QLinearGradient, QRadialGradient, QBrush, QColor, QPen
from PySide6.QtWidgets import QWidget

import lcdfont
from theme import qc

BOOT_TEXT = "  duncehat  OS  " + "  waiting  MPC  "


class LcdState:
    def __init__(self):
        self.codes = [ord(c) for c in BOOT_TEXT]
        self.cursor = -1
        self.blink = True

    def set(self, codes, cursor):
        codes = list(codes)[:32] + [32] * max(0, 32 - len(codes))
        if codes == self.codes and cursor == self.cursor:
            return False
        self.codes, self.cursor, self.blink = codes, cursor, True
        return True

    def text(self):
        return "".join(lcdfont.char_for_code(c)[0] for c in self.codes)


def paint_lcd(p, glass, state, lit=True):
    """Draw the glass (backlight) and the 32 characters inside 'glass' (QRectF, painter units)."""
    p.save()
    p.setPen(Qt.NoPen)
    if lit:
        g = QLinearGradient(glass.topLeft(), glass.bottomLeft())
        g.setColorAt(0, qc("lcd_top"))
        g.setColorAt(1, qc("lcd_bot"))
        p.setBrush(QBrush(g))
    else:
        p.setBrush(QColor("#5a6a5c"))
    p.drawRoundedRect(glass, glass.height() * 0.03, glass.height() * 0.03)
    if lit:   # blue bleed at the edges of the glass, like the backlight in the dark photo
        edge = QPen(qc("lcd_edge", 150), glass.height() * 0.05)
        p.setPen(edge)
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(glass.adjusted(0.5, 0.5, -0.5, -0.5), glass.height() * 0.03, glass.height() * 0.03)
        p.setPen(Qt.NoPen)

    # 16 cells x (5 dots + 1 gap) = 96 dots wide; 2 rows x 7 + 2 gap = 16 dots high
    pad_x, pad_y = glass.width() * 0.045, glass.height() * 0.16
    dot = min((glass.width() - 2 * pad_x) / 96.0, (glass.height() - 2 * pad_y) / 16.0)
    x0 = glass.left() + (glass.width() - 96 * dot) / 2
    y0 = glass.top() + (glass.height() - 16 * dot) / 2
    size = dot * 0.84
    on, off = qc("dot_on"), qc("dot_off" if lit else "#56685a")
    if not lit:
        on = QColor("#1e2a20")
    for row in range(2):
        for col in range(16):
            i = row * 16 + col
            code = state.codes[i] if i < len(state.codes) else 32
            ch = lcdfont.char_for_code(code)[0]
            rows = lcdfont.glyph(ch)
            x, y = x0 + col * 6 * dot, y0 + row * 9 * dot
            cursor = i == state.cursor and state.blink
            for ry in range(7):
                bits = 0x1F if cursor else rows[ry]
                for rx in range(5):
                    lit_dot = (bits >> (4 - rx)) & 1
                    p.fillRect(QRectF(x + rx * dot, y + ry * dot, size, size), on if lit_dot else off)
    # glass sheen
    sheen = QLinearGradient(glass.topLeft(), glass.bottomRight())
    sheen.setColorAt(0, QColor(255, 255, 255, 40))
    sheen.setColorAt(0.45, QColor(255, 255, 255, 0))
    p.fillRect(glass, QBrush(sheen))
    p.restore()


class LcdWidget(QWidget):
    """Stand-alone LCD (advanced mode mirror). Scroll on it = DATA wheel."""
    wheel_turned = Signal(int)

    def __init__(self, state=None, parent=None):
        super().__init__(parent)
        self.state = state or LcdState()
        self.setMinimumSize(240, 60)
        t = QTimer(self)
        t.timeout.connect(self._blink)
        t.start(450)

    def _blink(self):
        if self.state.cursor >= 0:
            self.state.blink = not self.state.blink
            self.update()

    def set_display(self, codes, cursor):
        if self.state.set(codes, cursor):
            self.update()

    def heightForWidth(self, w):
        return int(w / 4.4)

    def wheelEvent(self, e):
        self.wheel_turned.emit(1 if e.angleDelta().y() > 0 else -1)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        w = min(r.width(), r.height() * 4.4)
        h = w / 4.4
        frame = QRectF(r.center().x() - w / 2, r.center().y() - h / 2, w, h)
        p.setPen(Qt.NoPen)
        p.setBrush(qc("window"))
        p.drawRoundedRect(frame, 6, 6)
        paint_lcd(p, frame.adjusted(w * 0.03, h * 0.1, -w * 0.03, -h * 0.1), self.state)
