"""
theme.py - colours and fonts of duncehatOS, taken from photos of Rufus' own MPC500.

Colours were sampled from a daylight-corrected top-down photo (white paper as reference),
so they are the real panel colours, not the warm lamp-lit close-ups.
"""
from PySide6.QtGui import QFont, QColor

C = {
    # chassis
    "body":        "#1b1b1e",   # dark charcoal, not pure black
    "body_hi":     "#26262a",   # top light on the panel
    "body_edge":   "#3a3a40",   # bevel around the top plate
    "body_side":   "#0d0d0f",   # side rail / shadow
    "speckle":     "#2a2a2f",   # fine matte texture
    "window":      "#07080b",   # smoked LCD window
    "window_hi":   "#2b2f38",   # reflection on the window
    # LCD
    "lcd_top":     "#8ff0ff",   # cyan backlight
    "lcd_bot":     "#45c8f5",
    "lcd_edge":    "#1c63c9",   # blue bleed at the glass edge (seen in the dark photo)
    "dot_on":      "#0d23a8",   # lit pixel = deep navy
    "dot_off":     "#7fe1fb",   # unlit pixel, just visible
    "dot_dim":     "#4f8fe0",
    # caps
    "pad":         "#a5a4a0",   # neutral mid-grey rubber
    "pad_hi":      "#b9b8b4",
    "pad_lo":      "#7d7c79",
    "pad_hit":     "#d9d8d2",
    "cream":       "#e4dfd3",   # A-D, MODE, NUMERIC, ERASE, SHIFT, LOCATE, PLAY START, STOP, PLAY, AFTER
    "cream_lo":    "#b8b2a4",
    "grey_btn":    "#9c9891",   # TAP TEMPO, NOTE REPEAT, TRACK MUTE, STATUS, TIMING, METRONOME, SEQ, TRACK, PARAMS
    "grey_btn_lo": "#706c66",
    "red_btn":     "#a83226",   # deep brick red (REC, OVERDUB)
    "red_btn_lo":  "#6e1d16",
    "knob":        "#a8a6a1",
    "knob_lo":     "#5f5e5b",
    "wheel":       "#c9c6c0",   # DATA wheel: lighter, satin
    "wheel_lo":    "#77746f",
    # print
    "label":       "#ecebe6",   # white print
    "label_fn":    "#ead04f",   # yellow function print (SLIDER, LOAD, MODE...)
    "label_num":   "#4fb73c",   # green numbers / NUMERIC
    "label_dim":   "#9b9a95",
    # LEDs (photographed lit)
    "led_red":     "#ff2a1c",
    "led_green":   "#9dff3a",
    "led_off":     "#2a2a2c",
    # app chrome
    "bg":          "#0e0e10",
    "chrome":      "#16161a",
    "chrome_hi":   "#202026",
    "line":        "#2c2c33",
    "text":        "#dcdbd6",
    "text_dim":    "#8b8a86",
    "accent":      "#ead04f",   # yellow, like the function print
    "accent2":     "#45c8f5",   # LCD cyan
    "danger":      "#ff4a3a",
    "ok":          "#7cdc3a",
}


def qc(name, alpha=None):
    c = QColor(C.get(name, name))
    if alpha is not None:
        c.setAlpha(alpha)
    return c


_PANEL = None


def panel_family():
    """(family, horizontal squeeze). Arial Narrow comes with Office, not with every Windows: without it we use
    Arial and squeeze it to the same width, so the print still fits the panel."""
    global _PANEL
    if _PANEL is None:
        from PySide6.QtGui import QFontDatabase
        fams = set(QFontDatabase.families())
        for fam in ("Arial Narrow", "Liberation Sans Narrow", "Roboto Condensed", "Nimbus Sans Narrow"):
            if fam in fams:
                _PANEL = (fam, 1.0)
                break
        else:
            _PANEL = ("Arial" if "Arial" in fams else "Segoe UI", 0.82)
    return _PANEL


def panel_font(size, bold=True, condensed=True):
    """Small sans-serif caps like the panel print. Size is in the painter's units."""
    f = QFont(panel_family()[0])
    f.setStyleHint(QFont.SansSerif)
    f.setPixelSize(max(1, int(round(size))))
    f.setBold(bold)
    if condensed:
        f.setStretch(QFont.SemiCondensed)
    return f


def ui_font(size=12, bold=False):
    f = QFont("Segoe UI")
    f.setStyleHint(QFont.SansSerif)
    f.setPixelSize(size)
    f.setBold(bold)
    return f


STYLESHEET = f"""
QWidget {{ background: {C['bg']}; color: {C['text']}; font-family: 'Segoe UI', 'Arial'; font-size: 12px; }}
QToolTip {{ background: {C['chrome_hi']}; color: {C['text']}; border: 1px solid {C['line']}; padding: 4px; }}
QPushButton, QToolButton {{ background: {C['chrome_hi']}; border: 1px solid {C['line']}; border-radius: 4px;
    padding: 4px 10px; color: {C['text']}; }}
QPushButton:hover, QToolButton:hover {{ border-color: {C['accent']}; }}
QPushButton:checked, QToolButton:checked {{ background: #3a3320; border-color: {C['accent']}; color: {C['accent']}; }}
QPushButton:disabled {{ color: #555; }}
QPushButton:checked:disabled {{ background: #22201a; border-color: #4a442c; color: #555; }}
QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit {{ background: {C['chrome']}; border: 1px solid {C['line']};
    border-radius: 4px; padding: 2px 6px; selection-background-color: #3a3320; }}
QComboBox:disabled {{ color: #555; }}
QComboBox QAbstractItemView {{ background: {C['chrome']}; border: 1px solid {C['line']}; }}
QListWidget {{ background: {C['chrome']}; border: 1px solid {C['line']}; border-radius: 4px; }}
QMenu {{ background: {C['chrome']}; border: 1px solid {C['line']}; }}
QMenu::item:selected {{ background: #3a3320; color: {C['accent']}; }}
QMenu::item:disabled {{ color: #5a5a60; }}
QScrollBar:horizontal, QScrollBar:vertical {{ background: {C['chrome']}; height: 10px; width: 10px; }}
QScrollBar::handle {{ background: {C['line']}; border-radius: 4px; }}
QSplitter::handle {{ background: {C['line']}; }}
QLabel#h {{ color: {C['text_dim']}; font-weight: bold; letter-spacing: 1px; font-size: 11px; }}
"""
