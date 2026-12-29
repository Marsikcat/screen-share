"""Replies are ordinary signed messages, so older clients can read the entire discussion."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QPlainTextEdit, QScrollArea, QVBoxLayout, QWidget

from .dialogs import Dialog
from .search import MessageCard
from .widgets import button, label


def create_poll(win, core, cid):
    d = Dialog(win, "Новый опрос", "Участники смогут выбрать один вариант и изменить свой голос.")
    title = QLineEdit()
    title.setMaxLength(200)
    title.setPlaceholderText("Ваш вопрос")
    options = QPlainTextEdit()
    options.setPlaceholderText("От 2 до 10 вариантов, по одному на строку")
    d.v.addWidget(title)
    d.v.addWidget(options)
    error = label("", "hint", wrap=True)
    d.v.addWidget(error)
    publish = d.buttons("Опубликовать")
    publish.clicked.disconnect()

    def send():
        values = [s.strip() for s in options.toPlainText().splitlines() if s.strip()]
        if core.create_poll(cid, title.text(), values):
            d.accept()
        else:
            error.setText("Укажите вопрос и 2–10 разных вариантов до 80 символов каждый.")
    publish.clicked.connect(send)
    d.exec()


def add_results(widget, result):
    options, counts, mine = result
    mid = widget.msg["id"]
    total = sum(counts)
    for i, (text, n) in enumerate(zip(options, counts)):
        mark = "● " if i == mine else ""
        row = button(f"{mark}{text.replace('&', '&&')} · {n} ({round(100*n/max(1,total))}%)",
                     None if i == mine else "secondary",
                     lambda checked=False, idx=i: widget.core.vote(mid, idx))
        row.setMinimumWidth(0)
        row.setToolTip(text)
        widget.col.addWidget(row, 0, Qt.AlignLeft)
    widget.col.addWidget(label(f"Голосов: {total} · повторное нажатие снимет голос", "hint"))


class Thread(Dialog):
    def __init__(self, win, core, msg):
        super().__init__(win, "Ветка обсуждения", width=min(win.width() - 24, 570))
        self.win, self.core, self.mid, self.cid = win, core, msg["id"], msg["ch"]
        self.resize(self.width(), min(win.height() - 40, 660))
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.v.addWidget(self.scroll, 1)
        send = QHBoxLayout()
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("Ответить в ветке")
        self.edit.returnPressed.connect(self.post)
        send.addWidget(self.edit, 1)
        send.addWidget(button("Ответить", None, self.post))
        self.v.addLayout(send)
        self.refresh(self.cid)
        for signal in (core.message_added, core.message_removed, core.message_changed):
            signal.connect(self.refresh)
        self.edit.setFocus()

    def refresh(self, cid, *args):
        if cid != self.cid:
            return
        box = QWidget()
        col = QVBoxLayout(box)
        st = self.core.store_for(cid)
        for msg in st.thread(self.mid):
            card = MessageCard(self.core, msg, show_channel=False, full=True)
            card.clicked.connect(self.jump)
            col.addWidget(card)
        col.addStretch(1)
        self.edit.setEnabled(self.mid not in st.deleted)
        self.scroll.setWidget(box)
        sb = self.scroll.verticalScrollBar()
        QTimer.singleShot(0, self, lambda: sb.setValue(sb.maximum()))

    def jump(self, cid, mid):
        self.accept()
        self.win.reveal_message(cid, mid)

    def post(self):
        text = self.edit.text().strip()
        if text and self.edit.isEnabled():
            self.core.send_message(self.cid, text, reply=self.mid)
            self.edit.clear()


def open_thread(win, core, msg):
    dialog = Thread(win, core, msg)
    dialog.exec()
    dialog.deleteLater()
