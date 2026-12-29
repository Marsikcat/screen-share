"""Byte-limited pixmap caches and a read-only working set counter for the main process."""
from collections import OrderedDict
import ctypes as ct
import sys

MB = 1024 * 1024


class ImageCache:
    def __init__(self, budget):
        self.items = OrderedDict()
        self.limit, self.used = budget, 0

    def get(self, key):
        item = self.items.get(key)
        if item:
            self.items.move_to_end(key)
            return item[0]

    def __setitem__(self, key, image):
        size = image.width() * image.height() * max(1, (image.depth() + 7) // 8)
        previous = self.items.pop(key, None)
        if previous:
            self.used -= previous[1]
        if 0 < size <= self.limit:
            self.items[key] = image, size
            self.used += size
            self.resize(self.limit)

    def resize(self, budget):
        self.limit = budget
        while self.used > budget and self.items:
            self.used -= self.items.popitem(last=False)[1][1]

    def clear(self):
        self.items.clear()
        self.used = 0


avatars = ImageCache(12 * MB)
thumbnails = ImageCache(52 * MB)
economy = False
hidden = False


def configure(game, background):
    global economy, hidden
    economy, hidden = game, background
    avatars.resize((2 if background else 4 if game else 12) * MB)
    thumbnails.resize((6 if background else 12 if game else 52) * MB)


def working_set():
    if sys.platform != "win32":
        return None

    class Counters(ct.Structure):
        _fields_ = [("cb", ct.c_uint32), ("faults", ct.c_uint32), ("peak", ct.c_size_t),
                    ("working", ct.c_size_t), ("other", ct.c_size_t * 6)]

    counters = Counters()
    counters.cb = ct.sizeof(counters)
    if ct.windll.psapi.GetProcessMemoryInfo(ct.c_void_p(-1), ct.byref(counters), counters.cb):
        return counters.working
