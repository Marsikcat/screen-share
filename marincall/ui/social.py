"""Room switcher, friend requests and non-modal call controls."""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QScrollArea, QVBoxLayout, QWidget)

from ..permissions import managed_secret
from . import dialogs
from .theme import T
from .widgets import Avatar, IconButton, button, label


def _clear(layout):
    while layout.count():
        w = layout.takeAt(0).widget()
        if w:
            w.hide()
            w.deleteLater()


class Rail(QScrollArea):
    def __init__(self, win):
        super().__init__()
        self.win, self.book = win, win.book
        self.setWidgetResizable(True)
        self.setFixedWidth(62)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        pane = QWidget()
        pane.setObjectName("RoomRail")
        pane.setStyleSheet(f"#RoomRail {{background:{T.c['rail']};}}")
        self.col = QVBoxLayout(pane)
        self.col.setContentsMargins(5, 9, 5, 8)
        self.col.setSpacing(8)
        self.setWidget(pane)
        self._redraw = QTimer(self, singleShot=True, interval=80, timeout=self.refresh)
        self.book.changed.connect(self._queue_refresh)
        self.refresh()

    def _queue_refresh(self):
        if not self._redraw.isActive():
            self._redraw.start()

    def refresh(self):
        _clear(self.col)
        for core in self._ordered_rooms():
            name = core.room_name()
            key = "★" if core.direct else "".join(x[0] for x in name.split()[:2]).upper()
            active = core is self.book.active
            tile = button(key, None, lambda checked=False, c=core: self.select(c))
            tile.setFixedSize(44, 44)
            tile.setToolTip(name)
            tile.setStyleSheet(f"QPushButton {{padding:0; border-radius:{14 if active else 22}px;"
                               f"background:{T.c['accent' if active else 'main']};"
                               f"color:{T.c['on_accent'] if active else T.c['text']};font-size:16px;font-weight:700;}}"
                               f"QPushButton:hover {{background:{T.c['accent']};color:{T.c['on_accent']};border-radius:14px;}}")
            n = self.book.unread(core)
            if n:
                badge = QLabel(str(n) if n < 100 else "99+", tile)
                badge.setAttribute(Qt.WA_TransparentForMouseEvents)
                badge.setStyleSheet(f"background:{T.c['red']};color:white;border-radius:7px;font-size:10px;"
                                    "font-weight:bold;padding:1px 4px;")
                badge.adjustSize()
                badge.move(44 - badge.width(), 44 - badge.height())
            if not core.direct:
                tile.setContextMenuPolicy(Qt.CustomContextMenu)
                tile.customContextMenuRequested.connect(lambda p, c=core, w=tile: self.menu(c, w.mapToGlobal(p)))
            self.col.addWidget(tile, 0, Qt.AlignHCenter)
        add = button("+", "secondary", self.add)
        add.setFixedSize(44, 40)
        add.setToolTip("Создать комнату или войти по коду")
        self.col.addWidget(add, 0, Qt.AlignHCenter)
        self.col.addStretch(1)

    def _ordered_rooms(self):
        groups = {}
        saved = self.book.base.get("room_folders", {})
        for rid, core in self.book.all.items():
            group = "" if core.direct else saved.get(rid, "")
            groups.setdefault(group, []).append(core)
        yield from groups.pop("", [])
        folded = self.book.base.get("folded_folders", [])
        for name, members in sorted(groups.items(), key=lambda item: item[0].casefold()):
            closed = name in folded
            tile = IconButton("folder", name, 23, 42)
            tile.setAccessibleName(name)
            n = sum(self.book.unread(c) for c in members)
            names = ", ".join(c.room_name() for c in members)
            tile.setToolTip(f"{name} · {names}" + (f" · Новых {n}" if n else ""))
            tile.fixed_color = T.c["link" if closed or n else "icon"]
            tile.set_icon("folder")
            tile.setContextMenuPolicy(Qt.CustomContextMenu)
            tile.customContextMenuRequested.connect(lambda p, g=name, w=tile: self._folder_menu(g, w.mapToGlobal(p)))
            tile.clicked.connect(lambda checked=False, g=name: self._fold(g))
            self.col.addWidget(tile, 0, Qt.AlignCenter)
            caption = label("", "hint")
            caption.setTextFormat(Qt.PlainText)
            caption.setFixedWidth(48)
            caption.setAlignment(Qt.AlignCenter)
            caption.setText(caption.fontMetrics().elidedText(name, Qt.ElideRight, 46))
            caption.setToolTip(name)
            self.col.addWidget(caption)
            if not closed:
                yield from members
            elif self.book.active in members:
                yield self.book.active

    def _fold(self, name):
        folded = set(self.book.base["folded_folders"])
        folded.symmetric_difference_update([name])
        self.book.base.set("folded_folders", sorted(folded))
        self._queue_refresh()

    def _folder_menu(self, name, pos):
        menu = QMenu(self)
        rename = menu.addAction("Переименовать папку")
        remove = menu.addAction("Расформировать папку")
        selected = menu.exec(pos)
        if selected == rename:
            target = dialogs.ask_text(self.win, "Переименовать папку", "Название", value=name)
            if not target or target == name:
                return
        elif selected == remove:
            target = ""
        else:
            return
        mapping = self.book.base["room_folders"]
        for rid, folder in list(mapping.items()):
            if folder == name:
                if target:
                    mapping[rid] = target
                else:
                    mapping.pop(rid)
        self._save_folders()

    def _save_folders(self):
        base = self.book.base
        base["folded_folders"] = sorted(set(base["folded_folders"]) & set(base["room_folders"].values()))
        base.save()
        self._queue_refresh()

    def assign_folder(self, core, folder):
        mapping = self.book.base["room_folders"]
        rid = core.s.room_id()
        if folder:
            mapping[rid] = folder
        else:
            mapping.pop(rid, None)
        self._save_folders()

    def select(self, c):
        if self.book.active is c and c.direct:
            self.win.open_channel("friends")
        else:
            self.book.activate(c)

    def menu(self, core, pos):
        menu = QMenu(self)
        mapping = self.book.base["room_folders"]
        folders = menu.addMenu("Переместить в папку")
        new = folders.addAction("Новая папка…")
        selected = mapping.get(core.s.room_id(), "")
        for folder in sorted(set(mapping.values()), key=str.casefold):
            act = folders.addAction(folder)
            act.setCheckable(True)
            act.setChecked(folder == selected)
            act.triggered.connect(lambda checked=False, g=folder: self.assign_folder(core, g))
        if selected:
            folders.addAction("Убрать из папки", lambda: self.assign_folder(core, ""))
        leave = menu.addAction("Отключить комнату")
        leave.setEnabled(len(self.book.all) > 2)
        action = menu.exec(pos)
        if action == new:
            name = dialogs.ask_text(self.win, "Новая папка", "Название", placeholder="Игры")
            if name:
                self.assign_folder(core, name)
        elif action == leave and dialogs.confirm(self.win, "Отключить комнату?",
                "История сохранится. Для повторного входа потребуется приглашение или название.", "Отключить"):
            self.book.leave(core)

    def add(self):
        menu = QMenu(self)
        create = menu.addAction("Создать закрытую комнату")
        join = menu.addAction("Войти по коду")
        selected = menu.exec(self.mapToGlobal(self.rect().center()))
        if selected == create:
            name = dialogs.ask_text(self.win, "Новая комната", "Название", ok="Создать",
                                    text="Вы станете владельцем и сможете назначать роли. "
                                         "Для входа друзьям понадобится MarinCall 3.12.0 или новее.")
            if name:
                self.book.enter(name, managed_secret(self.book.base.uid))
        elif selected == join:
            dialogs.JoinDialog(self.win, self.book.active).exec()


class Friends(QScrollArea):
    def __init__(self, win):
        super().__init__()
        self.win, self.book = win, win.book
        self.setWidgetResizable(True)
        box = QWidget()
        self.setWidget(box)
        col = QVBoxLayout(box)
        col.setContentsMargins(22, 24, 22, 20)
        col.setSpacing(12)
        top = QHBoxLayout()
        top.addWidget(label("Друзья", "h2"), 1)
        self.copy = button("Скопировать мой ID", "secondary", self.copy_id)
        top.addWidget(self.copy)
        col.addLayout(top)
        col.addWidget(label("Обменяйтесь личными ID. Заявка придёт, когда вы оба будете в сети.",
                            "hint", wrap=True))
        line = QHBoxLayout()
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("Вставьте ID друга")
        self.edit.setMaxLength(130)
        self.edit.returnPressed.connect(self.request)
        line.addWidget(self.edit, 1)
        line.addWidget(button("Добавить", None, self.request))
        col.addLayout(line)
        self.rows = QVBoxLayout()
        col.addLayout(self.rows)
        col.addStretch(1)
        self.book.changed.connect(self.refresh)
        self.book.direct.members_changed.connect(self.refresh)
        self.refresh()

    def copy_id(self):
        QApplication.clipboard().setText(self.book.personal_id())
        self.win.toast("ID скопирован")

    def request(self):
        try:
            self.book.request(self.edit.text())
        except ValueError as exc:
            self.win.toast(str(exc), "error")
            return
        self.edit.clear()

    def refresh(self):
        _clear(self.rows)
        c = self.book.direct
        records = dict(self.book.base["contacts"])
        for uid in self.book.base["blocked"]:
            records[uid] = {"state": "blocked", "name": uid[:12]}
        for uid in self.book.base["friends"]:
            records.setdefault(uid, {"state": "saved", "name": self.book.base["known_peers"].get(uid, {}).get("name") or uid[:12]})
        for key, title in (("incoming", "Заявки"), ("accepted", "Мои друзья"), ("outgoing", "Отправлены"),
                           ("saved", "Сохранённые контакты"), ("blocked", "Заблокированы")):
            group = [(u, r) for u, r in records.items() if r["state"] == key]
            if not group:
                continue
            self.rows.addWidget(label(f"{title} · {len(group)}", "caption"))
            for uid, row in group:
                m = c.member(uid)
                wrap = QFrame()
                h = QHBoxLayout(wrap)
                h.setContentsMargins(2, 6, 2, 6)
                av = Avatar.of(m, 34)
                av.status = m["status"]
                h.addWidget(av)
                name = label((m["name"] if m["online"] else row["name"])[:22])
                name.setTextFormat(Qt.PlainText)
                name.setToolTip(uid)
                name.setMinimumWidth(15)
                h.addWidget(name, 1)
                if key == "accepted":
                    h.addWidget(button("Чат", "secondary", lambda checked=False, u=uid: self.win.open_dm(u)))
                    call = button("Вызов", None, lambda checked=False, u=uid: c.call_peer(u))
                    call.setEnabled(m["online"])
                    h.addWidget(call)
                if key == "saved":
                    h.addWidget(button("Добавить", None, lambda checked=False, u=uid: self.book.request(u)))
                for text, action in {"incoming": [("Принять", "accepted"), ("Отклонить", "declined")],
                                     "outgoing": [("Отменить", "removed")], "blocked": [("Разблокировать", "unblock")]
                                     }.get(key, []):
                    h.addWidget(button(text, "secondary", lambda checked=False, u=uid, a=action: self.book.decide(u, a)))
                if key not in ("blocked", "saved"):
                    h.addWidget(button("•••", "secondary", lambda checked=False, u=uid: self.options(u)))
                self.rows.addWidget(wrap)

    def options(self, uid):
        from PySide6.QtGui import QCursor
        menu = QMenu(self)
        menu.addAction("Скопировать ID", lambda: QApplication.clipboard().setText(uid))
        if self.book.accepted(uid):
            menu.addAction("Удалить из друзей", lambda: self.book.decide(uid, "removed"))
        menu.addAction("Заблокировать", lambda: self.book.decide(uid, "block"))
        menu.exec(QCursor.pos())


class CallBox(dialogs.Dialog):
    def __init__(self, win, c):
        incoming = c.call["phase"] == "incoming"
        super().__init__(win, "Входящий звонок" if incoming else "Вызываем…", width=360)
        self.core = c
        m = c.member(c.call["uid"])
        self.v.addWidget(Avatar.of(m, 78), 0, Qt.AlignCenter)
        name = label(m["name"], "h2")
        name.setTextFormat(Qt.PlainText)
        self.v.addWidget(name, 0, Qt.AlignCenter)
        if incoming:
            self.v.addWidget(button("Принять", None, c.accept_call))
        self.v.addWidget(button("Отклонить" if incoming else "Отменить", "danger", self.reject))
        self.setWindowFlag(Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating)

    def reject(self):
        self.core.end_call()
        super().reject()
