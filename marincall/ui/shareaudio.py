"""Source chooser for a new or already running presentation."""
from PySide6.QtCore import QFileInfo, QSize, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QComboBox, QDialog, QFileIconProvider, QHBoxLayout, QLineEdit,
                               QListWidget, QListWidgetItem, QVBoxLayout)

from .. import appaudio, stream
from . import icons
from .theme import T, style_window
from .widgets import button, label


class AudioPicker(QDialog):
    def __init__(self, parent, mode, apps, window=False, live=False):
        super().__init__(parent)
        self.setWindowTitle("Звук трансляции")
        self.resize(490, 510)
        self.chosen = {a["pid"]: a for a in apps}
        self.provider = QFileIconProvider()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        layout.addWidget(label("Звук трансляции", "h2"))
        self.mode = QComboBox()
        for name, value in stream.audio_choices():
            if value != stream.APP_AUDIO or window:
                self.mode.addItem(name, value)
        index = self.mode.findData(mode)
        self.mode.setCurrentIndex(index if index >= 0 else self.mode.findData(""))
        layout.addWidget(self.mode)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Найти приложение или окно")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        layout.addWidget(self.search)
        self.list = QListWidget()
        self.list.setIconSize(QSize(26, 26))
        self.list.itemChanged.connect(self._check)
        layout.addWidget(self.list, 1)
        self.hint = label("", "hint", wrap=True)
        layout.addWidget(self.hint)
        row = QHBoxLayout()
        self.count = label("", "caption")
        row.addWidget(self.count)
        row.addStretch()
        row.addWidget(button("Отмена", "link", self.reject))
        self.apply = button("Применить" if live else "Готово", None, self.accept)
        row.addWidget(self.apply)
        layout.addLayout(row)
        self.rows = {}
        self.timer = QTimer(self, interval=1000, timeout=self._refresh)
        self.mode.currentIndexChanged.connect(self._mode)
        self._mode()

    def showEvent(self, event):
        super().showEvent(event)
        style_window(self)

    def _mode(self):
        apps = self.mode.currentData() == stream.APPS_AUDIO
        self.list.setEnabled(apps)
        self.search.setEnabled(apps)
        if apps:
            self._refresh()
            self.timer.start()
            self.search.setFocus()
        else:
            self.timer.stop()
        self.hint.setText("Зелёным отмечены приложения, в которых сейчас есть звук. При закрытии "
                          "программы её звук отключится." if apps else
                          "Системный режим исключает голосовой чат и другие звуки MarinCall.")
        self._update()

    def _refresh(self):
        windows = {w["pid"]: w["title"] for w in stream.list_windows(minimized=True)}
        sessions = appaudio.applications(windows)
        available = set(sessions) | set(self.chosen)
        self.list.blockSignals(True)
        for pid in list(self.rows):
            if pid not in available:
                self.list.takeItem(self.list.row(self.rows.pop(pid)))
        for pid in sorted(available, key=lambda x: (x not in self.chosen, not sessions.get(x))):
            app = appaudio.process(pid)
            old = self.chosen.get(pid)
            if old and (not app or app["birth"] != old["birth"]):
                self.chosen.pop(pid)
            if not app:
                if pid in self.rows:
                    self.list.takeItem(self.list.row(self.rows.pop(pid)))
                continue
            item = self.rows.get(pid)
            if item is None:
                item = self.rows[pid] = QListWidgetItem()
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                self.list.addItem(item)
            if item.data(Qt.UserRole) != app:
                icon = self.provider.icon(QFileInfo(app["path"]))
                item.setIcon(icon if not icon.isNull() else icons.icon("volume", T.c["icon"], 22))
                item.setData(Qt.UserRole, app)
            item.setCheckState(Qt.Checked if pid in self.chosen else Qt.Unchecked)
            title = windows.get(pid, "")
            item.setToolTip(f"{title}\n{app['name']} · PID {pid}")
            suffix = title if title and title.casefold() != app["name"].casefold() else str(pid)
            item.setText(app["name"] + " · " + suffix + ("  ♫" if sessions.get(pid) else ""))
            item.setForeground(QColor(T.c["green"] if sessions.get(pid) else T.c["text"]))
        self.list.blockSignals(False)
        self._filter()
        self._update()

    def _filter(self):
        text = self.search.text().casefold().strip()
        for item in self.rows.values():
            item.setHidden(text not in item.text().casefold())

    def _check(self, item):
        app = item.data(Qt.UserRole)
        if item.checkState() == Qt.Checked:
            if len(self.chosen) >= appaudio.MAX_APPS:
                item.setCheckState(Qt.Unchecked)
                return
            self.chosen[app["pid"]] = app
        else:
            self.chosen.pop(app["pid"], None)
        self._update()

    def _update(self):
        apps = self.mode.currentData() == stream.APPS_AUDIO
        self.count.setText(f"Выбрано {len(self.chosen)} из 4" if apps else "")
        self.apply.setEnabled(not apps or bool(self.chosen))

    def done(self, result):
        self.timer.stop()
        super().done(result)


def change_audio(parent, sender):
    dialog = AudioPicker(parent, sender.audio, sender.apps, bool(sender.source.get("pid")), live=True)
    if dialog.exec() and sender.running:
        sender.change_audio(dialog.mode.currentData(), list(dialog.chosen.values()))
