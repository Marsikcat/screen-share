"""Settings pages that talk to hardware or the network."""

import re
import threading

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QFrame, QGridLayout, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem, QRadioButton,
                               QSlider, QVBoxLayout, QWidget)

from .. import firebase, hotkeys, stream, system, updater, voice
from ..config import DISCOVERY_PORT, PEER_PORT, VERSION
from . import icons
from .settings import section, switch_row
from .theme import T
from .widgets import IconButton, LevelMeter, button, human_size, label


class Bridge(QObject):
    """Deliver results from worker threads to the GUI thread."""
    done = Signal(object)


def run_async(fn, on_done):
    bridge = Bridge()
    bridge.done.connect(on_done)

    def work():
        try:
            result = fn()
        except Exception as e:  # shown to the user as-is
            result = e
        bridge.done.emit(result)
    threading.Thread(target=work, daemon=True).start()
    return bridge


def slider_row(title, value, lo, hi, on_change, suffix="%"):
    w = QWidget()
    v = QVBoxLayout(w)
    v.setContentsMargins(0, 0, 0, 0)
    cap = label(f"{title.upper()} · {value}{suffix}", "caption")
    s = QSlider(Qt.Horizontal)
    s.setRange(lo, hi)
    s.setValue(value)
    s.valueChanged.connect(lambda x: (cap.setText(f"{title.upper()} · {x}{suffix}"), on_change(x)))
    v.addWidget(cap)
    v.addWidget(s)
    return w


def keycaps(keys):
    """'Ctrl+Shift+M' → keys drawn as little caps."""
    c = T.c
    cap = (f"<span style='background-color:{c['rail'] if not T.light else c['active']}; "
           f"color:{c['header']}; font-weight:600'>&nbsp;{{}}&nbsp;</span>")
    groups = []
    for group in keys.split(" / "):
        # split on "+" between keys, but keep a trailing "+" that is itself the key ("Num +")
        groups.append(" ".join(cap.format(k.strip()) for k in re.split(r"\s*\+\s*(?=.)", group)))
    return f"<span style='color:{c['muted']}'> / </span>".join(groups)


class BindButton(QWidget):
    """Shows a hotkey and records a new one on click (Esc cancels, × clears)."""

    def __init__(self, view, action):
        super().__init__()
        self.view, self.action, self.s = view, action, view.s
        self.recorder = hotkeys.Recorder(self)
        self.recorder.captured.connect(self._captured)
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(4)
        self.btn = button("", "secondary", self._record)
        self.btn.setMinimumWidth(230)
        self.clear = IconButton("x", "Убрать сочетание", 16, 30)
        self.clear.clicked.connect(lambda: self._set(None))
        keep = self.clear.sizePolicy()
        keep.setRetainSizeWhenHidden(True)      # buttons line up whether or not × is shown
        self.clear.setSizePolicy(keep)
        h.addWidget(self.btn)
        h.addWidget(self.clear)
        mgr = view.win.hotkeys
        self.destroyed.connect(lambda: setattr(mgr, "paused", False))
        self._refresh()

    def _refresh(self):
        b = self.s["hotkeys"].get(self.action)
        self.btn.setText(hotkeys.describe(b))
        self.btn.setStyleSheet("")
        self.clear.setVisible(bool(b))

    def _record(self):
        self.view.win.hotkeys.paused = True
        self.btn.setText("Нажмите сочетание…  (Esc – отмена)")
        self.btn.setStyleSheet(f"background: {T.c['accent_soft']}; color: {T.c['header']};"
                               f"border: 1px solid {T.c['accent']};")
        self.recorder.start()

    def _captured(self, binding):
        self.view.win.hotkeys.paused = False
        if binding:
            self._set(binding)
        else:
            self._refresh()

    def _set(self, binding):
        hk = self.s["hotkeys"]
        if binding:
            for other, b in hk.items():
                if other != self.action and b == binding:
                    hk[other] = None
                    self.view.win.toast(f"Сочетание снято с «{hotkeys.ACTIONS[other][0]}»")
        hk[self.action] = binding
        self.s.save()
        self._refresh()


# ── hotkeys ─────────────────────────────────────────────────────────
def page_hotkeys(view, v):
    s = view.s
    v.addWidget(label("Горячие клавиши", "h2"))
    v.addSpacing(6)
    v.addWidget(label("Сочетания ниже работают, даже когда окно свёрнуто или вы в игре. Клавиши не "
                      "перехватываются – игра их тоже получит. Можно назначить кнопки мыши 4/5 и "
                      "одиночный модификатор (например, левый Ctrl для рации).", "muted", wrap=True))
    v.addWidget(switch_row("Работать вне окна приложения", "Выключите, если сочетания мешают в других "
                           "программах, – тогда они будут действовать только в окне MarinCall.",
                           s["hotkeys_global"], lambda on: (s.__setitem__("hotkeys_global", on), s.save())))
    v.addWidget(section("Голосовая связь и демонстрация"))
    for action, (title, hint) in hotkeys.ACTIONS.items():
        row = QFrame()
        row.setStyleSheet(f"QFrame {{ border-bottom: 1px solid {T.c['divider']}; }}"
                          f"QLabel, QPushButton, QToolButton {{ border-bottom: none; }}")
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 10, 0, 10)
        col = QVBoxLayout()
        col.setSpacing(1)
        t = QLabel(title)
        t.setStyleSheet(f"color: {T.c['header']}; font-weight: 600;")
        col.addWidget(t)
        if hint:
            col.addWidget(label(hint, "hint", wrap=True))
        h.addLayout(col, 1)
        h.addWidget(BindButton(view, action), 0, Qt.AlignVCenter)
        v.addWidget(row)
    v.addWidget(section("Внутри приложения", "Работают, когда окно MarinCall активно."))
    grid = QGridLayout()
    grid.setVerticalSpacing(8)
    grid.setHorizontalSpacing(24)
    for i, (keys, what) in enumerate(hotkeys.IN_APP):
        k = QLabel(keycaps(keys))
        k.setTextFormat(Qt.RichText)
        grid.addWidget(k, i, 0)
        grid.addWidget(label(what, wrap=True), i, 1)
    grid.setColumnStretch(1, 1)
    v.addLayout(grid)


# ── voice ───────────────────────────────────────────────────────────
def page_voice(view, v):
    s, core = view.s, view.core
    v.addWidget(label("Голос и звук", "h2"))
    voice.refresh_devices() if not core.voice.in_stream else None
    ins, outs = voice.list_devices()
    grid = QGridLayout()
    grid.setHorizontalSpacing(16)
    grid.setVerticalSpacing(6)
    grid.setContentsMargins(0, 18, 0, 0)

    def combo(items, current, key, restart):
        c = QComboBox()
        c.addItem("По умолчанию (как в Windows)", "")
        for name in items:
            c.addItem(name, name)
        c.setCurrentIndex(max(0, c.findData(current)))

        def changed():
            s[key] = c.currentData()
            s.save()
            restart()
        c.currentIndexChanged.connect(changed)
        return c

    grid.addWidget(label("УСТРОЙСТВО ВВОДА", "caption"), 0, 0)
    grid.addWidget(label("УСТРОЙСТВО ВЫВОДА", "caption"), 0, 1)
    grid.addWidget(combo(ins, s["input_device"], "input_device", core.voice.restart_input), 1, 0)
    grid.addWidget(combo(outs, s["output_device"], "output_device", core.voice.restart_output), 1, 1)
    for col, (title, key) in enumerate((("Громкость микрофона", "input_volume"),
                                        ("Громкость звука", "output_volume"))):
        row = slider_row(title, s[key], 0, 200, lambda x, k=key: s.__setitem__(k, x))
        row.layout().setContentsMargins(0, 12, 0, 0)     # air below the device lists
        grid.addWidget(row, 2, col)
    grid.setColumnStretch(0, 1)
    grid.setColumnStretch(1, 1)
    v.addLayout(grid)

    v.addWidget(section("Камера", "Для видео в голосовом канале – кнопка с камерой внизу канала."))
    cam = QComboBox()
    v.addWidget(switch_row("Компактная панель разговора", "Уменьшить кнопки управления в голосовом канале.",
                           s["compact_voice"], lambda on: (view._set("compact_voice", on),
                                                           view.win.voiceview._compact())))
    cams = stream.list_cameras()
    if not cams:
        cam.addItem("Камера не найдена", "")
    for name in cams:
        cam.addItem(name, name)
    cam.setCurrentIndex(max(0, cam.findData(s.get("camera_device") or "")))
    cam.currentIndexChanged.connect(lambda: (s.__setitem__("camera_device", cam.currentData()), s.save()))
    v.addWidget(cam)

    # mic test
    v.addWidget(section("Проверка микрофона", "Скажите что-нибудь – вы услышите себя. "
                        "Полоса показывает уровень, метка на ней – порог срабатывания."))
    meter = LevelMeter()
    meter.editable = not s["vad_auto"] and s["input_mode"] == "vad"
    test = button("Проверить", None)
    row = QHBoxLayout()
    row.setSpacing(14)
    row.addWidget(test)
    row.addWidget(meter, 1)
    v.addLayout(row)
    started_here = {"input": False}

    def toggle_test():
        on = not core.voice.monitor
        if on and core.voice.in_stream is None:
            started_here["input"] = core.voice.start_input()
        core.voice.monitor = on
        if not on and started_here["input"] and not core.my_voice:
            core.voice.stop_input()
            started_here["input"] = False
        test.setText("Остановить" if on else "Проверить")
    test.clicked.connect(toggle_test)

    def on_threshold(db):
        s["vad_threshold"] = int(db)
    meter.threshold_changed.connect(on_threshold)
    timer = QTimer(meter, interval=50)
    timer.timeout.connect(lambda: meter.set_values(core.voice.level, core.voice.threshold
                                                   if s["vad_auto"] else s["vad_threshold"]))
    timer.start()
    meter.destroyed.connect(lambda: (setattr(core.voice, "monitor", False),
                                     started_here["input"] and not core.my_voice and core.voice.stop_input()))

    # input mode
    v.addWidget(section("Режим ввода"))
    group = QButtonGroup(v.parentWidget())
    vad = QRadioButton("Голосовая активность – микрофон включается, когда вы говорите")
    ptt = QRadioButton("Режим рации – говорите, пока держите клавишу (работает в любом окне и игре)")
    vad.setChecked(s["input_mode"] == "vad")
    ptt.setChecked(s["input_mode"] == "ptt")
    group.addButton(vad)
    group.addButton(ptt)
    v.addWidget(vad)
    v.addWidget(ptt)

    ptt_box = QWidget()
    pb = QHBoxLayout(ptt_box)
    pb.setContentsMargins(28, 6, 0, 0)
    pb.addWidget(label("Клавиша:", "muted"))
    pb.addWidget(BindButton(view, "ptt"))
    pb.addWidget(slider_row("Задержка отпускания", s["ptt_release_ms"], 0, 1000,
                            lambda x: s.__setitem__("ptt_release_ms", x), " мс"), 1)
    v.addWidget(ptt_box)

    vad_box = QWidget()
    vb = QVBoxLayout(vad_box)
    vb.setContentsMargins(0, 0, 0, 0)
    vb.addWidget(switch_row("Определять чувствительность автоматически",
                            "Порог подстраивается под фоновый шум. Выключите, чтобы задать его вручную "
                            "перетаскиванием метки на полосе выше.", s["vad_auto"],
                            lambda on: (s.__setitem__("vad_auto", on), s.save(),
                                        setattr(meter, "editable", not on))))
    v.addWidget(vad_box)

    def mode_changed():
        s["input_mode"] = "ptt" if ptt.isChecked() else "vad"
        s.save()
        ptt_box.setVisible(ptt.isChecked())
        vad_box.setVisible(vad.isChecked())
        meter.editable = vad.isChecked() and not s["vad_auto"]
    vad.toggled.connect(mode_changed)
    mode_changed()

    # WebRTC audio processing — the same echo canceller / denoiser as Chrome and Discord
    v.addWidget(section("Обработка звука", "Работает на вашей стороне, до отправки: собеседники слышат "
                        "уже очищенный голос."))

    def proc(key):
        def apply(on):
            s[key] = on
            s.save()
            core.voice.rebuild_processing()
        return apply
    if not core.voice.processing_available():
        v.addWidget(label("Модуль pywebrtc-audio не установлен – запустите setup.bat.", "hint", wrap=True))
    v.addWidget(switch_row("Эхоподавление", "Убирает из микрофона звук ваших колонок – можно говорить "
                           "без наушников.", s["aec"], proc("aec")))
    v.addWidget(switch_row("Шумоподавление", "Гасит шум вентилятора, клавиатуры и улицы.", s["ns"], proc("ns")))
    level_row = QFrame()
    level_row.setObjectName("SettingRow")
    level_row.setStyleSheet(f"#SettingRow {{ border-bottom: 1px solid {T.c['divider']}; }}")
    lr = QHBoxLayout(level_row)
    lr.setContentsMargins(0, 10, 0, 12)
    lr_col = QVBoxLayout()
    lr_col.setSpacing(2)
    lr_title = QLabel("Сила шумоподавления")
    lr_title.setStyleSheet(f"color: {T.c['header']}; font-weight: 600;")
    lr_col.addWidget(lr_title)
    lr_col.addWidget(label("Сильнее – чище фон, но голос может звучать глуше.", "hint", wrap=True))
    lr.addLayout(lr_col, 1)
    level = QComboBox()
    level.setMinimumWidth(190)
    for i, name in enumerate(("Слабое", "Среднее", "Сильное", "Очень сильное")):
        level.addItem(name, i)
    level.setCurrentIndex(int(s["ns_level"]))

    def level_changed():
        s["ns_level"] = level.currentData()
        s.save()
        core.voice.rebuild_processing()
    level.currentIndexChanged.connect(level_changed)
    lr.addWidget(level, 0, Qt.AlignVCenter)
    v.addWidget(level_row)
    v.addWidget(switch_row("Автоматическая громкость", "Выравнивает громкость: тихий голос подтягивает, "
                           "крик приглушает.", s["agc"], proc("agc")))

    v.addWidget(section("Звуковая панель", "Короткие звуки для всех в голосовом канале – кнопка с нотой "
                        "внизу канала. Свои звуки добавляются там же, кнопкой «+»."))
    v.addWidget(switch_row("Звуки других участников", "Слышать звуки, которые включают другие. Когда "
                           "звук выключен (наушники), звуков тоже не слышно.", s.get("soundboard", True),
                           lambda on: (s.__setitem__("soundboard", on), s.save())))
    sb = slider_row("Громкость звуковой панели", int(s.get("soundboard_volume", 60)), 0, 100,
                    lambda x: s.__setitem__("soundboard_volume", x))
    sb.layout().setContentsMargins(0, 12, 0, 0)
    v.addWidget(sb)


# ── stream ──────────────────────────────────────────────────────────
def page_stream(view, v):
    s = view.s
    v.addWidget(label("Демонстрация экрана", "h2"))
    v.addSpacing(6)
    v.addWidget(label("Запускается кнопкой «Демонстрация экрана» в голосовом канале. Зрители смотрят "
                      "её прямо в канале; двойной щелчок или клавиша F – на весь экран.", "muted", wrap=True))
    grid = QGridLayout()
    grid.setContentsMargins(0, 18, 0, 0)
    grid.setHorizontalSpacing(16)
    grid.setVerticalSpacing(6)
    quality = QComboBox()
    for key, q in stream.QUALITY.items():
        quality.addItem(f"{q['label']} · до {q['kbps'] / 1000:g} Мбит/с", key)
    quality.setCurrentIndex(max(0, quality.findData(s["stream_quality"])))
    quality.currentIndexChanged.connect(lambda: (s.__setitem__("stream_quality", quality.currentData()),
                                                 s.save()))
    enc = QComboBox()
    enc.addItem("Автоматически", "auto")
    enc.addItem("NVIDIA NVENC", "nvenc")
    enc.addItem("Intel Quick Sync", "qsv")
    enc.addItem("AMD AMF", "amf")
    enc.addItem("Процессор", "cpu")
    enc.setCurrentIndex(max(0, enc.findData(s["stream_encoder"])))
    enc.currentIndexChanged.connect(lambda: (s.__setitem__("stream_encoder", enc.currentData()), s.save()))
    audio = QComboBox()
    for text, value in stream.audio_choices():
        audio.addItem(text, value)
    index = audio.findData(s["stream_audio"])
    audio.setCurrentIndex(index if index >= 0 else audio.findData(""))
    audio.currentIndexChanged.connect(lambda: (s.__setitem__("stream_audio", audio.currentData()), s.save()))
    codec = QComboBox()
    for name, value in (("H.264", "h264"), ("H.265 / HEVC", "hevc"), ("AV1", "av1")):
        codec.addItem(name, value)
    codec.setCurrentIndex(max(0, codec.findData(s["stream_codec"])))
    codec.currentIndexChanged.connect(lambda: view._set("stream_codec", codec.currentData()))
    columns = 1 if view.win.width() < T.px(1080) else 2
    for i, (title, control) in enumerate((("Качество по умолчанию", quality), ("Кодировщик", enc),
                                           ("Звук трансляции", audio), ("Видеокодек", codec))):
        row, col = divmod(i, columns)
        control.setMinimumContentsLength(12)
        control.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        grid.addWidget(label(title.upper(), "caption"), row * 2, col)
        grid.addWidget(control, row * 2 + 1, col)
        grid.setColumnStretch(col, 1)
    v.addLayout(grid)
    v.addSpacing(8)
    v.addWidget(label("В режиме «Автоматически» сначала проверяется видеокарта, затем процессор. "
                      "Для AV1 зрителям нужна новая версия MarinCall. Системный звук исключает "
                      "голоса из чата. Приложения выбираются перед показом.", "hint", wrap=True))
    v.addWidget(switch_row("Подстраивать качество под сеть",
                           "Снижать качество только для зрителей с медленной связью. Дополнительные потоки увеличивают нагрузку на ПК.",
                           s["stream_adaptive"], lambda on: view._set("stream_adaptive", on)))
    v.addWidget(switch_row("Экономить ресурсы при неподвижной картинке",
                           "Реже кодировать кадры, пока изображение почти не меняется.",
                           s["stream_idle"], lambda on: view._set("stream_idle", on)))
    def pause_changed(on):
        s["pause_preview_inactive"] = on
        s.save()
        view.win.update_previews()
    v.addWidget(switch_row("Пауза предпросмотра, когда окно не активно",
                           "Картинка вашей трансляции и вашей камеры не обновляется, пока вы в игре или "
                           "другом окне, – меньше нагрузка на процессор. Друзья видят всё как обычно, а "
                           "трансляции и камеры друзей продолжают показываться (например, на втором мониторе).",
                           s.get("pause_preview_inactive", True), pause_changed))
    v.addSpacing(16)
    v.addWidget(slider_row("Громкость трансляций, которые вы смотрите", s["stream_volume"], 0, 200,
                           lambda x: s.__setitem__("stream_volume", x)))


# ── network ─────────────────────────────────────────────────────────
def cloud_controls(view, v):
    s, cloud = view.s, view.core.cloud
    if s["network_mode"] != "internet":
        v.addWidget(section("Поиск друзей через Firebase",
                            "В локальном режиме Firebase выключен. Для подключения выберите "
                            "«Интернет и локальная сеть» ниже."))
        return
    v.addWidget(section("Поиск друзей через Firebase",
                        "Данные подключения, профили и названия каналов шифруются ключом закрытой комнаты. "
                        "Звонки и файлы идут через iroh."))
    try:
        cfg = firebase.project(s)
    except ValueError:
        cfg = {}
    status = label(cloud.status, "muted", wrap=True)
    cloud.changed.connect(status.setText)

    def update(key, value):
        s.set(key, value)
        if key == "firebase_enabled":
            mail.setVisible(value)
        view.core.book.refresh_cloud() if view.core.book else cloud.start()

    if cfg:
        v.addWidget(switch_row("Искать участников автоматически",
                               "Во всех закрытых комнатах. Вместе с поиском можно включить "
                               "доставку личных сообщений офлайн.",
                               s["firebase_enabled"], lambda on: update("firebase_enabled", on)))
        mail = switch_row("Доставлять личные сообщения через Firebase",
                          "Если друг офлайн, оставляем для него зашифрованные сообщения. "
                          "Вложения передаются при подключении участников.",
                          s["firebase_mail"], lambda on: update("firebase_mail", on))
        v.addWidget(mail)
        mail.setVisible(s["firebase_enabled"])
        v.addSpacing(8)
        v.addWidget(status)
        stats = label(cloud.diagnostics(), "hint", wrap=True)
        from PySide6.QtCore import QTimer
        tick = QTimer(stats, interval=3000, timeout=lambda: stats.setText(cloud.diagnostics()))
        tick.start()
        v.addWidget(stats)
    else:
        v.addWidget(label("Чтобы включить поиск, подключите проект Firebase.", "muted", wrap=True))

    def configure():
        from .dialogs import Dialog
        dialog = Dialog(view, "Проект Firebase", "У всех друзей должен быть один проект. "
                        "Используйте публичные настройки веб-приложения.", width=480)
        url = QLineEdit(cfg.get("databaseURL", ""))
        url.setPlaceholderText("https://…firebasedatabase.app")
        key = QLineEdit(cfg.get("apiKey", ""))
        key.setPlaceholderText("AIza…")
        for caption, field in (("REALTIME DATABASE · URL", url), ("WEB API KEY", key)):
            dialog.v.addWidget(label(caption, "caption"))
            dialog.v.addWidget(field)
        error = label("", "hint", wrap=True)
        dialog.v.addWidget(error)
        ok = dialog.buttons("Сохранить")
        ok.clicked.disconnect()

        def apply():
            try:
                project = firebase.config({"databaseURL": url.text(), "apiKey": key.text()})
            except ValueError as exc:
                error.setText(str(exc))
                return
            s.set("firebase", project)
            view.core.book.refresh_cloud() if view.core.book else cloud.start()
            dialog.accept()
        ok.clicked.connect(apply)
        if dialog.exec():
            view.show_page("network")
    v.addWidget(button("Настроить проект", "link", configure), 0, Qt.AlignLeft)


def page_network(view, v):
    from .dialogs import InviteDialog, JoinDialog
    s, core, win = view.s, view.core, view.win
    c = T.c
    v.addWidget(label("Сеть", "h2"))
    v.addSpacing(6)
    v.addWidget(label("iroh соединяет друзей через интернет, локальную сеть или Radmin VPN. "
                      "Если прямой связи нет, зашифрованный трафик идёт через ретранслятор n0.",
                      "muted", wrap=True))

    from .diagnostics import Diagnostics
    v.addSpacing(10)
    v.addWidget(button("Графики соединения", "secondary", lambda: Diagnostics(core, view).exec()))
    v.addWidget(section("Комната"))
    closed = s.room_closed()
    if core.direct:
        v.addWidget(label("Личные контакты работают через iroh. Для настройки комнаты выберите её слева.",
                          "muted", wrap=True))
    else:
        v.addWidget(label(f"«{core.room_name()}» – " + ("закрытая: войти можно только по приглашению."
                      if closed else "открытая: в неё попадает каждый в вашей сети, кто введёт то же "
                      "название, а через интернет – по приглашению."), None, wrap=True))
    if core.access.managed:
        from ..permissions import ROLES
        v.addWidget(label("Ваша роль · " + ROLES[core.access.role(core.me)] +
                          ". Управление ролями доступно владельцу в меню участника. "
                          "Для действий администраторов и модераторов владелец должен быть в сети.",
                          "hint", wrap=True))
    elif not core.direct:
        v.addWidget(label("Чтобы использовать роли и приватные каналы, создайте новую закрытую комнату.",
                          "hint", wrap=True))
    row = QHBoxLayout()
    row.setSpacing(8)
    if not core.direct:
        row.addWidget(button("Пригласить друга", None, lambda: InviteDialog(win, core).exec()))
    row.addWidget(button("Присоединиться по коду", "secondary", lambda: JoinDialog(win, core).exec()))

    def new_closed():
        from .dialogs import ask_text
        name = ask_text(win, "Закрытая комната", "Название", placeholder="Например, Команда мечты",
                        ok="Создать", text="В неё можно попасть только по вашему приглашению. "
                        "Остальные комнаты останутся на связи.")
        if name:
            if core.book:
                from ..permissions import managed_secret
                core.book.enter(name, managed_secret(core.me))
            else:
                core.create_closed_room(name)
                win.restart()
    v.addSpacing(6)
    v.addLayout(row)
    v.addSpacing(6)
    v.addWidget(button("Создать закрытую комнату", "secondary", new_closed), 0, Qt.AlignLeft)
    cloud_controls(view, v)
    v.addWidget(section("Открытая комната по названию", "Для компании в одной локальной сети или Radmin VPN. "
                        "Остальные комнаты останутся на связи."))
    room = QLineEdit(s["room"])
    room.setMaxLength(32)
    rrow = QHBoxLayout()
    rrow.setSpacing(8)
    rrow.addWidget(room, 1)

    def apply_room():
        name = " ".join(room.text().split())
        if name and (name != s["room"] or s["room_secret"]):
            if core.book:
                core.book.enter(name)
                return
            s["room"], s["room_secret"] = name, ""
            s.save()
            win.restart()
    rrow.addWidget(button("Перейти", "secondary", apply_room))
    v.addLayout(rrow)

    v.addWidget(section("Режим сети", "В локальном режиме отключаются Firebase и ретрансляторы iroh. "
                        "После смены режима приложение перезапустится."))
    group = QButtonGroup(v.parentWidget())
    modes = (("internet", "Интернет и локальная сеть"), ("lan", "Только локальная сеть / Radmin VPN"))
    for key, text in modes:
        rb = QRadioButton(text)
        rb.setChecked(s["network_mode"] == key)
        group.addButton(rb)
        rb.toggled.connect(lambda on, k=key: on and k != s["network_mode"] and
                           (s.__setitem__("network_mode", k), s.save(), win.restart()))
        v.addWidget(rb)

    v.addWidget(section("Участники"))
    peers = QListWidget()
    peers.setFixedHeight(170)

    def fill_peers():
        current = peers.currentItem().data(Qt.UserRole) if peers.currentItem() else None
        peers.clear()
        connected = core.mesh.peers()
        rows = []
        for uid, p in connected.items():
            how = "через ретранслятор" if p.get("via_relay") else "напрямую"
            rtt = f", {p['rtt']} мс" if p.get("rtt") is not None else ""
            rows.append((uid, "signal", c["green"], f"{core.name_of(uid)}  ·  {how}{rtt}"))
        for uid, p in core.mesh.discovered().items():
            if uid not in connected:
                rows.append((uid, "signal", c["yellow"], f"{p['name'] or '?'}  ·  в локальной сети, соединяемся…"))
        found = {r[0] for r in rows}
        for uid, p in core.cloud.peers.items():
            if uid not in found:
                rows.append((uid, "signal", c["yellow"], f"{p['name']}  ·  найден через Firebase, соединяемся…"))
                found.add(uid)
        room = s.room_id()
        for uid, p in (s["known_peers"] or {}).items():
            if uid not in found and p.get("room") == room:
                rows.append((uid, "signal", c["muted"], f"{p.get('name') or '?'}  ·  не в сети"))
        for uid, icon_name, color, text in rows:
            if uid in core.access.banned:
                continue
            item = QListWidgetItem(icons.icon(icon_name, color, 16), text)
            item.setData(Qt.UserRole, uid)
            peers.addItem(item)
            if uid == current:
                peers.setCurrentItem(item)
        if not rows:
            peers.addItem("Пока никого – пригласите друга")
    fill_peers()
    QTimer(peers, interval=1500, timeout=fill_peers).start()
    v.addWidget(peers)

    def forget():
        item = peers.currentItem()
        uid = item.data(Qt.UserRole) if item else None
        if uid:
            core.forget_peer(uid)
            fill_peers()
    frow = QHBoxLayout()
    frow.addWidget(button("Забыть выбранного", "secondary", forget))
    frow.addStretch(1)
    v.addLayout(frow)

    v.addWidget(section("Ваш ID", "Публичный ключ: по нему вас находят и по нему проверяют подпись "
                        "ваших сообщений."))
    idrow = QHBoxLayout()
    idrow.setSpacing(6)
    ident = QLabel(s.uid[:16] + "…" + s.uid[-8:])
    ident.setStyleSheet(f"color: {c['header']}; font-family: Consolas; font-size: {T.px(11)}pt;")
    copy = IconButton("copy", "Скопировать полностью", 18, 30)
    copy.clicked.connect(lambda: (QApplication.clipboard().setText(s.uid), win.toast("ID скопирован")))
    idrow.addWidget(ident)
    idrow.addWidget(copy)
    idrow.addStretch(1)
    v.addLayout(idrow)

    v.addWidget(section("Брандмауэр Windows",
                        f"Для прямых соединений нужны входящие UDP {DISCOVERY_PORT} (поиск в локальной сети) и "
                        f"{PEER_PORT} (всё остальное). Без них тоже работает, но чаще через ретранслятор."))

    def firewall():
        fw.setEnabled(False)
        fw.setText("Ждём подтверждения Windows…")

        def done(ok):
            fw.setEnabled(True)
            fw.setText("Открыть порты в брандмауэре")
            win.toast("Порты открыты" if ok is True else "Правила не добавлены", "info" if ok is True else "error")
        view._fw_bridge = run_async(system.open_firewall, done)
    fw = button("Открыть порты в брандмауэре", "secondary", firewall)
    v.addWidget(fw, 0, Qt.AlignLeft)


# ── updates ─────────────────────────────────────────────────────────
def plural(n, one, few, many):
    n = abs(n) % 100
    if 10 < n < 20:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def page_chat(view, v):
    s, core = view.s, view.core
    v.addWidget(label("Текст и файлы", "h2"))
    v.addWidget(section("Сообщения"))
    v.addWidget(switch_row("Превью ссылок", "Под сообщением со ссылкой – карточка с заголовком, описанием "
                           "и картинкой страницы. Страницу открывает ваш компьютер, когда вы отправляете "
                           "ссылку; остальные видят готовую карточку.", s.get("link_previews", True),
                           lambda on: (s.__setitem__("link_previews", on), s.save())))
    v.addWidget(switch_row("Анимировать GIF", "GIF в чате двигаются, пока их видно и окно MarinCall "
                           "активно. Выключите, чтобы они стояли на месте (в просмотре – всегда двигаются).",
                           s.get("animate_gifs", True),
                           lambda on: (s.__setitem__("animate_gifs", on), s.save())))
    v.addWidget(section("Файлы на этом компьютере", "Картинки и файлы из чатов хранятся у вас, чтобы "
                        "открываться сразу. Чужие файлы можно удалить – когда вы откроете сообщение, "
                        "файл снова скачается у участников, которые в сети. Ваши собственные файлы, "
                        "аватарки и звуки не удаляются: у других их может не быть."))
    info = label("", "muted", wrap=True)
    clear = button("Очистить кэш", "danger")
    row = QHBoxLayout()
    row.setContentsMargins(0, 6, 0, 0)
    row.addWidget(info, 1)
    row.addWidget(clear)
    v.addLayout(row)

    def show(sizes):
        try:
            if isinstance(sizes, Exception):
                info.setText("Не удалось посчитать размер")
                return
            free, kept = sizes
            info.setText(f"Можно освободить: <b>{human_size(free)}</b><br>"
                         f"Ваши файлы, аватарки, звуки и почта для друзей: {human_size(kept)}")
            clear.setEnabled(free > 0)
        except RuntimeError:            # the page was closed while we counted
            pass

    def do_clear():
        from .dialogs import confirm
        if not confirm(view.win, "Очистить кэш файлов?", "Чужие картинки и файлы удалятся с этого "
                       "компьютера и скачаются заново, когда понадобятся.", ok="Очистить"):
            return
        freed = core.clear_cache()
        view.win.toast(f"Освобождено {human_size(freed)}")
        view._cache_bridge = run_async(core.cache_size, show)

    clear.clicked.connect(do_clear)

    count, size = core.mail_stats()
    v.addWidget(section("Личные сообщения через комнату", "Если вы пишете тому, кто не в сети, сообщение "
                        "запечатывается его ключом и передаётся тем, кто в сети, – они доставят его, когда "
                        "встретят получателя. Прочитать его по дороге нельзя: видно только, кому оно и какого "
                        "размера. Так же и вы помогаете доставлять чужие: сейчас у вас "
                        f"{count} {plural(count, 'сообщение', 'сообщения', 'сообщений')} "
                        f"({human_size(size)}), они удаляются после доставки или через 30 дней."))
    v.addWidget(switch_row("Помогать доставлять чужие сообщения", "Хранить запечатанные личные сообщения "
                           "друзей друг другу (до 16 МБ текста и 300 МБ файлов). Ваши собственные доставляются "
                           "в любом случае.", s.get("relay_mail", True),
                           lambda on: (s.__setitem__("relay_mail", on), s.save())))
    info.setText("Считаю…")
    clear.setEnabled(False)
    view._cache_bridge = run_async(core.cache_size, show)


def page_updates(view, v):
    s, win = view.s, view.win
    c = T.c
    v.addWidget(label("Обновления", "h2"))
    v.addSpacing(6)
    v.addWidget(label(f"Установлена версия {VERSION}. Новые версии выходят как релизы на GitHub – "
                      f"с описанием изменений и установщиком. Ставится только установщик с подписью ключа "
                      f"MarinCall – подменить обновление нельзя.", "muted", wrap=True))
    v.addWidget(switch_row("Проверять обновления", "При запуске и каждые 6 часов тихо проверять, не вышел ли "
                           "новый релиз.", s["check_updates"],
                           lambda on: (s.__setitem__("check_updates", on), s.save())))
    v.addWidget(switch_row("Устанавливать автоматически", "Новая версия скачивается в фоне, проверяется подпись, "
                           "и она ставится, когда вы закроете MarinCall (или сразу – кнопкой на полоске сверху).",
                           s.get("auto_update", True),
                           lambda on: (s.__setitem__("auto_update", on), s.save())))
    row = QHBoxLayout()
    row.setSpacing(8)
    check = button("Проверить сейчас", "secondary")
    apply_btn = button("Обновить", "success")
    apply_btn.hide()
    releases = button("Все релизы на GitHub", "url",
                      lambda: __import__("webbrowser").open(updater.RELEASES_PAGE))
    row.addWidget(check)
    row.addWidget(apply_btn)
    row.addStretch(1)
    row.addWidget(releases)
    v.addSpacing(16)
    v.addLayout(row)
    v.addSpacing(10)
    status = label("", "muted", wrap=True)
    v.addWidget(status)
    last = {}                   # the latest check result: what «Обновить» installs

    card = QFrame()
    card.setStyleSheet(f"QFrame {{ background: {c['side']}; border-radius: 8px; }}")
    cl = QVBoxLayout(card)
    cl.setContentsMargins(18, 14, 18, 16)
    cl.setSpacing(6)
    head = QHBoxLayout()
    title = QLabel()
    title.setStyleSheet(f"color: {c['header']}; font-weight: 700; font-size: {T.px(12)}pt;")
    badge = QLabel()
    date = label("", "hint")
    head.addWidget(title)
    head.addWidget(badge)
    head.addStretch(1)
    head.addWidget(date)
    cl.addLayout(head)
    notes = QLabel()
    notes.setTextFormat(Qt.MarkdownText)
    notes.setWordWrap(True)
    notes.setOpenExternalLinks(True)
    notes.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
    cl.addWidget(notes)
    open_page = button("Открыть релиз на GitHub", "url",
                       lambda: __import__("webbrowser").open(last.get("url", updater.RELEASES_PAGE)))
    cl.addWidget(open_page, 0, Qt.AlignLeft)
    card.hide()
    v.addSpacing(8)
    v.addWidget(card)

    def checked(res):
        check.setEnabled(True)
        if isinstance(res, Exception):
            status.setText(f"Не удалось проверить: {res}")
            return
        last.clear()
        last.update(res)
        if res["available"]:
            status.setText(f"Вышла версия {res['latest']} – у вас {res['current']}.")
            apply_btn.setText(f"Обновить до {res['latest']}")
            apply_btn.show()
            badge.setText("НОВАЯ")
            badge.setStyleSheet(f"background: {c['green']}; color: white; border-radius: 4px;"
                                f"font-size: {T.px(7)}pt; font-weight: 800; padding: 1px 6px;")
        else:
            status.setText(f"У вас последняя версия ({res['current']}).")
            apply_btn.hide()
            badge.setText("УСТАНОВЛЕНА")
            badge.setStyleSheet(f"background: {c['active']}; color: {c['text']}; border-radius: 4px;"
                                f"font-size: {T.px(7)}pt; font-weight: 800; padding: 1px 6px;")
        title.setText(res["title"])
        date.setText(".".join(reversed(res["date"].split("-"))) if res["date"] else "")
        notes.setText(res["notes"] or "_Описание не загрузилось – откройте релиз на GitHub._")
        card.show()

    def do_check():
        check.setEnabled(False)
        status.setText("Проверяю…")
        view._upd_bridge = run_async(updater.check, checked)

    def applied(res):
        if isinstance(res, Exception):
            apply_btn.setEnabled(True)
            status.setText(f"Не удалось обновить: {res}")
            return
        status.setText(f"Установлена версия {res}. Перезапуск…")
        QTimer.singleShot(600, win.restart)

    def do_apply():
        apply_btn.setEnabled(False)
        status.setText(f"Скачиваю MarinCall {last.get('latest', '')}…")
        info = dict(last)
        view._apply_bridge = run_async(lambda: updater.apply(info or None), applied)

    check.clicked.connect(do_check)
    apply_btn.clicked.connect(do_apply)
    do_check()
