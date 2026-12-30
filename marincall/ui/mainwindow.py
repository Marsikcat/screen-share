"""Main window: three columns, settings overlay, tray icon, notifications."""

import subprocess

from PySide6.QtCore import QByteArray, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
                               QMenu, QPlainTextEdit, QStackedWidget, QSystemTrayIcon, QTextEdit,
                               QVBoxLayout, QWidget)

from .. import updater
from ..hotkeys import HotkeyManager
from ..config import APP_NAME, FROZEN, ROOT
from ..system import classic_command
from . import dialogs, icons, theme
from .chat import ChatView
from .members import MemberList
from .search import SearchPanel
from .settings import SettingsView
from .settings_pages import run_async
from .sidebar import Sidebar
from .theme import T
from .voiceview import MiniPlayer, SourcePicker, VoiceView
from .widgets import Toast, button


def app_icon(accent=None, badge=False):
    pm = QPixmap(256, 256)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(accent or T.c["accent"]))
    p.drawRoundedRect(QRectF(8, 8, 240, 240), 64, 64)
    p.drawPixmap(48, 52, icons.pixmap("message", "#ffffff", 160, 2.2).scaled(
        160, 160, Qt.KeepAspectRatio, Qt.SmoothTransformation))
    if badge:
        p.setBrush(QColor(T.c["red"]))
        p.drawEllipse(QRectF(160, 150, 96, 96))
    p.end()
    return QIcon(pm)


class MainWindow(QMainWindow):
    def __init__(self, core, app, start_hidden=False):
        super().__init__()
        self.core, self.app, self.s = core, app, core.s
        self.book = core.book
        self.call_box = None
        self.picking_source = False
        self.notice_room = None
        self.quitting = False
        self.current = None
        self.last_notified = None
        self.settings_view = None
        self._tray_hint_shown = False
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(760, 500)
        app.styleHints().colorSchemeChanged.connect(self._system_theme)
        self.setWindowIcon(app_icon())
        geo = self.s.get("window")
        if geo:
            self.restoreGeometry(QByteArray.fromBase64(geo.encode()))
        else:
            self.resize(1320, 820)

        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)
        self.toaster = Toast(self)
        self.build()
        self.tray = self._make_tray()

        if self.book:
            self.book.switched.connect(self._switch)
            self.book.added.connect(self._listen)
            self.book.call_changed.connect(self._call)
            self.book.changed.connect(self.update_badge)
            self.book.audio_changed.connect(self._audio_strip)
            for c in self.book.all.values():
                self._listen(c)
        else:
            self._listen(core)
        core.channels_changed.connect(self._check_current)
        core.stream_changed.connect(self.update_mini)       # after the voice view has rebuilt
        core.voice_changed.connect(self.update_mini)
        # Windows logging off or shutting down closes no window of ours (it lives in the tray):
        # still write out what is waiting to be saved
        app.aboutToQuit.connect(self._flush)
        # global hotkeys (mute, deafen, stream…) — also active while the window is focused
        self.hotkeys = HotkeyManager(self.s, lambda: QApplication.activeWindow() is not None,
                                     self._is_typing)
        self.hotkeys.triggered.connect(self.on_hotkey)
        self.hotkeys.start()
        # in-window shortcuts; the Cyrillic twins make them work on the Russian layout too
        for keys, fn in (
            (("Ctrl+K", "Ctrl+Л"), self.quick_switch),
            (("Alt+Up",), lambda: self.step_channel(-1)),
            (("Alt+Down",), lambda: self.step_channel(1)),
            (("Alt+Shift+Up",), lambda: self.step_channel(-1, unread=True)),
            (("Alt+Shift+Down",), lambda: self.step_channel(1, unread=True)),
            (("Ctrl+E", "Ctrl+У"), self._emoji),
            (("Ctrl+Shift+U", "Ctrl+Shift+Г"), self._attach),
            (("Ctrl+,", "Ctrl+Б"), lambda: self.open_settings("profile")),
            (("Ctrl+/", "Ctrl+."), self.show_shortcuts),
            (("F", "А"), self._stream_fullscreen),
            (("Ctrl+F", "Ctrl+А"), self.show_search),
            (("Ctrl+I", "Ctrl+Ш"), self.show_inbox),
        ):
            sc = QShortcut(self)
            sc.setKeys([QKeySequence(k) for k in keys])
            sc.activated.connect(fn)

        if self.s["check_updates"]:
            QTimer.singleShot(4000, self._check_updates)
            # it often lives in the tray for days: look again every 6 hours
            self._update_timer = QTimer(self, interval=6 * 3600 * 1000, timeout=self._check_updates)
            self._update_timer.start()
        if start_hidden:
            self.update_previews()
        else:
            self.show()
            theme.style_window(self)

    def _audio_strip(self):
        voice = self.book.talking() if self.book else None
        self.return_call.setVisible(bool(voice and voice is not self.core))
        if voice and voice is not self.core:
            channel = voice.channel(voice.my_voice) or {}
            self.return_call.setText(f"{voice.call_status()} · {voice.room_name()} / {channel.get('name', '')} · Вернуться")

    def _back_to_call(self):
        voice = self.book.talking()
        if voice:
            self.book.activate(voice)
            self.open_channel(voice.my_voice)

    def _voice_owner(self):
        return (self.book.talking() if self.book else None) or self.core

    def _listen(self, core):
        core.background = core is not self.core or not self.isVisible()
        core.toast.connect(self.toast)
        core.notify.connect(self.on_notify)

    def _switch(self, core):
        self.close_settings()
        old = self.core
        old.channels_changed.disconnect(self._check_current)
        old.stream_changed.disconnect(self.update_mini)
        old.voice_changed.disconnect(self.update_mini)
        self.core, self.s, self.current = core, core.s, None
        self.rebuild()
        core.channels_changed.connect(self._check_current)
        core.stream_changed.connect(self.update_mini)
        core.voice_changed.connect(self.update_mini)
        self.update_previews()

    def _call(self, core):
        from .social import CallBox
        if self.call_box:
            self.call_box.hide()
            self.call_box.deleteLater()
            self.call_box = None
        if not core.call or self.quitting:
            return
        if core.call["phase"] == "active":
            self.show_window()
            self.open_channel("call:" + core.call["id"])
            return
        self.call_box = CallBox(self, core)
        if core.call["phase"] == "incoming" and core.snoozed() and not self.isActiveWindow():
            return  # the call is still answerable from the tray or by returning to the app
        self.call_box.show()
        if core.call["phase"] == "incoming" and not core.snoozed() and self.tray and self.s["notify"] and not self.isActiveWindow():
            self.tray.showMessage("Входящий звонок", core.name_of(core.call["uid"]), app_icon(), 10000)

    # ── layout ──────────────────────────────────────────────────────
    def build(self):
        root = QWidget()
        root.setObjectName("Root")
        h = QHBoxLayout(root)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        self.sidebar = Sidebar(self.core, self)
        self.sidebar.channel_selected.connect(self.open_channel)
        self.sidebar.open_settings.connect(self.open_settings)
        self.sidebar.stream_requested.connect(self.pick_stream)
        center = QWidget()
        center.setMinimumWidth(1)
        v = QVBoxLayout(center)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.banner = QFrame()
        self.banner.setObjectName("Banner")
        self.banner.setFixedHeight(36)
        b = QHBoxLayout(self.banner)
        b.setContentsMargins(16, 0, 8, 0)
        self.banner_text = QLabel()
        self.banner_text.setStyleSheet("font-weight: 600;")
        b.addStretch(1)
        b.addWidget(self.banner_text)
        go = button("Что нового", "secondary", self._banner_clicked)
        go.setStyleSheet("padding: 3px 12px;")
        self.banner_go = go
        b.addWidget(go)
        b.addStretch(1)
        self.banner.hide()
        v.addWidget(self.banner)
        self.return_call = button("", "secondary", self._back_to_call)
        v.addWidget(self.return_call)
        self._audio_strip()
        self.views = QStackedWidget()
        self.views.setMinimumWidth(1)
        self.chat = ChatView(self.core)
        self.chat.members_toggled.connect(self._toggle_members)
        self.chat.search_requested.connect(self.show_search)
        self.voiceview = VoiceView(self.core)
        self.voiceview.stream_requested.connect(self.pick_stream)
        self.views.addWidget(self.chat)
        self.views.addWidget(self.voiceview)
        if getattr(self, "mini", None) is not None:
            self.mini.deleteLater()
        self.mini = MiniPlayer(self, self.core)
        self.voiceview.mini = self.mini
        v.addWidget(self.views, 1)
        self.members = MemberList(self.core)
        self.members.setVisible(self.s.get("show_members", True))
        self.members.dm_requested.connect(self.open_dm)
        self.search = SearchPanel(self.core)
        self.search.open_message.connect(self.reveal_message)
        self.search.closed.connect(self.close_search)
        self.search.hide()
        if self.book:
            from .social import Friends, Rail
            self.rail = Rail(self)
            h.addWidget(self.rail)
            if self.core.direct:
                self.friends = Friends(self)
                self.views.addWidget(self.friends)
        h.addWidget(self.sidebar)
        h.addWidget(center, 1)
        h.addWidget(self.members)
        h.addWidget(self.search)
        self.root = root
        self._responsive()
        self.stack.addWidget(root)
        self.stack.setCurrentWidget(root)
        target = self.current or self.s["last_channel"]
        self.current = None
        if self.core.direct and not target:
            target = "friends"
        elif not self.core.channel(target or ""):
            texts = self.core.store.channel_list("text")
            target = texts[0]["id"] if texts else None
        if target:
            self.open_channel(target)

    def rebuild(self):
        """Re-create every view (after a theme change — styles are baked in at creation)."""
        self.chat.save_draft()
        if self.voiceview.full:
            self.voiceview.full.close()
        old = self.root
        self.stack.removeWidget(old)
        old.deleteLater()
        self.build()

    def open_channel(self, cid):
        if self.core.direct and (cid == "friends" or not self.core.channel(cid)):
            self.current = "friends"
            self.views.setCurrentWidget(self.friends)
            self._responsive()
            self.sidebar.select("friends")
            self.s.set("last_channel", "friends")
            self.close_settings()
            self.update_mini()
            return
        ch = self.core.channel(cid)
        if not ch:
            return
        self.current = cid
        self.search.set_context(cid)
        if ch["kind"] in ("text", "dm"):
            self.chat.set_channel(cid)
            self.views.setCurrentWidget(self.chat)
            if self.core.direct:
                self._responsive()
            self.s["last_channel"] = cid
            self.s.save()
        else:
            self.voiceview.set_channel(cid)
            self.views.setCurrentWidget(self.voiceview)
        self.sidebar.select(cid)
        self.close_settings()
        self.update_mini()

    def _check_current(self):
        if self.current and self.current.startswith("call:") and not self.core.channel(self.current):
            self.open_channel(self.s["last_channel"] or ("friends" if self.core.direct else "d:text:general"))
            return
        if self.current and not self.core.channel(self.current) and not self.core.direct:
            texts = self.core.store.channel_list("text")
            if texts:
                self.open_channel(texts[0]["id"])
            elif self.core.me in self.core.access.banned and self.book:
                self.book.activate(self.book.direct)

    # ── the mini player ─────────────────────────────────────────────
    def update_mini(self):
        """Show the stream you watch in a corner whenever its big tile is out of sight."""
        mini = getattr(self, "mini", None)
        if mini is None:
            return
        vv = self.voiceview
        in_view = (self.stack.currentWidget() is self.root and self.views.currentWidget() is vv
                   and vv.big is not None)
        show = bool(self.core.viewer.uid) and not in_view and vv.full is None
        if show:
            mini.refresh_title()
            if vv.frame is not None:
                mini.set_frame(vv.frame)
            mini.place()
        mini.setVisible(show)
        vv.update_target()

    def _responsive(self):
        if not hasattr(self, "search"):
            return
        narrow = self.width() < T.px(1040)
        if self.book:
            self.rail.setVisible(self.search.isHidden() or self.width() >= T.px(860))
        self.members.setVisible(not narrow and self.search.isHidden() and self.current != "friends"
                                and self.s.get("show_members", True))
        self.chat.members_button.setChecked(not self.members.isHidden())
        self.sidebar.setVisible(self.width() >= T.px(970) or
                                (self.search.isHidden() and self.members.isHidden()))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._responsive()
        if getattr(self, "mini", None) is not None and self.mini.isVisible():
            self.mini.place()

    # ── direct messages & search ────────────────────────────────────
    def open_dm(self, uid):
        cid = self.core.open_dm(uid)
        if cid:
            self.open_channel(cid)

    def start_dm_dialog(self):
        uid = dialogs.pick_member(self, self.core)
        if uid:
            self.open_dm(uid)

    def show_inbox(self):
        from .inbox import Inbox
        popup = Inbox(self)
        popup.exec()
        popup.deleteLater()

    def show_search(self):
        if self.stack.currentWidget() is not self.root:
            return
        self.members.hide()
        self.search.set_context(self.current)
        self.search.show()
        self._responsive()
        self.search.focus()

    def close_search(self):
        self.search.hide()
        self._responsive()

    def reveal_message(self, cid, mid):
        if cid != self.current:
            self.open_channel(cid)
        QTimer.singleShot(60, lambda: self.chat.list.reveal(mid))

    def _toggle_members(self):
        vis = not self.members.isVisible()
        self.search.hide()
        if self.book:
            self.rail.show()
        self.sidebar.setVisible(not vis or self.width() >= T.px(1040))
        self.members.setVisible(vis)
        self.chat.members_button.setChecked(vis)
        if self.width() >= T.px(1040):
            self.s["show_members"] = vis
            self.s.save()

    # ── hotkeys ─────────────────────────────────────────────────────
    @staticmethod
    def _is_typing():
        return isinstance(QApplication.focusWidget(), (QLineEdit, QPlainTextEdit, QTextEdit))

    def on_hotkey(self, action):
        core = self.core
        if self.picking_source and action in ("pause_stream", "toggle_stream"):
            return
        if action == "toggle_mute":
            core.toggle_mute()
        elif action == "toggle_deafen":
            core.toggle_deafen()
        elif action == "leave_voice":
            self._voice_owner().leave_voice()
        elif action == "join_voice" and not core.direct:
            cid = self.s["last_voice"] if core.store.channel(self.s["last_voice"] or "") else None
            cid = cid or next((c["id"] for c in core.store.channel_list("voice")), None)
            if cid:
                core.join_voice(cid)
        elif action == "pause_stream":
            self._voice_owner().pause_stream()
        elif action == "toggle_stream":
            if self._voice_owner() is not core:
                self._back_to_call()
                core = self.core
            if core.sender.running:
                core.stop_stream()
            else:
                self.show_window()
                self.pick_stream()
        elif action == "show_window":
            if self.isVisible() and self.isActiveWindow():
                self.hide() if (self.tray and self.s["close_to_tray"]) else self.showMinimized()
            else:
                self.show_window()

    def _channel_order(self):
        return self.core.store.channel_list("text") + self.core.store.channel_list("voice")

    def step_channel(self, delta, unread=False):
        chans = self._channel_order()
        if unread:
            chans = [c for c in chans if c["kind"] == "text" and
                     (c["id"] == self.current or self.core.unread(c["id"])[0])]
        ids = [c["id"] for c in chans]
        if not ids:
            return
        i = ids.index(self.current) if self.current in ids else -1 if delta > 0 else len(ids)
        target = ids[(i + delta) % len(ids)]
        if target != self.current:
            self.open_channel(target)

    def quick_switch(self):
        d = dialogs.QuickSwitcher(self, self.core)
        if d.exec() and d.cid:
            self.open_channel(d.cid)

    def show_shortcuts(self):
        dialogs.ShortcutsHelp(self, self.s).exec()

    def _chat_active(self):
        return self.stack.currentWidget() is self.root and self.views.currentWidget() is self.chat

    def _stream_fullscreen(self):
        from .media import viewer_open
        if viewer_open():
            return
        if self.stack.currentWidget() is self.root and self.views.currentWidget() is self.voiceview:
            self.voiceview.open_fullscreen()

    def _emoji(self):
        if self._chat_active():
            self.chat.composer.open_emoji()

    def _attach(self):
        if self._chat_active():
            self.chat.composer.pick_files()

    # ── settings ────────────────────────────────────────────────────
    def open_settings(self, page="profile"):
        self.close_settings()
        self.settings_view = SettingsView(self, page)
        self.settings_view.closed.connect(self.close_settings)
        self.settings_view.appearance_changed.connect(self.apply_appearance)
        self.stack.addWidget(self.settings_view)
        self.stack.setCurrentWidget(self.settings_view)
        self.settings_view.setFocus()
        self.update_mini()

    def close_settings(self):
        if self.settings_view:
            self.core.voice.monitor = False
            self.stack.setCurrentWidget(self.root)
            self.stack.removeWidget(self.settings_view)
            self.settings_view.deleteLater()
            self.settings_view = None
            self.sidebar.update_user()
            self.update_mini()

    def _system_theme(self, scheme):
        if self.s.get("theme") == "system":
            QTimer.singleShot(100, self.apply_appearance)

    def apply_appearance(self):
        page = self.settings_view.page_key if self.settings_view else None
        theme.apply(self.app, self.s)
        icons.clear_cache()
        theme.style_window(self)
        self.setWindowIcon(app_icon())
        if self.tray:
            self.tray.setIcon(app_icon())
        self.close_settings()
        self.rebuild()
        if page:
            self.open_settings(page)

    # ── channel dialogs ─────────────────────────────────────────────
    def create_channel_dialog(self, kind):
        title = "Создать текстовый канал" if kind == "text" else "Создать голосовой канал"
        members = None
        if self.core.access.managed:
            if not self.core.access.can_manage(self.core.me):
                return
            dlg = dialogs.ChannelDialog(self, self.core, kind)
            if not dlg.exec():
                return
            name, members = dlg.name.text(), dlg.members()
        else:
            name = dialogs.ask_text(self, title, "Название канала",
                                    placeholder="новый-канал" if kind == "text" else "Новый канал",
                                    ok="Создать канал")
        if name:
            ev = self.core.create_channel(kind, name, members)
            if ev and kind == "text":
                self.open_channel(ev["id"])

    def rename_channel_dialog(self, cid):
        ch = self.core.store.channel(cid)
        if ch:
            name = dialogs.ask_text(self, "Переименовать канал", "Название канала", ch["name"])
            if name:
                self.core.rename_channel(cid, name)

    def delete_channel_dialog(self, cid):
        ch = self.core.store.channel(cid)
        if ch and dialogs.confirm(self, "Удалить канал",
                                  f"Канал «{ch['name']}» пропадёт у всех участников комнаты. "
                                  f"Отменить это нельзя."):
            self.core.delete_channel(cid)

    def rename_room_dialog(self):
        name = dialogs.ask_text(self, "Переименовать комнату", "Название",
                                self.core.room_name(), text="Название увидят все участники комнаты.")
        if name:
            self.core.set_room_name(name)

    # ── voice & stream ──────────────────────────────────────────────
    def pick_stream(self):
        if not self.core.my_voice:
            self.toast("Сначала зайдите в голосовой канал", "error")
            return
        core = self.core
        switching = core.sender.running
        paused = core.sender.paused
        if switching and not paused:
            core.pause_stream(True)
        self.picking_source = True
        try:
            picker = SourcePicker(core, self)
            accepted = picker.exec() and picker.source
            picker.deleteLater()
        finally:
            self.picking_source = False
        if switching:
            if accepted:
                core.switch_stream(picker.source)
            elif not paused and core.sender.running:
                core.pause_stream(False)
        elif accepted and core.my_voice:
            core.start_stream(picker.source)

    def launch_classic(self):
        cmd = classic_command()
        if cmd:
            subprocess.Popen(cmd, cwd=str(ROOT))
        else:
            self.toast("Классическая демонстрация не найдена", "error")

    # ── notifications & tray ────────────────────────────────────────
    def toast(self, text, kind="info"):
        self.toaster.show_text(text, kind)

    def on_notify(self, title, body, cid):
        if self.core.do_not_disturb():
            self.sidebar.update_unread()
            return
        source = self.sender() or self.core
        active = self.isVisible() and self.isActiveWindow()
        if active and source is self.core and self.current == cid and self.stack.currentWidget() is self.root:
            return
        self.core.voice.play("message")
        if not active:
            QApplication.alert(self)
            if self.s["notify"] and self.tray:
                self.notice_room = source
                self.last_notified = cid
                self.tray.showMessage(title, body, app_icon(), 5000)
        self.sidebar.update_unread()

    def update_badge(self):
        tray = getattr(self, "tray", None)
        if not tray:
            return
        cids = [c["id"] for c in self.core.store.channel_list("text")] + [c for _, c in self.core.dm_list()]
        total = sum(self.core.unread(c)[0] for c in cids if c != self.current or not self.isActiveWindow())
        if self.book:
            total += sum(self.book.unread(c) for c in self.book.all.values() if c is not self.core)
        tray.setToolTip(f"{APP_NAME} – непрочитанных: {total}" if total else APP_NAME)
        tray.setIcon(app_icon(badge=total > 0))

    def _make_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        tray = QSystemTrayIcon(app_icon(), self)
        menu = QMenu()
        menu.addAction(f"Открыть {APP_NAME}", self.show_window)
        menu.addSeparator()
        self.tray_mute = menu.addAction("Выключить микрофон", lambda: self.core.toggle_mute())
        self.tray_deaf = menu.addAction("Выключить звук", lambda: self.core.toggle_deafen())
        self.tray_leave = menu.addAction("Отключиться от голосового канала", lambda: self._voice_owner().leave_voice())
        self.tray_accept = menu.addAction("Принять звонок", lambda: self.call_box and self.call_box.core.accept_call())
        self.tray_decline = menu.addAction("Отклонить звонок", lambda: self.call_box and self.call_box.reject())
        menu.addSeparator()
        menu.addAction("Настройки", lambda: (self.show_window(), self.open_settings("profile")))
        menu.addAction("Выход", self.quit)
        menu.aboutToShow.connect(self._update_tray_menu)
        tray.setContextMenu(menu)
        self._tray_menu = menu
        tray.activated.connect(self._tray_activated)
        tray.messageClicked.connect(self._tray_message_clicked)
        tray.setToolTip(APP_NAME)
        tray.show()
        return tray

    def _update_tray_menu(self):
        s = self.s
        self.tray_mute.setText("Включить микрофон" if s["muted"] else "Выключить микрофон")
        self.tray_deaf.setText("Включить звук" if s["deafened"] else "Выключить звук")
        self.tray_leave.setVisible(bool(self._voice_owner().my_voice))
        incoming = bool(self.call_box and self.call_box.core.call and self.call_box.core.call["phase"] == "incoming")
        self.tray_accept.setVisible(incoming)
        self.tray_decline.setVisible(incoming)

    def _tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.isVisible() and self.isActiveWindow():
                self.hide()
            else:
                self.show_window()

    def _tray_message_clicked(self):
        self.show_window()
        if self.call_box:
            self.call_box.raise_()
            return
        if self.last_notified:
            if self.book and self.notice_room in self.book.all.values():
                self.book.activate(self.notice_room)
            self.open_channel(self.last_notified)

    def show_window(self):
        if self.isMinimized():
            self.showNormal()
        self.show()
        theme.style_window(self)
        self.raise_()
        self.activateWindow()

    # ── previews: no work for nobody ────────────────────────────────
    def update_previews(self):
        """Your own share/camera preview pauses while another window is active (if chosen) and
        always while the window is minimized or in the tray; friends' video only in the latter."""
        if not hasattr(self, "voiceview"):
            return
        vv = self.voiceview
        shown = self.isVisible() and not self.isMinimized()
        focused = self.isActiveWindow() or (vv.full is not None and vv.full.isActiveWindow())
        from .. import resources
        game = self.s.get("game_mode", False)
        quiet = not shown or game
        if (game, not shown) != (resources.economy, resources.hidden):
            from .widgets import Avatar
            from . import media
            resources.configure(game, not shown)
            for avatar in self.findChildren(Avatar):
                if avatar.isVisible():
                    avatar._animate_image()
            if media._gif_timer:
                media._check_gifs()
                media._gif_timer.setInterval(1500 if quiet else 400)
        for timer in (self.sidebar._stream_timer, vv._stats_timer):
            if timer.isActive() != shown:
                timer.start() if shown else timer.stop()
        for core in self.book.all.values() if self.book else [self.core]:
            core.background = not shown or core is not self.core
        pause_own = not shown or ((game or self.s.get("pause_preview_inactive", True)) and not focused)
        self.core.preview.paused = pause_own
        self.core.cameras.set_paused(self.core.me, pause_own)
        vv.window_shown = shown and (not game or focused)
        vv.update_target()
        vv.refresh_paused()

    def showEvent(self, e):
        super().showEvent(e)
        self.update_previews()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.update_previews()

    def changeEvent(self, e):
        if e.type() in (e.Type.ActivationChange, e.Type.WindowStateChange):
            QTimer.singleShot(0, self.update_previews)
        if e.type() == e.Type.ActivationChange and self.isActiveWindow() and self.call_box and self.call_box.isHidden():
            self.call_box.show()
        if e.type() == e.Type.ActivationChange and self.isActiveWindow() and self.current:
            ch = self.core.channel(self.current)
            if ch and ch["kind"] in ("text", "dm"):
                self.core.mark_read(self.current)
                self.sidebar.update_unread()
        super().changeEvent(e)

    def closeEvent(self, e):
        if not self.quitting and self.s["close_to_tray"] and self.tray:
            e.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage(APP_NAME, "Приложение продолжает работать в трее. "
                                      "Выйти можно через меню значка.", app_icon(), 4000)
            return
        self.s["window"] = bytes(self.saveGeometry().toBase64()).decode()
        self.chat.save_draft()
        self.s.save()
        (self.book or self.core).shutdown()
        if not getattr(self, "_restarting", False) and self.s.get("auto_update", True):
            updater.install_on_exit()            # a downloaded update goes in now, quietly
        if self.tray:
            self.tray.hide()
        e.accept()
        self.app.quit()

    def _flush(self):
        try:
            self.chat.save_draft()
            for c in self.book.all.values() if self.book else [self.core]:
                c.mail.save()
            self.s.save()
        except Exception:
            pass

    def quit(self):
        self.quitting = True
        self.close()

    def restart(self):
        self.quitting = True
        self._restarting = True
        self.close()
        updater.restart()

    def _check_updates(self):
        if updater.downloaded():
            return                               # already waiting for the app to close

        def downloaded(version):
            if isinstance(version, Exception):
                self._announce_update(self._update_info["latest"])     # couldn't fetch: just tell
                return
            self.banner_text.setText(f"MarinCall {version} скачан – установится, когда вы закроете приложение")
            self.banner_go.setText("Установить сейчас")
            self.banner.show()

        def done(res):
            if not (isinstance(res, dict) and res.get("available")):
                return
            self._update_info = res
            if FROZEN and self.s.get("auto_update", True):
                self._download_bridge = run_async(lambda: updater.apply(res), downloaded)
            else:
                self._announce_update(res["latest"])
        self._update_bridge = run_async(updater.check, done)

    def _announce_update(self, version):
        self.banner_text.setText(f"Вышла новая версия MarinCall {version}")
        self.banner.show()
        if self.tray and not self.isVisible():
            self.tray.showMessage(APP_NAME, f"Доступна новая версия {version}", app_icon(), 5000)

    def _banner_clicked(self):
        if updater.downloaded():
            self.restart()                       # installs and starts the new version
        else:
            self.open_settings("updates")
