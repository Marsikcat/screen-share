"""Last minute of actual QUIC transport counters per peer."""
from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QComboBox, QDialog, QVBoxLayout, QWidget

from .theme import T, style_window
from .widgets import label


class Graph(QWidget):
    def __init__(self, title, unit, lines):
        super().__init__()
        self.title, self.unit, self.lines = title, unit, lines
        self.samples = []
        self.setMinimumHeight(98)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(T.c["card"]))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(self.rect(), 12, 12)
        p.setFont(T.font(10))
        p.setPen(QColor(T.c["header"]))
        p.drawText(14, 24, self.title)
        if not self.samples:
            return
        w, h = self.width() - 28, self.height() - 54
        peak = max(1, max((s[key] or 0) for key, _, _ in self.lines for s in self.samples))
        right = self.width() - 14
        for key, color, prefix in self.lines:
            values = [s[key] for s in self.samples]
            p.setPen(QColor(T.c[color]))
            text = f"{prefix}{values[-1]:.1f} {self.unit}" if values[-1] is not None else "…"
            right -= p.fontMetrics().horizontalAdvance(text)
            p.drawText(right, 24, text)
            right -= 16
            path = QPainterPath()
            for i, val in enumerate(values):
                x = 14 + (60 - len(values) + i) * w / 59
                y = 38 + h * (1 - (val or 0) / peak)
                if i == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)
            p.setPen(QPen(QColor(T.c[color]), 2.2))
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
            p.setBrush(QColor(T.c[color]))
            p.drawEllipse(QPointF(x, y), 2, 2)


class Diagnostics(QDialog):
    def __init__(self, core, parent):
        super().__init__(parent)
        self.core = core
        self.setWindowTitle("Качество связи")
        self.resize(520, 510)
        col = QVBoxLayout(self)
        col.setContentsMargins(20, 18, 20, 18)
        col.setSpacing(10)
        col.addWidget(label("Качество связи", "h2"))
        self.peers = QComboBox()
        col.addWidget(self.peers)
        self.route = label("", "hint")
        col.addWidget(self.route)
        self.charts = [Graph("Задержка", "мс", [("rtt", "link", "")]),
                       Graph("Потери при отправке", "%", [("loss", "red", "")]),
                       Graph("Трафик", "Мбит/с", [("up", "link", "↑ "), ("down", "green", "↓ ")])]
        for chart in self.charts:
            col.addWidget(chart)
        self.peers.currentIndexChanged.connect(self.refresh)
        self.timer = QTimer(self, interval=1000, timeout=self.refresh)
        self.timer.start()
        self.refresh()

    def refresh(self):
        history = self.core.mesh.history
        uid = self.peers.currentData()
        if list(history) != [self.peers.itemData(i) for i in range(self.peers.count())]:
            self.peers.blockSignals(True)
            self.peers.clear()
            for key in history:
                self.peers.addItem(self.core.name_of(key), key)
            self.peers.setCurrentIndex(max(0, self.peers.findData(uid)))
            self.peers.blockSignals(False)
        samples = list(history.get(self.peers.currentData(), ()))
        self.route.setText(("Через ретранслятор" if samples[-1]["relay"] else "Напрямую")
                           + " · Последняя минута" if samples else "Пока нет подключённых участников")
        for chart in self.charts:
            chart.samples = samples
            chart.update()

    def showEvent(self, event):
        super().showEvent(event)
        style_window(self)
