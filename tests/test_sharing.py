"""Use only synthetic video and silent sources. No desktop, microphone or network peers."""
import os
import time
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication

from marincall import appaudio, stream
from marincall.encoding import Quality, candidates
from marincall.net import Peer


def test_mix_and_limit():
    inputs = [dict(pid=n, birth=10) for n in range(1, 6)]
    assert appaudio.selection([None, *inputs[:4], inputs[0]]) == inputs[:4]
    with pytest.raises(ValueError):
        appaudio.selection(inputs)
    full = np.full(appaudio.BLOCK, 15000, dtype=np.int16)
    assert np.all(appaudio.mix([full, None, full]) == 30000)
    assert np.all(appaudio.mix([full] * 4) == 32767)
    assert np.all(appaudio.mix([-full] * 4) == -32768)
    assert not appaudio.mix([]).any()


def test_mixer_changes_levels_without_recapturing(monkeypatch):
    from threading import Event
    readers = []

    def make_reader(source, parent, warn):
        item = SimpleNamespace(stop=Event(), take=lambda: np.full(appaudio.BLOCK, 10000, np.int16))
        readers.append(item)
        return item

    monkeypatch.setattr(appaudio, "Input", make_reader)
    a = dict(pid=4, birth=10, volume=50, path="game.exe")
    b = dict(pid=6, birth=15, volume=120, path="music.exe")
    mixer = appaudio.Mixer(9, None)
    mixer.configure("apps", [a, b])
    assert np.all(mixer.take() == 17000)
    mixer.configure("apps", [dict(a, volume=0), dict(b, volume=220)])
    assert len(readers) == 2 and np.all(mixer.take() == 20000)
    mixer.configure("apps", [dict(a, birth=11)])
    assert len(readers) == 3 and all(r.stop.is_set() for r in readers[:2])
    mixer.close()
    assert readers[2].stop.is_set() and not mixer.take().any()
    assert "path" not in appaudio.selection([a])[0]


def test_audio_preset_matches_only_unique_paths():
    a = dict(pid=10, birth=101, path="C:/Game/game.exe", volume=37)
    b = dict(pid=20, birth=102, path="C:/Radio/player.exe", volume=0)
    saved = appaudio.preset([a, b])
    assert saved == [dict(path=a["path"], volume=37), dict(path=b["path"], volume=0)]
    with pytest.raises(ValueError):
        appaudio.preset([a, dict(a, pid=40)])
    chosen, absent = appaudio.restore_preset(saved, [dict(a, pid=1, birth=202, volume=100),
                                                    dict(b, path="C:/Other/player.exe")])
    assert chosen == {1: dict(a, pid=1, birth=202)} and absent == ["player.exe"]
    chosen, absent = appaudio.restore_preset(saved, [a, dict(a, pid=40), b])
    assert list(chosen) == [20] and absent == ["game.exe"] and chosen[20]["volume"] == 0


def test_preview_only_adjusts_original_targets_and_all_tiers(monkeypatch):
    sender = stream.StreamSender(None)
    low = stream.StreamSender(None)
    sender.lanes[1] = low
    for target in (sender, low):
        target.apps = [dict(pid=9, birth=11, volume=64)]
        target.audio = "apps"
    sender.change_levels([dict(pid=9, birth=15, volume=200)])
    assert low.apps == sender.apps == [dict(pid=9, birth=11, volume=64)]
    sender.change_levels([dict(pid=9, birth=11, volume=0)])
    assert low.apps == sender.apps == [dict(pid=9, birth=11, volume=0)]


def test_window_volume_and_reused_pid(monkeypatch):
    sender = stream.StreamSender(None)
    low = stream.StreamSender(None)
    sender.lanes[1] = low
    pid = os.getpid() + 1
    current = dict(pid=pid, birth=10)
    monkeypatch.setattr(stream.loopback, "available", lambda: True)
    monkeypatch.setattr(appaudio, "process", lambda _: dict(current))
    monkeypatch.setattr(appaudio, "parents", lambda: {})
    for lane in (sender, low):
        lane.source = dict(pid=pid, audio_birth=10, window_volume=57)
    sender.change_audio("app", [])
    assert sender.apps == low.apps == [dict(current, volume=57)]
    sender.change_audio("app", [dict(current, volume=15)])
    sender.change_audio("", [])
    sender.change_audio("app", [])
    assert sender.apps == low.apps == [dict(current, volume=15)]
    sender.change_audio("", [])
    current["birth"] += 1
    sender.change_audio("app", [])
    assert sender.apps == low.apps == [] and sender.audio != "system"


def test_no_implicit_system_audio(monkeypatch):
    sender = stream.StreamSender(None)
    monkeypatch.setattr(stream.loopback, "available", lambda: True)
    sender.change_audio("app", [])
    assert sender.audio != "system" and not sender.apps
    sender.change_audio("apps", [])
    assert sender.audio != "system" and not sender.apps
    item = appaudio.process(os.getpid())
    assert item
    warnings = []
    reader = appaudio.Input(dict(pid=item["pid"], birth=item["birth"] - 1), 0, warnings.append)
    reader.thread.join(1)
    assert not reader.thread.is_alive() and reader.take() is None and warnings


def test_adaptation_and_codecs():
    assert list(candidates("hevc", "auto")) == ["hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265", "libx264"]
    q = Quality()
    assert not q.update(True)
    assert q.update(True) and q.level == 1
    for _ in range(9):
        assert not q.update(False)
    assert q.update(False) and q.level == 0


def test_diagnostics_use_counter_deltas():
    stats = SimpleNamespace(udp_tx_bytes=100, udp_rx_bytes=600, udp_tx_datagrams=1, lost_packets=0)
    peer = SimpleNamespace(conn=SimpleNamespace(stats=lambda: SimpleNamespace(**vars(stats))),
                           path=lambda: dict(rtt=24, via_relay=False), last_stats=None)
    assert Peer.sample(peer, 10)["up"] == 0.0
    stats.udp_tx_bytes += 250000
    stats.udp_rx_bytes += 500000
    stats.udp_tx_datagrams += 200
    stats.lost_packets = 5
    assert Peer.sample(peer, 12) == dict(rtt=24, relay=False, up=1, down=2, loss=2.5)


@pytest.mark.parametrize("codec", ("h264", "hevc", "av1"))
def test_live_codec_and_control(codec):
    app = QCoreApplication.instance() or QCoreApplication([])
    sender = stream.StreamSender(None)
    decoder = stream.VideoDecoder()
    decoder.start()
    decoder.target = (320, 180)
    frames = []
    errors = []
    sender.stopped.connect(errors.append)
    try:
        assert sender.start(dict(kind="test"), dict(fps=24, h=180, kbps=550), "cpu", "", codec)
        proc = sender.proc
        start = time.monotonic()
        resume = None
        while time.monotonic() - start < 12 and sender.running:
            if resume and time.monotonic() >= resume:
                decoder.show_video = True
                resume = None
            app.processEvents()
            if sender._bytes and not sender.tap:
                sender.tap = decoder.feed  # a late join
            if decoder._waiting:
                image = decoder.take_frame()
                assert image.width() == 320 and image.height() == 180
                frames.append(image.width())
                if len(frames) == 2:
                    sender.change_audio("apps", [])
                    sender.quality.level = 2
                    sender._send_control()
                if len(frames) == 8:
                    decoder.show_video = False
                    resume = time.monotonic() + 0.4
                if len(frames) == 13:
                    sender.quality.level = 0
                    sender.change_audio("", [])
                if len(frames) >= 32:
                    break
            time.sleep(0.01)
        assert len(frames) >= 32, (len(frames), errors, sender._err_tail)
        assert sender.proc is proc
        assert sender.encoder_label == {"h264": "LIBX264", "hevc": "LIBX265", "av1": "LIBSVTAV1"}[codec]
    finally:
        sender.stop()
        decoder.stop()
    assert proc.poll() is not None
