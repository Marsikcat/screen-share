"""Right column: who is in the room, online first."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from .message import readable
from .sidebar import elide
from .theme import T
from .widgets import Avatar


class MemberRow(QFrame):
    def __init__(self, core, m, on_dm):
        super().__init__()
        self.core, self.uid, self.on_dm = core, m["uid"], on_dm
        if self.uid != core.me:
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip("Двойной щелчок – написать лично. Профиль в меню правой кнопки.")
        self.setStyleSheet(f"MemberRow {{ border-radius: 4px; }}"
                           f"MemberRow:hover {{ background: {T.c['hover']}; }}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 4, 8, 4)
        lay.setSpacing(10)
        av = Avatar.of(m, 32)
        av.status = m["status"]
        self.av = av
        av.set_speaking(core.is_speaking(self.uid))
        core.speaking_changed.connect(self._speaking)
        lay.addWidget(av)
        col = QVBoxLayout()
        col.setSpacing(0)
        name = QLabel(("★ " if m.get("friend") else "") + elide(m["name"], 20)
                      + (" (вы)" if m["uid"] == core.me else ""))
        name.setStyleSheet(f"color: {readable(m['color']) if m['online'] else T.c['muted']};"
                           f"font-weight: 600;")
        col.addWidget(name)
        if core.access.managed and core.access.role(self.uid) != "member":
            from ..permissions import ROLES
            role = QLabel(ROLES[core.access.role(self.uid)])
            role.setProperty("role", "hint")
            col.addWidget(role)
        st = m["state"]
        sub = ""
        if st.get("streaming"):
            sub = "Показ на паузе" if st.get("share_paused") else "В эфире"
        elif st.get("voice"):
            ch = core.store.channel(st["voice"])
            sub = f"Голос · {ch['name']}" if ch else ""
        if m.get("found"):
            sub = "Firebase · соединяемся…"
        if sub and (m["online"] or m.get("found")):
            s = QLabel(sub)
            s.setProperty("role", "hint")
            col.addWidget(s)
        for text in core.status_lines(self.uid):
            line = QLabel(elide(text, 23))
            line.setProperty("role", "hint")
            line.setToolTip(text)
            col.addWidget(line)
        lay.addLayout(col, 1)
        if not m["online"]:
            name.setStyleSheet(f"color: {T.c['muted']}; font-weight: 500;")

    def mouseDoubleClickEvent(self, e):
        if self.uid != self.core.me:
            self.on_dm(self.uid)

    def _speaking(self, uid, on):
        if uid == self.uid:
            self.av.set_speaking(on)

    def contextMenuEvent(self, e):
        self.window().sidebar.member_menu(self.uid, e.globalPos())


class MemberList(QWidget):
    dm_requested = Signal(str)

    def __init__(self, core):
        super().__init__()
        self.core = core
        self.setObjectName("Members")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedWidth(T.px(240))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.body = QWidget()
        self.col = QVBoxLayout(self.body)
        self.col.setContentsMargins(8, 12, 8, 12)
        self.col.setSpacing(1)
        scroll.setWidget(self.body)
        lay.addWidget(scroll)
        core.members_changed.connect(self.rebuild)
        core.voice_changed.connect(self.rebuild)
        self.rebuild()

    def rebuild(self):
        while self.col.count():
            it = self.col.takeAt(0)
            if it.widget():
                it.widget().hide()
                it.widget().deleteLater()
        members = self.core.members()
        online = [m for m in members if m["online"]]
        found = [m for m in members if m.get("found")]
        offline = [m for m in members if not m["online"] and not m.get("found")]
        for title, group in ((f"В СЕТИ – {len(online)}", online), (f"НАЙДЕНЫ – {len(found)}", found),
                             (f"НЕ В СЕТИ – {len(offline)}", offline)):
            if not group:
                continue
            cap = QLabel(title)
            cap.setProperty("role", "caption")
            cap.setContentsMargins(8, 12, 0, 4)
            self.col.addWidget(cap)
            for m in group:
                self.col.addWidget(MemberRow(self.core, m, self.dm_requested.emit))
        self.col.addStretch(1)
