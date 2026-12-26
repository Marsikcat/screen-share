"""An opt-in watch room launched from an attachment in chat."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QLabel, QVBoxLayout

from ..party import MAX_QUEUE, REACTIONS
from ..video import is_video
from .media import VideoSurface, probes
from .theme import style_window
from .widgets import IconButton, Switch, button, label


def present(win, core):
    panel = getattr(win, "party_panel", None)
    if panel is None or panel.sid != core.party.sid:
        panel = win.party_panel = WatchPanel(win, core)
    panel.show()
    panel.raise_()
    panel.activateWindow()


def start_or_add(win, core, msg, meta, pos):
    p = core.party
    ref = [msg["id"], meta["id"]]
    if p.host and p.cid == msg["ch"]:
        if ref not in p.queue and p.controls:
            p.command("add", ref)
    else:
        p.start(msg["ch"], ref, pos)
    if p.host:
        present(win, core)


class SharedVideo(VideoSurface):
    def toggle(self):
        self.core.party.command("toggle")

    def _seek(self, fraction):
        self.want = fraction * self.info["duration"]
        if not hasattr(self, "debounce"):
            self.debounce = QTimer(self, interval=140, singleShot=True, timeout=self._send_seek)
        self.debounce.start()

    def _send_seek(self):
        if self.playback:
            self.core.party.command("seek", self.want)

    def _failed(self, text):
        self.stop()
        self.core.toast.emit("Это видео не удалось воспроизвести", "error")


class WatchPanel(QDialog):
    def __init__(self, win, core):
        super().__init__(win)
        self.core = core
        self.party = p = core.party
        self.sid = p.sid
        self.surface = self.current = self.requested = None
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("Совместный просмотр")
        self.resize(min(890, win.width()), min(630, win.height()))
        col = QVBoxLayout(self)
        col.setContentsMargins(16, 14, 16, 14)
        col.setSpacing(10)
        h = QHBoxLayout()
        self.title = label("", "h2")
        self.title.setTextFormat(Qt.PlainText)
        h.addWidget(self.title, 1)
        access_label = label("Разрешить управление всем", "muted")
        access_label.setVisible(p.owner)
        h.addWidget(access_label)
        self.access = Switch(p.shared)
        self.access.setAccessibleName("Разрешить управление всем")
        self.access.setVisible(p.owner)
        self.access.clicked.connect(lambda on: p.command("permissions", on))
        h.addWidget(self.access)
        col.addLayout(h)
        self.tip = label("", "hint")
        self.tip.setTextFormat(Qt.PlainText)
        col.addWidget(self.tip)
        self.stage = QVBoxLayout()
        self.placeholder = label("Подключаемся…", "muted")
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.stage.addWidget(self.placeholder)
        col.addLayout(self.stage, 1)
        reacts = QHBoxLayout()
        for emoji in REACTIONS:
            b = button(emoji, "secondary", lambda checked=False, e=emoji: p.command("react", e))
            b.setFixedWidth(48)
            b.setStyleSheet("padding: 5px; font-size: 15pt;")
            reacts.addWidget(b)
        self.note = QLabel()
        self.note.setTextFormat(Qt.PlainText)
        reacts.addWidget(self.note, 1)
        self.clear = QTimer(self, interval=2500, singleShot=True, timeout=self.note.clear)
        col.addLayout(reacts)
        row = QHBoxLayout()
        self.queue = QComboBox()
        self.queue.setMinimumContentsLength(12)
        self.queue.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        row.addWidget(self.queue, 1)
        self.remove = IconButton("x", "Убрать из очереди")
        self.remove.clicked.connect(lambda: p.command("remove", self.queue.currentIndex()))
        row.addWidget(self.remove)
        self.add = button("Добавить", "secondary", self._add)
        self.next = button("Далее", None, lambda: p.command("next"))
        row.addWidget(self.add)
        row.addWidget(self.next)
        col.addLayout(row)
        self.queue.currentIndexChanged.connect(self._buttons)
        self.previous = []
        p.changed.connect(self.sync)
        p.reaction.connect(self._react)
        core.file_ready.connect(self._ready)
        probes().done.connect(self._ready)
        self.sync()

    def showEvent(self, event):
        super().showEvent(event)
        style_window(self)

    def _react(self, uid, emoji):
        self.note.setText(f"{self.core.name_of(uid)}  {emoji}")
        self.clear.start()

    def _ready(self, fid):
        if self.current and self.current[1] == fid:
            self.sync()

    def _add(self):
        p = self.party
        dlg = QDialog(self)
        dlg.setWindowTitle("Видео из переписки")
        col = QVBoxLayout(dlg)
        combo = QComboBox()
        for msg in reversed(self.core.store_for(p.cid).visible_messages(p.cid)):
            for meta in msg["files"]:
                ref = [msg["id"], meta["id"]]
                if is_video(meta) and ref not in p.queue:
                    combo.addItem(meta["name"][:65], ref)
        if combo.count():
            col.addWidget(combo)
            col.addWidget(button("В очередь", None, dlg.accept))
        else:
            col.addWidget(label("Все доступные видео уже в очереди.", "muted"))
            col.addWidget(button("Закрыть", "secondary", dlg.reject))
        if dlg.exec() and self.sid == p.sid:
            p.command("add", combo.currentData())

    def _buttons(self):
        p = self.party
        self.remove.setEnabled(p.controls and self.queue.currentIndex() > 0)
        self.next.setEnabled(p.controls and len(p.queue) > 1)
        self.add.setEnabled(p.controls and len(p.queue) < MAX_QUEUE)

    def _ended(self):
        if self.party.owner and self.surface and self.sender() is self.surface.playback:
            self.party.command("next")

    def _discard(self):
        if self.surface:
            self.surface.stop()
            self.surface.hide()
            self.surface.deleteLater()
            self.surface = None

    def sync(self):
        p = self.party
        if p.sid != self.sid:
            self.close()
            return
        if not p.queue:
            return
        current = p.resolve(p.queue[0])
        if not current:
            return
        msg, meta = current
        self.title.setText(self.title.fontMetrics().elidedText(meta["name"], Qt.ElideMiddle, max(120, self.width() - 335)))
        role = "Управляют все" if p.shared else "Управляет ведущий"
        self.tip.setText(f"Ведущий – {self.core.name_of(p.host)} · Участников {p.count} · {role}")
        if p.queue != self.previous:
            self.queue.clear()
            for i, ref in enumerate(p.queue):
                pair = p.resolve(ref)
                if pair:
                    name = pair[1]["name"]
                    self.queue.addItem(f"{i+1}. {name}")
            self.previous = list(p.queue)
        self._buttons()
        if self.current != p.queue[0]:
            self._discard()
            self.current = p.queue[0]
            self.requested = None
        if not self.surface:
            fid = meta["id"]
            self.placeholder.show()
            path = self.core.file_path(fid)
            if not path:
                self.placeholder.setText("Загружаем видео у участников…")
                if self.requested != fid:
                    self.requested = fid
                    self.core.request_file(fid, prefer=msg["author"], only=self.core.dm_peer.get(p.cid))
                return
            info = probes().get(fid, path)
            if info == "loading" or not info:
                self.placeholder.setText("Готовим видео…" if info else "Не удалось открыть видео")
                return
            self.placeholder.hide()
            self.surface = SharedVideo(self.core, meta, path, info, compact=False, radius=12)
            self.surface.setAttribute(Qt.WA_StyledBackground, True)
            self.surface.setStyleSheet("SharedVideo { background: #090f1a; }")
            self.stage.addWidget(self.surface)
            self.surface.bar.show()
        view = self.surface
        view.b_play.setEnabled(p.controls)
        view.seekbar.setEnabled(p.controls)
        duration = view.info["duration"]
        at = max(0, min(p.position(), duration - 0.05))
        if view.playback is None:
            view.start(at, paused=not p.playing)
            view.playback.finished.connect(self._ended)
        elif not view._loading:
            if not p.playing and view.playing():
                view.pause()
            if abs(view.position() - at) > (0.45 if p.playing else 0.05):
                view.playback.seek(at)
            if p.playing and not view.playing() and at < duration - 0.05:
                VideoSurface.toggle(view)
            view._update()

    def done(self, result):
        self.party.changed.disconnect(self.sync)
        self._discard()
        if self.party.sid == self.sid:
            self.party.leave()
        self.parentWidget().party_panel = None
        super().done(result)
