"""Local activity across rooms. Resolve references at display time, never copy message text."""
import time
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QMenu, QScrollArea, QVBoxLayout, QWidget

from .dialogs import Dialog
from .search import MessageCard
from .widgets import button, label
from .theme import T

KINDS = {"mention": "Упоминание", "reply": "Ответ вам", "call": "Пропущенный звонок"}
MODES = {"default": "Как в настройках", "all": "Все сообщения", "mentions": "Упоминания и ответы",
         "silent": "Без уведомлений"}
TIMES = [(15, "15 минут"), (60, "1 час"), (480, "8 часов"), (1440, "24 часа")]


def rooms(win):
    return list(win.book.all.values()) if win.book else [win.core]


def channel_menu(menu, core, cid):
    s = core.s
    mode, until = s.get("channel_alerts", {}).get(cid, ["default", 0])
    sub = menu.addMenu("Уведомления")
    def update(value, minutes=0):
        alerts = dict(s.get("channel_alerts", {}))
        alerts[cid] = [value, int(time.time()) + minutes * 60 if minutes else 0]
        s.set("channel_alerts", alerts)
    for value, text in MODES.items():
        a = sub.addAction(text)
        a.setCheckable(True)
        a.setChecked(mode == value)
        a.triggered.connect(lambda _, v=value: update(v))
    sub.addSeparator()
    if until > time.time():
        end = datetime.fromtimestamp(until).strftime("%H:%M")
        sub.addAction(f"Вернуть звук сейчас (пауза до {end})", lambda: update(mode))
    for minutes, text in TIMES:
        sub.addAction("Выключить на " + text, lambda checked=False, m=minutes: update(mode, m))


class Inbox(Dialog):
    def __init__(self, win):
        super().__init__(win, "Уведомления", width=min(570, win.width()-32))
        self.win = win
        self.resize(self.width(), min(640, win.height()-32))
        bar = QHBoxLayout()
        self.kind = QComboBox()
        for value, name in [("", "Все события"), ("unread", "Непрочитанные"), ("mention", "Упоминания"),
                            ("reply", "Ответы"), ("call", "Звонки")]:
            self.kind.addItem(name, value)
        bar.addWidget(self.kind, 1)
        self.silent = button("", "secondary", self.snooze)
        self.silent.setToolTip("Без звука и всплывающих оповещений во всех комнатах. Ответить можно из приложения или трея.")
        bar.addWidget(self.silent)
        self.v.addLayout(bar)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.v.addWidget(self.scroll, 1)
        footer = QHBoxLayout()
        footer.addWidget(button("Прочитать все", "link", self.read_all))
        footer.addStretch()
        footer.addWidget(button("Закрыть", None, self.accept))
        self.v.addLayout(footer)
        self.kind.currentIndexChanged.connect(self.refresh)
        self.limit = 30
        self.redraw = QTimer(self, singleShot=True, interval=125, timeout=self.refresh)
        for core in rooms(win):
            core.inbox_changed.connect(self.redraw.start)
            core.message_changed.connect(self._queue)
            core.message_removed.connect(self._queue)
            core.channels_changed.connect(self._queue)
        self.refresh()

    def _queue(self, *_):
        self.redraw.start()

    def snooze(self):
        menu = QMenu(self)
        def set_time(minutes):
            self.win.s.set("snooze_until", int(time.time())+60*minutes if minutes else 0)
            self.refresh()
        if self.win.core.snoozed():
            menu.addAction("Включить сейчас", lambda: set_time(0))
        for minutes, name in TIMES:
            menu.addAction("Выключить на " + name, lambda checked=False, n=minutes: set_time(n))
        menu.exec(self.silent.mapToGlobal(self.silent.rect().bottomLeft()))

    def read_all(self):
        for core in rooms(self.win):
            for row in core.s.get("inbox", []):
                row["read"] = True
            core.inbox_changed.emit()
        self.win.s.save()
        self.refresh()

    def more(self):
        self.limit += 30
        self.refresh()

    def refresh(self):
        c = self.win.core
        until = datetime.fromtimestamp(c.s.get("snooze_until", 0))
        self.silent.setText("Пауза до " + until.strftime("%H:%M") if c.snoozed() else "На паузу…")
        rows = [(r, core) for core in rooms(self.win) for r in core.s.get("inbox", [])]
        old = self.scroll.verticalScrollBar().value()
        pane = QWidget()
        col = QVBoxLayout(pane)
        col.setContentsMargins(0, 6, 8, 6)
        col.setSpacing(7)
        kind, count = self.kind.currentData(), 0
        for row, core in sorted(rows, key=lambda x: -x[0]["ts"]):
            if row["uid"] in core.s.get("blocked", []):
                continue
            if kind and not (kind == row["kind"] or (kind == "unread" and not row["read"])):
                continue
            if count == self.limit:
                col.addWidget(button("Показать ещё", "link", self.more))
                break
            cid, mid = row["ch"], row["id"]
            if cid:
                if not core.channel(cid):
                    continue
                store = core.store_for(cid)
                msg = store.msg_by_id.get(mid)
                if not msg or mid in store.deleted or msg["ch"] != cid:
                    continue
                card = MessageCard(core, msg)
                card.clicked.connect(lambda *_, r=row, c=core: self.visit(c, r))
            else:
                stamp = datetime.fromtimestamp(row["ts"]/1000).strftime("%d.%m %H:%M")
                card = button(f'{core.name_of(row["uid"])} · {stamp}   /   Открыть диалог', "secondary",
                              lambda checked=False, c=core, r=row: self.visit(c, r))
            head = QLabel(("" if row["read"] else "●  ") + KINDS[row["kind"]] + " · " + core.room_name())
            head.setTextFormat(Qt.PlainText)
            head.setStyleSheet("color:" + T.c["muted" if row["read"] else "link"] + "; font-weight:600;")
            col.addWidget(head)
            col.addWidget(card)
            count += 1
        if not count:
            col.addWidget(label("Здесь появятся упоминания, ответы на ваши сообщения и пропущенные звонки.",
                                "hint", wrap=True))
        col.addStretch()
        self.scroll.setWidget(pane)
        QTimer.singleShot(0, self, lambda: self.scroll.verticalScrollBar().setValue(old))

    def visit(self, core, row):
        if core not in rooms(self.win) or row["uid"] in core.s.get("blocked", []):
            return
        if row["ch"] and (not core.channel(row["ch"]) or row["id"] in core.store_for(row["ch"]).deleted):
            self.refresh()
            return
        row["read"] = True
        core.s.save()
        core.inbox_changed.emit()
        self.accept()
        if self.win.book:
            self.win.book.activate(core)
        if row["ch"]:
            self.win.reveal_message(row["ch"], row["id"])
        else:
            self.win.open_dm(row["uid"])
