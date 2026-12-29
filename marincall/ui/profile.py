"""Bounded profile art and the member profile card."""
import tempfile
from pathlib import Path

from PIL import Image, ImageOps, ImageSequence
from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QMovie, QImageReader, QPixmap
from PySide6.QtWidgets import QLabel

from .widgets import Avatar, label, button


def prepare(path, banner=False, px=256):
    size = (720, 240) if banner else (px, px)
    try:
        with Image.open(path) as src:
            if src.width * src.height > 24_000_000:
                return None
            frames, delays = [], []
            for frame in ImageSequence.Iterator(src):
                if len(frames) >= (60 if banner else 100) or sum(delays) >= 10000:
                    break
                if len(frames) and src.width * src.height * (len(frames) + 1) > 100_000_000:
                    break
                frames.append(ImageOps.fit(ImageOps.exif_transpose(frame.convert("RGBA")), size,
                                           method=Image.Resampling.LANCZOS))
                delays.append(max(50, min(2000, int(frame.info.get("duration", 100)))))
        with tempfile.NamedTemporaryFile(prefix="mc-profile-", suffix=".gif" if len(frames) > 1 else ".png",
                                         delete=False) as f:
            out = Path(f.name)
        if len(frames) > 1:
            frames[0].save(out, save_all=True, append_images=frames[1:], duration=delays, loop=0, disposal=2)
        else:
            frames[0].save(out)
        return out
    except (ValueError, OSError, Image.DecompressionBombError, SyntaxError):
        return None


def movie_for(widget, path, size):
    if not path:
        return None
    reader = QImageReader(str(path))
    dim = reader.size()
    if not dim.isValid() or dim.width() > 1024 or dim.height() > 1024 or not reader.supportsAnimation():
        return None
    m = QMovie(str(path), parent=widget)
    m.setScaledSize(size)
    return m if m.isValid() else None


class Banner(QLabel):
    def __init__(self, path, height=116):
        super().__init__()
        self.setFixedHeight(height)
        self.setMinimumWidth(0)
        self.setScaledContents(True)
        self.anim = None
        self.set_image(path)

    def set_image(self, path):
        if self.anim:
            self.anim.stop()
            self.anim.deleteLater()
        self.clear()
        self.anim = movie_for(self, path, QSize(720, 240))
        if self.anim:
            self.setMovie(self.anim)
            if self.isVisible():
                self.anim.start()
        elif path:
            r = QImageReader(str(path))
            if r.size().isValid() and max(r.size().width(), r.size().height()) <= 1024:
                self.setPixmap(QPixmap.fromImage(r.read()))

    def showEvent(self, e):
        if self.anim:
            self.anim.start()
        super().showEvent(e)

    def hideEvent(self, e):
        if self.anim:
            self.anim.stop()
        super().hideEvent(e)


def member_card(win, core, uid):
    from .dialogs import Dialog
    d = Dialog(win, "Профиль", width=404)
    m = core.member(uid)
    art = Banner(core.banner_path(uid))
    art.setStyleSheet(f"background: {m['color']};border-radius:10px;")
    d.v.addWidget(art)
    d.v.addWidget(Avatar.of(m, 72), 0, Qt.AlignCenter)
    for text in (m["name"], *core.status_lines(uid)):
        line = label(text, "h2" if text == m["name"] else "muted", wrap=True)
        line.setTextFormat(Qt.PlainText)
        d.v.addWidget(line, 0, Qt.AlignCenter)
    if uid != core.me:
        d.v.addWidget(button("Написать", None, lambda: (d.accept(), win.open_dm(uid))))
    d.exec()
    d.deleteLater()
