"""
mpc_panel.py - MPC MODE: the MPC500 front panel on screen, every control clickable.

Layout: measured on a straight top-down photo of the MPC500 and drawn in those "photo units" (body ≈ 676 x 462),
then scaled to the window. Colours: from photos of Rufus' own unit (theme.py).
Brand marks are NOT copied: the maker's logo and model wordmark are replaced by the duncehatOS logo.

Mouse
  pads        click = hit (higher on the pad = harder; FULL LEVEL = 127), release = note off
  buttons     press/release like the real ones
  MODE, SHIFT, REC, OVERDUB, ERASE, NOTE REPEAT, NUMERIC, TAP TEMPO
              click = held (yellow ring) until the next control; click again = let go
  DATA wheel  drag around it, or scroll on it (also on the LCD); every detent = one wheel step
  CURSOR      click the four keys
Keyboard (H shows the key stickers on the panel)
  pads 10-12: 1 2 3   pads 7-9: Q W E   pads 4-6: A S D   pads 1-3: Z X C
  arrows = CURSOR · PgUp/PgDn or + / - = DATA wheel · Space = PLAY/STOP · Home = PLAY START
  Enter = DO IT (12 LEVELS) · Esc = CANCEL (FULL LEVEL) / let go of latched keys · Shift (held) = SHIFT
  F1-F4 = PAD BANK A-D · F5 SEQUENCE · F6 TRACK · F7 PARAMS · F8 MODE · F9 REC (hold) · F10 OVERDUB (hold)
  Del = ERASE (hold) · , . = LOCATE < > · M MODE · N NUMERIC · T TAP TEMPO · R NOTE REPEAT · U STATUS
"""
import math
import random
import time

from PySide6.QtCore import Qt, QRectF, QPointF, QTimer, Signal
from PySide6.QtGui import (QPainter, QColor, QPen, QBrush, QLinearGradient, QRadialGradient, QPainterPath,
                           QPixmap, QFont, QPolygonF, QConicalGradient)
from PySide6.QtWidgets import QWidget, QToolTip

from theme import C, qc, panel_font, panel_family
from lcd import LcdState, paint_lcd
from link import nice

BOUNDS = QRectF(33, 143, 731, 474)
BODY = QRectF(45, 153, 707, 453)

PAD_COLS = (175, 278, 381)
PAD_ROWS = (261, 340, 420, 501)       # top row = pads 10-12
PAD_W, PAD_H = 85, 61
PAD_INFO = {                          # pad -> (white top line, yellow function, green number, letters)
    1: ("", "SLIDER", "1", "ABC"), 2: ("", "LOAD", "2", "DEF"), 3: ("", "SAVE", "3", "GHI"),
    4: ("", "RECORD", "4", "JKL"), 5: ("", "TRIM", "5", "MNO"), 6: ("", "PROGRAM", "6", "PQR"),
    7: ("", "MIDI/SYNC", "7", "STU"), 8: ("", "OTHER", "8", "VWX"), 9: ("PLAY ALL", "EFFECT", "9", "YZ"),
    10: ("PLAY LOOP", "SEQ EDIT", "0", "&#-"), 11: ("PLAY TO", "STEP EDIT", "-/+", "()"),
    12: ("PLAY FROM", "SONG", "", "SPACE"),
}
PAD_KEYS = {1: "Z", 2: "X", 3: "C", 4: "A", 5: "S", 6: "D", 7: "Q", 8: "W", 9: "E", 10: "1", 11: "2", 12: "3"}

COLS = (510, 565, 618, 671)           # the four columns of small buttons
SMALL = (30, 13)
# keys that are held while you use another control. Click = held (yellow ring) until the next control, click again = let go.
# MODE: the OS posts "MODE released" only when MODE is switched off (2nd press, or after a pad), and closes the MODE
# screen on it, so a click must not send the release (found on hardware + in the firmware 2026-12-05).
LATCHING = {"SHIFT", "REC", "OVERDUB", "ERASE", "NOTE_REPEAT", "MODE", "NUMERIC", "TAP_TEMPO"}
HOLD_THROUGH_PADS = {"NOTE_REPEAT", "ERASE", "NUMERIC", "TAP_TEMPO"}   # stay held while you play several pads
# MODE is a toggle in the OS (press = on, press again = off); while it is on, pads are sent as keys 0x21 + pad.


class Control:
    def __init__(self, kind, key, rect, style="cream", hint="", tip="", led=None, path=None):
        self.kind, self.key, self.rect, self.style = kind, key, QRectF(*rect) if isinstance(rect, tuple) else rect, style
        self.hint, self.tip, self.led, self.path = hint, tip, led, path

    def contains(self, pt):
        if self.path is not None:
            return self.path.contains(pt)
        if self.kind in ("wheel", "knob"):
            c = self.rect.center()
            return math.hypot(pt.x() - c.x(), pt.y() - c.y()) <= self.rect.width() / 2
        return self.rect.adjusted(-2, -2, 2, 2).contains(pt)


def small_btn(key, col, y, style="cream", hint="", led=None, w=SMALL[0], h=SMALL[1]):
    return Control("button", key, (col - w / 2, y - h / 2, w, h), style, hint, led=led)


def build_controls():
    cs = []
    # pads
    for n in range(1, 13):
        row = 3 - (n - 1) // 3
        col = (n - 1) % 3
        cs.append(Control("pad", n - 1, (PAD_COLS[col], PAD_ROWS[row], PAD_W, PAD_H), "pad", PAD_KEYS[n]))
    # right side
    cs += [
        small_btn("FULL_LEVEL", 616, 284, hint="Esc", led="full_level"),
        small_btn("LEVELS_12", 670, 284, hint="Enter", led="levels12"),
        small_btn("BANK_A", COLS[0], 319, hint="F1"), small_btn("BANK_B", COLS[1], 319, hint="F2"),
        small_btn("BANK_C", COLS[2], 319, hint="F3"), small_btn("BANK_D", COLS[3], 319, hint="F4"),
        small_btn("TAP_TEMPO", COLS[0], 358, "grey", "T"), small_btn("NOTE_REPEAT", COLS[1], 358, "grey", "R"),
        small_btn("TRACK_MUTE", COLS[2], 358, "grey"), small_btn("STATUS", COLS[3], 358, "grey", "U"),
        small_btn("MODE", COLS[0], 397, "cream", "F8/M"), small_btn("TIMING_CORRECT", COLS[1], 397, "grey"),
        small_btn("METRONOME", COLS[2], 397, "grey"), small_btn("NUMERIC", COLS[3], 397, "cream", "N"),
        small_btn("SEQUENCE", COLS[0], 437, "grey", "F5"), small_btn("TRACK", COLS[1], 437, "grey", "F6"),
        small_btn("PARAMS", COLS[2], 437, "grey", "F7"), small_btn("ERASE", COLS[3], 437, "cream", "Del"),
        Control("button", "SHIFT", (500, 466, 24, 19), "shift", "Shift"),
        Control("button", "STEP_BACK", (552, 467, 33, 14), "cream", ","),
        Control("button", "STEP_FWD", (607, 467, 33, 14), "cream", "."),
        Control("button", "PLAY_START", (660, 470, 40, 28), "cream", "Home"),
        Control("button", "REC", (494, 538, 42, 30), "red", "F9", led="rec"),
        Control("button", "OVERDUB", (549, 538, 42, 30), "red", "F10", led="overdub"),
        Control("button", "STOP", (604, 538, 42, 30), "cream", "Space"),
        Control("button", "PLAY", (660, 538, 44, 30), "cream", "Space", led="play"),
        Control("wheel", "DATA", (485, 180, 100, 100), "wheel", "PgUp/PgDn"),
        Control("button", "QLINK_AFTER", (107, 380, 36, 13), "cream", "", led="qlink"),
        Control("knob", "MAIN VOLUME", (98, 195, 54, 54), "knob",
                tip="MAIN VOLUME is an analog knob: it can only be turned on the MPC itself."),
        Control("knob", "REC GAIN", (98, 278, 54, 54), "knob",
                tip="REC GAIN is an analog knob: it can only be turned on the MPC itself."),
        Control("slider", "QLINK", (93, 412, 44, 146), "slider",
                tip="Q-link slider: Open500 has no message to move it yet, so it only works on the MPC itself."),
    ]
    # cursor keys: four shapes inside the block (600,180)-(690,250)
    ox, oy = 600, 182

    def poly(pts):
        path = QPainterPath()
        path.addPolygon(QPolygonF([QPointF(ox + x, oy + y) for x, y in pts]))
        path.closeSubpath()
        return path
    for key, pts, hint in (
            ("CURSOR_LEFT", [(2, 3), (28, 3), (30, 18), (30, 46), (28, 61), (2, 61)], "←"),
            ("CURSOR_RIGHT", [(63, 3), (89, 3), (89, 61), (63, 61), (61, 46), (61, 18)], "→"),
            ("CURSOR_UP", [(30, 3), (61, 3), (60, 16), (60, 26), (45.5, 31), (31, 26), (31, 16)], "↑"),
            ("CURSOR_DOWN", [(31, 28.5), (45.5, 33.5), (60, 28.5), (60, 48), (61, 61), (30, 61), (31, 48)], "↓")):
        path = poly(pts)
        cs.append(Control("cursor", key, path.boundingRect(), "cursor", hint, path=path))
    return cs


# ------------------------------------------------------------------ drawing helpers
def text(p, s, x, y, size, colour, align="c", bold=True, spacing=0.0, family=None, italic=False):
    """Text at fractional sizes: draw at 100 px and scale. (x, y) = anchor at the vertical centre."""
    if not s:
        return 0
    p.save()
    f = panel_font(100, bold=bold) if family is None else QFont(family)
    if family:
        f.setPixelSize(100)
        f.setBold(bold)
    f.setItalic(italic)
    if spacing:
        f.setLetterSpacing(QFont.AbsoluteSpacing, spacing * 100 / size)
    p.setFont(f)
    fm = p.fontMetrics()
    sq = panel_family()[1] if family is None else 1.0
    w = fm.horizontalAdvance(s) * sq
    k = size / 100.0
    p.translate(x, y)
    p.scale(k * sq, k)
    w /= sq
    dx = {"c": -w / 2, "l": 0, "r": -w}[align]
    p.setPen(QColor(colour) if isinstance(colour, str) else colour)
    p.drawText(QPointF(dx, fm.capHeight() / 2), s)
    p.restore()
    return w * k * sq


def text_width(p, s, size, bold=True):
    p.save()
    p.setFont(panel_font(100, bold=bold))
    w = p.fontMetrics().horizontalAdvance(s) * size / 100.0 * panel_family()[1]
    p.restore()
    return w


def rpen(colour, width):
    pen = QPen(colour, width)
    pen.setCapStyle(Qt.RoundCap)
    return pen


def rule(p, x0, x1, y, colour=None, width=0.7):
    p.setPen(QPen(QColor(colour or C["label"]), width))
    p.drawLine(QPointF(x0, y), QPointF(x1, y))


def led(p, x, y, on, colour, r=2.3):
    p.save()
    p.setPen(Qt.NoPen)
    if on:
        g = QRadialGradient(QPointF(x, y), r * 4.5)
        c = QColor(colour)
        c.setAlpha(110)
        g.setColorAt(0, c)
        c2 = QColor(colour)
        c2.setAlpha(0)
        g.setColorAt(1, c2)
        p.setBrush(QBrush(g))
        p.drawEllipse(QPointF(x, y), r * 4.5, r * 4.5)
        core = QRadialGradient(QPointF(x - r * 0.3, y - r * 0.3), r)
        core.setColorAt(0, QColor("#ffffff"))
        core.setColorAt(0.35, QColor(colour))
        core.setColorAt(1, QColor(colour).darker(130))
        p.setBrush(QBrush(core))
    else:
        g = QRadialGradient(QPointF(x - r * 0.3, y - r * 0.3), r)
        g.setColorAt(0, QColor("#4a4a4e"))
        g.setColorAt(1, QColor("#161618"))
        p.setBrush(QBrush(g))
    p.drawEllipse(QPointF(x, y), r, r)
    p.restore()


def cap(p, r, top, low, pressed=False, radius=2.6, glow=None, latched=False):
    """A plastic key cap seen from above: shadow, body, top highlight."""
    p.save()
    p.setPen(Qt.NoPen)
    if not pressed:   # drop shadow
        p.setBrush(QColor(0, 0, 0, 120))
        p.drawRoundedRect(r.translated(0.6, 1.4), radius, radius)
    if glow:
        p.setBrush(Qt.NoBrush)
        for k, a in ((3.2, 40), (2.0, 80), (1.0, 150)):
            c = QColor(glow)
            c.setAlpha(a)
            p.setPen(QPen(c, k))
            p.drawRoundedRect(r.adjusted(-k / 2, -k / 2, k / 2, k / 2), radius + 1, radius + 1)
        p.setPen(Qt.NoPen)
    rr = r.translated(0, 0.8) if pressed else r
    g = QLinearGradient(rr.topLeft(), rr.bottomLeft())
    t, l = QColor(top), QColor(low)
    if pressed:
        t, l = t.darker(118), l.darker(112)
    g.setColorAt(0, t.lighter(108))
    g.setColorAt(0.55, t)
    g.setColorAt(1, l)
    p.setBrush(QBrush(g))
    p.drawRoundedRect(rr, radius, radius)
    # rim light on the top edge
    p.setPen(QPen(QColor(255, 255, 255, 70 if not pressed else 30), 0.6))
    p.drawLine(QPointF(rr.left() + radius, rr.top() + 0.5), QPointF(rr.right() - radius, rr.top() + 0.5))
    if latched:
        p.setPen(QPen(qc("accent"), 1.2))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rr.adjusted(-1.8, -1.8, 1.8, 1.8), radius + 1.5, radius + 1.5)
    p.restore()


def speckle(w, h, seed=7):
    """Fine matte texture of the panel (cached pixmap)."""
    pm = QPixmap(max(1, w), max(1, h))
    pm.fill(Qt.transparent)
    q = QPainter(pm)
    rnd = random.Random(seed)
    for _ in range(int(w * h / 18)):
        a = rnd.randint(6, 22)
        c = QColor(255, 255, 255, a) if rnd.random() < 0.5 else QColor(0, 0, 0, a + 10)
        q.fillRect(QRectF(rnd.uniform(0, w), rnd.uniform(0, h), 1, 1), c)
    q.end()
    return pm


# ------------------------------------------------------------------ the panel widget
class MpcPanel(QWidget):
    status_msg = Signal(str)

    def __init__(self, link, parent=None):
        super().__init__(parent)
        self.link = link
        self.controls = build_controls()
        self.lcd = LcdState()
        self.down = None                 # control under the mouse button
        self.hover = None
        self.held = set()                # keys physically held (mouse/keyboard)
        self.latched = set()             # modifiers latched by a click
        self.pad_glow = {}               # pad (0..11) -> (time, velocity)
        self.wheel_angle = 0.0
        self.wheel_acc = 0.0
        self.wheel_last = None
        self.hints = False
        self.static = None
        self.static_size = None
        self.scale, self.ox, self.oy = 1.0, 0.0, 0.0
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(700, 480)
        self.blink = QTimer(self)
        self.blink.timeout.connect(self._tick)
        self.blink.start(60)
        self.blink_phase = 0
        link.display.connect(self.on_display)
        link.state_changed.connect(self.update)
        link.pad_hit.connect(self.on_pad_hit)

    # ---- data in
    def on_display(self, codes, cursor):
        if self.lcd.set(codes, cursor):
            self.update()

    def on_pad_hit(self, absolute, vel):
        if absolute // 12 == self.link.bank:
            i = absolute % 12
            if vel:
                self.pad_glow[i] = (time.perf_counter(), vel)
            self.update()

    def _tick(self):
        self.blink_phase += 1
        if self.blink_phase % 8 == 0 and self.lcd.cursor >= 0:
            self.lcd.blink = not self.lcd.blink
            self.update()
        if self.link.blink:
            self.update()
        if self.pad_glow or self.latched:
            now = time.perf_counter()
            for k in [k for k, (t, _) in self.pad_glow.items() if now - t > 0.6 and k not in self.held_pads()]:
                del self.pad_glow[k]
            self.update()

    def held_pads(self):
        return {c.key for c in self.controls if c.kind == "pad" and ("pad", c.key) in self.held}

    # ---- geometry
    def _layout(self):
        s = min(self.width() / BOUNDS.width(), self.height() / BOUNDS.height())
        self.scale = s
        self.ox = (self.width() - BOUNDS.width() * s) / 2 - BOUNDS.left() * s
        self.oy = (self.height() - BOUNDS.height() * s) / 2 - BOUNDS.top() * s

    def to_panel(self, pos):
        return QPointF((pos.x() - self.ox) / self.scale, (pos.y() - self.oy) / self.scale)

    def control_at(self, pos):
        pt = self.to_panel(pos)
        for c in self.controls:
            if c.contains(pt):
                return c
        return None

    def resizeEvent(self, e):
        self._layout()
        self.static = None
        super().resizeEvent(e)

    # ---- painting
    def paintEvent(self, _):
        self._layout()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.fillRect(self.rect(), qc("bg"))
        if self.static is None or self.static_size != self.size():
            self.static = self._render_static()
            self.static_size = self.size()
        p.drawPixmap(0, 0, self.static)
        p.translate(self.ox, self.oy)
        p.scale(self.scale, self.scale)
        self._paint_dynamic(p)
        if self.hints:
            self._paint_hints(p)

    def _render_static(self):
        dpr = self.devicePixelRatioF()
        pm = QPixmap(int(self.width() * dpr), int(self.height() * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.translate(self.ox, self.oy)
        p.scale(self.scale, self.scale)
        self._paint_body(p)
        self._paint_print(p)
        p.end()
        return pm

    def _paint_body(self, p):
        p.setPen(Qt.NoPen)
        # floor shadow
        for k, a in ((10, 25), (6, 40), (3, 70)):
            p.setBrush(QColor(0, 0, 0, a))
            p.drawRoundedRect(BODY.adjusted(-k * 0.3, 0, k * 0.3, k), 30, 30)
        # side (darker) and top plate
        p.setBrush(qc("body_side"))
        p.drawRoundedRect(BODY, 30, 30)
        top = BODY.adjusted(3, 2, -3, -9)
        g = QLinearGradient(top.topLeft(), top.bottomLeft())
        g.setColorAt(0, qc("body_hi"))
        g.setColorAt(0.25, qc("body"))
        g.setColorAt(1, QColor(C["body"]).darker(115))
        p.setBrush(QBrush(g))
        p.drawRoundedRect(top, 27, 27)
        # bevel line around the plate
        p.setPen(QPen(qc("body_edge"), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(top.adjusted(0.5, 0.5, -0.5, -0.5), 27, 27)
        p.setPen(QPen(QColor(0, 0, 0, 160), 1.2))
        p.drawRoundedRect(top.adjusted(9, 7, -9, -6), 20, 20)
        # texture
        tex = speckle(int(top.width() * 2), int(top.height() * 2))
        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(top, 27, 27)
        p.setClipPath(clip)
        p.drawPixmap(top, tex, QRectF(0, 0, tex.width(), tex.height()))
        p.restore()

        # LCD window (smoked glass)
        win = QRectF(175, 160, 297, 82)
        p.setPen(QPen(QColor("#3a3c44"), 0.8))
        wg = QLinearGradient(win.topLeft(), win.bottomLeft())
        wg.setColorAt(0, QColor("#12141a"))
        wg.setColorAt(1, qc("window"))
        p.setBrush(QBrush(wg))
        p.drawRoundedRect(win, 4, 4)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 10))
        p.drawPolygon(QPolygonF([QPointF(180, 162), QPointF(330, 162), QPointF(250, 240), QPointF(180, 240)]))
        p.setBrush(QColor(0, 0, 0, 200))
        p.drawRoundedRect(QRectF(236, 182, 174, 44), 2, 2)
        # dark gutters around the pads
        for x in PAD_COLS:
            for y in PAD_ROWS:
                p.setBrush(QColor(0, 0, 0, 150))
                p.drawRoundedRect(QRectF(x - 2.2, y - 2.2, PAD_W + 4.4, PAD_H + 4.4), 4, 4)
        # cursor block well
        p.setBrush(QColor(0, 0, 0, 170))
        p.drawRoundedRect(QRectF(598, 180, 94, 66), 7, 7)
        # data wheel well
        p.setBrush(QColor(0, 0, 0, 160))
        p.drawEllipse(QPointF(535, 230), 52, 52)
        # slider housing
        house = QRectF(93, 412, 44, 146)
        hg = QLinearGradient(house.topLeft(), house.topRight())
        hg.setColorAt(0, QColor("#08080a"))
        hg.setColorAt(1, QColor("#17171b"))
        p.setBrush(QBrush(hg))
        p.drawRoundedRect(house, 7, 7)
        p.setBrush(QColor("#030304"))
        p.drawRoundedRect(QRectF(111, 425, 8, 122), 3, 3)
        p.setBrush(QColor("#3a2a1c"))                      # a glimpse of the track inside
        p.drawRect(QRectF(113.5, 428, 3, 116))
        # SHIFT frame (light grey surround)
        frame = QRectF(494, 455, 36, 35)
        p.setPen(QPen(QColor("#8d8a84"), 0.6))
        fg = QLinearGradient(frame.topLeft(), frame.bottomLeft())
        fg.setColorAt(0, QColor("#dad7d0"))
        fg.setColorAt(1, QColor("#aaa69e"))
        p.setBrush(QBrush(fg))
        p.drawRoundedRect(frame, 5, 5)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#1a1a1d"))
        p.drawRoundedRect(QRectF(498, 464, 28, 23), 3, 3)
        # knob scale dots and wells
        for (cx, cy) in ((125, 222), (125, 305)):
            for k in range(11):
                a = math.radians(225 - k * 27)
                p.setBrush(qc("label"))
                p.drawEllipse(QPointF(cx + math.cos(a) * 33, cy - math.sin(a) * 33), 1.1, 1.1)
            p.setBrush(QColor(0, 0, 0, 170))
            p.drawEllipse(QPointF(cx, cy), 29, 29)

    def _paint_print(self, p):
        W, Y, G = C["label"], C["label_fn"], C["label_num"]
        # --- left: knobs, Q-link, slider scale
        text(p, "MAIN VOLUME", 125, 185, 7.6, W)
        text(p, "MIN", 104, 254, 6.0, W)
        text(p, "MAX", 147, 254, 6.0, W)
        text(p, "REC GAIN", 125, 268, 7.6, W)
        text(p, "MIN", 104, 338, 6.0, W)
        text(p, "MAX", 147, 338, 6.0, W)
        text(p, "Q·link", 126, 370, 8.0, W, bold=False)
        text(p, "AFTER", 125, 401, 7.0, W)
        p.setPen(Qt.NoPen)
        for k in range(7):
            p.setBrush(qc("label"))
            p.drawEllipse(QPointF(146, 432 + k * 18.5), 1.3, 1.3)
        # --- LCD window print
        text(p, "PAD BANK", 438, 199, 5.4, W)
        for k in range(12):
            text(p, str(k + 1), 249 + k * 9.7, 233, 4.6, C["label_dim"], bold=False)
        self._logo_small(p, 440, 228)
        # --- pads print
        for n in range(1, 13):
            row = 3 - (n - 1) // 3
            col = (n - 1) % 3
            x, y = PAD_COLS[col], PAD_ROWS[row]
            top, fn, num, letters = PAD_INFO[n]
            text(p, f"PAD {n}", x + 1, y - 6.5, 7.8, W, align="l")
            right = x + PAD_W
            if num:
                nw = text(p, num, right, y - 6.5, 7.4, G, align="r")
                right -= nw + 4
            else:
                right -= 2
            text(p, fn, right, y - 6.5, 7.4, Y, align="r")
            if top:
                text(p, top, x + 1, y - 13.8, 5.0, W, align="l")
            for k, ch in enumerate(letters):        # letters stacked vertically, left of the pad
                text(p, ch, x - 7.0, y + 6 + k * 7.0, 5.6, W, bold=False)
        # --- right side
        text(p, "DATA", 535, 175, 8.0, W)
        text(p, "CURSOR", 645, 175, 8.0, W)
        text(p, "FULL LEVEL", 616, 272, 6.8, W)
        text(p, "CANCEL", 616, 295, 5.0, W)
        text(p, "12 LEVELS", 670, 272, 6.8, W)
        text(p, "DO IT", 670, 295, 5.0, W)
        lw = text_width(p, "PAD BANK", 6.2)
        rule(p, 491, 591 - lw / 2 - 3, 302)
        rule(p, 591 + lw / 2 + 3, 690, 302)
        text(p, "PAD BANK", 591, 302, 6.2, W)
        for k, ch in enumerate("ABCD"):
            text(p, ch, COLS[k], 309, 6.2, W)
        for col, (a, b) in zip(COLS, (("TAP", "TEMPO"), ("NOTE", "REPEAT"), ("TRACK", "MUTE"), ("", "STATUS"))):
            if a:
                text(p, a, col, 337, 6.6, W)
            text(p, b, col, 345, 6.6, W)
        text(p, "MODE", COLS[0], 385, 6.8, Y)
        text(p, "TIMING", COLS[1], 376.5, 6.6, W)
        text(p, "CORRECT", COLS[1], 385, 6.6, W)
        text(p, "METRONOME", COLS[2], 385, 6.6, W)
        text(p, "NUMERIC", COLS[3], 385, 6.8, G)
        mw = text_width(p, "MAIN", 6.4)
        rule(p, 491, 537 - mw / 2 - 3, 413)
        rule(p, 537 + mw / 2 + 3, 592, 413)
        text(p, "MAIN", 537, 413, 6.4, W)
        text(p, "SEQUENCE", COLS[0], 424, 6.6, W)
        text(p, "TRACK", COLS[1], 424, 6.6, W)
        text(p, "PARAMS", COLS[2], 424, 6.6, W)
        text(p, "ERASE/", COLS[3], 417, 6.6, W)
        text(p, "UNDO", COLS[3], 425, 6.6, W)
        text(p, "SHIFT", 512, 459.8, 5.8, "#2a2a2c")
        lw = text_width(p, "LOCATE", 6.4)
        rule(p, 552, 596 - lw / 2 - 3, 453)
        rule(p, 596 + lw / 2 + 3, 640, 453)
        text(p, "LOCATE", 596, 453, 6.4, W)
        text(p, "<", 568.5, 460.5, 6.0, W)
        text(p, "STEP", 596, 461, 5.2, W)
        text(p, ">", 623.5, 460.5, 6.0, W)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#d9d7d0"))
        p.drawRect(QRectF(552, 486, 33, 8))
        p.drawRect(QRectF(607, 486, 33, 8))
        text(p, "<", 568.5, 490, 6.0, "#1b1b1e")
        text(p, ">", 623.5, 490, 6.0, "#1b1b1e")
        text(p, "EVENT", 596, 490, 4.8, W)
        text(p, "PLAY", 680, 453, 6.8, W)
        text(p, "START", 680, 461.5, 6.8, W)
        text(p, "REC", 515, 529, 7.0, W)
        text(p, "OVER", 570, 521, 7.0, W)
        text(p, "DUB", 570, 529.5, 7.0, W)
        text(p, "STOP", 625, 529, 7.0, W)
        text(p, "PLAY", 682, 529, 7.0, W)
        # own marks instead of the maker's
        self._logo_big(p, 590, 594)
        text(p, "OPEN500 LINK", 66, 592, 6.0, C["label_dim"], align="l", spacing=0.9)

    def _logo_small(self, p, x, y):
        text(p, "duncehatOS", x, y, 8.4, "#cfd0d4", italic=True)

    def _logo_big(self, p, x, y):
        """DUNCEHAT word + boxed 'os' with a little dunce hat on it (own design)."""
        p.save()
        f = QFont("Arial Black")
        f.setPixelSize(100)
        f.setWeight(QFont.Black)
        f.setItalic(True)
        p.setFont(f)
        fm = p.fontMetrics()
        k = 13.0 / 100
        w = fm.horizontalAdvance("DUNCEHAT") * k
        p.translate(x, y)
        p.scale(k, k)
        path = QPainterPath()
        path.addText(QPointF(0, 0), f, "DUNCEHAT")
        p.setPen(QPen(QColor("#d8d9dd"), 3.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        p.restore()
        bx = x + w + 3
        p.setPen(QPen(QColor("#d8d9dd"), 0.9))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(bx, y - 10, 15, 11), 2, 2)
        text(p, "os", bx + 7.5, y - 4.5, 8.0, "#d8d9dd")
        p.setPen(Qt.NoPen)
        p.setBrush(qc("label_fn"))
        p.drawPolygon(QPolygonF([QPointF(bx + 1, y - 10), QPointF(bx + 8, y - 10), QPointF(bx + 3.5, y - 17)]))
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(QPointF(bx + 3.5, y - 17), 1.1, 1.1)
        text(p, "R E M O T E   P R O D U C T I O N   C E N T E R", x + 1, y + 6, 3.6, "#c8c9cd", align="l")

    def _is_down(self, c):
        return ("btn", c.key) in self.held or c.key in self.latched or (self.down is c)

    def _paint_dynamic(self, p):
        L = self.link
        # LCD
        glass = QRectF(240, 186, 166, 36)
        paint_lcd(p, glass, self.lcd)
        # LEDs
        blink_on = (self.blink_phase // 6) % 2 == 0
        bl = lambda attr: attr in L.blink and blink_on            # the MPC blinks it (read from the MPC)
        led(p, 592, 284, L.full_level or bl("full_level"), C["led_red"])
        led(p, 646, 284, L.levels12 or bl("levels12"), C["led_red"])
        led(p, 515, 515, L.rec or bl("rec") or ("REC" in self.latched and blink_on), C["led_red"])
        led(p, 570, 515, L.overdub or bl("overdub") or ("OVERDUB" in self.latched and blink_on), C["led_red"])
        led(p, 682, 515, L.playing or bl("playing"), C["led_green"])
        led(p, 125, 357, L.qlink_after, C["led_red"])
        # knobs (static positions: they are analog)
        self._knob(p, 125, 222, 26, -20, "#f3efe2")
        self._knob(p, 125, 305, 26, 75, "#e8522e")
        # slider cap
        self._slider(p)
        # wheel
        self._wheel(p)
        # cursor
        for c in self.controls:
            if c.kind == "cursor":
                self._cursor_key(p, c)
        # buttons
        for c in self.controls:
            if c.kind != "button":
                continue
            down = self._is_down(c)
            latched = c.key in self.latched
            glow = None
            if c.key == "PLAY_START" and L.playing and L.from_start:
                glow = C["led_green"]
            if c.key in ("REC", "OVERDUB") and (L.rec if c.key == "REC" else L.overdub):
                glow = C["led_red"]
            if c.style == "red":
                top, low = C["red_btn"], C["red_btn_lo"]
            elif c.style == "grey":
                top, low = C["grey_btn"], C["grey_btn_lo"]
            else:
                top, low = C["cream"], C["cream_lo"]
            cap(p, c.rect, top, low, pressed=down, radius=2.4 if c.rect.height() < 18 else 3.2, glow=glow,
                latched=latched)
            if c is self.hover and not down:
                p.setPen(QPen(QColor(255, 255, 255, 60), 0.8))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(c.rect.adjusted(-1, -1, 1, 1), 3, 3)
        # pads
        now = time.perf_counter()
        for c in self.controls:
            if c.kind == "pad":
                self._pad(p, c, now)

    def _pad(self, p, c, now):
        i = c.key
        held = ("pad", i) in self.held
        glow = self.pad_glow.get(i)
        r = c.rect
        rr = r.translated(0, 0.9) if held else r
        p.save()
        p.setPen(Qt.NoPen)
        if not held:
            p.setBrush(QColor(0, 0, 0, 110))
            p.drawRoundedRect(r.translated(0.5, 1.6), 3.5, 3.5)
        g = QLinearGradient(rr.topLeft(), rr.bottomLeft())
        base = QColor(C["pad"])
        if held:
            base = base.darker(108)
        g.setColorAt(0, QColor(C["pad_hi"]) if not held else base)
        g.setColorAt(0.12, base)
        g.setColorAt(1, QColor(C["pad"]).darker(112))
        p.setBrush(QBrush(g))
        p.drawRoundedRect(rr, 3.5, 3.5)
        # soft rubber edge
        p.setPen(QPen(QColor(0, 0, 0, 50), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rr.adjusted(0.6, 0.6, -0.6, -0.6), 3, 3)
        if glow:
            t, vel = glow
            age = now - t
            a = max(0.0, 1.0 - age / 0.6) if not held else 1.0
            if a > 0:
                hit = QColor(255, 255, 240, int(110 * a * (0.4 + vel / 212)))
                p.setPen(Qt.NoPen)
                p.setBrush(hit)
                p.drawRoundedRect(rr, 3.5, 3.5)
                p.setPen(QPen(QColor(C["accent"]), 1.3 * a))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(rr.adjusted(-1.2, -1.2, 1.2, 1.2), 4.2, 4.2)
        # sample name of this pad (the MPC knows it, the hardware doesn't print it): small, like pencil on rubber
        absolute = self.link.bank * 12 + i
        name = self.link.pad_names[absolute] if absolute < len(self.link.pad_names) else ""
        bank = "ABCD"[self.link.bank]
        text(p, f"{bank}{i + 1:02d}", rr.left() + 4, rr.bottom() - 6, 5.2, "#6f6e6a", align="l")
        if name:
            text(p, name[:14], rr.center().x(), rr.center().y(), 7.0, "#55544f", bold=True)
        if c is self.hover and not held:
            p.setPen(QPen(QColor(255, 255, 255, 70), 0.9))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(rr.adjusted(-0.8, -0.8, 0.8, 0.8), 4, 4)
        p.restore()

    def _knob(self, p, cx, cy, r, angle_deg, mark):
        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 120))
        p.drawEllipse(QPointF(cx + 0.8, cy + 1.6), r, r)
        # knurled skirt
        g = QRadialGradient(QPointF(cx - r * 0.3, cy - r * 0.4), r * 1.3)
        g.setColorAt(0, QColor(C["knob"]).lighter(110))
        g.setColorAt(1, QColor(C["knob_lo"]))
        p.setBrush(QBrush(g))
        p.drawEllipse(QPointF(cx, cy), r, r)
        p.setPen(QPen(QColor(0, 0, 0, 70), 0.5))
        for k in range(72):
            a = k * math.pi / 36
            p.drawLine(QPointF(cx + math.cos(a) * r * 0.9, cy + math.sin(a) * r * 0.9),
                       QPointF(cx + math.cos(a) * r, cy + math.sin(a) * r))
        # face
        p.setPen(Qt.NoPen)
        fg = QRadialGradient(QPointF(cx - r * 0.25, cy - r * 0.35), r)
        fg.setColorAt(0, QColor(C["knob"]).lighter(115))
        fg.setColorAt(1, QColor(C["knob"]).darker(105))
        p.setBrush(QBrush(fg))
        p.drawEllipse(QPointF(cx, cy), r * 0.87, r * 0.87)
        # raised ridges
        p.setPen(rpen(QColor(0, 0, 0, 60), 1.4))
        for k in range(12):
            a = math.radians(angle_deg) + k * math.pi / 6
            p.drawLine(QPointF(cx + math.sin(a) * r * 0.5, cy - math.cos(a) * r * 0.5),
                       QPointF(cx + math.sin(a) * r * 0.76, cy - math.cos(a) * r * 0.76))
        a = math.radians(angle_deg)
        p.setPen(rpen(QColor(mark), 2.0))
        p.drawLine(QPointF(cx + math.sin(a) * r * 0.35, cy - math.cos(a) * r * 0.35),
                   QPointF(cx + math.sin(a) * r * 0.78, cy - math.cos(a) * r * 0.78))
        p.restore()

    def _slider(self, p):
        r = QRectF(101, 420, 28, 30)
        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 140))
        p.drawRoundedRect(r.translated(0.5, 2), 3, 3)
        g = QLinearGradient(r.topLeft(), r.bottomLeft())
        g.setColorAt(0, QColor("#c9c8c4"))
        g.setColorAt(1, QColor("#8e8c88"))
        p.setBrush(QBrush(g))
        p.drawRoundedRect(r, 3, 3)
        p.setBrush(QColor("#f1efe8"))
        p.drawRect(QRectF(r.left(), r.center().y() - 1.4, r.width(), 2.8))
        p.setPen(QPen(QColor(0, 0, 0, 60), 0.6))
        p.drawLine(QPointF(r.left() + 9, r.top() + 2), QPointF(r.left() + 9, r.bottom() - 2))
        p.drawLine(QPointF(r.right() - 9, r.top() + 2), QPointF(r.right() - 9, r.bottom() - 2))
        p.restore()

    def _wheel(self, p):
        cx, cy, r = 535.0, 230.0, 49.0
        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 140))
        p.drawEllipse(QPointF(cx + 1, cy + 2), r, r)
        # knurled rim
        rim = QConicalGradient(QPointF(cx, cy), 120)
        for k, col in enumerate(("#d8d5ce", "#8e8b85", "#cfccc5", "#7a7772", "#d8d5ce")):
            rim.setColorAt(k / 4, QColor(col))
        p.setBrush(QBrush(rim))
        p.drawEllipse(QPointF(cx, cy), r, r)
        p.setPen(QPen(QColor(0, 0, 0, 90), 0.5))
        for k in range(120):
            a = k * math.pi / 60 + math.radians(self.wheel_angle)
            p.drawLine(QPointF(cx + math.cos(a) * r * 0.93, cy + math.sin(a) * r * 0.93),
                       QPointF(cx + math.cos(a) * r, cy + math.sin(a) * r))
        # face
        p.setPen(Qt.NoPen)
        fg = QRadialGradient(QPointF(cx - 12, cy - 14), r)
        fg.setColorAt(0, QColor("#efece5"))
        fg.setColorAt(0.7, QColor(C["wheel"]))
        fg.setColorAt(1, QColor("#a9a59e"))
        p.setBrush(QBrush(fg))
        p.drawEllipse(QPointF(cx, cy), r * 0.91, r * 0.91)
        # 20 raised spokes
        for k in range(20):
            a = math.radians(self.wheel_angle) + k * math.pi / 10
            x0, y0 = cx + math.cos(a) * r * 0.6, cy + math.sin(a) * r * 0.6
            x1, y1 = cx + math.cos(a) * r * 0.83, cy + math.sin(a) * r * 0.83
            p.setPen(rpen(QColor(0, 0, 0, 55), 2.6))
            p.drawLine(QPointF(x0 + 0.4, y0 + 0.6), QPointF(x1 + 0.4, y1 + 0.6))
            p.setPen(rpen(QColor("#8f8b84"), 1.9))
            p.drawLine(QPointF(x0, y0), QPointF(x1, y1))
        # dished centre
        p.setPen(Qt.NoPen)
        dg = QRadialGradient(QPointF(cx + 6, cy + 7), r * 0.55)
        dg.setColorAt(0, QColor("#d4d1ca"))
        dg.setColorAt(0.8, QColor("#9e9a93"))
        dg.setColorAt(1, QColor("#b9b5ae"))
        p.setBrush(QBrush(dg))
        p.drawEllipse(QPointF(cx, cy), r * 0.52, r * 0.52)
        a = math.radians(self.wheel_angle) - math.pi / 2
        p.setBrush(QColor("#5e5b56"))
        p.drawEllipse(QPointF(cx + math.cos(a) * r * 0.32, cy + math.sin(a) * r * 0.32), 2.4, 2.4)
        if self.hover and self.hover.kind == "wheel":
            p.setPen(QPen(QColor(255, 255, 255, 50), 1.0))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPointF(cx, cy), r + 1.5, r + 1.5)
        p.restore()

    def _cursor_key(self, p, c):
        down = self._is_down(c)
        p.save()
        path = c.path.translated(0, 0.7) if down else c.path
        if not down:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 120))
            p.drawPath(c.path.translated(0.5, 1.4))
        br = path.boundingRect()
        g = QLinearGradient(br.topLeft(), br.bottomLeft())
        base = QColor("#b5b2ac") if c.key in ("CURSOR_LEFT", "CURSOR_RIGHT") else QColor("#a9a6a0")
        if down:
            base = base.darker(115)
        g.setColorAt(0, base.lighter(108))
        g.setColorAt(1, base.darker(110))
        p.setBrush(QBrush(g))
        p.setPen(QPen(QColor(0, 0, 0, 90), 0.6))
        p.drawPath(path)
        ctr = br.center()
        dx, dy = {"CURSOR_LEFT": (-1, 0), "CURSOR_RIGHT": (1, 0), "CURSOR_UP": (0, -1), "CURSOR_DOWN": (0, 1)}[c.key]
        cxy = QPointF(ctr.x(), ctr.y() + (-3 if dy < 0 else 3 if dy > 0 else 0))
        k = 4.0
        p.setPen(rpen(QColor(255, 255, 255, 200), 0.9))
        if dx:
            p.drawPolyline(QPolygonF([cxy + QPointF(-dx * k / 2, -k), cxy + QPointF(dx * k / 2, 0),
                                      cxy + QPointF(-dx * k / 2, k)]))
        else:
            p.drawPolyline(QPolygonF([cxy + QPointF(-k, -dy * k / 2), cxy + QPointF(0, dy * k / 2),
                                      cxy + QPointF(k, -dy * k / 2)]))
        if c is self.hover and not down:
            p.setPen(QPen(QColor(255, 255, 255, 70), 0.8))
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
        p.restore()

    def _paint_hints(self, p):
        for c in self.controls:
            if not c.hint:
                continue
            r = c.rect
            cx = r.center().x()
            cy = r.top() + 4 if c.kind == "pad" else r.center().y()
            w = max(12.0, text_width(p, c.hint, 6.5) + 6)
            box = QRectF(cx - w / 2, cy - 5, w, 10)
            if c.kind == "pad":
                box.moveTo(r.right() - w - 3, r.top() + 3)
            p.setPen(QPen(QColor(0, 0, 0, 180), 0.6))
            p.setBrush(QColor(C["accent"]))
            p.drawRoundedRect(box, 2.5, 2.5)
            text(p, c.hint, box.center().x(), box.center().y(), 6.5, "#1b1b1e")

    # ---- input: mouse
    def mouseMoveEvent(self, e):
        c = self.control_at(e.position())
        if c is not self.hover:
            self.hover = c
            self.setCursor(Qt.PointingHandCursor if c and c.kind not in ("knob", "slider") else Qt.ArrowCursor)
            if c and c.tip:
                QToolTip.showText(e.globalPosition().toPoint(), c.tip, self)
            elif c:
                QToolTip.showText(e.globalPosition().toPoint(), self._label(c), self)
            else:
                QToolTip.hideText()
            self.update()
        if self.down and self.down.kind == "wheel":
            self._wheel_drag(e.position())

    def _label(self, c):
        if c.kind == "pad":
            n = c.key + 1
            fn = PAD_INFO[n][1]
            return f"PAD {n} ({fn})  ·  key {c.hint}"
        name = {"DATA": "DATA wheel: drag around it or scroll"}.get(c.key, nice(c.key))
        return name + (f"  ·  key {c.hint}" if c.hint else "")

    def leaveEvent(self, e):
        self.hover = None
        self.update()

    def mousePressEvent(self, e):
        self.setFocus()
        c = self.control_at(e.position())
        if not c or e.button() != Qt.LeftButton:
            return
        self.down = c
        if c.kind == "pad":
            pt = self.to_panel(e.position())
            rel = (pt.y() - c.rect.top()) / c.rect.height()
            vel = 127 if self.link.full_level else int(round(127 - max(0.0, min(1.0, rel)) * 85))
            self._pad_down(c.key, vel)
        elif c.kind == "wheel":
            self.wheel_last = self.to_panel(e.position())
        elif c.kind in ("button", "cursor"):
            self._button_down(c.key)
        elif c.kind in ("knob", "slider"):
            QToolTip.showText(e.globalPosition().toPoint(), c.tip, self)
        self.update()

    def mouseReleaseEvent(self, e):
        c = self.down
        self.down = None
        if not c:
            return
        if c.kind == "pad":
            self._pad_up(c.key)
        elif c.kind in ("button", "cursor"):
            self._button_up(c.key)
        elif c.kind == "wheel":
            self.wheel_last = None
            self.wheel_acc = 0.0
        self.update()

    def mouseDoubleClickEvent(self, e):
        self.mousePressEvent(e)

    def wheelEvent(self, e):
        pt = self.to_panel(e.position())
        on_wheel = math.hypot(pt.x() - 535, pt.y() - 230) < 60
        on_lcd = QRectF(175, 160, 297, 82).contains(pt)
        if on_wheel or on_lcd:
            d = 1 if e.angleDelta().y() > 0 else -1
            self._turn(d)
            e.accept()

    def _wheel_drag(self, pos):
        pt = self.to_panel(pos)
        if self.wheel_last is None:
            self.wheel_last = pt
            return
        a0 = math.atan2(self.wheel_last.y() - 230, self.wheel_last.x() - 535)
        a1 = math.atan2(pt.y() - 230, pt.x() - 535)
        da = math.degrees(a1 - a0)
        if da > 180:
            da -= 360
        if da < -180:
            da += 360
        self.wheel_last = pt
        self.wheel_angle = (self.wheel_angle + da) % 360
        self.wheel_acc += da
        steps = int(self.wheel_acc / 18)          # 20 spokes -> one detent every 18 degrees
        if steps:
            self.wheel_acc -= steps * 18
            self.link.wheel(steps)
            self.status_msg.emit(f"DATA {'+' if steps > 0 else ''}{steps}")
        self.update()

    def _turn(self, steps):
        self.wheel_angle = (self.wheel_angle + steps * 18) % 360
        self.link.wheel(steps)
        self.status_msg.emit(f"DATA {'+' if steps > 0 else ''}{steps}")
        self.update()

    # ---- the button logic shared by mouse and keyboard
    def _shift(self):
        return "SHIFT" in self.latched or ("btn", "SHIFT") in self.held

    def _button_down(self, key):
        L = self.link
        if key in LATCHING:
            if key in self.latched:                     # second click: let go
                self.latched.discard(key)
                L.release(key)
                self.status_msg.emit(f"{nice(key)} released")
                return
            self.held.add(("btn", key))
            L.press(key)
            self.status_msg.emit(f"{nice(key)} held")
            L.sent.emit(nice(key))
            return
        self.held.add(("btn", key))
        send = key
        if key == "PLAY" and self._mod("REC"):
            send = "REC_PLAY"
        elif key == "PLAY" and self._mod("OVERDUB"):
            send = "OVERDUB_PLAY"
        self._sent_key = send
        L.press(send, shift=self._shift())
        if send in L.LEVEL_KEYS and not self._shift():
            return                                      # Link reports what it really sent: DO IT / CANCEL / the level key
        label = ("SHIFT + " if self._shift() else "") + nice(send)
        self.status_msg.emit(label)
        L.sent.emit(label)

    def _mod(self, key):
        return key in self.latched or ("btn", key) in self.held

    def _button_up(self, key):
        L = self.link
        self.held.discard(("btn", key))
        if key in LATCHING:
            if key not in self.latched and not getattr(self, "_used_while_held", False):
                self.latched.add(key)                   # click = latch, press stays sent
                self.status_msg.emit(f"{nice(key)} held · click it again or press Esc to let go")
            else:
                L.release(key)
            if not (self.held & {("btn", k) for k in LATCHING}):
                self._used_while_held = False
            self.update()
            return
        send = getattr(self, "_sent_key", key)
        L.release(send, shift=self._shift())
        if self.held & {("btn", k) for k in LATCHING}:
            self._used_while_held = True
        self._release_latched()

    def _release_latched(self):
        for k in list(self.latched):
            self.latched.discard(k)
            self.link.release(k)
        self.update()

    def _pad_down(self, i, vel):
        if self.held & {("btn", k) for k in LATCHING}:
            self._used_while_held = True
        self.held.add(("pad", i))
        self.pad_glow[i] = (time.perf_counter(), vel)
        # what the OS's own pad scanner would send right now
        self._pad_kind = "mode" if self._mod("MODE") else "numeric" if self._mod("NUMERIC") else "pad"
        if self._pad_kind == "mode":
            self.link.pad_as_key(i, True)
            name = PAD_INFO[i + 1][1]
            self.link.sent.emit(f"MODE + PAD {i + 1} ({name})")
            self.status_msg.emit(f"MODE + PAD {i + 1}: {name}")
        elif self._pad_kind == "numeric":
            self.link.numeric_pad(i, True)
            self.link.sent.emit(f"NUMERIC + PAD {i + 1} ({PAD_INFO[i + 1][2] or '-'})")
        else:
            self.link.pad(i, vel, True)

    def _pad_up(self, i):
        self.held.discard(("pad", i))
        kind = getattr(self, "_pad_kind", "pad")
        if kind == "mode":
            self.link.pad_as_key(i, False)
        elif kind == "numeric":
            self.link.numeric_pad(i, False)
        else:
            self.link.pad(i, 0, False)
        if self.latched - HOLD_THROUGH_PADS:          # MODE, SHIFT, REC...: let go after the pad
            for k in list(self.latched - HOLD_THROUGH_PADS):
                self.latched.discard(k)
                self.link.release(k)
            self.update()

    # ---- input: keyboard
    KEYMAP = {
        Qt.Key_Left: "CURSOR_LEFT", Qt.Key_Right: "CURSOR_RIGHT", Qt.Key_Up: "CURSOR_UP", Qt.Key_Down: "CURSOR_DOWN",
        Qt.Key_Home: "PLAY_START", Qt.Key_Return: "LEVELS_12", Qt.Key_Enter: "LEVELS_12",
        Qt.Key_F1: "BANK_A", Qt.Key_F2: "BANK_B", Qt.Key_F3: "BANK_C", Qt.Key_F4: "BANK_D",
        Qt.Key_F5: "SEQUENCE", Qt.Key_F6: "TRACK", Qt.Key_F7: "PARAMS", Qt.Key_F8: "MODE", Qt.Key_M: "MODE",
        Qt.Key_F9: "REC", Qt.Key_F10: "OVERDUB", Qt.Key_Delete: "ERASE", Qt.Key_Comma: "STEP_BACK",
        Qt.Key_Period: "STEP_FWD", Qt.Key_N: "NUMERIC", Qt.Key_T: "TAP_TEMPO", Qt.Key_R: "NOTE_REPEAT",
        Qt.Key_U: "STATUS", Qt.Key_Shift: "SHIFT",
    }
    PADKEYS = {Qt.Key_Z: 0, Qt.Key_X: 1, Qt.Key_C: 2, Qt.Key_A: 3, Qt.Key_S: 4, Qt.Key_D: 5,
               Qt.Key_Q: 6, Qt.Key_W: 7, Qt.Key_E: 8, Qt.Key_1: 9, Qt.Key_2: 10, Qt.Key_3: 11}

    def keyPressEvent(self, e):
        if e.isAutoRepeat():
            if e.key() in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
                k = self.KEYMAP[e.key()]
                self._button_down(k)
                self._button_up(k)
            elif e.key() in (Qt.Key_PageUp, Qt.Key_PageDown, Qt.Key_Plus, Qt.Key_Minus, Qt.Key_Equal):
                self._turn(1 if e.key() in (Qt.Key_PageUp, Qt.Key_Plus, Qt.Key_Equal) else -1)
            return
        k = e.key()
        if k == Qt.Key_H:
            self.hints = not self.hints
            self.update()
        elif k == Qt.Key_Escape:
            if self.latched:
                self._release_latched()
                self.status_msg.emit("latched keys released")
            else:
                self._button_down("FULL_LEVEL")
                self._button_up("FULL_LEVEL")
        elif k == Qt.Key_Space:
            key = "STOP" if self.link.playing else "PLAY"
            self._button_down(key)
            self._button_up(key)
        elif k in (Qt.Key_PageUp, Qt.Key_Plus, Qt.Key_Equal):
            self._turn(1)
        elif k in (Qt.Key_PageDown, Qt.Key_Minus):
            self._turn(-1)
        elif k in self.PADKEYS:
            i = self.PADKEYS[k]
            vel = 127 if self.link.full_level else (127 if e.modifiers() & Qt.ShiftModifier else 100)
            self._pad_down(i, vel)
        elif k in self.KEYMAP:
            self._button_down(self.KEYMAP[k])
        else:
            super().keyPressEvent(e)
            return
        self.update()

    def keyReleaseEvent(self, e):
        if e.isAutoRepeat():
            return
        k = e.key()
        if k in self.PADKEYS:
            self._pad_up(self.PADKEYS[k])
        elif k in self.KEYMAP:
            key = self.KEYMAP[k]
            self._button_up(key)     # held key + another key = real hold; quick tap = latched, like a click
        self.update()
