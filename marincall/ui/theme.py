"""Colour themes and the application stylesheet."""

import ctypes
import sys
import tempfile
from pathlib import Path

from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import QApplication

THEMES = {
    "dark": {
        "label": "Тёмная",
        "rail": "#0d1321", "side": "#151d2d", "main": "#1b2537", "float": "#0e1726",
        "hover": "#213148", "active": "#304461", "input": "#25344b", "card": "#141e30",
        "border": "#101a2b", "divider": "#32435b",
        "text": "#dce6f6", "muted": "#a0b2ce", "header": "#f4f8ff", "icon": "#b6c8e3",
        "msg_hover": "#1f2c42", "mention_bg": "#3e3940", "code": "#121c2d",
    },
    "ash": {
        "label": "Пепельная",
        "rail": "#121214", "side": "#1a1a1e", "main": "#202024", "float": "#0e0e10",
        "hover": "#27272c", "active": "#303036", "input": "#26262b", "card": "#1a1a1e",
        "border": "#101012", "divider": "#2e2e34",
        "text": "#dcdde0", "muted": "#8f929a", "header": "#f3f4f6", "icon": "#aeb1b8",
        "msg_hover": "#1c1c20", "mention_bg": "#3a362d", "code": "#18181b",
    },
    "onyx": {
        "label": "Полночь",
        "rail": "#000000", "side": "#0a0a0b", "main": "#050506", "float": "#000000",
        "hover": "#141416", "active": "#1c1c1f", "input": "#111113", "card": "#0c0c0e",
        "border": "#000000", "divider": "#1e1e21",
        "text": "#d7d8db", "muted": "#85888f", "header": "#f5f5f7", "icon": "#a6a9b0",
        "msg_hover": "#0c0c0e", "mention_bg": "#2e2a20", "code": "#0f0f11",
    },
    "light": {
        "label": "Светлая",
        "rail": "#dee7f5", "side": "#eff4fc", "main": "#ffffff", "float": "#ffffff",
        "hover": "#e4ecfa", "active": "#d5e2f6", "input": "#edf2fa", "card": "#f1f5fb",
        "border": "#d9e3f3", "divider": "#d9e3f3",
        "text": "#25344b", "muted": "#536580", "header": "#101f39", "icon": "#475d80",
        "msg_hover": "#f5f8fe", "mention_bg": "#fff2d6", "code": "#edf2fa",
    },
}

ACCENTS = ["#3562d6", "#5865f2", "#3ba55c", "#eb459e", "#ed4245", "#faa61a",
           "#00a8fc", "#9b59b6", "#1abc9c"]

GREEN, RED, YELLOW = "#23a55a", "#f23f43", "#f0b232"


def windows_prefers_light():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 1
    except OSError:
        return False


def shade(hex_color, factor):
    """factor < 1 darkens, > 1 lightens."""
    c = QColor(hex_color)
    return (c.darker(int(100 / factor)) if factor < 1 else c.lighter(int(100 * factor))).name()


def mix(a, b, t):
    ca, cb = QColor(a), QColor(b)
    return QColor(round(ca.red() + (cb.red() - ca.red()) * t),
                  round(ca.green() + (cb.green() - ca.green()) * t),
                  round(ca.blue() + (cb.blue() - ca.blue()) * t)).name()


class Theme:
    """The active palette. Widgets read colours from here (T.c['text'] …)."""

    def __init__(self):
        self.name = "dark"
        self.c = dict(THEMES["dark"])
        self.scale = 1.0

    def load(self, settings):
        name = settings["theme"]
        if name == "system":
            name = "light" if windows_prefers_light() else "dark"
        self.name = name if name in THEMES else "dark"
        c = dict(THEMES[self.name])
        custom = settings.get("custom_colors", {}).get(self.name, {})
        for key in ("side", "main", "rail"):
            value = QColor(custom.get(key, ""))
            if value.isValid():
                # Keep the active theme's text legible even with saturated colour choices.
                r, g, b, _ = value.getRgb()
                lightness = (r*299 + g*587 + b*114)/1000
                if self.name == "light" and lightness < 202:
                    c[key] = mix(value.name(), "#ffffff", (202-lightness)/(255-lightness))
                elif self.name != "light" and lightness > 66:
                    c[key] = mix(value.name(), "#000000", 1-66/lightness)
                else:
                    c[key] = value.name()
        if custom:
            for k, t in (("msg_hover", .06), ("hover", .09), ("active", .15),
                         ("divider", .14), ("input", .08)):
                c[k] = mix(c["main" if k == "msg_hover" else "side"], c["header"], t)
        accent = settings["accent"]
        def linear(x):
            return x/12.92 if x <= .04045 else ((x + .055)/1.055)**2.4
        r, g, b, _ = QColor(accent).getRgbF()
        bright = .2126*linear(r) + .7152*linear(g) + .0722*linear(b) > .18
        c.update(accent=accent, on_accent="#10131b" if bright else "#ffffff",
                 accent_hover=mix(accent, "#ffffff" if bright else "#000000", .13),
                 accent_down=mix(accent, "#ffffff" if bright else "#000000", .25),
                 accent_soft=mix(c["main"], accent, 0.18),
                 green="#087951" if self.name == "light" else "#35c894", red="#d33e59" if self.name == "light" else "#f1536a", yellow=YELLOW, white="#ffffff",
                 link="#006ce7" if self.name == "light" else "#00a8fc")
        self.c = c
        self.scale = max(0.8, min(1.4, settings["font_scale"] / 100))

    @property
    def light(self):
        return self.name == "light"

    def px(self, n):
        return round(n * self.scale)

    def font(self, size=10, weight=QFont.Normal):
        f = QFont(FONT_FAMILY)
        f.setPointSizeF(size * self.scale)
        f.setWeight(weight)
        return f


T = Theme()
FONT_FAMILY = "Segoe UI Variable Text"


def apply(app: QApplication, settings):
    T.load(settings)
    f = QFont(FONT_FAMILY)
    f.setPointSizeF(10 * T.scale)
    f.setHintingPreference(QFont.PreferNoHinting)
    app.setFont(f)
    app.setStyleSheet(stylesheet(_arrow_file(T.c["icon"])))


def _arrow_file(color):
    """Style sheets take images only from files: the combo box chevron in the theme colour."""
    from . import icons
    folder = Path(tempfile.gettempdir()) / "MarinCall"
    path = folder / f"chevron-{color.lstrip('#')}.png"
    try:
        if not path.exists():
            folder.mkdir(parents=True, exist_ok=True)
            icons.pixmap("chevron_down", color, 32, 2.4).save(str(path))
    except OSError:
        return ""
    return path.as_posix()


def stylesheet(arrow=""):
    c = T.c
    arrow_rule = (f'QComboBox::down-arrow {{ image: url("{arrow}"); width: 14px; height: 14px; }}'
                  if arrow else "")
    return f"""
    * {{ outline: none; }}
    QWidget {{ color: {c['text']}; background: transparent; }}
    QDialog {{ background: {c['main']}; }}
    QMainWindow, #Root {{ background: {c['main']}; }}
    QToolTip {{ background: {c['float']}; color: {c['header']}; border: none;
                padding: 6px 9px; border-radius: 5px; }}

    #Sidebar {{ background: {c['side']}; }}
    #SideHeader {{ background: {c['side']}; border-bottom: 1px solid {c['border']}; }}
    #SideHeader:hover {{ background: {c['hover']}; }}
    #UserPanel {{ background: {mix(c['side'], c['rail'], 0.55)}; }}
    #VoicePanel {{ background: {mix(c['side'], c['rail'], 0.55)};
                   border-bottom: 1px solid {c['divider']}; }}
    #Members {{ background: {c['side']}; }}
    #ChatHeader {{ background: {c['main']}; border-bottom: 1px solid {c['border']}; }}
    #Banner {{ background: {c['accent']}; }}
    #Banner QLabel {{ color: {c['on_accent']}; }}

    QScrollArea {{ border: none; background: transparent; }}
    QScrollArea > QWidget > QWidget {{ background: transparent; }}
    QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
    QScrollBar::handle:vertical {{ background: {mix(c['muted'], c['side'], 0.53)};
                                   border-radius: 3px; min-height: 34px; }}
    QScrollBar::handle:vertical:hover {{ background: {c['muted']}; }}
    QScrollBar::handle:vertical:pressed {{ background: {c['accent']}; }}
    QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page
        {{ height: 0; background: none; }}
    QScrollBar:horizontal {{ height: 10px; margin: 2px; }}
    QScrollBar::handle:horizontal {{ background: {c['active']}; min-width: 24px; border-radius: 3px; }}
    QProgressBar {{ border: none; border-radius: 5px; background: {c['active']};
                    color: {c['header']}; text-align: center; min-height: 10px; }}
    QProgressBar::chunk {{ background: {c['accent']}; border-radius: 5px; }}

    QLineEdit, QPlainTextEdit, QTextEdit {{
        background: {c['input']}; color: {c['text']}; border: 1px solid transparent; border-radius: 9px;
        padding: 8px 10px; selection-background-color: {c['accent']}; selection-color: {c['on_accent']}; }}
    QLineEdit:focus, QTextEdit:focus, QComboBox:focus {{ border-color: {c['accent']}; }}
    #Composer QPlainTextEdit {{ background: transparent; padding: 10px 2px; }}
    #ComposerBox {{ background: {c['input']}; border-radius: 14px; border: 1px solid {c['divider']}; }}

    QComboBox {{ background: {c['input']}; border: 1px solid transparent; border-radius: 9px; padding: 8px 12px;
                 padding-right: 34px; color: {c['text']}; min-height: 20px; }}
    QComboBox:hover {{ background: {c['active']}; }}
    QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: center right;
                            border: none; width: 34px; }}
    {arrow_rule}
    QComboBox QAbstractItemView {{ background: {c['float']}; color: {c['text']}; border: none;
        padding: 4px; selection-background-color: {c['accent']}; selection-color: {c['on_accent']};
        outline: none; }}

    QPushButton {{ background: {c['accent']}; color: {c['on_accent']}; border: 1px solid transparent; border-radius: 9px;
                   padding: 8px 16px; font-weight: 600; }}
    QPushButton:hover {{ background: {c['accent_hover']}; }}
    QPushButton:focus {{ border-color: {c['header']}; }}
    QPushButton:pressed {{ background: {c['accent_down']}; }}
    QPushButton:disabled {{ background: {c['active']}; color: {c['muted']}; }}
    QPushButton[kind="secondary"] {{ background: {c['active']}; color: {c['header']}; }}
    QPushButton[kind="secondary"]:hover {{ background: {shade(c['active'], 1.15) if not T.light else '#c9ccd1'}; }}
    QPushButton[kind="danger"] {{ background: {c['red']}; color: white; }}
    QPushButton[kind="danger"]:hover {{ background: {shade(c['red'], 0.85)}; }}
    QPushButton[kind="success"] {{ background: {c['green']}; color: white; }}
    QPushButton[kind="success"]:hover {{ background: {shade(c['green'], 0.85)}; }}
    QPushButton[kind="link"] {{ background: transparent; color: {c['text']}; font-weight: 500;
                                padding: 6px 8px; }}
    QPushButton[kind="link"]:hover {{ text-decoration: underline; }}
    QPushButton[kind="url"] {{ background: transparent; color: {c['link']}; font-weight: 500;
                               padding: 6px 4px; }}
    QPushButton[kind="url"]:hover {{ text-decoration: underline; }}

    QMenu {{ background: {c['float']}; border: 1px solid {c['divider']}; border-radius: 10px; padding: 6px; }}
    QMenu::item {{ padding: 7px 26px 7px 10px; border-radius: 3px; color: {c['text']}; }}
    QMenu::item:selected {{ background: {c['accent']}; color: {c['on_accent']}; }}
    QMenu::item[danger="true"] {{ color: {c['red']}; }}
    QMenu::separator {{ height: 1px; background: {c['divider']}; margin: 4px 6px; }}

    QSlider:horizontal {{ min-height: 26px; }}
    QSlider::groove:horizontal {{ height: 8px; background: {c['active']}; border-radius: 4px; }}
    QSlider::sub-page:horizontal {{ background: {c['accent']}; border-radius: 4px; }}
    QSlider::handle:horizontal {{ background: white; width: 10px; height: 24px; margin: -8px 0;
                                  border-radius: 4px; border: 1px solid {c['divider']}; }}

    QListWidget::indicator, QCheckBox::indicator {{ width: 15px; height: 15px;
        border: 1px solid {c['muted']}; border-radius: 5px; background: {c['input']}; }}
    QListWidget::indicator:checked, QCheckBox::indicator:checked {{
        background: {c['accent']}; border: 2px solid {c['header']}; }}
    QCheckBox {{ spacing: 8px; }}
    QRadioButton {{ spacing: 10px; padding: 4px 0; }}
    QRadioButton::indicator {{ width: 18px; height: 18px; border-radius: 10px;
                               border: 2px solid {c['icon']}; }}
    QRadioButton::indicator:checked {{ border: 2px solid {c['accent']};
        background: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5,
                    stop:0 {c['accent']}, stop:0.45 {c['accent']}, stop:0.5 transparent); }}

    QListWidget {{ background: {c['card']}; border: none; border-radius: 8px; padding: 4px; }}
    QListWidget::item {{ padding: 8px; border-radius: 4px; }}
    QListWidget::item:selected {{ background: {c['active']}; color: {c['header']}; }}
    QListWidget::item:hover {{ background: {c['hover']}; }}

    QLabel[role="h1"] {{ color: {c['header']}; font-size: {T.px(20)}pt; font-weight: 700; }}
    QLabel[role="h2"] {{ color: {c['header']}; font-size: {T.px(14)}pt; font-weight: 700; }}
    QLabel[role="caption"] {{ color: {c['muted']}; font-size: {T.px(8)}pt; font-weight: 700; }}
    QLabel[role="muted"] {{ color: {c['muted']}; }}
    QLabel[role="hint"] {{ color: {c['muted']}; font-size: {T.px(9)}pt; }}
    """


def style_window(widget):
    """Dark/coloured native title bar on Windows 10/11 to match the theme."""
    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        dwm = ctypes.windll.dwmapi

        def colorref(hex_color):
            q = QColor(hex_color)
            return ctypes.c_int(q.red() | (q.green() << 8) | (q.blue() << 16))

        dark = ctypes.c_int(0 if T.light else 1)
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), 4)            # immersive dark
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(colorref(T.c["rail"])), 4)  # caption
        dwm.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(colorref(T.c["header"])), 4)  # title text
    except (OSError, AttributeError):
        pass
