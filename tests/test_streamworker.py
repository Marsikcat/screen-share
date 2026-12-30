"""The screen-share encoder process: a test pattern and a tone in, MPEG-TS with both out."""
import io
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import av

ROOT = Path(__file__).resolve().parent.parent


def test_worker_streams_video_and_sound():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(30)
    cfg = {"source": {"kind": "test", "label": "test", "height": 720}, "fps": 30, "height": 720,
           "kbps": 2000, "encoder": "x264", "audio": "test",
           "port": listener.getsockname()[1], "parent_pid": 0}
    proc = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--stream-worker", json.dumps(cfg)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        conn, _ = listener.accept()
        data = bytearray()
        t0 = time.time()
        while time.time() - t0 < 3:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        conn.close()                                   # the app stops the share
        assert proc.wait(timeout=15) == 0              # …and the worker leaves on its own
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.stderr.read().decode("utf-8", "replace").startswith("OK 1280x720 libx264")

    container = av.open(io.BytesIO(bytes(data)), format="mpegts")
    assert sorted(s.type for s in container.streams) == ["audio", "video"]
    frames = samples = 0
    for packet in container.demux():
        if packet.size:
            for frame in packet.decode():
                if packet.stream.type == "video":
                    frames += 1
                else:
                    samples += frame.samples
    assert frames >= 45                                # ~3 s at 30 fps, paced like a live screen
    assert abs(samples / 48000 - frames / 30) < 0.5   # sound keeps up with the picture


def test_source_switch_and_pause():
    """Only synthetic inputs. Decode the same transport before, during and after a pause."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(20)
    cfg = dict(source=dict(kind="test"), fps=20, height=360, kbps=1100, encoder="x264",
               audio="test", port=listener.getsockname()[1], parent_pid=0, control=True, switchable=True)
    proc = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--stream-worker", json.dumps(cfg)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    data = bytearray()
    try:
        conn, _ = listener.accept()
        conn.settimeout(7)
        with conn:
            def capture(seconds):
                until = time.monotonic() + seconds
                while time.monotonic() < until:
                    block = conn.recv(65536)
                    assert block
                    data.extend(block)

            capture(1)
            conn.sendall(b'{"source":{"kind":"pause"}}\n')
            capture(1.7)
            conn.sendall(b'{"source":{"kind":"camera_test"}}\n')
            capture(1.5)
            conn.shutdown(socket.SHUT_RDWR)
        assert proc.wait(timeout=10) == 0
    finally:
        listener.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    report = proc.stderr.read().decode("utf-8", "replace")
    assert report.startswith("OK ") and "PAUSE " not in report, report
    pictures, samples = [], []
    with av.open(io.BytesIO(data), format="mpegts") as container:
        for frame in container.decode():
            if isinstance(frame, av.VideoFrame):
                pic = frame.to_ndarray(format="rgb24")
                assert pic.shape == (360, 640, 3)
                card = pic[180, 310].min() > 200 and pic[12, 12].max() < 60
                pictures.append((frame.time, card))
            else:
                samples.append((frame.time, abs(frame.to_ndarray()).max()))
    paused = [t for t, card in pictures if card]
    assert len(paused) >= 4
    assert all(yes for t, yes in pictures if min(paused) <= t <= max(paused))
    assert pictures[0][0] < min(paused)-.4 and pictures[-1][0] > max(paused)+.5
    assert all(t1 < t2 for (t1, _), (t2, _) in zip(pictures, pictures[1:]))
    quiet = [v for t, v in samples if min(paused)+.18 < t < max(paused)-.1]
    assert quiet and max(quiet) < .001
    assert max(v for t, v in samples if t > max(paused)+.3) > .01
