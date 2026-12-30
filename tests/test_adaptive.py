"""Check that a congested viewer doesn't change another viewer's transport or encoder."""
import time
from types import SimpleNamespace

from PySide6.QtCore import QCoreApplication

from marincall.stream import StreamSender


class Pipe:
    def __init__(self):
        self.size = self.dropped = self.total = 0
        self.closed = self.failed = False
        self.started = time.monotonic()

    def push(self, data):
        self.total += len(data)

    def close(self):
        self.closed = True


def test_separate_quality_workers():
    app = QCoreApplication.instance() or QCoreApplication([])
    mesh = SimpleNamespace(history={}, open_stream=lambda *a, **k: Pipe(), send=lambda *a: True)
    sender = StreamSender(mesh)
    mesh.history["slow"] = [{"rtt": 380}]
    try:
        assert sender.start({"kind": "test"}, {"h": 432, "fps": 24, "kbps": 1200}, "cpu", "")
        sender.set_viewers(["slow", "fast"])
        fast = sender.outs["fast"]
        for _ in range(4):
            sender.heal()
        assert sender.assigned == {"slow": 2, "fast": 0}
        second = sender.lanes[2]
        assert second._preset["h"] == 360
        assert second._preset["fps"] == 20
        proc = second.proc
        end = time.monotonic() + 8
        while not (fast.total and second.outs["slow"].total) and time.monotonic() < end:
            app.processEvents()
            time.sleep(.025)
        assert fast.total and second.outs["slow"].total
        assert sender.outs["fast"] is fast and not fast.closed
        assert sender.quality.level == 0
        sender.set_paused(True)
        assert sender.paused and second.paused
        assert sender._video_source()["kind"] == second._video_source()["kind"] == "pause"
        sender.switch({"kind": "camera_test"}, "")
        assert not sender.paused and not second.paused and second.proc is proc
        assert sender.outs["fast"] is fast and not fast.closed
        assert second.source["kind"] == "camera_test"
        sender.change_audio("", [])
        assert second.audio == ""
        sender.caps["fast"] = 2
        sender.set_viewers(["slow", "fast"])
        assert len(sender.lanes) == 1 and len(second.outs) == 2
        sender.set_viewers([])
        assert proc.poll() is not None
        assert not sender.lanes
    finally:
        sender.stop()
