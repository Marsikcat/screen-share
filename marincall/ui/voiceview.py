"""Voice channel view (participant tiles, the stream you watch, controls) and the source picker."""

import math
import threading

from PySide6.QtCore import QObject, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout,
                               QLabel, QListWidget, QListWidgetItem, QMenu, QScrollArea, QSlider, QStackedWidget,
                               QToolButton, QVBoxLayout, QWidget, QWidgetAction)

from .. import appaudio, stream
from . import icons, theme
from .theme import T, mix
from .widgets import Avatar, IconButton, button, label
from .shareaudio import AudioPicker, change_audio

SMALL = (200, 112)              # participant tiles under the stream you watch
BADGE = "background: rgba(0,0,0,0.55); color: white; border-radius: 4px; padding: 3px 8px; font-weight: 600;"


def _clear(layout):
    while layout.count():
        it = layout.takeAt(0)
        if it.widget():
            it.widget().hide()              # gone at once, not on the next event loop pass
            it.widget().deleteLater()
        elif it.layout():
            _clear(it.layout())
            it.layout().deleteLater()


def _live_badge(size=8):
    live = QLabel("В ЭФИРЕ")
    live.setStyleSheet(f"background: {T.c['red']}; color: white; border-radius: 4px;"
                       f"font-size: {T.px(size)}pt; font-weight: 800; padding: 2px 6px;")
    return live


def _fit(img_w, img_h, rect):
    """The largest rect with the picture's aspect ratio inside `rect`, centred."""
    if img_w <= 0 or img_h <= 0:
        return rect
    k = min(rect.width() / img_w, rect.height() / img_h)
    w, h = img_w * k, img_h * k
    return QRectF(rect.x() + (rect.width() - w) / 2, rect.y() + (rect.height() - h) / 2, w, h)


def _draw_reconnecting(p, rect):
    """Over the stream while it is being restarted (no data for a few seconds)."""
    p.save()
    p.fillRect(rect, QColor(0, 0, 0, 140))
    p.setPen(QColor("white"))
    f = p.font()
    f.setBold(True)
    p.setFont(f)
    p.drawText(rect, Qt.AlignCenter, "Восстанавливаю трансляцию…")
    p.restore()


def _draw_frame(p, img, rect):
    """A decoded picture, letterboxed; it usually arrives at exactly the size it is shown."""
    dpr = p.device().devicePixelRatioF() if hasattr(p.device(), "devicePixelRatioF") else 1.0
    target = _fit(img.width() / dpr, img.height() / dpr, rect)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.drawImage(target, img)


class Tile(QFrame):
    """A participant. mode: "normal" | "small" (under a watched stream) | "watch" (the stream)."""

    def __init__(self, view, uid, mode="normal"):
        super().__init__()
        self.view, self.core, self.uid, self.mode = view, view.core, uid, mode
        m = self.core.member(uid)
        self.m = m
        self.preview = None          # live thumbnail of our own screen share
        self.frame = None            # the picture of the stream we watch (mode "watch")
        self.cam = None              # the person's camera, if it is on
        self.share_action = None
        self.stats = None
        self.speaking = self.core.is_speaking(uid) and not m["state"].get("muted")
        st = m["state"]
        self.setCursor(Qt.PointingHandCursor if st.get("streaming") and uid != self.core.me
                       else Qt.ArrowCursor)
        lay = QVBoxLayout(self)
        small = mode == "small"
        lay.setContentsMargins(8, 6, 8, 6) if small else lay.setContentsMargins(12, 10, 12, 10)
        top = QHBoxLayout()
        if st.get("streaming"):
            live = _live_badge(7 if small else 8)
            if (self.core.sender.paused if uid == self.core.me else st.get("share_paused")):
                live.setText("ПАУЗА")
                live.setStyleSheet(BADGE + "font-weight: 700;")
            top.addWidget(live)
        top.addStretch(1)
        if mode == "watch":
            self.stats = QLabel()
            self.stats.setStyleSheet(BADGE + "font-weight: 500;")
            top.addWidget(self.stats)
            for name, tip, fn in (("screen", "Во весь экран (F, двойной щелчок)", view.open_fullscreen),
                                  ("x", "Прекратить просмотр", self.core.unwatch)):
                b = QToolButton()                   # white on the picture, whatever the theme
                b.setIcon(icons.icon(name, "white", 18))
                b.setIconSize(QSize(18, 18))
                b.setFixedSize(30, 30)
                b.setToolTip(tip)
                b.setAccessibleName(tip)
                b.setCursor(Qt.PointingHandCursor)
                b.setStyleSheet("QToolButton { background: rgba(0,0,0,0.55); border: none; border-radius: 4px; }"
                                "QToolButton:hover { background: rgba(0,0,0,0.8); }")
                b.clicked.connect(fn)
                top.addWidget(b)
        lay.addLayout(top)
        lay.addStretch(1)
        self.avatar = Avatar.of(m, 44 if small else 76)
        if mode != "watch":
            center = QHBoxLayout()
            center.addStretch(1)
            center.addWidget(self.avatar)
            center.addStretch(1)
            lay.addLayout(center)
        else:
            self.avatar.hide()
        if st.get("streaming") and mode == "normal":
            lay.addSpacing(8)
            if uid == self.core.me:
                self.avatar.hide()          # the preview itself shows who is sharing what
                self.stats = QLabel()
                self.stats.setAlignment(Qt.AlignCenter)
                self.stats.setStyleSheet(BADGE)
                lay.addWidget(self.stats, 0, Qt.AlignHCenter)
                lay.addSpacing(6)
            row = QHBoxLayout()
            row.addStretch(1)
            if uid == self.core.me:
                b = button("Остановить трансляцию", "danger", self.core.stop_stream)
            else:
                b = button("Смотреть трансляцию", None, lambda: self.core.watch(uid))
            self.share_action = b
            row.addWidget(b)
            row.addStretch(1)
            lay.addLayout(row)
        elif st.get("streaming") and small and uid == self.core.me:
            self.avatar.hide()
        lay.addStretch(1)
        bottom = QHBoxLayout()
        name = QLabel(m["name"] + (" (вы)" if uid == self.core.me else ""))
        name.setStyleSheet(BADGE + (f"font-size: {T.px(8)}pt; padding: 2px 6px;" if small else ""))
        bottom.addWidget(name)
        for flag, icon_name in (("muted", "mic_off"), ("deafened", "headphones_off")):
            if st.get(flag):
                ic = QLabel()
                ic.setPixmap(icons.pixmap(icon_name, "white", 14 if small else 16))
                ic.setStyleSheet("background: rgba(0,0,0,0.55); border-radius: 4px; padding: 3px;")
                bottom.addWidget(ic)
        bottom.addStretch(1)
        lay.addLayout(bottom)
        self.avatar.set_speaking(self.speaking)
        self.update_stats()

    def set_speaking(self, on):
        self.speaking = on
        self.avatar.set_speaking(on)
        self.update()

    def set_preview(self, pixmap):
        self.preview = pixmap
        self.update()

    def set_frame(self, img):
        self.frame = img
        self.update()

    def set_camera(self, img):
        self.cam = img
        if img is not None and self.mode != "watch":
            self.avatar.hide()                   # the face is the avatar now
        self.update()

    def update_stats(self):
        if self.stats is None:
            return
        if self.mode == "watch":
            w, h = self.core.viewer.source_size
            fps = self.core.viewer.fps
            self.stats.setText(f"{w}×{h} · {fps:.0f} к/с" if w else "Подключаемся…")
        else:
            rate = self.core.sender.bitrate()
            names = self.core.watcher_names()
            who = f"смотрят: {names}" if names else "никто не смотрит"
            caption = ("Показ на паузе · " + who if self.core.sender.paused else
                       f"{who} · {rate:.1f} Мбит/с".replace(".", ","))
            self.stats.setText(self.stats.fontMetrics().elidedText(caption, Qt.ElideMiddle, max(120, self.width() - 52)))
            self.stats.setToolTip(caption)

    def paintEvent(self, e):
        self._paint(e)
        if self.uid == self.core.me and self.mode != "watch" and (
                (self.preview is not None and self.core.preview.paused)
                or (self.cam is not None and self.core.cameras.paused(self.uid))):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            path = QPainterPath()
            path.addRoundedRect(QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5), 10, 10)
            p.fillPath(path, QColor(0, 0, 0, 120))
            p.setPen(QColor("white"))
            f = p.font()
            f.setBold(True)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignCenter, "Предпросмотр на паузе\nокно MarinCall не активно")

    def _paint(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        watching = self.mode == "watch"
        p.setBrush(QColor("#000000" if watching else mix(self.m["color"], T.c["rail"], 0.55)))
        p.setPen(QPen(QColor(T.c["green"]), 3) if self.speaking and not watching else Qt.NoPen)
        p.drawRoundedRect(r, 10, 10)
        if not watching and self.uid == self.core.me and self.core.sender.running and self.core.sender.paused:
            p.setBrush(QColor("#121d2b"))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(r, 10, 10)
            return
        if not watching and self.cam is not None and not self.cam.isNull() and self.preview is None:
            path = QPainterPath()
            path.addRoundedRect(r, 10, 10)
            p.setClipPath(path)
            img = self.cam
            k = max(r.width() / img.width(), r.height() / img.height())     # cover the tile
            w, h = img.width() * k, img.height() * k
            if self.uid == self.core.me:         # yourself as in a mirror, as every app shows it
                p.translate(r.x() + r.right(), 0)
                p.scale(-1, 1)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.drawImage(QRectF(r.center().x() - w / 2, r.center().y() - h / 2, w, h), img)
            p.resetTransform()
            p.setClipping(False)
            if self.speaking:
                p.setPen(QPen(QColor(T.c["green"]), 3))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(r, 10, 10)
            return
        picture = self.frame if watching else self.preview
        if picture is not None and not picture.isNull():
            path = QPainterPath()
            path.addRoundedRect(r, 10, 10)
            p.setClipPath(path)
            if watching:
                _draw_frame(p, picture, r)
                if self.core.viewer.stalled:
                    _draw_reconnecting(p, r)
            else:
                scaled = picture.scaled(self.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                p.drawPixmap(int((self.width() - scaled.width()) / 2),
                             int((self.height() - scaled.height()) / 2), scaled)
            p.setClipping(False)
            if self.speaking and not watching:
                p.setPen(QPen(QColor(T.c["green"]), 3))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(r, 10, 10)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.share_action is not None:
            small = self.height() < T.px(210) or self.width() < T.px(315)
            mine = self.uid == self.core.me
            self.avatar.setVisible(not small and not mine and self.cam is None)
            if self.stats is not None:
                self.stats.setVisible(not small)
            self.share_action.setText(("Остановить" if mine else "Смотреть") +
                                      ("" if small else " трансляцию"))
            self.share_action.setMinimumHeight(30)
            self.share_action.setStyleSheet("padding: 4px 10px;" if small else "")
            self.layout().setSpacing(1 if small else 6)
        if self.mode == "watch":
            self.view.update_target()
        else:                                   # the camera picture is made to fit the tile
            dpr = self.devicePixelRatioF()
            self.core.cameras.set_target(self.uid, (int(self.width() * dpr), int(self.height() * dpr)))

    def mouseDoubleClickEvent(self, e):
        if self.mode == "watch":
            self.view.open_fullscreen()
        elif self.uid != self.core.me and self.m["state"].get("streaming"):
            self.core.watch(self.uid)

    def contextMenuEvent(self, e):
        if self.mode == "watch":
            self.view.stream_menu(e.globalPos())
        else:
            self.window().sidebar.member_menu(self.uid, e.globalPos())


class StreamWindow(QWidget):
    """The stream you watch, full screen. Esc, F or a double click returns to the app."""

    def __init__(self, view, title):
        super().__init__(None, Qt.Window)
        self.view = view
        self.frame = None
        self.setWindowTitle(title)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setCursor(Qt.BlankCursor)
        self._cursor_timer = QTimer(self, singleShot=True, interval=2000,
                                    timeout=lambda: self.setCursor(Qt.BlankCursor))
        self.setMouseTracking(True)

    def set_frame(self, img):
        self.frame = img
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#000000"))
        if self.frame is not None and not self.frame.isNull():
            _draw_frame(p, self.frame, QRectF(self.rect()))
        if self.view.core.viewer.stalled:
            _draw_reconnecting(p, QRectF(self.rect()))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.view.update_target()

    def mouseMoveEvent(self, e):
        self.setCursor(Qt.ArrowCursor)          # show the cursor for a moment when it moves
        self._cursor_timer.start()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Escape, Qt.Key_F, 0x410):     # 0x410: «А» – F on the Russian layout
            self.close()
        else:
            super().keyPressEvent(e)

    def mouseDoubleClickEvent(self, e):
        self.close()

    def contextMenuEvent(self, e):
        self.view.stream_menu(e.globalPos())

    def closeEvent(self, e):
        self.view.fullscreen_closed(self)
        super().closeEvent(e)


class MiniPlayer(QFrame):
    """The stream you watch, small in a corner while you are elsewhere in the app.
    Drag it anywhere; double click — back to the voice channel."""

    W, H = 336, 189

    def __init__(self, window, core):
        super().__init__(window)
        self.win, self.core = window, core
        self.frame = None
        self._drag = None
        self._corner = None             # offset from the bottom-right corner, kept on resize
        self.setFixedSize(self.W, self.H)
        self.setCursor(Qt.OpenHandCursor)
        self.setToolTip("Двойной щелчок – вернуться к трансляции, перетащите, чтобы подвинуть")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        top = QHBoxLayout()
        top.setSpacing(4)
        self.title = QLabel()
        self.title.setStyleSheet(BADGE)
        top.addWidget(self.title)
        top.addStretch(1)
        for name, tip, fn in (("volume", "Вернуться к трансляции", self.back),
                              ("screen", "Во весь экран", lambda: self.win.voiceview.open_fullscreen()),
                              ("x", "Прекратить просмотр", self.core.unwatch)):
            b = QToolButton()
            b.setIcon(icons.icon(name, "white", 16))
            b.setIconSize(QSize(16, 16))
            b.setFixedSize(28, 28)
            b.setToolTip(tip)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet("QToolButton { background: rgba(0,0,0,0.55); border: none; border-radius: 4px; }"
                            "QToolButton:hover { background: rgba(0,0,0,0.8); }")
            b.clicked.connect(fn)
            top.addWidget(b)
        lay.addLayout(top)
        lay.addStretch(1)
        self.hide()

    def set_frame(self, img):
        self.frame = img
        self.update()

    def refresh_title(self):
        uid = self.core.viewer.uid
        self.title.setText(f"Трансляция · {self.core.name_of(uid)}" if uid else "")

    def place(self):
        """Bottom-right above the message box, or where it was dragged to."""
        w, h = self.win.width(), self.win.height()
        dx, dy = self._corner or (24, 96)
        x = max(8, min(w - self.W - 8, w - self.W - dx))
        y = max(8, min(h - self.H - 8, h - self.H - dy))
        self.move(x, y)
        self.raise_()

    def back(self):
        uid = self.core.viewer.uid
        cid = self.core.states.get(uid, {}).get("voice") if uid else None
        if cid:
            self.win.open_channel(cid)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(r, 10, 10)
        p.fillPath(path, QColor("#000000"))
        if self.frame is not None and not self.frame.isNull():
            p.setClipPath(path)
            _draw_frame(p, self.frame, r)
            if self.core.viewer.stalled:
                _draw_reconnecting(p, r)
            p.setClipping(False)
        p.setPen(QPen(QColor(T.c["border"]), 1))
        p.drawPath(path)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = e.position().toPoint()
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            pos = self.mapToParent(e.position().toPoint() - self._drag)
            w, h = self.win.width(), self.win.height()
            pos.setX(max(8, min(w - self.W - 8, pos.x())))
            pos.setY(max(8, min(h - self.H - 8, pos.y())))
            self.move(pos)
            self._corner = (w - self.W - pos.x(), h - self.H - pos.y())

    def mouseReleaseEvent(self, e):
        self._drag = None
        self.setCursor(Qt.OpenHandCursor)

    def mouseDoubleClickEvent(self, e):
        self.back()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.win.voiceview.update_target()


def richtext_escape(text):
    import html
    return html.escape(text)


class VoiceView(QWidget):
    stream_requested = Signal()

    def __init__(self, core):
        super().__init__()
        self.core = core
        self.cid = None
        self.tiles = {}
        self.preview = None                 # last frame of our own screen share
        self.frame = None                   # last picture of the stream we watch
        self.big = None                     # the tile showing it
        self.full = None                    # …or the full-screen window
        self.mini = None                    # …or the mini player (set by the main window)
        self.window_shown = True            # False while the window is minimized or in the tray
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        header = QFrame()
        header.setObjectName("ChatHeader")
        header.setFixedHeight(48)
        h = QHBoxLayout(header)
        h.setContentsMargins(16, 0, 16, 0)
        self.channel_icon = QLabel()
        self.title = QLabel()
        self.title.setMinimumWidth(1)
        self.title.setStyleSheet(f"color: {T.c['header']}; font-weight: 700; font-size: {T.px(11)}pt;")
        h.addWidget(self.channel_icon)
        h.addWidget(self.title)
        h.addStretch(1)
        self.connection = button("Связь", "secondary", self._diagnostics)
        h.addWidget(self.connection)
        self.audio_btn = button("Звук эфира", "secondary", lambda: change_audio(self, core.sender))
        h.addWidget(self.audio_btn)
        self.source_btn = IconButton("screen", "Сменить окно или экран")
        self.source_btn.clicked.connect(lambda: self.stream_requested.emit())
        h.addWidget(self.source_btn)
        self.pause_btn = IconButton("pause", "Приостановить показ и звук эфира")
        self.pause_btn.clicked.connect(lambda: core.pause_stream())
        h.addWidget(self.pause_btn)
        self.sound_note = QLabel()
        self.sound_note.setStyleSheet(f"color: {T.c['text']}; background: {T.c['side']}; border-radius: 10px;"
                                      f"padding: 3px 10px;")
        self.sound_note.hide()
        h.addWidget(self.sound_note, 0, Qt.AlignVCenter)
        self._note_timer = QTimer(self, singleShot=True, interval=3000, timeout=self.sound_note.hide)
        core.sound_played.connect(self._sound_played)
        lay.addWidget(header)

        stage_bg = T.c["rail"] if not T.light else T.c["side"]
        self.stage = QWidget()
        self.stage.setObjectName("Stage")
        self.stage.setAttribute(Qt.WA_StyledBackground, True)
        self.stage.setStyleSheet(f"#Stage {{ background: {stage_bg}; }}")
        self.grid = QVBoxLayout(self.stage)          # rows of tiles, each row centred
        self.grid.setContentsMargins(24, 24, 24, 24)
        self.grid.setSpacing(12)
        lay.addWidget(self.stage, 1)

        self.controls = QFrame()
        self.controls.setObjectName("VoiceControls")
        self.controls.setStyleSheet(f"#VoiceControls {{ background: {stage_bg}; }}")
        c = QHBoxLayout(self.controls)
        c.setContentsMargins(0, 8, 0, 20)
        c.setSpacing(9)
        self.buttons = []
        c.addStretch(1)
        self.b_mic = self._round("mic", "Микрофон", core.toggle_mute)
        self.b_cam = self._round("video", "Камера", core.toggle_camera)
        self.b_deaf = self._round("headphones", "Звук", core.toggle_deafen)
        self.b_share = self._round("screen", "Демонстрация экрана", self._share)
        self.b_sound = self._round("music", "Звуковая панель", self._soundboard)
        self.b_leave = self._round("phone_off", "Отключиться", core.leave_voice, danger=True)
        for b in (self.b_mic, self.b_deaf, self.b_cam, self.b_share, self.b_sound, self.b_leave):
            c.addWidget(b)
            self.buttons.append(b)
        c.addStretch(1)
        lay.addWidget(self.controls)

        core.voice_changed.connect(self.rebuild)
        core.stream_changed.connect(self.rebuild)
        core.members_changed.connect(self.rebuild)
        core.speaking_changed.connect(self._speaking)
        core.preview.frame.connect(self._on_preview)
        core.cameras.frame_ready.connect(self._on_camera)
        self.cam_frames = {}                # uid -> last camera picture (survives rebuilds)
        core.viewer.frame_ready.connect(self._on_frame)
        self._stats_timer = QTimer(self, interval=1000, timeout=self._update_stats)
        self._stats_timer.start()

    def _diagnostics(self):
        from .diagnostics import Diagnostics
        Diagnostics(self.core, self).exec()

    def _compact(self):
        small = self.core.s.get("compact_voice") or self.width() < 560 or self.height() < 470
        for b in self.buttons:
            size = 38 if small else 52
            b.setFixedSize(size, size)
            b.setIconSize(QSize(19, 19) if small else QSize(23, 23))

    def _round(self, name, tip, fn, danger=False):
        b = QToolButton()
        b.setToolTip(tip)
        b.setAccessibleName(tip)
        b.setCursor(Qt.PointingHandCursor)
        b.setFixedSize(56, 56)
        b.setIconSize(QSize(24, 24))
        b.clicked.connect(fn)
        b._name, b._danger = name, danger
        return b

    def _paint_round(self, b, name, active, lit=False):
        bg = T.c["red"] if (b._danger or active) else (T.c["green"] if lit else T.c["active"])
        b.setIcon(icons.icon(name, "white" if (b._danger or active or lit) else T.c["header"], 24))
        b.setStyleSheet(f"QToolButton {{ background: {bg}; border: 2px solid transparent; border-radius: 17px; }}"
                        f"QToolButton:focus {{ border-color: {T.c['accent']}; }}"
                        f"QToolButton:pressed {{ background: {T.c['rail']}; }}"
                        f"QToolButton:hover {{ background: {mix(bg, '#ffffff', 0.12)}; }}")

    def _soundboard(self):
        from .soundboard import open_soundboard
        self._board = open_soundboard(self.b_sound, self.core)

    def _sound_played(self, uid, what):
        """«Борис: 🥁 Ба-дум-тсс» in the header for a few seconds."""
        self.sound_note.setText(f"<b>{richtext_escape(self.core.name_of(uid))}</b>: {richtext_escape(what)}")
        self.sound_note.show()
        self._note_timer.start()

    def _share(self):
        if self.core.sender.running:
            self.core.stop_stream()
        else:
            self.stream_requested.emit()

    def set_channel(self, cid):
        self.cid = cid
        self.rebuild()

    def rebuild(self):
        if not self.cid:
            return
        ch = self.core.channel(self.cid)
        if not ch:
            return
        self.channel_icon.setPixmap(icons.pixmap("lock" if ch.get("members") else "volume", T.c["muted"], 22))
        self.channel_icon.setToolTip("Приватный канал" if ch.get("members") else "")
        self.title.setText(ch["name"])
        self.title.setToolTip(ch["name"])
        _clear(self.grid)
        self.tiles, self.big = {}, None
        joined = self.core.my_voice == self.cid
        uids = self.core.voice_members(self.cid)
        watched = self.core.viewer.uid if joined and self.core.viewer.uid in uids else None
        if watched is None:
            self.frame = None
            if self.full:
                self.full.close()
        if not joined:
            self.grid.addStretch(1)
            self.grid.addWidget(self._invite(ch, uids), 0, Qt.AlignHCenter)
            self.grid.addStretch(1)
        elif watched:
            # the stream you watch fills the stage, everyone else in a row underneath
            self.big = Tile(self, watched, "watch")
            self.big.set_frame(self.frame)
            self.tiles[watched] = self.big
            self.grid.addWidget(self.big, 1, Qt.AlignHCenter)
            row = QHBoxLayout()
            row.setSpacing(10)
            row.addStretch(1)
            for uid in uids:
                if uid != watched:
                    t = Tile(self, uid, "small")
                    if uid == self.core.me and self.core.sender.running:
                        t.set_preview(self.preview)
                    self._camera_to(t)
                    t.setFixedSize(*SMALL)
                    self.tiles[uid] = t
                    row.addWidget(t)
            row.addStretch(1)
            self.grid.addLayout(row)
            self._size_tiles()
        else:
            self.grid.addStretch(1)
            cols = max(1, min(4, math.ceil(math.sqrt(len(uids)))))
            for start in range(0, len(uids), cols):
                row = QHBoxLayout()
                row.setSpacing(12)
                row.addStretch(1)
                for uid in uids[start:start + cols]:
                    t = Tile(self, uid)
                    if uid == self.core.me and self.core.sender.running:
                        t.set_preview(self.preview)
                    self._camera_to(t)
                    self.tiles[uid] = t
                    row.addWidget(t)
                row.addStretch(1)
                self.grid.addLayout(row)
            self._cols = cols
            self._size_tiles()
            self.grid.addStretch(1)
        self.controls.setVisible(joined)
        for b in (self.audio_btn, self.source_btn, self.pause_btn):
            b.setVisible(joined and self.core.sender.running)
        paused = self.core.sender.paused
        self.pause_btn.set_icon("play" if paused else "pause")
        self.pause_btn.setToolTip("Продолжить показ" if paused else "Приостановить показ и звук эфира")
        self.audio_btn.setEnabled(not paused)
        if paused or not self.core.sender.running:
            self.preview = None
            if tile := self.tiles.get(self.core.me):
                tile.set_preview(None)
                if paused and tile.stats is not None:
                    tile.stats.setText("Показ на паузе")
        self._compact()
        self._update_stats()
        s = self.core.s
        self._paint_round(self.b_mic, "mic_off" if s["muted"] or s["deafened"] else "mic",
                          s["muted"] or s["deafened"])
        self._paint_round(self.b_deaf, "headphones_off" if s["deafened"] else "headphones", s["deafened"])
        cam_on = self.core.camera_on()
        self._paint_round(self.b_cam, "video" if cam_on else "video_off", False, lit=cam_on)
        self.b_cam.setToolTip("Выключить камеру" if cam_on else "Включить камеру")
        self._paint_round(self.b_share, "screen_off" if self.core.sender.running else "screen",
                          self.core.sender.running)
        self._paint_round(self.b_sound, "music", False)
        self._paint_round(self.b_leave, "phone_off", False)
        self.update_target()

    _cols = 1

    def _size_tiles(self):
        if not self.tiles:
            return
        if self.big is not None:
            others = len(self.tiles) - 1
            w_avail = self.stage.width() - 48
            thumb = max(96, min(SMALL[0], (w_avail + 10) // max(1, others) - 10))
            for tile in self.tiles.values():
                if tile != self.big:
                    tile.setFixedSize(thumb, max(84, thumb * 9 // 16))
            h_avail = self.stage.height() - 48 - ((SMALL[1] + 12) if others else 0)
            w = int(max(320, min(w_avail, h_avail * 16 / 9)))
            self.big.setFixedSize(w, w * 9 // 16)
            return
        cols = self._cols
        rows = math.ceil(len(self.tiles) / cols)
        w_avail = (self.stage.width() - 48 - 12 * (cols - 1)) / cols
        h_avail = (self.stage.height() - 48 - 12 * (rows - 1)) / rows
        w = int(max(160, min(720, w_avail, h_avail * 16 / 9)))
        for t in self.tiles.values():
            t.setFixedSize(w, w * 9 // 16)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._compact()
        self._size_tiles()

    # ── the stream you watch ────────────────────────────────────────
    def update_target(self):
        """Tell the decoder how big the picture is shown, and whether anyone sees it."""
        viewer = self.core.viewer
        self.core.cameras.set_visible(self.isVisible() and self.window_shown)
        if not self.window_shown and not (self.full is not None and self.full.isActiveWindow()):
            shown = None
        elif self.full is not None:
            shown = self.full
        elif self.big is not None and self.isVisible():
            shown = self.big
        elif self.mini is not None and self.mini.isVisible():
            shown = self.mini
        else:
            shown = None
        viewer.show_video = shown is not None
        if shown is not None:
            dpr = shown.devicePixelRatioF()
            viewer.target = (max(160, int(shown.width() * dpr)), max(90, int(shown.height() * dpr)))

    def _on_frame(self):
        img = self.core.viewer.take_frame()
        if img is None:
            return
        self.frame = img
        if self.full is not None:
            self.full.set_frame(img)
        elif self.big is not None and self.isVisible():
            self.big.set_frame(img)
        elif self.mini is not None and self.mini.isVisible():
            self.mini.set_frame(img)

    def open_fullscreen(self):
        uid = self.core.viewer.uid
        if not uid:
            return
        if self.full is None:
            self.full = StreamWindow(self, f"Трансляция – {self.core.name_of(uid)}")
            self.full.set_frame(self.frame)
            screen = self.window().screen()
            if screen:
                self.full.setGeometry(screen.geometry())
            self.full.showFullScreen()
        self.full.raise_()
        self.full.activateWindow()
        self._mini_changed()
        self.update_target()

    def _mini_changed(self):
        win = self.window()
        if hasattr(win, "update_mini"):
            win.update_mini()

    def fullscreen_closed(self, win):
        if self.full is win:
            self.full = None
            self._mini_changed()
            if self.big is not None and self.frame is not None:
                self.big.set_frame(self.frame)
            self.update_target()

    def stream_menu(self, pos):
        s = self.core.s
        m = QMenu(self)
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(10, 6, 10, 6)
        cap = label(f"Громкость трансляции · {s['stream_volume']}%", "caption")
        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, 200)
        slider.setValue(s["stream_volume"])
        slider.setMinimumWidth(200)

        def changed(val):
            s["stream_volume"] = val
            cap.setText(f"Громкость трансляции · {val}%")
        slider.valueChanged.connect(changed)
        slider.sliderReleased.connect(s.save)
        v.addWidget(cap)
        v.addWidget(slider)
        act = QWidgetAction(m)
        act.setDefaultWidget(box)
        m.addAction(act)
        quality = m.addMenu("Качество для меня")
        for cap, title in enumerate(("Автоматически", "До 720p · 30 FPS", "До 360p · 20 FPS")):
            action = quality.addAction(title)
            action.setCheckable(True)
            action.setChecked(s.get("stream_cap", 0) == cap)
            action.triggered.connect(lambda checked=False, level=cap: self.core.set_stream_cap(level))
        m.addSeparator()
        if self.full is None:
            m.addAction("Во весь экран", self.open_fullscreen)
        else:
            m.addAction("Выйти из полноэкранного режима", self.full.close)
        m.addAction("Прекратить просмотр", self.core.unwatch)
        m.exec(pos)

    def showEvent(self, e):
        super().showEvent(e)
        self.update_target()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.update_target()          # in another channel: keep the sound, skip the pictures

    def refresh_paused(self):
        for tile in self.tiles.values():
            tile.update()

    def _camera_to(self, tile):
        if self.core.cameras.has(tile.uid) and tile.uid in self.cam_frames:
            tile.set_camera(self.cam_frames[tile.uid])
        elif not self.core.cameras.has(tile.uid):
            self.cam_frames.pop(tile.uid, None)

    def _on_camera(self, uid):
        img = self.core.cameras.take_frame(uid)
        if img is None:
            return
        self.cam_frames[uid] = img
        tile = self.tiles.get(uid)
        if tile is not None and tile.mode != "watch":
            tile.set_camera(img)
            dpr = tile.devicePixelRatioF()           # decode at the size the tile has now
            self.core.cameras.set_target(uid, (int(tile.width() * dpr), int(tile.height() * dpr)))

    def _invite(self, ch, uids):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(10)
        v.addWidget(label(ch["name"], "h1"), 0, Qt.AlignHCenter)
        who = ", ".join(self.core.name_of(u) for u in uids) if uids else "Пока никого нет"
        v.addWidget(label(who, "muted"), 0, Qt.AlignHCenter)
        row = QHBoxLayout()
        row.addStretch(1)
        for u in uids[:8]:
            row.addWidget(Avatar.of(self.core.member(u), 40))
        row.addStretch(1)
        v.addLayout(row)
        b = button("Присоединиться к голосовому каналу", "success",
                   lambda: self.core.join_voice(self.cid))
        b.setMinimumHeight(40)
        v.addWidget(b, 0, Qt.AlignHCenter)
        return w

    def _speaking(self, uid, on):
        t = self.tiles.get(uid)
        if t:
            t.set_speaking(on and not self.core.member(uid)["state"].get("muted"))

    def _on_preview(self, image):
        if self.core.sender.paused or not self.core.sender.running:
            return
        self.preview = QPixmap.fromImage(image)
        tile = self.tiles.get(self.core.me)
        if tile:
            tile.set_preview(self.preview)

    def _update_stats(self):
        if not self.isVisible():
            return
        if self.core.reconnecting:
            self.connection.setText(self.core.call_status())
            return
        samples = [v[-1] for uid, v in self.core.mesh.history.items()
                   if v and uid in self.core.voice.allowed and v[-1]["rtt"] is not None]
        if samples:
            delay = max(s["rtt"] for s in samples)
            loss = max(s["loss"] for s in samples)
            grade = "Хорошая" if delay < 100 and loss < 2 else "Средняя" if delay < 220 and loss < 5 else "Слабая"
            self.connection.setText(f"{grade} · {delay:.0f} мс")
            self.connection.setToolTip(f"Максимальная задержка в канале. Потери до {loss:.1f}%")
        else:
            self.connection.setText("Диагностика")
        for tile in self.tiles.values():
            if tile.stats is not None:
                tile.update_stats()


def _thumbnail(mon):
    try:
        import mss
        with mss.MSS() as sct:
            shot = sct.grab({"left": mon["left"], "top": mon["top"],
                             "width": mon["width"], "height": mon["height"]})
        img = QImage(shot.rgb, shot.width, shot.height, shot.width * 3, QImage.Format_RGB888)
        return QPixmap.fromImage(img.scaled(256, 144, Qt.KeepAspectRatio, Qt.SmoothTransformation))
    except Exception:
        return icons.pixmap("screen", T.c["muted"], 96, 1.2)


class _Thumbs(QObject):
    """Window pictures made in a background thread, handed to the picker one by one."""

    ready = Signal(int, QImage)


class SourcePicker(QDialog):
    """Pick a monitor or a window, quality and audio, then start streaming."""

    def __init__(self, core, parent):
        super().__init__(parent)
        self.core = core
        self.source = None
        self.setWindowTitle("Демонстрация экрана")
        self.setMinimumSize(590, 490)
        self.resize(650, 574)
        self.switching = core.sender.running
        self.apps = list(core.sender.apps) if self.switching and core.sender.audio == stream.APPS_AUDIO else []
        self.setStyleSheet(f"QDialog {{ background: {T.c['main']}; }}")
        v = QVBoxLayout(self)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(12)
        v.addWidget(label("Демонстрация экрана", "h2"))
        hint = ("Показ и звук эфира на паузе. Выберите новый источник для всех зрителей."
                if self.switching else "Смотреть смогут участники вашего голосового канала.")
        v.addWidget(label(hint, "muted", wrap=True))
        tabs = QHBoxLayout()
        self.tab_group = QButtonGroup(self)
        self.pages = QStackedWidget()
        for i, name in enumerate(("Экраны", "Окна")):
            b = QToolButton()
            b.setText(name)
            b.setCheckable(True)
            b.setChecked(i == 0)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet(f"QToolButton {{ border: none; padding: 6px 14px; border-radius: 4px;"
                            f"color: {T.c['muted']}; font-weight: 600; }}"
                            f"QToolButton:checked {{ background: {T.c['active']}; color: {T.c['header']}; }}"
                            f"QToolButton:hover {{ color: {T.c['header']}; }}")
            self.tab_group.addButton(b, i)
            tabs.addWidget(b)
        tabs.addStretch(1)
        self.tab_group.idClicked.connect(self._tab)
        v.addLayout(tabs)

        screens = QWidget()
        grid = QGridLayout(screens)
        grid.setContentsMargins(0, 4, 0, 0)
        grid.setSpacing(12)
        self.mon_group = QButtonGroup(self)
        self.monitors = stream.list_monitors()
        for i, mon in enumerate(self.monitors):
            b = QToolButton()
            b.setCheckable(True)
            b.setIcon(QIcon(_thumbnail(mon)))
            b.setIconSize(QSize(256, 144))
            b.setText(mon["label"])
            b.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet(f"QToolButton {{ background: {T.c['side']}; border: 2px solid transparent;"
                            f"border-radius: 8px; padding: 8px; color: {T.c['text']}; }}"
                            f"QToolButton:checked {{ border: 2px solid {T.c['accent']}; }}"
                            f"QToolButton:hover {{ background: {T.c['hover']}; }}")
            self.mon_group.addButton(b, i)
            grid.addWidget(b, i // 2, i % 2)
            if i == 0:
                b.setChecked(True)
        grid.setRowStretch(math.ceil(len(self.monitors) / 2), 1)    # thumbnails stay at the top
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(screens)
        self.pages.addWidget(area)
        self.win_list = QListWidget()
        self.win_list.setViewMode(QListWidget.IconMode)            # a grid of pictures, as in Discord
        self.win_list.setIconSize(QSize(224, 126))
        self.win_list.setGridSize(QSize(248, 172))
        self.win_list.setResizeMode(QListWidget.Adjust)
        self.win_list.setMovement(QListWidget.Static)
        self.win_list.setWordWrap(True)
        self.win_list.setUniformItemSizes(True)
        self.win_list.setStyleSheet(
            f"QListWidget {{ background: transparent; border: none; }}"
            f"QListWidget::item {{ background: {T.c['side']}; border: 2px solid transparent; border-radius: 8px;"
            f"color: {T.c['text']}; padding: 6px; margin: 4px; }}"
            f"QListWidget::item:selected {{ border: 2px solid {T.c['accent']}; color: {T.c['header']}; }}"
            f"QListWidget::item:hover {{ background: {T.c['hover']}; }}")
        self.windows = stream.list_windows(exclude_titles=(parent.windowTitle(),))
        blank = QPixmap(224, 126)
        blank.fill(QColor(T.c["rail"] if not T.light else T.c["active"]))
        p = QPainter(blank)
        p.drawPixmap((224 - 48) // 2, (126 - 48) // 2, icons.pixmap("screen", T.c["muted"], 48, 1.4))
        p.end()
        for w in self.windows:
            w["audio_birth"] = (appaudio.process(w["pid"]) or {}).get("birth")
            title = w["title"] if len(w["title"]) <= 44 else w["title"][:43] + "…"
            item = QListWidgetItem(QIcon(blank), title)
            item.setToolTip(w["title"])
            item.setData(Qt.UserRole, w)
            self.win_list.addItem(item)
        self.win_list.itemDoubleClicked.connect(lambda _: self._accept())
        self._thumbs = _Thumbs()
        self._thumbs.ready.connect(self._thumb_ready)
        self._thumbs_started = False
        self._closing = False
        self.pages.addWidget(self.win_list)
        v.addWidget(self.pages, 1)

        opts = QGridLayout()
        opts.setHorizontalSpacing(12)
        self.quality = QComboBox()
        for key, q in stream.QUALITY.items():
            self.quality.addItem(q["label"], key)
        self.quality.setCurrentIndex(max(0, self.quality.findData(core.s["stream_quality"])))
        self.audio = QComboBox()
        self.audio.setMinimumContentsLength(16)
        self.audio.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        for text, value in stream.audio_choices():
            self.audio.addItem(text, value)
        self.quality.setEnabled(not self.switching)
        preferred = core.sender.audio if self.switching else core.s["stream_audio"]
        self._use_window_audio = preferred == stream.APP_AUDIO
        if self._use_window_audio:
            preferred = stream.APPS_AUDIO
        index = self.audio.findData(preferred)
        self.audio.setCurrentIndex(index if index >= 0 else self.audio.findData(""))
        self.audio.activated.connect(lambda _: self._pick_apps() if self.audio.currentData() == stream.APPS_AUDIO else None)
        opts.addWidget(label("КАЧЕСТВО", "caption"), 0, 0)
        opts.addWidget(label("ЗВУК ТРАНСЛЯЦИИ", "caption"), 0, 1)
        opts.addWidget(self.quality, 1, 0)
        opts.addWidget(self.audio, 1, 1)
        self.pick_apps = button(f"Выбрано {len(self.apps)}" if self.apps else "Выбрать", "secondary", self._pick_apps)
        opts.addWidget(self.pick_apps, 1, 2)
        self.window_level = QWidget()
        levels = QHBoxLayout(self.window_level)
        levels.setContentsMargins(0, 0, 0, 0)
        levels.addWidget(label("Громкость окна"))
        self.level = QSlider(Qt.Horizontal)
        self.level.setRange(0, 200)
        current = core.sender.apps if self.switching and self._use_window_audio else []
        self.level.setValue(current[0].get("volume", 100) if current else 100)
        self.level.setAccessibleName("Громкость окна для зрителей")
        pct = label(f"{self.level.value()} %")
        pct.setMinimumWidth(55)
        self.level.valueChanged.connect(lambda value: pct.setText(f"{value} %"))
        levels.addWidget(self.level, 1)
        levels.addWidget(pct)
        opts.addWidget(self.window_level, 2, 0, 1, 3)
        self.audio.currentIndexChanged.connect(self._mode)
        self._mode()
        v.addLayout(opts)
        hint = label("Можно выбрать до четырёх программ. Чтобы поменять их во время показа, "
                     "нажмите «Звук эфира» в голосовом канале.", "hint", wrap=True)
        v.addWidget(hint)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(button("Отмена", "link", self.reject))
        go = button("Показать выбранный источник" if self.switching else "Начать трансляцию", None, self._accept)
        go.setMinimumHeight(38)
        row.addWidget(go)
        v.addLayout(row)

    def showEvent(self, e):
        super().showEvent(e)
        theme.style_window(self)

    def _load_thumbs(self):
        """Pictures of the windows, only once the «Окна» tab is opened."""
        if self._thumbs_started:
            return
        self._thumbs_started = True
        windows, thumbs = list(self.windows), self._thumbs

        def work():
            for i, w in enumerate(windows):
                if self._closing:
                    return
                img = stream.window_thumbnail(w.get("hwnd")) if w.get("hwnd") else None
                if img is not None:
                    try:
                        thumbs.ready.emit(i, img)
                    except RuntimeError:
                        return
        threading.Thread(target=work, daemon=True, name="window-thumbs").start()

    def _thumb_ready(self, row, img):
        item = self.win_list.item(row)
        if item is None:
            return
        canvas = QPixmap(224, 126)
        canvas.fill(Qt.transparent)
        p = QPainter(canvas)
        p.drawImage((224 - img.width()) // 2, (126 - img.height()) // 2, img)
        p.end()
        item.setIcon(QIcon(canvas))

    def done(self, result):
        self._closing = True
        super().done(result)

    def _mode(self):
        self.pick_apps.setVisible(self.audio.currentData() == stream.APPS_AUDIO)
        self.window_level.setVisible(self.audio.currentData() == stream.APP_AUDIO)

    def _pick_apps(self):
        dlg = AudioPicker(self, stream.APPS_AUDIO, self.apps, self.pages.currentIndex() == 1)
        accepted = dlg.exec()
        dlg.deleteLater()
        if accepted:
            self.apps = list(dlg.chosen.values())
            self.pick_apps.setText(f"Выбрано {len(self.apps)}")
            self.audio.setCurrentIndex(self.audio.findData(dlg.mode.currentData()))
            return True
        return False

    def _tab(self, index):
        """A window: its own sound by default (as Discord does); a screen: the whole PC."""
        self.pages.setCurrentIndex(index)
        if index == 1:
            self._load_thumbs()
        current = self.audio.currentData()
        swap = {stream.SYSTEM_AUDIO: stream.APP_AUDIO} if index == 1 else {stream.APP_AUDIO: stream.APPS_AUDIO}
        if self._use_window_audio and index == 1 and not self.apps:
            swap[stream.APPS_AUDIO] = stream.APP_AUDIO
        if current in swap and self.audio.findData(swap[current]) >= 0:
            self.audio.setCurrentIndex(self.audio.findData(swap[current]))

    def _accept(self):
        if self.pages.currentIndex() == 0:
            i = self.mon_group.checkedId()
            self.source = self.monitors[i] if 0 <= i < len(self.monitors) else None
        else:
            item = self.win_list.currentItem()
            self.source = item.data(Qt.UserRole) if item else None
        if not self.source:
            return
        if self.audio.currentData() == stream.APPS_AUDIO and not self.apps and not self._pick_apps():
            return
        if self.audio.currentData() == stream.APP_AUDIO and not self.source.get("pid"):
            self.audio.setCurrentIndex(self.audio.findData(stream.APPS_AUDIO))
            if not self._pick_apps():
                return
        self.source = dict(self.source, apps=self.apps if self.audio.currentData() == stream.APPS_AUDIO else [],
                           window_volume=self.level.value())
        self.core.s["stream_quality"] = self.quality.currentData()
        self.core.s["stream_audio"] = self.audio.currentData()
        self.core.s.save()
        self.accept()
