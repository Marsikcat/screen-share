"""Run each DPI in its own Qt process, without a desktop, microphone or network."""
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


@pytest.mark.parametrize(("scale", "theme"), [("1", "dark"), ("1.25", "light"), ("1.5", "dark")])
def test_compact_layout(scale, theme):
    with tempfile.TemporaryDirectory() as folder:
        env = dict(os.environ, APPDATA=folder, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR=scale,
                   QT_QPA_FONTDIR=str(Path(os.environ["SystemRoot"]) / "Fonts"),
                   MOYDISCORD_NO_LAN="1", MOYDISCORD_INSTANCE="19")
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), theme],
                                cwd=Path(__file__).resolve().parents[1], env=env,
                                capture_output=True, timeout=40)
        assert result.returncode == 0 and b"Traceback" not in result.stderr, result.stderr.decode(errors="replace")


def check_layout(style):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from marincall import appaudio, stream
    from marincall.config import Settings
    from marincall.core import Core
    from marincall.ui import theme
    from marincall.ui.mainwindow import MainWindow
    from marincall.ui.dialogs import InviteDialog
    from marincall.ui.shareaudio import AudioPicker

    app = QApplication([])
    s = Settings()
    s.update(name="Алиса", room_secret=secrets.token_hex(32), theme=style, check_updates=False,
             hotkeys_global=False, network_mode="lan", sounds=False)
    theme.apply(app, s)
    core = Core(s)
    cid = core.my_voice = core.store.channel_list("voice")[0]["id"]
    for i, name in enumerate(("Борис", "Вика")):
        uid = str(i+1) * 64
        core.mesh.peers_map[uid] = SimpleNamespace(hello={"name": name}, path=lambda: {})
        core.states[uid] = dict(voice=cid)
    core.sender.running = True
    with patch.object(MainWindow, "_make_tray", return_value=None), \
            patch("marincall.ui.mainwindow.HotkeyManager.start"), \
            patch.object(stream, "list_audio_devices", return_value=[]), \
            patch.object(stream.loopback, "available", return_value=True):
        win = MainWindow(core, app)
        win.open_channel(cid)
        win.resize(760, 500)
        app.processEvents()
        win.grab()
        view = win.voiceview
        tile = view.tiles[core.me]
        action = tile.share_action
        assert action.isVisible() and action.height() >= 30
        assert action.fontMetrics().horizontalAdvance(action.text()) + 8 < action.width()
        assert tile.rect().contains(action.geometry())
        assert not win.members.isVisible()
        assert all(b.height() <= 40 for b in view.buttons)
        assert view.audio_btn.isVisible()
        win.open_settings("stream")
        app.processEvents()
        win.grab()
        assert win.settings_view.scroll.horizontalScrollBar().maximum() == 0
        s["firebase"] = {"apiKey": "AIza" + "x" * 35, "databaseURL": "https://demo-marincall.firebaseio.com"}
        s["network_mode"] = "internet"
        s["firebase_enabled"] = True
        win.open_settings("network")
        app.processEvents()
        win.grab()
        assert win.settings_view.scroll.horizontalScrollBar().maximum() == 0
        core.set_room_name("Тестовая комната")
        with patch.object(core.cloud, "directory", object()):
            from PySide6.QtWidgets import QLineEdit
            from marincall.net import parse_cloud_code
            invite = InviteDialog(win, core)
            assert parse_cloud_code(invite.findChild(QLineEdit).text()) == s["room_secret"]
            invite.close()
        win.open_settings("appearance")
        win.settings_view._set("theme", "light" if style == "dark" else "dark", restyle=True)
        app.processEvents()
        win.close_settings()
        win.resize(1280, 760)
        app.processEvents()
        assert theme.T.light == (style == "dark")
        assert win.members.isVisible() and win.current == cid

        apps = {n: dict(name=f"Test{n}", pid=n, birth=10**17+n, path=sys.executable)
                for n in range(1, 6)}
        with patch.object(stream, "list_windows", return_value=[]), \
                patch.object(appaudio, "applications", side_effect=lambda w: {n: n == 1 for n in apps}), \
                patch.object(appaudio, "process", side_effect=apps.get):
            dlg = AudioPicker(win, "apps", [])
            for item in dlg.rows.values():
                item.setCheckState(Qt.Checked)
            assert len(dlg.chosen) == 4 and dlg.chosen[1]["birth"] == apps[1]["birth"]
            dlg.search.setText("test1")
            assert not dlg.rows[1].isHidden() and dlg.rows[2].isHidden()
            apps.pop(1)
            dlg._refresh()
            assert 1 not in dlg.chosen and len(dlg.chosen) == 3
            dlg.sliders[2].setValue(35)
            dlg._refresh()
            assert dlg.chosen[2]["volume"] == 35
            for i in [3, 4]:
                dlg.rows[i].setCheckState(Qt.Unchecked)
            with patch("marincall.ui.dialogs.ask_text", return_value="Игра"):
                dlg._save_preset()
            assert s["audio_presets"]["Игра"] == [{"path": sys.executable, "volume": 35}]
            apps.pop(3)
            apps.pop(4)
            apps.pop(5)
            dlg.sliders[2].setValue(150)
            dlg._load_preset()
            assert dlg.sliders[2].value() == 35
            with patch("marincall.ui.dialogs.confirm", return_value=True):
                dlg._delete_preset()
            assert not s["audio_presets"]
            dlg.close()
            sender = stream.StreamSender(None)
            sender.running = True
            sender.apps = [dict(pid=2, birth=apps[2]["birth"], volume=72)]
            sender.audio = "apps"
            live = AudioPicker(win, "apps", sender.apps, live=True, sender=sender)
            live.sliders[2].setValue(0)
            live._preview()
            assert sender.apps[0]["volume"] == 0
            live.reject()
            assert sender.apps[0]["volume"] == 72
        win.hide()
        core.sender.running = False
        app.processEvents()

        from marincall.rooms import Rooms
        from marincall.ui.discussion import Thread
        from marincall.voice import VoiceEngine
        s.update(firebase_enabled=False, network_mode="lan", last_channel="", link_previews=False)
        book = Rooms(s)
        a = book.active
        frame = MainWindow(a, app)
        frame.resize(790, 560)
        general = "d:text:general"
        assert a.create_poll(general, "Время", ["19:00", "20:00"])
        first = a.store.visible_messages(general)[-1]
        a.vote(first["id"], 0)
        discussion = Thread(frame, a, first)
        discussion.show()
        discussion.edit.setText("Успею")
        discussion.post()
        app.processEvents()
        assert len(a.store.thread(first["id"])) == 2
        discussion.close()
        frame.chat.composer.input.setPlainText("Черновик")
        b = book.enter("Вторая", "12"*16)
        assert not frame.chat.composer.input.toPlainText()
        book.activate(a)
        assert frame.chat.composer.input.toPlainText() == "Черновик"
        with patch.object(VoiceEngine, "start_input"):
            a.receive_call("b"*64, {"id": "1"*32, "action": "invite"})
            assert frame.call_box and not a.my_voice
            a.accept_call()
            assert frame.current == a.my_voice and frame.call_box is None
            book.activate(b)
            assert not frame.return_call.isHidden() and a.my_voice
            frame._back_to_call()
            a.end_call()
            assert not a.my_voice
        from marincall.permissions import managed_secret
        from marincall.ui.dialogs import ChannelDialog
        from marincall import resources
        managed = book.enter("Для друзей", managed_secret(a.me))
        managed.set_room_name("Для друзей")
        dlg = ChannelDialog(frame, managed, "text")
        dlg.show()
        dlg.name.setText("команда")
        dlg.lock.setChecked(True)
        app.processEvents()
        assert dlg.people.isVisible() and dlg.members() == [] and dlg.ok.isEnabled()
        ev = managed.create_channel("text", dlg.name.text(), dlg.members())
        dlg.close()
        frame.open_channel(ev["id"])
        assert frame.sidebar.items[ev["id"]].locked
        if style == "light":
            from PySide6.QtTest import QTest
            from marincall.ui.chat import WINDOW, PAGE
            from marincall import history
            channel = ev["id"]
            st = managed.store_for(channel)
            with patch.object(history, "INDEX_AFTER", 0):
                for i in range(310):
                    st.create("msg", ch=channel, text="Проверка " + str(i))
                managed.send_message(channel, "готово")
            chat = frame.chat.list
            chat.set_channel(channel)
            def ready():
                from time import monotonic
                stop = monotonic() + 3
                QTest.qWait(100)
                while chat._loading and monotonic() < stop:
                    QTest.qWait(30)
                assert not chat._loading
                QTest.qWait(60)
            ready()
            rows = st.visible_messages(channel)
            assert len(chat.shown) == PAGE and chat.shown[-1][0]["text"] == "готово"
            assert chat.reveal(rows[25]["id"])
            ready()
            assert chat.widget_for(rows[25]["id"]) and len(chat.shown) <= WINDOW
            sb = chat.verticalScrollBar()
            for _ in range(4):
                end = chat.end
                sb.setValue(sb.maximum())
                ready()
                assert chat.end > end and len(chat.shown) <= WINDOW
            start = chat.start
            sb.setValue(0)
            ready()
            assert chat.start < start and len(chat.shown) <= WINDOW
            chat.to_present()
            ready()
            assert chat.shown[-1][0]["id"] == rows[-1]["id"] and chat.at_bottom()
            st.history.close()
        frame.open_settings("startup")
        app.processEvents()
        assert frame.settings_view.scroll.horizontalScrollBar().maximum() == 0
        frame.close_settings()
        frame.s["game_mode"] = True
        frame.update_previews()
        assert resources.economy and resources.thumbnails.limit == 12 * resources.MB
        frame.hide()
        app.processEvents()
        assert resources.hidden and not frame.sidebar._stream_timer.isActive()
        frame.s["game_mode"] = False
        frame.show()
        app.processEvents()
        assert not resources.hidden and not resources.economy
        book.activate(book.direct)
        assert frame.current == "friends"
        frame.friends.edit.setText("c"*64)
        frame.friends.request()
        for page in ("profile", "notifications", "network"):
            frame.open_settings(page)
            app.processEvents()
            frame.grab()
            frame.close_settings()
        frame.hide()


if __name__ == "__main__":
    check_layout(sys.argv[1])
