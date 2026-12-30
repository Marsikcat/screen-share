"""Search through the history (Ctrl+F) and the message cards it shares with the pins popup."""

import html
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from PySide6.QtCore import QObject, QDate, QSize
from PySide6.QtGui import QImageReader, QPixmap, QIcon
from PySide6.QtWidgets import QComboBox, QDateEdit, QGridLayout, QSizePolicy
from .. import finder, video
from .widgets import button, human_size
import re

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit, QScrollArea,
                               QToolButton, QVBoxLayout, QWidget)

from .. import audio
from . import icons
from .message import readable, when
from .theme import T, mix
from .widgets import Avatar, IconButton, label


def _snippet(text, words, width=150):
    """A piece of the text around the first match, the matches marked."""
    text = re.sub(r"\|\|(.+?)\|\|", "▒▒▒", text, flags=re.S)                 # spoilers stay hidden
    plain = " ".join(re.sub(r"```[\w+-]*|[*_~`>|]", " ", text).split())   # code stays searchable
    low = plain.casefold()
    first = min((low.find(w) for w in words if low.find(w) >= 0), default=0)
    start = max(0, first - width // 3)
    piece = plain[start:start + width]
    piece = ("…" if start else "") + piece + ("…" if start + width < len(plain) else "")
    out = html.escape(piece)
    if words:
        mark = f"background-color:{mix(T.c['main'], T.c['yellow'], 0.4)}; color:{T.c['header']}"
        pattern = re.compile("|".join(re.escape(html.escape(w)) for w in words), re.IGNORECASE)
        out = pattern.sub(lambda m: f"<span style='{mark}'>{m.group(0)}</span>", out)
    return out


class MessageCard(QFrame):
    """One message, compact: who, where, when and a piece of the text. Click → go there."""

    clicked = Signal(str, str)          # channel id, message id

    def __init__(self, core, msg, words=(), show_channel=True, action=None, full=False):
        super().__init__()
        self.cid, self.mid = msg["ch"], msg["id"]
        c = T.c
        self.setCursor(Qt.PointingHandCursor)
        self.setObjectName("MessageCard")
        self.setStyleSheet(f"#MessageCard {{ background: {c['main']}; border-radius: 8px; }}"
                           f"#MessageCard:hover {{ background: {c['hover']}; }}")
        v = QVBoxLayout(self)
        v.setContentsMargins(10, 8, 10, 10)
        v.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(6)
        member = core.member(msg["author"])
        top.addWidget(Avatar.of(member, 20))
        where = ""
        if show_channel:
            ch = core.channel(msg["ch"]) or {"name": "", "kind": "text"}
            where = (f" · @{html.escape(ch['name'])}" if ch["kind"] == "dm"
                     else f" · #{html.escape(ch['name'])}")
        head = QLabel(f"<span style='color:{readable(member['color'])}; font-weight:600'>"
                      f"{html.escape(member['name'])}</span>"
                      f"<span style='color:{c['muted']}; font-size:{T.px(8)}pt'>{where} · "
                      f"{when(msg['ts'])}</span>")
        top.addWidget(head, 1)
        if action:
            name, tip, fn = action
            b = IconButton(name, tip, 16, 26)
            b.clicked.connect(fn)
            top.addWidget(b)
        v.addLayout(top)
        store = core.store_for(msg["ch"])
        text = store.text_of(msg)
        if text:
            body = QLabel(_snippet(text, list(words), width=len(text) + 1 if full else 150))
            body.setWordWrap(True)
            body.setTextFormat(Qt.RichText)
            body.setStyleSheet(f"color: {c['text']};")
            v.addWidget(body)
        if any(audio.is_voice(f) for f in msg["files"]):
            v.addWidget(label(audio.files_label(msg["files"]), "hint"))
        else:
            for f in msg["files"][:3]:
                name = label(f"📎 {f['name']}", "hint")
                name.setTextFormat(Qt.PlainText)
                v.addWidget(name)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit(self.cid, self.mid)


_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="history-search")


class _Query(QObject):
    ready = Signal(object)
    thumb = Signal(str, object)
    error = Signal(str)

    def __init__(self):
        super().__init__()
        self.cancel = threading.Event()

    def run(self, channels, options, path_for):
        try:
            rows = finder.find(channels, **options, cancelled=self.cancel.is_set)
            if self.cancel.is_set():
                return
            self.ready.emit(rows)
            seen = set()
            for _, f in rows[:24]:
                if self.cancel.is_set():
                    break
                if not f or f["id"] in seen or finder.attachment_kind(f) not in ("image", "video"):
                    continue
                seen.add(f["id"])
                path = path_for(f["id"])
                if not path:
                    continue
                try:
                    if finder.attachment_kind(f) == "video":
                        image = video.probe(path, (280, 172)).get("thumb")
                    else:
                        reader = QImageReader(str(path))
                        reader.setAutoTransform(True)
                        if not reader.size().isValid():
                            continue
                        reader.setScaledSize(reader.size().scaled(280, 172, Qt.KeepAspectRatio))
                        image = reader.read()
                    if image is not None and not image.isNull():
                        self.thumb.emit(f["id"], image)
                except Exception:
                    continue  # a damaged or incomplete file keeps its generic icon
        except Exception as exc:
            self.error.emit(str(exc))


class SearchPanel(QWidget):
    """The right column while searching: a query, where to look, the results."""

    open_message = Signal(str, str)
    closed = Signal()

    def __init__(self, core):
        super().__init__()
        self.core = core
        self.cid = None                  # the channel you are in: for «В этом канале»
        self.setObjectName("Members")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedWidth(T.px(360))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 8, 0)
        lay.setSpacing(8)
        top = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText("Поиск по сообщениям")
        self.input.addAction(icons.icon("search", T.c["muted"], 18), QLineEdit.LeadingPosition)
        self.input.setClearButtonEnabled(True)
        close = IconButton("x", "Закрыть поиск (Esc)", 18, 30)
        close.clicked.connect(self.closed.emit)
        top.addWidget(self.input, 1)
        top.addWidget(close)
        lay.addLayout(top)

        scope = QHBoxLayout()
        scope.setSpacing(4)
        self.group = QButtonGroup(self)
        for i, text in enumerate(("Везде", "В этом канале")):
            b = QToolButton()
            b.setText(text)
            b.setCheckable(True)
            b.setChecked(i == 0)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet(f"QToolButton {{ border: none; padding: 4px 7px; border-radius: 4px;"
                            f"color: {T.c['muted']}; font-weight: 600; }}"
                            f"QToolButton:checked {{ background: {T.c['active']}; color: {T.c['header']}; }}"
                            f"QToolButton:hover {{ color: {T.c['header']}; }}")
            self.group.addButton(b, i)
            scope.addWidget(b)
        scope.addStretch(1)
        self.count = label("", "hint")
        scope.addWidget(self.count)
        lay.addLayout(scope)

        self.gallery = QToolButton()
        self.gallery.setText("Галерея")
        self.gallery.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.gallery.setCheckable(True)
        self.gallery.setIcon(icons.icon("folder", T.c["icon"], 17))
        self.gallery.setStyleSheet(b.styleSheet())
        scope.insertWidget(2, self.gallery)
        self.author = QComboBox()
        self.author.setAccessibleName("Автор")
        self.author.addItem("Все авторы", None)
        self.period = QComboBox()
        self.period.addItems(["За всё время", "Сегодня", "За 7 дней", "За 30 дней", "Выбрать дату"])
        self.day = QDateEdit(QDate.currentDate())
        self.day.setCalendarPopup(True)
        self.day.setDisplayFormat("dd.MM.yyyy")
        self.day.hide()
        self.kind = QComboBox()
        for name, value in (("Любой тип", ""), ("С вложениями", "any"), ("Изображения", "image"),
                            ("Видео", "video"), ("Аудио", "audio"), ("Другие файлы", "file")):
            self.kind.addItem(name, value)
        filters = QGridLayout()
        filters.setSpacing(6)
        for i, widget in enumerate((self.author, self.period, self.kind, self.day)):
            widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            filters.addWidget(widget, i // 2, i % 2)
        lay.addLayout(filters)
        self.offset = 0
        self.job = None
        self.thumbs = {}
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lay.addWidget(self.scroll, 1)
        self._timer = QTimer(self, singleShot=True, interval=250, timeout=self.run)
        self.input.textChanged.connect(self._edited)
        for combo in (self.author, self.kind, self.period):
            combo.currentIndexChanged.connect(self.run)
        self.day.dateChanged.connect(self.run)
        self.gallery.toggled.connect(self.run)
        self.core.message_removed.connect(self._refresh)
        self.core.message_changed.connect(self._refresh)
        self.core.channels_changed.connect(self._refresh)

        self.input.returnPressed.connect(self.run)
        self.group.idClicked.connect(lambda _: self.run())
        self.run()

    def _refresh(self, *_):
        if self.isVisible():
            self._edited()

    def _edited(self, *_):
        self._cancel()
        self._timer.start()

    def _cancel(self):
        if self.job:
            self.job.cancel.set()
            self.job = None

    def hideEvent(self, e):
        self._timer.stop()
        self._cancel()
        super().hideEvent(e)

    def showEvent(self, e):
        super().showEvent(e)
        chosen = self.author.currentData()
        self.author.blockSignals(True)
        self.author.clear()
        self.author.addItem("Все авторы", None)
        authors = {uid for st in [self.core.store, *self.core.private.values(), *self.core.dms.values()]
                   for uid in st.seqs}
        for uid in sorted(authors, key=self.core.name_of):
            self.author.addItem(self.core.name_of(uid), uid)
        self.author.setCurrentIndex(max(0, self.author.findData(chosen)))
        self.author.blockSignals(False)
        self.run()

    def set_context(self, cid):
        self.cid = cid
        if self.group.checkedId() == 1 and self.isVisible():
            self.run()

    def focus(self):
        self.input.setFocus()
        self.input.selectAll()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.closed.emit()
        else:
            super().keyPressEvent(e)

    def run(self, *_):
        self.offset = 0
        self._query()

    def _query(self):
        self._timer.stop()
        self._cancel()
        self.thumbs = {}
        self.day.setVisible(self.period.currentIndex() == 4)
        self.words = self.input.text().casefold().split()
        self.count.setText("")
        pane = QWidget()
        self.col = QVBoxLayout(pane)
        self.col.setContentsMargins(0, 0, 6, 12)
        self.col.setSpacing(6)
        self.scroll.setWidget(pane)
        author, period, kind = self.author.currentData(), self.period.currentIndex(), self.kind.currentData()
        if not (self.words or author or period or kind or self.gallery.isChecked()):
            self.col.addWidget(label("Введите текст, выберите фильтр или откройте галерею вложений.", "hint", wrap=True))
            self.col.addStretch()
            return
        since = until = 0
        if period:
            day = self.day.date().toPython() if period == 4 else date.today() - timedelta(days=(0, 0, 6, 29)[period])
            since = int(datetime.combine(day, datetime.min.time()).timestamp()*1000)
            if period == 4:
                until = int(datetime.combine(day + timedelta(days=1), datetime.min.time()).timestamp()*1000)
        here = self.group.checkedId() == 1
        channels = finder.snapshot(self.core, self.cid if here else None)
        opts = dict(query=self.input.text(), author=author, since=since, until=until, kind=kind,
                    gallery=self.gallery.isChecked(), limit=25, offset=self.offset)
        self.job = _Query()
        self.job.ready.connect(self._display)
        self.job.thumb.connect(self._thumbnail)
        self.job.error.connect(self._error)
        self.count.setText("…")
        _pool.submit(self.job.run, channels, opts, self.core.file_path)

    def _error(self, reason):
        if self.job and self.sender() is self.job:
            self.count.setText("")
            self.col.addWidget(label("Не удалось прочитать историю. " + reason, "hint", wrap=True))
            self.col.addStretch()

    def _display(self, rows):
        if not self.job or self.sender() is not self.job:
            return
        self.count.setText(str(self.offset+min(len(rows), 24)) + ("+" if len(rows) > 24 else ""))
        if not rows:
            self.col.addWidget(label("Ничего не найдено. Измените запрос или фильтры.", "hint", wrap=True))
        if self.gallery.isChecked():
            grid = QGridLayout()
            grid.setSpacing(7)
            self.col.addLayout(grid)
        for i, (msg, meta) in enumerate(rows[:24]):
            if not self.core.channel(msg["ch"]):
                continue
            if meta:
                grid.addWidget(self._file(msg, meta), i//2, i%2)
            else:
                card = MessageCard(self.core, msg, self.words, show_channel=self.group.checkedId() != 1)
                card.clicked.connect(self.open_message.emit)
                self.col.addWidget(card)
        nav = QHBoxLayout()
        if self.offset:
            nav.addWidget(button("Назад", "secondary", lambda: self._page(-24)))
        if len(rows) > 24:
            nav.addWidget(button("Далее", "secondary", lambda: self._page(24)))
        self.col.addLayout(nav)
        self.col.addStretch()
        self.col.parentWidget().adjustSize()

    def _page(self, delta):
        self.offset = max(0, self.offset + delta)
        self._query()

    def _file(self, msg, meta):
        frame = QWidget()
        col = QVBoxLayout(frame)
        col.setSpacing(3)
        col.setContentsMargins(0, 0, 0, 5)
        b = QToolButton()
        b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        b.setFixedHeight(T.px(90))
        b.setCursor(Qt.PointingHandCursor)
        b.setStyleSheet(f"QToolButton {{background:{T.c['main']};border-radius:8px;}}"
                        f"QToolButton:hover {{border:2px solid {T.c['accent']};}}")
        b.setToolTip(meta["name"] + " · " + human_size(meta["size"]) + " · " + when(msg["ts"]))
        b.setAccessibleName(meta["name"])
        kind = finder.attachment_kind(meta)
        b.setIcon(icons.icon({"video":"play", "audio":"music"}.get(kind, "folder"), T.c["icon"], 32))
        b.setIconSize(QSize(32,32))
        b.clicked.connect(lambda: self._open_file(msg, meta))
        col.addWidget(b)
        self.thumbs.setdefault(meta["id"], []).append(b)
        link = button("", "link", lambda: self.open_message.emit(msg["ch"], msg["id"]))
        link.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        link.setText(link.fontMetrics().elidedText(meta["name"], Qt.ElideMiddle, T.px(116)))
        link.setToolTip("К сообщению · " + self.core.name_of(msg["author"]))
        col.addWidget(link)
        return frame

    def _thumbnail(self, fid, image):
        if self.job and self.sender() is self.job:
            for b in self.thumbs.get(fid, []):
                b.setIconSize(QSize(T.px(135), T.px(84)))
                b.setIcon(QIcon(QPixmap.fromImage(image)))

    def _open_file(self, msg, meta):
        from . import media
        from .message import open_file
        if not self.core.channel(msg["ch"]) or msg["id"] in self.core.store_for(msg["ch"]).deleted:
            return
        if media.is_media(meta):
            media.open_viewer(self.window(), self.core, msg, meta)
        elif self.core.file_path(meta["id"]):
            open_file(self.core, meta, save=True)
        else:
            self.open_message.emit(msg["ch"], msg["id"])
