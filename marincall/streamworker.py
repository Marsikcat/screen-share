"""
The screen-share encoder, in a process of its own: `MarinCall.exe --stream-worker <json>`.

FFmpeg's own libraries do the work through PyAV — no ffmpeg.exe ships any more:
DXGI desktop duplication (ddagrab) hands D3D11 frames straight to NVENC on the GPU;
windows and scaled shares go through system memory. Sound sources can be switched
while streaming: system, up to four process trees, a DirectShow device or silence. The MPEG-TS goes to
a loopback TCP socket the app reads and relays to the viewers.

The same worker sends a webcam (`camera`): DirectShow video, small and steady.

A separate process keeps the encoder away from the app's voice and UI threads, and the
app ties it to its own lifetime (a job object), so it never outlives MarinCall.
"""

import ctypes
import json
import socket
import sys
import threading
import time
from fractions import Fraction

SR = 48000


def _say(text):
    """A line for the app (stderr) — works in the windowed exe too, which has no sys.stderr."""
    data = (text.replace("\n", " ") + "\n").encode("utf-8", "replace")
    try:
        k32 = ctypes.windll.kernel32
        k32.GetStdHandle.restype = ctypes.c_void_p
        handle = k32.GetStdHandle(-12)
        written = ctypes.c_ulong()
        k32.WriteFile(ctypes.c_void_p(handle), data, len(data), ctypes.byref(written), None)
    except Exception:
        pass


class _Sink:
    """PyAV writes the muxed stream here; a broken socket means the app is gone — stop."""

    def __init__(self, sock):
        self.sock = sock

    def write(self, data):
        self.sock.sendall(data)
        return len(data)


def _even(n):
    return max(2, int(n) // 2 * 2)


class _WindowInput:
    """A window through Windows.Graphics.Capture, shaped like a PyAV input for the loop below:
    decode() yields BGRA frames, already paced to the frame rate."""

    def __init__(self, hwnd, fps, stopping):
        from . import wgc
        self._frames = wgc.frames(hwnd, fps, stopping)
        self._first = next(self._frames)       # fails here (OSError) if this capture can't start

    def decode(self, video=0):
        import av
        if self._first is not None:
            first, self._first = self._first, None
            yield av.VideoFrame.from_ndarray(first, format="bgra")
        for img in self._frames:
            yield av.VideoFrame.from_ndarray(img, format="bgra")

    def close(self):
        self._frames.close()


class _Curtain:
    """A synthetic pause card. No desktop, no retained frame and no audio input."""
    def __init__(self, size):
        import numpy as np
        # The encoder scales this static graphic to the original output size.
        scale = min(1.0, 960 / max(size))
        w, h = (_even(n * scale) for n in size)
        y, x = np.ogrid[:h, :w]
        x, y = (x - w / 2) / min(size), (y - h / 2) / min(size)
        radius = x*x + y*y
        card = np.empty((h, w, 4), np.uint8)
        card[:] = (43, 29, 18, 255)
        card[radius < .024] = (79, 49, 29, 255)
        card[radius < .015] = (214, 98, 53, 255)
        card[(abs(abs(x) - .032) < .016) & (abs(y) < .057)] = 255
        self.card = card

    def decode(self, video=0):
        import av
        while True:
            yield av.VideoFrame.from_ndarray(self.card, format="bgra")

    def close(self):
        pass


class Worker:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()         # one muxer, two threads
        self.stopping = threading.Event()
        self.out = self.video = self.audio = None
        self.t0 = 0.0
        self.level = 0
        self.requested = cfg["source"]
        self.failed_source = None
        self.inputs = (cfg.get("audio", ""), cfg.get("apps", []))

    def _commands(self, sock):
        try:
            with sock.makefile("rb") as control:
                while line := control.readline(65536):
                    msg = json.loads(line)
                    if self.cfg.get("switchable") and "source" in msg:
                        self.requested = msg["source"]
                    if "audio" in msg:
                        self.inputs = (msg["audio"], msg.get("apps", []))
                    if "level" in msg:
                        self.level = max(0, min(3, int(msg["level"])))
        finally:
            self.stopping.set()

    # ── inputs ──────────────────────────────────────────────────────
    def _open_video(self):
        import av
        src, fps, nvenc = self.cfg["source"], self.cfg["fps"], self.name.endswith("_nvenc")
        target = self.cfg.get("height")
        if src["kind"] == "pause":
            return _Curtain(getattr(self, "size", (1280, 720)))
        if src["kind"] == "test":                       # tools/screens.py: no real screen involved
            return av.open(f"testsrc2=s=1280x720:r={fps}", format="lavfi")
        if src["kind"] == "camera_test":                # …and no real webcam
            return av.open(f"testsrc=s=640x360:r={fps}", format="lavfi")
        if src["kind"] == "camera":
            # webcams offer a handful of modes: try the usual good ones, then whatever it gives
            last = None
            for mode in ({"video_size": "1280x720", "framerate": str(fps)},
                         {"video_size": "640x480", "framerate": str(fps)}, {}):
                try:
                    return av.open(f"video={src['device']}", format="dshow",
                                   options={**mode, "rtbufsize": "64M"})
                except av.error.FFmpegError as e:
                    last = e
            raise last
        if src["kind"] == "monitor" and src.get("dxgi") is not None:
            graph = f"ddagrab=output_idx={src['dxgi']}:framerate={fps}:draw_mouse=1"
            scale = target if target and src.get("height", 0) > target else None
            if scale or not nvenc or self.video is not None:                       # otherwise the frames never leave the GPU
                graph += ",hwdownload,format=bgra"
                if scale:
                    graph += f",scale=-2:{scale}:flags=bicubic"
            return av.open(graph, format="lavfi")
        opts = {"framerate": str(fps), "draw_mouse": "1"}
        if src["kind"] == "monitor":
            opts.update(offset_x=str(src["left"]), offset_y=str(src["top"]),
                        video_size=f"{src['width']}x{src['height']}")
            return av.open("desktop", format="gdigrab", options=opts)
        if src.get("hwnd"):
            if src.get("pid"):
                from .appaudio import process
                pid = ctypes.c_ulong()
                ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(src["hwnd"]), ctypes.byref(pid))
                birth = src.get("audio_birth")
                if pid.value != src["pid"] or (birth and (process(pid.value) or {}).get("birth") != birth):
                    raise OSError("Выбранное окно больше недоступно")
            # by the window itself, not its title (a browser changes it with every tab), and with
            # what games and hardware-accelerated windows really draw, even when covered
            try:
                return _WindowInput(src["hwnd"], fps, self.stopping)
            except OSError as e:
                _say(f"INFO захват окна через GDI ({e})")
            return av.open(f"hwnd={int(src['hwnd'])}", format="gdigrab", options=opts)
        return av.open(f"title={src['title']}", format="gdigrab", options=opts)

    def _add_video(self, frame):
        cfg, fps = self.cfg, self.cfg["fps"]
        from .encoding import configure
        w, h = frame.width, frame.height
        target = cfg.get("height")
        if cfg["source"]["kind"] == "pause" and target:
            # A quality tier can start while paused. Do not lock it to the card's dimensions.
            w, h = target * 16 / 9, target
        if frame.format.name != "d3d11" and target and h > target:
            w, h = w * target / h, target
        self.size = (_even(w), _even(h))
        vs = self.out.add_stream(self.name, rate=fps)
        configure(vs.codec_context, self.name, self.size, fps, cfg["kbps"], frame.format.name)
        vs.codec_context.open()
        self.video = vs

    def _add_audio(self):
        a = self.out.add_stream("aac", rate=SR)
        a.codec_context.layout = "stereo"
        a.codec_context.bit_rate = 160_000
        self.audio = a

    # ── muxing ──────────────────────────────────────────────────────
    def _mux(self, packets):
        with self.lock:
            for p in packets:
                self.out.mux(p)

    def _pictures(self, vin, first):
        """Replace only the input. The output clock, audio track and TS muxer stay alive."""
        source = self.cfg["source"]
        iterator = vin.decode(video=0)
        tick = self.t0
        changed = True
        try:
            while not self.stopping.is_set():
                request = self.requested
                if request != source:
                    if hasattr(vin, "close"):
                        vin.close()
                    source = self.cfg["source"] = request
                    first = None
                    changed = True
                    vin = None
                try:
                    if vin is None:
                        vin = self._open_video()
                        iterator = vin.decode(video=0)
                    frame = first if first is not None else next(iterator)
                    first = None
                except Exception as exc:
                    if self.stopping.is_set():
                        return
                    if source != self.requested:
                        continue
                    if not self.cfg.get("switchable") or source["kind"] == "pause":
                        raise
                    if hasattr(vin, "close"):
                        vin.close()
                    self.failed_source = source
                    _say(f"PAUSE Источник недоступен. Показ на паузе ({exc})")
                    vin = _Curtain(self.size)
                    iterator = vin.decode()
                    changed = True
                    continue
                paused = source["kind"] == "pause" or source == self.failed_source
                if paused:
                    if not changed:
                        self.stopping.wait(.18)
                elif source["kind"] in ("test", "camera_test"):
                    now = time.perf_counter()
                    if changed:
                        tick = now
                    self.stopping.wait(max(0, tick - now))
                    tick += 1 / self.cfg["fps"]
                if source != self.requested:
                    continue
                yield frame, changed, paused
                changed = False
        finally:
            if hasattr(vin, "close"):
                vin.close()

    def _video_loop(self, vin, first):
        from av.video.reformatter import VideoReformatter
        vs, fps = self.video, self.cfg["fps"]
        reformat = VideoReformatter()
        import av
        from .encoding import configure
        last = encoded = -1
        ctx, level, quiet = vs.codec_context, 0, 0
        key = -fps
        base = vs.codec_context
        for frame, changed, paused in self._pictures(vin, first):
            if changed:
                key, quiet, encoded, level = -fps, 0, -1, -1
                if base.pix_fmt == "d3d11" and frame.format.name != "d3d11":
                    # The original zero-copy surface belongs to the old monitor.
                    # Keep the codec and timebase, but accept frames from system RAM.
                    from .encoding import CPU
                    for name in (self.name, CPU[self.name.split("_")[0]]):
                        try:
                            new = av.CodecContext.create(name, "w")
                            configure(new, name, self.size, fps, self.cfg["kbps"], "bgra")
                            new.open()
                            self.name, base = name, new
                            break
                        except Exception:
                            if name == CPU[self.name.split("_")[0]]:
                                raise
            # wall-clock timestamps: the sound runs on the same clock
            pts = max(last + 1, round((time.perf_counter() - self.t0) * fps))
            last = pts
            if level != self.level:
                level = self.level
                if level == 0:
                    ctx = base
                else:
                    try:
                        new = av.CodecContext.create(self.name, "w")
                        rate = int(self.cfg["kbps"] * (0.65 ** level))
                        configure(new, self.name, self.size, fps, rate, base.pix_fmt)
                        new.open()
                        ctx = new
                    except Exception:
                        # Some drivers allow only one session. Frame pacing still adapts.
                        ctx = base
                key = -fps
            stride = (1, 2, 3, 5)[level]
            if quiet >= fps and self.cfg.get("idle", True) and self.cfg["source"]["kind"] in ("window", "monitor"):
                stride = max(stride, fps // 8)
            if encoded >= 0 and pts - encoded < stride:
                continue
            encoded = pts
            # checked on every frame: a window that is resized, or a capture that changes its
            # format, must not hand the encoder a picture of another size (that ends the stream)
            if (not paused and frame.format.name != "d3d11" and
                    abs(frame.width * self.size[1] - frame.height * self.size[0]) > max(self.size) * 2):
                from .wgc import _fit
                frame = av.VideoFrame.from_ndarray(_fit(frame.to_ndarray(format="bgra"), self.size[::-1]), format="bgra")
            if frame.format.name != "d3d11" and (frame.format.name != ctx.pix_fmt
                                                 or (frame.width, frame.height) != self.size):
                frame = reformat.reformat(frame, width=self.size[0], height=self.size[1],
                                          format=ctx.pix_fmt, interpolation="BICUBIC", threads=2)
            frame.pts = pts
            frame.time_base = Fraction(1, fps)
            force = pts - key >= fps
            frame.pict_type = 1 if force else 0
            if force:
                key = pts
            if self.requested != self.cfg["source"]:
                continue
            packets = ctx.encode(frame)
            for packet in packets:
                packet.stream = vs
            if packets and not force:
                quiet = quiet + stride if sum(p.size for p in packets) < 1400 else 0
            self._mux(packets)

    def _audio_loop(self):
        import av
        import numpy as np
        from .appaudio import BLOCK, Mixer
        sent = 0

        def encode(samples_s16):
            nonlocal sent
            frame = av.AudioFrame.from_ndarray(samples_s16.reshape(1, -1), format="s16", layout="stereo")
            frame.sample_rate = SR
            frame.pts = sent
            frame.time_base = Fraction(1, SR)
            sent += samples_s16.size // 2
            self._mux(self.audio.encode(frame))

        if self.cfg["audio"] != "test":
            current = None
            mixer = Mixer(self.cfg["parent_pid"], lambda msg: _say("WARN " + msg))
            silence = np.zeros(BLOCK, np.int16)
            try:
                while not self.stopping.is_set():
                    paused = self.requested["kind"] == "pause" or self.requested == self.failed_source
                    inputs = ("", []) if paused else self.inputs
                    if current != inputs:
                        current = inputs
                        mixer.configure(*current)
                    wait = self.t0 + (sent + BLOCK // 2) / SR - time.perf_counter()
                    if wait > 0:
                        self.stopping.wait(min(0.02, wait))
                        continue
                    encode(mixer.take() if mixer.readers else silence)
            finally:
                mixer.close()
        else:
            t = np.arange(SR // 50) / SR
            tone = (np.sin(2 * np.pi * 330 * t) * 3000).astype(np.int16)
            pcm = np.repeat(tone, 2)
            while not self.stopping.is_set():
                due = int((time.perf_counter() - self.t0) * SR) - sent
                if due >= len(tone):
                    encode(np.zeros_like(pcm) if self.requested["kind"] == "pause" else pcm)
                else:
                    time.sleep(0.005)

    # ── run ─────────────────────────────────────────────────────────
    def run(self):
        import av
        from .encoding import choose
        self.name = choose(self.cfg)
        sock = socket.create_connection(("127.0.0.1", self.cfg["port"]), timeout=10)
        sock.settimeout(None)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self.cfg.get("control"):
            threading.Thread(target=self._commands, args=(sock,), daemon=True).start()
        vin = self._open_video()
        first = next(vin.decode(video=0))

        def output():
            self.out = av.open(_Sink(sock), mode="w", format="mpegts",
                               options={"max_delay": "0", "flush_packets": "1"})
            self._add_video(first)

        try:
            output()
        except (ValueError, RuntimeError, av.error.FFmpegError, OSError):
            if self.name == "libx264":
                raise
            _say(f"WARN {self.name} недоступен для этого формата, выбран H.264 на процессоре")
            self.name = "libx264"
            if first.format.name == "d3d11":
                vin.close()
                vin = self._open_video()
                first = next(vin.decode(video=0))
            output()
        if self.cfg["audio"] or self.cfg.get("switchable"):
            self._add_audio()
        self.out.start_encoding()
        _say(f"OK {self.size[0]}x{self.size[1]} {self.video.codec_context.name}")
        self.t0 = time.perf_counter()
        errors = []
        thread = None
        if self.audio is not None:
            def audio_thread():
                try:
                    self._audio_loop()
                except Exception as e:
                    errors.append(e)
                    self.stopping.set()
            thread = threading.Thread(target=audio_thread, daemon=True, name="audio")
            thread.start()
        try:
            self._video_loop(vin, first)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        finally:
            self.stopping.set()
            if thread:
                thread.join(timeout=0.5)
            sock.close()
        if errors:
            raise errors[0]


def main(arg):
    try:
        Worker(json.loads(arg)).run()
    except (ConnectionError, OSError) as e:
        if isinstance(e, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return 0                                       # the app stopped the share
        _say(f"{type(e).__name__}: {e}")
        return 1
    except StopIteration:
        _say("захват экрана прекратился")
        return 1
    except Exception as e:
        if type(e).__name__ == "WindowClosed":
            _say(str(e))
            return 1
        _say(f"{type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
