"""Small modal dialogs styled like the rest of the app."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLineEdit, QVBoxLayout

from ..config import APP_NAME, PALETTE
from . import theme
from .settings import ColorDot
from .theme import T
from .widgets import Avatar, button, label


class Dialog(QDialog):
    def __init__(self, parent, title, text=None, width=440):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setFixedWidth(width)
        self.setStyleSheet(f"QDialog {{ background: {T.c['main']}; }}")
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(22, 20, 22, 18)
        self.v.setSpacing(10)
        self.v.addWidget(label(title, "h2"))
        if text:
            self.v.addWidget(label(text, "muted", wrap=True))

    def showEvent(self, e):
        super().showEvent(e)
        theme.style_window(self)            # dark title bar in the dark themes

    def buttons(self, ok_text, kind=None, cancel=True):
        row = QHBoxLayout()
        row.addStretch(1)
        if cancel:
            row.addWidget(button("Отмена", "link", self.reject))
        ok = button(ok_text, kind, self.accept)
        ok.setDefault(True)
        row.addWidget(ok)
        self.v.addSpacing(6)
        self.v.addLayout(row)
        return ok


def ask_text(parent, title, caption, value="", placeholder="", ok="Сохранить", text=None):
    d = Dialog(parent, title, text)
    d.v.addWidget(label(caption.upper(), "caption"))
    edit = QLineEdit(value)
    edit.setPlaceholderText(placeholder)
    edit.setMaxLength(32)
    edit.selectAll()
    d.v.addWidget(edit)
    d.buttons(ok)
    edit.returnPressed.connect(d.accept)
    if d.exec() == QDialog.Accepted:
        return " ".join(edit.text().split())
    return None


class ChannelDialog(Dialog):
    def __init__(self, parent, core, kind):
        from PySide6.QtWidgets import QCheckBox, QScrollArea, QWidget
        from .widgets import Switch
        super().__init__(parent, "Создать текстовый канал" if kind == "text" else "Создать голосовой канал",
                         width=460)
        self.name = QLineEdit()
        self.name.setPlaceholderText("новый-канал" if kind == "text" else "Новый канал")
        self.name.setMaxLength(32)
        self.v.addWidget(label("НАЗВАНИЕ КАНАЛА", "caption"))
        self.v.addWidget(self.name)
        self.lock = Switch(False)
        row = QHBoxLayout()
        row.addWidget(label("Приватный канал"), 1)
        row.addWidget(self.lock)
        self.v.addLayout(row)
        self.note = label("Вы и владелец уже в списке. Состав выбирается при создании канала. "
                          "Участникам комнаты видны название и список доступа.", "hint", wrap=True)
        self.v.addWidget(self.note)
        self.people = QScrollArea()
        self.people.setWidgetResizable(True)
        body = QWidget()
        column = QVBoxLayout(body)
        self.choices = {}
        for m in core.members():
            uid = m["uid"]
            if uid in (core.me, core.access.owner):
                continue
            box = QCheckBox(f'{m["name"][:26]} · {uid[:8]}')
            self.choices[uid] = box
            column.addWidget(box)
        self.people.setFixedHeight(max(62, min(184, 20 + 30 * len(self.choices))))
        if not self.choices:
            column.addWidget(label("Других участников пока нет", "hint"))
        column.addStretch()
        self.people.setWidget(body)
        self.v.addWidget(self.people)
        self.people.hide()
        self.note.hide()
        self.lock.toggled.connect(self.people.setVisible)
        self.lock.toggled.connect(self.note.setVisible)
        self.lock.toggled.connect(lambda _: self.adjustSize())
        self.ok = self.buttons("Создать канал")
        self.ok.setEnabled(False)
        self.name.textChanged.connect(self.validate_input)
        self.lock.toggled.connect(self.validate_input)
        for box in self.choices.values():
            box.toggled.connect(self.validate_input)

    def members(self):
        return [uid for uid, box in self.choices.items() if box.isChecked()] if self.lock.isChecked() else None

    def validate_input(self):
        count = len(self.members() or [])
        self.ok.setEnabled(bool(self.name.text().strip()) and count <= 62)
        self.ok.setText("Максимум 62 участника" if count > 62 else "Создать канал")


def confirm(parent, title, text, ok="Удалить", kind="danger"):
    d = Dialog(parent, title, text)
    d.buttons(ok, kind)
    return d.exec() == QDialog.Accepted


def onboarding(parent, settings):
    """First launch: pick a name and a colour. Returns (name, color) or None."""
    d = Dialog(parent, f"Добро пожаловать в {APP_NAME}!",
               "Как вас называть? Имя увидят друзья в чате и в голосовых каналах. "
               "Его всегда можно поменять в настройках.", width=480)
    state = {"color": settings["color"]}
    head = QHBoxLayout()
    avatar = Avatar(settings["name"] or "?", state["color"], 56)
    head.addWidget(avatar)
    edit = QLineEdit(settings["name"])
    edit.setPlaceholderText("Ваше имя")
    edit.setMaxLength(32)
    edit.textChanged.connect(lambda t: avatar.set(name=t or "?"))
    head.addWidget(edit, 1)
    d.v.addLayout(head)
    d.v.addWidget(label("ЦВЕТ", "caption"))
    row = QHBoxLayout()
    row.setSpacing(4)
    dots = []

    def pick(col):
        state["color"] = col
        avatar.set(color=col)
        for dot in dots:
            dot.sel = dot.color == col
            dot.update()
    for col in PALETTE:
        dot = ColorDot(col, col == state["color"], 32)
        dot.clicked.connect(lambda _=False, x=col: pick(x))
        dots.append(dot)
        row.addWidget(dot)
    row.addStretch(1)
    d.v.addLayout(row)
    ok = d.buttons("Поехали", cancel=False)
    ok.setEnabled(bool(edit.text().strip()))
    edit.textChanged.connect(lambda t: ok.setEnabled(bool(t.strip())))
    edit.returnPressed.connect(lambda: ok.isEnabled() and d.accept())
    d.setWindowFlag(Qt.WindowCloseButtonHint, False)
    if d.exec() == QDialog.Accepted and edit.text().strip():
        return " ".join(edit.text().split()), state["color"]
    return None


def _fuzzy(query, name):
    """Substring match scores best; otherwise all letters in order (Discord-style)."""
    q, n = query.lower(), name.lower()
    if not q:
        return 1
    if n.startswith(q):
        return 3
    if q in n:
        return 2
    it = iter(n)
    return 1 if all(ch in it for ch in q) else 0


class QuickSwitcher(Dialog):
    """Ctrl+K: type part of a channel name, Enter to jump."""

    def __init__(self, parent, core):
        super().__init__(parent, "Быстрый переход", width=520)
        from PySide6.QtWidgets import QListWidget
        from . import icons
        self.core, self.icons = core, icons
        self.cid = None
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("Куда перейти? Начните вводить название канала")
        self.edit.addAction(icons.icon("search", T.c["muted"], 18), QLineEdit.LeadingPosition)
        self.list = QListWidget()
        self.list.setMinimumHeight(300)
        self.v.addWidget(self.edit)
        self.v.addWidget(self.list)
        self.v.addWidget(label("↑ ↓ – выбор   ·   Enter – перейти   ·   Esc – закрыть", "hint"))
        self.edit.textChanged.connect(self._fill)
        self.edit.returnPressed.connect(self._go)
        self.list.itemActivated.connect(lambda _: self._go())
        self.edit.installEventFilter(self)
        self._fill("")

    def _fill(self, text):
        from PySide6.QtWidgets import QListWidgetItem
        self.list.clear()
        rows = []
        chans = [*self.core.store.channel_list("text"), *self.core.store.channel_list("voice"),
                 *(self.core.channel(cid) for _, cid in self.core.dm_list())]
        for ch in chans:
            score = _fuzzy(text.strip(), ch["name"])
            if score:
                unread = self.core.unread(ch["id"])[0] if ch["kind"] != "voice" else 0
                who = len(self.core.voice_members(ch["id"])) if ch["kind"] == "voice" else 0
                rows.append((-score, -(unread > 0), ch, unread, who))
        rows.sort(key=lambda r: (r[0], r[1]))
        for _, _, ch, unread, who in rows:
            extra = (f"   ·   непрочитанных: {unread}" if unread else "") + \
                    (f"   ·   в канале: {who}" if who else "") + ("   ·   лично" if ch["kind"] == "dm" else "")
            icon = {"text": "hash", "voice": "volume", "dm": "at"}[ch["kind"]]
            item = QListWidgetItem(self.icons.icon(icon, T.c["muted"], 18), ch["name"] + extra)
            item.setData(Qt.UserRole, ch["id"])
            self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)

    def eventFilter(self, obj, e):
        if obj is self.edit and e.type() == e.Type.KeyPress and e.key() in (Qt.Key_Up, Qt.Key_Down):
            row = self.list.currentRow() + (1 if e.key() == Qt.Key_Down else -1)
            self.list.setCurrentRow(max(0, min(self.list.count() - 1, row)))
            return True
        return super().eventFilter(obj, e)

    def _go(self):
        item = self.list.currentItem()
        if item:
            self.cid = item.data(Qt.UserRole)
            self.accept()


def pick_member(parent, core):
    """Who to write to: the room's members, online first. Returns a uid or None."""
    from PySide6.QtWidgets import QListWidget, QListWidgetItem
    d = Dialog(parent, "Написать лично", "Друзья отмечены звёздочкой. Добавить друга можно "
                                         "правой кнопкой мыши в списке участников.", width=440)
    search = QLineEdit()
    search.setPlaceholderText("Имя или начало ID участника комнаты")
    search.setClearButtonEnabled(True)
    d.v.addWidget(search)
    lst = QListWidget()
    lst.setMinimumHeight(260)
    from . import icons
    for m in sorted(core.members(), key=lambda m: (not m["friend"], not m["online"], m["name"].lower())):
        if m["uid"] == core.me:
            continue
        status = "в сети" if m["online"] else "соединяемся" if m["found"] else "не в сети"
        item = QListWidgetItem(icons.icon("at", T.c["green"] if m["online"] else T.c["muted"], 18),
                               ("★ " if m["friend"] else "") + m["name"] + " · " + m["uid"][:6] + " · " + status)
        item.setToolTip(m["uid"])
        item.setData(Qt.UserRole, m["uid"])
        lst.addItem(item)
    if not lst.count():
        lst.addItem("В комнате пока никого – пригласите друга")
    lst.setCurrentRow(0)
    d.v.addWidget(lst)
    ok = d.buttons("Написать")
    lst.itemActivated.connect(lambda _: d.accept())
    def filter_members(query):
        first = None
        query = query.strip().casefold()
        for i in range(lst.count()):
            item = lst.item(i)
            uid = item.data(Qt.UserRole)
            item.setHidden(bool(uid) and query not in item.text().casefold() and not uid.startswith(query))
            if first is None and uid and not item.isHidden():
                first = item
        lst.setCurrentItem(first)
        ok.setEnabled(first is not None)
    search.textChanged.connect(filter_members)
    filter_members("")
    if d.exec() == QDialog.Accepted and lst.currentItem():
        return lst.currentItem().data(Qt.UserRole)
    return None


class ShortcutsHelp(Dialog):
    """Ctrl+/: every shortcut in one place."""

    def __init__(self, parent, settings):
        super().__init__(parent, "Горячие клавиши", width=620)
        from PySide6.QtWidgets import QGridLayout, QLabel
        from .. import hotkeys
        from .settings_pages import keycaps

        def table(rows):
            grid = QGridLayout()
            grid.setVerticalSpacing(7)
            grid.setHorizontalSpacing(20)
            for i, (keys, what) in enumerate(rows):
                k = QLabel(keycaps(keys) if keys else f"<span style='color:{T.c['muted']}'>не назначено</span>")
                k.setTextFormat(Qt.RichText)
                grid.addWidget(k, i, 0)
                grid.addWidget(label(what, wrap=True), i, 1)
            grid.setColumnStretch(1, 1)
            return grid

        self.v.addWidget(label("ГЛОБАЛЬНЫЕ – РАБОТАЮТ И В ИГРАХ", "caption"))
        bound = settings["hotkeys"]
        self.v.addLayout(table([(hotkeys.describe(bound.get(a)) if bound.get(a) else "", title)
                                for a, (title, _) in hotkeys.ACTIONS.items()]))
        self.v.addSpacing(8)
        self.v.addWidget(label("ВНУТРИ ПРИЛОЖЕНИЯ", "caption"))
        self.v.addLayout(table(hotkeys.IN_APP))
        self.v.addWidget(label("Изменить глобальные сочетания: Настройки → Горячие клавиши.", "hint"))
        self.buttons("Понятно", cancel=False)


class InviteDialog(Dialog):
    """Shows an invite code for the current room."""

    def __init__(self, parent, core):
        super().__init__(parent, "Пригласить друга", width=520)
        from PySide6.QtWidgets import QApplication, QPlainTextEdit
        code = core.create_invite()
        self.v.addWidget(label("Отправьте этот код другу – например, в Telegram. Друг вставит его в "
                               "«Присоединиться по коду» и попадёт в комнату «" + core.room_name() + "», "
                               "даже если он в другом городе.", "muted", wrap=True))
        box = QPlainTextEdit(code)
        box.setReadOnly(True)
        box.setFixedHeight(64)
        box.setStyleSheet("font-family: Consolas;")
        self.v.addWidget(box)
        if core.cloud.directory:
            from ..net import cloud_code
            short = cloud_code(core.s.room_secret())
            self.v.addWidget(label("КОРОТКИЙ КОД · FIREBASE", "caption"))
            compact = QLineEdit(short)
            compact.setReadOnly(True)
            compact.setStyleSheet("font-family: Consolas;")
            row = QHBoxLayout()
            row.addWidget(compact, 1)
            copy = button("Скопировать", "secondary")
            copy.clicked.connect(lambda: (QApplication.clipboard().setText(short), copy.setText("Скопировано")))
            row.addWidget(copy)
            self.v.addLayout(row)
            self.v.addWidget(label("Работает у друзей с тем же проектом Firebase. При сбое облака "
                                   "отправьте полный код выше.", "hint", wrap=True))
        if core.s["network_mode"] != "internet":
            self.v.addWidget(label("Сейчас включён режим «только локальная сеть» – по коду смогут "
                                   "войти только из вашей сети.", "hint", wrap=True))
        if core.access.managed:
            self.v.addWidget(label("Для входа нужен MarinCall 3.12.0 или новее.", "hint", wrap=True))
        self.v.addWidget(label("Код открывает доступ к комнате – не публикуйте его в открытых чатах.",
                               "hint", wrap=True))
        ok = self.buttons("Скопировать полный код" if core.cloud.directory else "Скопировать и закрыть",
                          cancel=False)
        ok.clicked.connect(lambda: QApplication.clipboard().setText(code))


class JoinDialog(Dialog):
    """Paste an invite code: join that room (restarting if it is a different one)."""

    def __init__(self, parent, core):
        super().__init__(parent, "Присоединиться по коду", width=520)
        from PySide6.QtWidgets import QPlainTextEdit
        self.core, self.win = core, parent
        self.v.addWidget(label("Вставьте код приглашения, который прислал друг.", "muted", wrap=True))
        self.box = QPlainTextEdit()
        self.box.setPlaceholderText("marin-… или mc-…")
        self.box.setFixedHeight(64)
        self.box.setStyleSheet("font-family: Consolas;")
        self.v.addWidget(self.box)
        self.error = label("", "hint", wrap=True)
        self.error.setStyleSheet(f"color: {T.c['red']};")
        self.error.hide()
        self.v.addWidget(self.error)
        ok = self.buttons("Присоединиться")
        ok.clicked.disconnect()
        ok.clicked.connect(self._join)

    def _join(self):
        code = self.box.toPlainText().strip()
        try:
            if code.startswith("mc-") and not self.core.s["firebase_enabled"]:
                from .. import firebase
                from ..net import parse_cloud_code
                parse_cloud_code(code)
                if self.core.s["network_mode"] == "internet" and firebase.project(self.core.s):
                    if not confirm(self, "Включить Firebase?", "Короткий код использует облачный поиск. "
                                   "В закрытых комнатах Firebase будет хранить зашифрованные данные "
                                   "подключения, профили и каналы. Доставка личных сообщений офлайн "
                                   "настраивается в разделе «Сеть».", ok="Включить и войти", kind=None):
                        return
                    self.core.s.set("firebase_enabled", True)
            if self.core.book:
                self.core.book.join(code)
                self.core.book.refresh_cloud()
                self.accept()
                return
            restart = self.core.join_invite(code)
            if not restart and code.startswith("mc-") and not self.core.cloud.directory:
                self.core.cloud.start()
        except ValueError as e:
            self.error.setText(str(e).capitalize())
            self.error.show()
            return
        self.accept()
        if restart:
            self.win.toast("Переходим в комнату из приглашения – перезапуск…")
            from PySide6.QtCore import QTimer
            QTimer.singleShot(800, self.win.restart)
        else:
            self.win.toast("Соединяемся с другом…")
