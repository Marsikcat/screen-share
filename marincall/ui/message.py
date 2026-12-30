"""One chat message row (Discord layout: avatar + name on the first message of a group)."""

import datetime as dt
import re
import shutil
import tempfile
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (QFileDialog, QFrame, QHBoxLayout, QLabel, QPlainTextEdit,
                               QToolButton, QVBoxLayout, QWidget)

from .. import video
from ..resources import thumbnails as _thumbs
from ..config import AUTO_FILE, MAX_FILE
from ..audio import files_label
from . import icons, richtext
from .theme import T, mix
from .widgets import Avatar, FlowLayout, IconButton, human_size

MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]


def when(ts, full=True):
    d = dt.datetime.fromtimestamp(ts / 1000)
    today = dt.date.today()
    hm = d.strftime("%H:%M")
    if not full:
        return hm
    if d.date() == today:
        return f"Сегодня в {hm}"
    if d.date() == today - dt.timedelta(days=1):
        return f"Вчера в {hm}"
    return d.strftime("%d.%m.%Y ") + hm


def day_title(ts):
    d = dt.datetime.fromtimestamp(ts / 1000)
    return f"{d.day} {MONTHS[d.month - 1]} {d.year} г."


def readable(color):
    """Name colours must stay readable on the light theme too."""
    return mix(color, "#000000", 0.25) if T.light else mix(color, "#ffffff", 0.25)


def rounded(pm, radius):
    """Picture with rounded corners, like Discord's attachments."""
    out = QPixmap(pm.size())
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QBrush(pm))
    p.drawRoundedRect(QRectF(0, 0, pm.width(), pm.height()), radius, radius)
    p.end()
    return out


def media_is_animated(fid, path):
    from .media import is_animated
    return is_animated(fid, path)


RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
# opening these runs them: ask first, as Discord does
RISKY = {".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh",
         ".msi", ".msp", ".scr", ".pif", ".lnk", ".url", ".hta", ".cpl", ".reg", ".jar", ".appx",
         ".msix", ".application", ".gadget", ".inf", ".scf", ".dll", ".sys", ".chm", ".iso", ".img", ".vhd"}


def safe_name(name):
    """The sender chooses the name: keep only a plain file name (no folders, no «..», no device
    names), so opening or saving it can never write anywhere but where we put it."""
    name = re.split(r"[\\/]", str(name))[-1]
    name = re.sub(r'[\x00-\x1f<>:"|?*]', "_", name).strip().strip(".").strip()
    stem = name.split(".", 1)[0].upper()
    if not name or stem in RESERVED:
        name = "file_" + name
    return name[:120]


def open_file(core, meta, save=False):
    src = core.file_path(meta["id"])
    if not src:
        return
    name = safe_name(meta["name"])
    if save:
        dest, _ = QFileDialog.getSaveFileName(None, "Сохранить файл", str(Path.home() / "Downloads" / name))
        if dest:
            shutil.copyfile(src, dest)
        return
    if Path(name).suffix.lower() in RISKY:
        from PySide6.QtWidgets import QApplication
        from .dialogs import confirm
        if not confirm(QApplication.activeWindow(), "Запустить программу?",
                       f"«{name}» – это программа или ярлык: открыв его, вы запустите его на своём "
                       f"компьютере. Делайте это, только если доверяете отправителю и ждали этот файл.",
                       ok="Запустить"):
            return
    # stored under its hash; give the OS a copy with the real name so it picks the right app
    tmp = Path(tempfile.gettempdir()) / "MarinCall" / meta["id"]
    tmp.mkdir(parents=True, exist_ok=True)
    target = tmp / name
    if target.resolve().parent != tmp.resolve():
        return
    if not target.exists():
        shutil.copyfile(src, target)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


class DateDivider(QWidget):
    def __init__(self, ts):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 6)
        for side in (0, 1):
            line = QFrame()
            line.setFixedHeight(1)
            line.setStyleSheet(f"background: {T.c['divider']};")
            lay.addWidget(line, 1)
            if side == 0:
                lb = QLabel(day_title(ts))
                lb.setStyleSheet(f"color: {T.c['muted']}; font-size: {T.px(8)}pt; font-weight: 600;")
                lay.addWidget(lb)


class EditBox(QPlainTextEdit):
    save = Signal(str)
    cancel = Signal()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and not e.modifiers() & Qt.ShiftModifier:
            self.save.emit(self.toPlainText())
        elif e.key() == Qt.Key_Escape:
            self.cancel.emit()
        else:
            super().keyPressEvent(e)


class MessageWidget(QFrame):
    hovered = Signal(object)
    reply_clicked = Signal(str)      # jump to the replied message

    def __init__(self, core, msg, first):
        super().__init__()
        self.core, self.msg, self.first = core, msg, first
        self.store = core.store_for(msg["ch"])       # the room's log or a conversation's
        self.revealed = set()                       # ||spoilers|| clicked open
        self.editing = False
        self.time_lb = None
        self.head = None
        self._author = None                         # (name, colour, picture) the header shows
        self.setAutoFillBackground(True)
        self._set_bg(False)
        self.lay = QHBoxLayout(self)
        self.lay.setContentsMargins(18, 18 if first else 2, 40, 2)
        self.lay.setSpacing(0)
        self.gutter = QWidget()
        self.gutter.setFixedWidth(56)
        g = QVBoxLayout(self.gutter)
        g.setContentsMargins(0, 0, 0, 0)
        if first:
            member = core.member(msg["author"])
            self.avatar = Avatar.of(member, 40)
            g.addWidget(self.avatar, 0, Qt.AlignTop | Qt.AlignLeft)
        else:
            self.time_lb = QLabel(when(msg["ts"], full=False))
            self.time_lb.setStyleSheet(f"color: transparent; font-size: {T.px(7)}pt;")
            g.addWidget(self.time_lb, 0, Qt.AlignTop | Qt.AlignLeft)
            g.setContentsMargins(2, 4, 0, 0)
        g.addStretch(1)
        self.lay.addWidget(self.gutter)
        self.body = QWidget()
        self.col = QVBoxLayout(self.body)
        self.col.setContentsMargins(0, 0, 0, 0)
        self.col.setSpacing(4)
        self.lay.addWidget(self.body, 1)
        self.refresh()

    # ── building ────────────────────────────────────────────────────
    def refresh(self):
        while self.col.count():
            item = self.col.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        store, msg, c = self.store, self.msg, T.c
        if store.is_pinned(msg["id"]):
            pin = QWidget()
            ph = QHBoxLayout(pin)
            ph.setContentsMargins(0, 0, 0, 0)
            ph.setSpacing(4)
            ic = QLabel()
            ic.setPixmap(icons.pixmap("pin", c["muted"], 13))
            ph.addWidget(ic)
            ph.addWidget(QLabel(f"<span style='color:{c['muted']}; font-size:{T.px(8)}pt'>Закреплено</span>"))
            ph.addStretch(1)
            self.col.addWidget(pin)
        if msg.get("reply"):
            ref = store.msg_by_id.get(msg["reply"])
            text = (f"<b style='color:{readable(self.core.member(ref['author'])['color'])}'>"
                    f"@{self.core.name_of(ref['author'])}</b>&nbsp; "
                    f"{richtext.html.escape(richtext.plain_preview(store.text_of(ref)) or files_label(ref['files']))}"
                    if ref and ref["id"] not in store.deleted else "<i>Исходное сообщение удалено</i>")
            rb = QLabel(f"<span style='color:{c['muted']}'>↱&nbsp;</span>{text}")
            rb.setStyleSheet(f"color: {c['muted']}; font-size: {T.px(9)}pt;")
            rb.setCursor(Qt.PointingHandCursor)
            rb.mousePressEvent = lambda e: self.reply_clicked.emit(msg["reply"])
            self.col.addWidget(rb)
        if self.first:
            self.head = QLabel()
            self._author = None
            self.refresh_author()
            self.col.addWidget(self.head)
        if self.editing:
            self._build_editor()
        else:
            text = store.text_of(msg)
            if text:
                jumbo = richtext.is_jumbo(text)
                html = richtext.render(text, self.core.s["name"], self.revealed)
                if store.is_edited(msg):
                    html += (f"<span style='color:{c['muted']}; font-size:{T.px(7)}pt'>"
                             f"&nbsp;(изменено)</span>")
                lb = QLabel(html)
                lb.setWordWrap(True)
                lb.setTextFormat(Qt.RichText)
                lb.setOpenExternalLinks(False)
                lb.linkActivated.connect(self._link)
                lb.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
                lb.setStyleSheet(f"color: {c['text']};" + (f"font-size: {T.px(28)}pt;" if jumbo else ""))
                if self.core.mentions_me(text) and msg["author"] != self.core.me:
                    self._mention = True
                    self._set_bg(False)
                self.col.addWidget(lb)
        for meta in msg["files"]:
            self.col.addWidget(self._attachment(meta))
        if not self.editing:
            text = store.text_of(msg)
            for card in store.embeds_of(msg["id"]):
                if card["url"] in text:                  # an edit may have removed the link
                    self.col.addWidget(self._embed(card))
        from .discussion import add_results, open_thread
        from .widgets import button
        result = store.poll_result(msg["id"])
        if result:
            add_results(self, result)
        children = store.replies.get(msg["id"])
        if children:
            count = sum(mid not in store.deleted and store.msg_by_id[mid]["ch"] == msg["ch"] for mid in children)
            if count:
                thread = button(f"Обсуждение · {count} ↗", "link", lambda: open_thread(self.window(), self.core, msg))
                self.col.addWidget(thread, 0, Qt.AlignLeft)
        reactions = store.reactions_of(msg["id"])
        if reactions:
            box = QWidget()
            flow = FlowLayout(box, spacing=4)
            for emoji, users in reactions.items():
                flow.addWidget(self._reaction_chip(emoji, users))
            self.col.addWidget(box)

    def refresh_author(self):
        """Someone changed their name, colour or picture: only the header changes."""
        if not self.first or self.head is None:
            return
        member = self.core.member(self.msg["author"])
        key = (member["name"], member["color"], member["avatar"], member.get("decoration"))
        if key == self._author:
            return
        self._author = key
        c = T.c
        self.head.setText(f"<span style='color:{readable(member['color'])}; font-weight:600'>"
                          f"{richtext.html.escape(member['name'])}</span>&nbsp;&nbsp;"
                          f"<span style='color:{c['muted']}; font-size:{T.px(8)}pt'>"
                          f"{when(self.msg['ts'])}</span>")
        self.avatar.decoration = member.get("decoration")
        self.avatar.set(member["name"], member["color"], member.get("avatar"))

    def _link(self, url):
        if url.startswith("spoiler:"):
            self.revealed.add(int(url.split(":", 1)[1]))
            self.refresh()
        else:
            QDesktopServices.openUrl(QUrl(url))

    def _view(self, meta):
        from .media import open_viewer
        open_viewer(self.window(), self.core, self.msg, meta)

    def _embed_picture(self, card, box):
        fid = card["image"]
        if not fid:
            return None
        path = self.core.file_path(fid)
        if not path:
            self.core.request_file(fid, prefer=self.msg["author"], only=self.core.dm_peer.get(self.msg["ch"]))
            return None
        key = ("embed", fid, box)
        pm = _thumbs.get(key)
        if pm is None:
            src = QPixmap(str(path))
            if src.isNull():
                return None
            if src.width() > box[0] or src.height() > box[1]:
                src = src.scaled(QSize(*box), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pm = _thumbs[key] = rounded(src, 6)
        lb = QLabel()
        lb.setPixmap(pm)
        lb.setCursor(Qt.PointingHandCursor)
        lb.setToolTip(card["url"])
        lb.mousePressEvent = lambda e: QDesktopServices.openUrl(QUrl(card["url"]))
        return lb

    def _embed(self, card):
        """A link card: site, title (a link), description, the page's picture."""
        c = T.c
        if not card["title"]:                       # a direct link to a picture: just the picture
            pic = self._embed_picture(card, (420, 320))
            wrap = QWidget()
            h = QHBoxLayout(wrap)
            h.setContentsMargins(0, 4, 0, 4)
            if pic:
                h.addWidget(pic)
            h.addStretch(1)
            return wrap
        f = QFrame()
        f.setObjectName("Embed")
        f.setStyleSheet(f"QFrame#Embed {{ background: {c['side']}; border-left: 4px solid {c['accent']};"
                        f"border-radius: 4px; }} QLabel {{ background: transparent; border: none; }}")
        f.setMaximumWidth(T.px(440))
        v = QVBoxLayout(f)
        v.setContentsMargins(12, 8, 14, 12)
        v.setSpacing(4)
        esc = richtext.html.escape
        if card["site"]:
            site = QLabel(esc(card["site"]))
            site.setStyleSheet(f"color: {c['muted']}; font-size: {T.px(8)}pt;")
            v.addWidget(site)
        title = QLabel(f"<a href='{esc(card['url'], quote=True)}' style='color:{c['link']};"
                       f"text-decoration:none; font-weight:600'>{esc(card['title'])}</a>")
        title.setWordWrap(True)
        title.setTextFormat(Qt.RichText)
        title.linkActivated.connect(lambda url: QDesktopServices.openUrl(QUrl(url)))
        v.addWidget(title)
        if card["desc"]:
            desc = QLabel(esc(card["desc"]))
            desc.setWordWrap(True)
            desc.setStyleSheet(f"color: {c['text']}; font-size: {T.px(9)}pt;")
            v.addWidget(desc)
        pic = self._embed_picture(card, (400, 225))
        if pic:
            v.addSpacing(4)
            v.addWidget(pic)
        wrap = QWidget()
        h = QHBoxLayout(wrap)
        h.setContentsMargins(0, 4, 0, 4)
        h.addWidget(f)
        h.addStretch(1)
        return wrap

    def _reaction_chip(self, emoji, users):
        c = T.c
        mine = self.core.me in users
        b = QToolButton()
        b.setText(f"{emoji}  {len(users)}")
        b.setCursor(Qt.PointingHandCursor)
        b.setToolTip(", ".join(self.core.name_of(u) for u in users))
        border = c["accent"] if mine else "transparent"
        bg = c["accent_soft"] if mine else c["side"]
        b.setStyleSheet(f"QToolButton {{ background: {bg}; border: 1px solid {border}; border-radius: 8px;"
                        f"padding: 2px 8px; color: {c['header'] if mine else c['text']}; font-weight: 600; }}"
                        f"QToolButton:hover {{ border: 1px solid {c['muted']}; }}")
        b.clicked.connect(lambda: self.core.toggle_reaction(self.msg["id"], emoji))
        return b

    def _attachment(self, meta):
        c = T.c
        path = self.core.file_path(meta["id"])
        if not path and 0 <= meta["size"] <= AUTO_FILE:
            self.core.request_file(meta["id"], prefer=self.msg["author"],
                                   only=self.core.dm_peer.get(self.msg["ch"]))
        if meta["type"].startswith("audio/") and path:
            from .player import AudioCard
            wrap = QWidget()
            h = QHBoxLayout(wrap)
            h.setContentsMargins(0, 4, 0, 4)
            h.addWidget(AudioCard(self.core, meta, path, open_file))
            h.addStretch(1)
            return wrap
        if path and video.is_video(meta):
            from .media import VideoCard
            return VideoCard(self.core, self.msg, meta, path)
        if meta["type"].startswith("image/") and path and media_is_animated(meta["id"], path):
            from .media import AnimatedImage
            gif = AnimatedImage(self.core, path)
            gif.setToolTip(f"{meta['name']} · {human_size(meta['size'])}")
            gif.clicked.connect(lambda: self._view(meta))
            wrap = QWidget()
            h = QHBoxLayout(wrap)
            h.setContentsMargins(0, 4, 0, 4)
            h.addWidget(gif)
            h.addStretch(1)
            return wrap
        if meta["type"].startswith("image/") and path:
            pm = _thumbs.get(meta["id"])
            if pm is None:
                src = QPixmap(str(path))
                if not src.isNull():
                    pm = src.scaled(QSize(420, 320), Qt.KeepAspectRatio, Qt.SmoothTransformation) \
                        if src.width() > 420 or src.height() > 320 else src
                    pm = rounded(pm, 8)
                    _thumbs[meta["id"]] = pm
            if pm is not None:
                lb = QLabel()
                lb.setPixmap(pm)
                lb.setCursor(Qt.PointingHandCursor)
                lb.setToolTip(f"{meta['name']} · {human_size(meta['size'])}")
                lb.mousePressEvent = lambda e: self._view(meta) if e.button() == Qt.LeftButton else None
                wrap = QWidget()
                h = QHBoxLayout(wrap)
                h.setContentsMargins(0, 4, 0, 4)
                h.addWidget(lb)
                h.addStretch(1)
                return wrap
        card = QFrame()
        card.setStyleSheet(f"QFrame {{ background: {c['side']}; border: 1px solid {c['border']};"
                           f"border-radius: 8px; }} QLabel {{ border: none; background: transparent; }}")
        card.setMaximumWidth(420)
        h = QHBoxLayout(card)
        h.setContentsMargins(12, 10, 10, 10)
        ic = QLabel()
        ic.setPixmap(icons.pixmap("file", c["accent"], 30, 1.6))
        h.addWidget(ic)
        info = QVBoxLayout()
        info.setSpacing(0)
        name = QLabel(f"<span style='color:{c['link']}'>{richtext.html.escape(meta['name'])}</span>")
        size = QLabel(human_size(meta["size"]) if path else "Загрузка у участников…")
        size.setProperty("role", "hint")
        info.addWidget(name)
        info.addWidget(size)
        h.addLayout(info, 1)
        if path:
            for icon_name, tip, save in (("eye", "Открыть", False), ("download", "Сохранить как…", True)):
                b = IconButton(icon_name, tip, 18, 30)
                b.clicked.connect(lambda _=False, s=save: open_file(self.core, meta, s))
                h.addWidget(b)
        elif 0 <= meta["size"] <= MAX_FILE:
            fid, total = meta["id"], meta["size"]
            start = IconButton("download", "Скачать или продолжить загрузку", 18, 30)
            h.addWidget(start)

            def request():
                self.core.wanted.pop(fid, None)
                self.core.request_file(fid, prefer=self.msg["author"], only=self.core.dm_peer.get(self.msg["ch"]),
                                       limit=total)
                update()

            def update():
                dl = self.core.downloads.get(fid)
                start.setVisible(not dl)
                if dl and dl.get("verifying"):
                    size.setText("Проверяем файл…")
                elif dl and dl.get("speed"):
                    rate = dl["speed"]
                    size.setText(f"{100 * dl['got'] / max(1, total):.0f}% · {human_size(rate)}/с · "
                                 f"ещё {max(1, int((total - dl['got']) / rate))} с")
                elif dl or fid in self.core.wanted:
                    size.setText(f"{human_size(total)} · ждём участника")
                else:
                    part = self.core.partial(fid)
                    size.setText(human_size(total) + (" · продолжить" if part.exists() else " · скачать"))
            start.clicked.connect(request)
            tick = QTimer(card, interval=500, timeout=update)
            tick.start()
            update()
        else:
            size.setText("Превышен лимит 512 МБ")
        return card

    # ── editing ─────────────────────────────────────────────────────
    def start_edit(self):
        self.editing = True
        self.refresh()

    def _build_editor(self):
        box = EditBox()
        box.setPlainText(self.store.text_of(self.msg))
        box.setFixedHeight(max(44, min(200, int(box.document().size().height() * 20) + 24)))
        box.save.connect(self._save_edit)
        box.cancel.connect(self._cancel_edit)
        link = T.c["link"]
        hint = QLabel(f"Esc – <span style='color:{link}'>отмена</span> • Enter – "
                      f"<span style='color:{link}'>сохранить</span>")
        hint.setProperty("role", "hint")
        self.col.addWidget(box)
        self.col.addWidget(hint)
        box.setFocus()
        cur = box.textCursor()
        cur.movePosition(cur.MoveOperation.End)
        box.setTextCursor(cur)

    def _save_edit(self, text):
        self.editing = False
        if text.strip() and text.strip() != self.store.text_of(self.msg):
            self.core.edit_message(self.msg["id"], text)
        self.refresh()

    def _cancel_edit(self):
        self.editing = False
        self.refresh()

    # ── hover ───────────────────────────────────────────────────────
    _mention = False
    _flash = False

    def flash(self):
        """Light up for a moment: this is the message you jumped to."""
        self._flash = True
        self._set_bg(False)
        QTimer.singleShot(1600, self._unflash)

    def _unflash(self):
        self._flash = False
        self._set_bg(False)

    def _set_bg(self, hover):
        pal = self.palette()
        if self._flash:
            color = T.c["accent_soft"]
        elif self._mention:
            color = mix(T.c["main"], T.c["yellow"], 0.16 if hover else 0.12)
        else:
            color = T.c["msg_hover"] if hover else ("transparent" if self.core.s.get("chat_background") else T.c["main"])
        pal.setColor(QPalette.Window, QColor(color))
        self.setPalette(pal)
        if self.time_lb:
            self.time_lb.setStyleSheet(
                f"color: {T.c['muted'] if hover else 'transparent'}; font-size: {T.px(7)}pt;")

    def paintEvent(self, e):
        super().paintEvent(e)
        if self._mention:                   # Discord's yellow bar on messages that mention you
            p = QPainter(self)
            p.fillRect(0, 0, 2, self.height(), QColor(T.c["yellow"]))

    def enterEvent(self, e):
        self._set_bg(True)
        self.hovered.emit(self)
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._set_bg(False)
        super().leaveEvent(e)
