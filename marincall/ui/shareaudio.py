"""Source chooser for a new or already running presentation."""
from PySide6.QtCore import QFileInfo, QSize, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QComboBox, QDialog, QFileIconProvider, QHBoxLayout, QLineEdit,
                               QListWidget, QListWidgetItem, QSlider, QVBoxLayout, QWidget)

from .. import appaudio, stream
from . import icons
from .theme import T, style_window
from .widgets import IconButton, button, label


class AudioPicker(QDialog):
    def __init__(self, parent, mode, apps, window=False, live=False, sender=None):
        super().__init__(parent)
        self.setWindowTitle("Звук трансляции")
        self.full_height = min(640, max(440, parent.screen().availableGeometry().height() - 60))
        self.resize(540, self.full_height)
        self.settings = parent.core.s
        self.sender = sender
        self.original = [dict(a) for a in apps]
        self.chosen = {a["pid"]: dict(a) for a in apps}
        self.single = {}
        if window and sender:
            pid = sender.source.get("pid")
            info = appaudio.process(pid) if pid else None
            previous = self.chosen.get(pid)
            if (info and sender.source.get("audio_birth", info["birth"]) == info["birth"]
                    and (not previous or info["birth"] == previous["birth"])):
                self.single[pid] = dict(info, volume=(previous or {}).get("volume", sender.source.get("window_volume", 100)))
        self.sliders = {}
        self._displayed = None
        self._previewed = False
        self._delay = QTimer(self, interval=60, singleShot=True, timeout=self._preview)
        self._notice = ""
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
        self.presets = QWidget()
        bar = QHBoxLayout(self.presets)
        bar.setContentsMargins(0, 0, 0, 0)
        self.saved = QComboBox()
        self.saved.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.saved.setMinimumContentsLength(12)
        self.saved.activated.connect(self._load_preset)
        bar.addWidget(self.saved, 1)
        self.save_btn = button("Сохранить набор", "secondary", self._save_preset)
        bar.addWidget(self.save_btn)
        self.delete_btn = IconButton("trash", "Удалить набор")
        self.delete_btn.clicked.connect(self._delete_preset)
        bar.addWidget(self.delete_btn)
        self._populate()
        layout.addWidget(self.presets)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Найти приложение или окно")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        layout.addWidget(self.search)
        self.list = QListWidget()
        self.list.setIconSize(QSize(26, 26))
        self.list.itemChanged.connect(self._check)
        self.list.setMinimumHeight(98)
        layout.addWidget(self.list, 1)
        self.mixer = QWidget()
        self.level_rows = QVBoxLayout(self.mixer)
        self.level_rows.setContentsMargins(0, 0, 0, 0)
        self.level_rows.setSpacing(3)
        layout.addWidget(self.mixer)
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
        if self.mode.currentData() != stream.APPS_AUDIO:
            self.adjustSize()
            self.resize(540, self.sizeHint().height())

    def showEvent(self, event):
        super().showEvent(event)
        style_window(self)

    def _mode(self):
        apps = self.mode.currentData() == stream.APPS_AUDIO
        self.presets.setVisible(apps)
        self.list.setVisible(apps)
        self.search.setVisible(apps)
        self.mixer.setVisible(apps and bool(self.chosen))
        self._notice = ""
        if apps:
            self._refresh()
            self.timer.start()
            self.search.setFocus()
        else:
            self.timer.stop()
        self._update()
        if self.isVisible():
            self.resize(self.width(), self.full_height if apps else self.minimumSizeHint().height())

    def _populate(self, selected=None):
        self.saved.clear()
        self.saved.addItem("Загрузить набор…", None)
        for name in sorted(self.settings.get("audio_presets", {}), key=str.casefold):
            self.saved.addItem(name, name)
        self.saved.setCurrentIndex(max(0, self.saved.findData(selected)))
        self.delete_btn.setEnabled(bool(selected))

    def _save_preset(self):
        from .dialogs import ask_text, confirm
        try:
            values = appaudio.preset(self.chosen.values())
        except ValueError as exc:
            self._notice = str(exc)
            self._update()
            return
        name = ask_text(self, "Сохранить набор", "Название", value=self.saved.currentData() or "",
                        placeholder="Например, Игра и музыка")
        if not name:
            return
        presets = dict(self.settings.get("audio_presets", {}))
        if name in presets and not confirm(self, "Заменить набор?", "Сохранённые приложения и громкость изменятся.",
                                           "Заменить", "secondary"):
            return
        presets[name] = values
        self.settings.set("audio_presets", presets)
        self._populate(name)
        self._notice = "Набор сохранён на этом компьютере."
        self._update()

    def _delete_preset(self):
        from .dialogs import confirm
        name = self.saved.currentData()
        if name and confirm(self, "Удалить набор?", "Звук текущей трансляции не изменится."):
            presets = dict(self.settings.get("audio_presets", {}))
            presets.pop(name, None)
            self.settings.set("audio_presets", presets)
            self._populate()
            self._notice = ""
            self._update()

    def _load_preset(self):
        name = self.saved.currentData()
        self.delete_btn.setEnabled(bool(name))
        if not name:
            return
        self._refresh()
        saved = self.settings.get("audio_presets", {}).get(name, [])
        self.chosen, missing = appaudio.restore_preset(saved, [it.data(Qt.UserRole) for it in self.rows.values()])
        self._notice = ("Не найдены или запущены в нескольких экземплярах – " + ", ".join(missing)
                        if missing else "")
        self._displayed = None
        self.search.clear()
        self._refresh()
        self._queue_preview()

    def _queue_preview(self):
        if self.sender and not self._delay.isActive():
            self._delay.start()

    def _preview(self):
        if self.sender and self.sender.running:
            self.sender.change_levels(self.sources().values())
            self._previewed = True

    def sources(self):
        return self.single if self.mode.currentData() == stream.APP_AUDIO else self.chosen

    def _mixer_rows(self):
        sources = self.sources()
        signature = (self.mode.currentData(), tuple((pid, a["birth"]) for pid, a in sources.items()))
        if self._displayed == signature:
            return
        self._displayed = signature
        while self.level_rows.count():
            widget = self.level_rows.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        self.sliders.clear()
        self.level_rows.addWidget(label("ГРОМКОСТЬ ДЛЯ ЗРИТЕЛЕЙ", "caption"))
        for pid, source in sources.items():
            row = QWidget()
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            title = label(source.get("name", str(pid)))
            title.setTextFormat(Qt.PlainText)
            title.setToolTip(f"{title.text()} · PID {pid}")
            title.setFixedWidth(134)
            title.setText(title.fontMetrics().elidedText(title.text(), Qt.ElideRight, 130))
            line.addWidget(title)
            slider = self.sliders[pid] = QSlider(Qt.Horizontal)
            slider.setAccessibleName(title.toolTip())
            slider.setRange(0, 200)
            slider.setValue(appaudio.volume(source.get("volume")))
            line.addWidget(slider, 1)
            percent = label(f"{slider.value()} %")
            percent.setFixedWidth(58)
            percent.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            line.addWidget(percent)
            reset = IconButton("refresh", "Вернуть 100 %", 16, 26)
            reset.clicked.connect(lambda checked=False, s=slider: s.setValue(100))
            line.addWidget(reset)

            def adjust(value, app=source, output=percent):
                app["volume"] = value
                output.setText(f"{value} %")
                self._queue_preview()
            slider.valueChanged.connect(adjust)
            self.level_rows.addWidget(row)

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
            elif old:
                old.update(app)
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
        self._notice = ""
        self._update()

    def _update(self):
        apps = self.mode.currentData() == stream.APPS_AUDIO
        self._mixer_rows()
        self.mixer.setVisible(apps and bool(self.chosen) or
                              self.mode.currentData() == stream.APP_AUDIO and bool(self.single))
        self.save_btn.setEnabled(bool(self.chosen))
        if apps:
            self.hint.setTextFormat(Qt.PlainText)
            self.hint.setText(self._notice or ("Громкость активных программ меняется в эфире. "
                              "Нажмите «Применить», чтобы изменить состав." if self.sender else
                              "Зелёным отмечены программы со звуком. Закрытое приложение перестанет звучать."))
        elif self.mode.currentData() == stream.APP_AUDIO:
            self.hint.setText("Изменения громкости слышны сразу. Отмена вернёт исходный уровень."
                              if self.single else "Будет передаваться только звук программы из выбранного окна.")
        else:
            self.hint.setText("Системный режим исключает голосовой чат и другие звуки MarinCall."
                              if self.mode.currentData() == stream.SYSTEM_AUDIO else
                              "Для настройки громкости каждой программы выберите «Выбранные приложения».")
        self.count.setText(f"Выбрано {len(self.chosen)} из 4" if apps else "")
        self.apply.setEnabled(not apps or bool(self.chosen))

    def done(self, result):
        self.timer.stop()
        self._delay.stop()
        if not result and self._previewed and self.sender and self.sender.running:
            self.sender.change_levels(self.original)
        super().done(result)


def change_audio(parent, sender):
    dialog = AudioPicker(parent, sender.audio, sender.apps, bool(sender.source.get("pid")), live=True, sender=sender)
    if dialog.exec() and sender.running:
        sender.change_audio(dialog.mode.currentData(), list(dialog.sources().values()))
    dialog.deleteLater()
