"""Encoder policy and link-driven frame budgets for screen shares."""
from fractions import Fraction


CPU = {"h264": "libx264", "hevc": "libx265", "av1": "libsvtav1"}


def candidates(codec, encoder):
    if codec not in CPU:
        codec = "h264"
    devices = ("nvenc", "qsv", "amf")
    for device in devices if encoder == "auto" else (encoder,):
        if device in devices:
            yield f"{codec}_{device}"
    yield CPU[codec]
    if codec != "h264":
        yield CPU["h264"]


def configure(ctx, name, size, fps, kbps, fmt=""):
    ctx.width, ctx.height = size
    ctx.bit_rate = int(kbps * 1000)
    ctx.time_base, ctx.framerate = Fraction(1, fps), Fraction(fps)
    ctx.gop_size = fps
    ctx.max_b_frames = 0
    ctx.pix_fmt = "yuv420p"
    opts = {"maxrate": f"{kbps}k", "bufsize": f"{kbps // 2}k"}
    if name.endswith("_nvenc"):
        if fmt in ("d3d11", "bgra", "bgr0"):
            ctx.pix_fmt = fmt
        opts.update(preset="p4", tune="ll", rc="vbr", zerolatency="1")
    elif name.endswith("_qsv"):
        ctx.pix_fmt = "nv12"
        opts.update(preset="veryfast", async_depth="1")
    elif name.endswith("_amf"):
        ctx.pix_fmt = "nv12"
        opts.update(usage="lowlatency", quality="speed")
    elif name == "libsvtav1":
        opts.update(preset="10", **{"svtav1-params": "lp=3:pred-struct=1"})
    elif name == "libx265":
        opts.update(preset="ultrafast", tune="zerolatency",
                    **{"x265-params": "log-level=error:pools=3:repeat-headers=1"})
    else:
        opts.update(preset="superfast" if fps >= 60 else "veryfast", tune="zerolatency")
    ctx.options = opts


def choose(cfg):
    """Probe the real runtime. A compiled-in codec can lack a usable driver/session."""
    import av
    for name in candidates(cfg.get("codec", "h264"), cfg["encoder"]):
        if name == "libx264":
            return name
        try:
            ctx = av.CodecContext.create(name, "w")
            configure(ctx, name, (640, 360), 30, 1200)
            ctx.open()
            return name
        except (ValueError, RuntimeError, av.error.FFmpegError, OSError):
            continue
    return "libx264"


class Quality:
    """One encoder shared by all viewers. Reduce quickly, recover cautiously."""
    def __init__(self):
        self.level = self.good = self.bad = 0

    def update(self, congested):
        self.bad = self.bad + 1 if congested else 0
        self.good = 0 if congested else self.good + 1
        if self.bad >= 2 and self.level < 3:
            self.level += 1
        elif self.good >= 10 and self.level:
            self.level -= 1
        else:
            return False
        self.bad = self.good = 0
        return True
