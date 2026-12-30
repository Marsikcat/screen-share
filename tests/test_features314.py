"""Offline tour with a temporary identity, synthetic messages and a local test picture."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def test_new_views():
    with tempfile.TemporaryDirectory() as folder:
        env = dict(os.environ, APPDATA=folder, QT_QPA_PLATFORM="offscreen",
                   MOYDISCORD_NO_LAN="1", MOYDISCORD_INSTANCE="22",
                   QT_QPA_FONTDIR=str(Path(os.environ["SystemRoot"])/"Fonts"))
        result = subprocess.run([sys.executable, str(Path(__file__).resolve())], env=env,
                                capture_output=True, timeout=50)
        assert not result.returncode and b"Traceback" not in result.stderr, result.stderr.decode(errors="replace")


def tour():
    from unittest.mock import patch
    from time import monotonic
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from PySide6.QtGui import QImage, QPixmap
    from marincall import config
    from marincall.rooms import Rooms
    from marincall.ui import theme
    from marincall.ui.inbox import Inbox, channel_menu
    from PySide6.QtWidgets import QMenu
    from marincall.ui.voiceview import SourcePicker
    from marincall.ui.search import MessageCard
    from marincall.ui.social import Rail
    from marincall.ui.mainwindow import MainWindow

    app = QApplication([])
    cid = "d:text:general"
    s = config.Settings()
    path = Path(__file__).resolve().parents[1] / "assets/icon.png"
    assert path.is_file()
    s.update(name="Алиса", room_secret="1"*32, theme="dark", decoration="aurora",
             chat_background=str(path), custom_colors={"dark":{"side":"#24213e","main":"#221e33"}},
             check_updates=False, sounds=False, hotkeys_global=False, network_mode="lan", firebase_enabled=False)
    theme.apply(app, s)
    assert theme.T.c["main"] == "#221e33"
    book = Rooms(s)
    core = book.active
    fid = "a"*32
    pic = QImage(str(path))
    assert pic.save(str(config.FILES_DIR / fid), "PNG")
    attachment = {"id":fid, "name":"Логотип.png", "size":path.stat().st_size,"type":"image/png"}
    msg = core.store.create("msg", ch=cid, text="Проверим поиск по галерее", files=[attachment])
    for n in range(35):
        core.store.create("msg", ch=cid, text=f"Чат {n}")
    core.record_notice("reply",core.me,msg["id"],cid)
    core.record_notice("call",core.me,"b"*32)
    def grab(widget, name):
        app.processEvents()
        img = widget.grab()
        if folder := os.environ.get("TEST_SHOTS"):
            img.save(str(Path(folder)/(name+".png")))
    def wait(cond):
        end = monotonic()+6
        while not cond() and monotonic() < end:
            QTest.qWait(20)
        assert cond()
    with patch.object(MainWindow, "_make_tray", return_value=None), patch("marincall.ui.mainwindow.HotkeyManager.start"):
        win = MainWindow(core, app)
        win.resize(1160, 705)
        win.show()
        win.open_channel(cid)
        rail = win.findChild(Rail)
        rail.assign_folder(core, "Игры")
        rail._fold("Игры")
        rail.refresh()
        assert s["room_folders"][core.s.room_id()] == "Игры"
        assert win.chat.list.wallpaper
        QTest.qWait(180)
        grab(win, "wall")
        win.show_search()
        panel = win.search
        panel.input.setText("чат")
        panel.run()
        wait(lambda: panel.count.text() == "24+")
        panel._page(24)
        wait(lambda: panel.count.text() == "35")
        panel.input.setText("пока")
        panel.input.setText("поиск")
        panel.run()
        wait(lambda: panel.count.text()=="1")
        assert panel.findChild(MessageCard).mid == msg["id"]
        panel.gallery.setChecked(True)
        panel.period.setCurrentIndex(4)
        panel.kind.setCurrentIndex(2)
        wait(lambda: fid in panel.thumbs and panel.thumbs[fid][0].iconSize().width()>32)
        grab(win, "gallery")
        assert panel.scroll.horizontalScrollBar().maximum() == 0
        win.resize(760, 500)
        QTest.qWait(90)
        grab(win, "compact")
        assert win.width() == 760 and panel.isVisible()
        assert panel.geometry().right() < win.width()
        win.resize(1160, 705)
        win.close_search()
        menu = QMenu(win)
        channel_menu(menu, core, cid)
        actions = menu.actions()[0].menu().actions()
        actions[3].trigger()
        assert not core.alert_allowed(cid, True)
        actions[0].trigger()
        assert core.alert_allowed(cid, True)
        popup = Inbox(win)
        popup.show()
        QTest.qWait(90)
        grab(popup, "inbox")
        assert popup.findChild(MessageCard).mid == msg["id"]
        popup.read_all()
        assert all(r["read"] for r in core.s["inbox"])
        popup.close()
        for page in ("profile", "appearance"):
            win.open_settings(page)
            QTest.qWait(50)
            grab(win, page)
            assert win.settings_view.scroll.horizontalScrollBar().maximum()==0
            win.close_settings()
        core.sender.running = True
        core.sender.source = dict(kind="test", label="Тест")
        core.my_voice = core.store.channel_list("voice")[0]["id"]
        win.open_channel(core.my_voice)
        win.voiceview.pause_btn.click()
        assert core.sender.paused
        grab(win, "pause")
        win.on_hotkey("pause_stream")
        assert not core.sender.paused
        def confirm_source(dlg):
            assert core.sender.paused and not dlg.quality.isEnabled()
            dlg._accept()
            return dlg.result()
        with patch("marincall.stream.list_monitors", return_value=[dict(kind="camera_test", label="Тест 2")]), \
                patch("marincall.stream.list_windows", return_value=[]), \
                patch("marincall.stream.list_audio_devices", return_value=[]), \
                patch("marincall.ui.voiceview._thumbnail", return_value=QPixmap(10, 10)):
            with patch.object(SourcePicker, "exec", return_value=0):
                win.pick_stream()
                assert not core.sender.paused and core.sender.source["kind"] == "test"
                win.on_hotkey("pause_stream")
                win.pick_stream()
                assert core.sender.paused
            with patch.object(SourcePicker, "exec", confirm_source):
                win.pick_stream()
            assert not core.sender.paused and core.sender.source["kind"] == "camera_test"
        core.preview.stop()
        core.sender.running = False
        s.update(theme="light", accent="#f5ec96")
        win.apply_appearance()
        win.open_channel(cid)
        win.show_search()
        win.search.gallery.setChecked(True)
        wait(lambda: fid in win.search.thumbs)
        grab(win, "light")
        assert theme.T.c["on_accent"] != "#ffffff"
        win.hide()
        app.processEvents()


if __name__ == "__main__":
    tour()
