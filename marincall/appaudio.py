"""Windows audio session discovery and bounded, independent loopback sources."""
import ctypes as ct
import ctypes.wintypes as wt
import os
import threading
from collections import deque
from pathlib import Path

import numpy as np

from .loopback import GUID, HRESULT, LoopbackCapture, P, _call, _check, _release

BLOCK = 960 * 2  # 20 ms, interleaved stereo
MAX_APPS = 4


def process(pid):
    """Use creation time as well as PID. Windows recycles process IDs."""
    k = ct.windll.kernel32
    k.OpenProcess.restype = wt.HANDLE
    handle = k.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        path, n = ct.create_unicode_buffer(32768), wt.DWORD(32768)
        birth = ct.c_uint64()
        rest = (ct.c_uint64 * 3)()
        if not k.QueryFullProcessImageNameW(P(handle), 0, path, ct.byref(n)):
            return None
        if not k.GetProcessTimes(P(handle), ct.byref(birth), *[ct.byref(rest, i * 8) for i in range(3)]):
            return None
        return dict(pid=pid, birth=birth.value, path=path.value, name=Path(path.value).stem)
    finally:
        k.CloseHandle(handle)


def parents():
    """Relate a browser's audio helper to its top-level window."""
    class Entry(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("uses", wt.DWORD), ("pid", wt.DWORD),
                    ("heap", ct.c_size_t), ("module", wt.DWORD), ("threads", wt.DWORD),
                    ("parent", wt.DWORD), ("priority", wt.LONG), ("flags", wt.DWORD),
                    ("exe", wt.WCHAR * 260)]

    k = ct.windll.kernel32
    k.CreateToolhelp32Snapshot.restype = wt.HANDLE
    snap = k.CreateToolhelp32Snapshot(2, 0)
    if snap == P(-1).value:
        return {}
    result = {}
    try:
        entry = Entry(size=ct.sizeof(Entry))
        ok = k.Process32FirstW(P(snap), ct.byref(entry))
        while ok:
            result[entry.pid] = entry.parent
            ok = k.Process32NextW(P(snap), ct.byref(entry))
    finally:
        k.CloseHandle(snap)
    return result


def ancestors(pid, tree):
    seen = set()
    while pid and pid not in seen:
        seen.add(pid)
        yield pid
        pid = tree.get(pid)


def applications(windows):
    """Fold background sessions into their app without offering our own process tree."""
    tree = parents()
    roots = set(windows)
    blocked = set(ancestors(os.getpid(), tree))
    active = {}
    for pid, playing in sessions().items():
        root = next((p for p in ancestors(pid, tree) if p in roots and p not in blocked), pid)
        active[root] = playing or active.get(root, False)
    return {pid: active.get(pid, False) for pid in (roots | set(active)) - blocked
            if os.getpid() not in ancestors(pid, tree)}


def _get(obj, index, *args):
    out = P()
    _check(_call(obj, index, HRESULT, (P,) * (len(args) + 1), *args, ct.byref(out)), "Audio session")
    return out


def _device_sessions(device):
    manager = sessions = None
    try:
        iid = GUID.of("77aa99a0-1bd6-484f-8bc7-2c654c9a9b6f")
        manager = _get(device, 3, ct.byref(iid), 23, None)
        sessions = _get(manager, 5)
        count = ct.c_int()
        _check(_call(sessions, 3, HRESULT, (P,), ct.byref(count)), "Session count")
        for i in range(count.value):
            ctrl = ext = meter = None
            try:
                ctrl = _get(sessions, 4, i)
                iid = GUID.of("bfb7ff88-7239-4fc9-8fa2-07c950be9c6d")
                ext = _get(ctrl, 0, ct.byref(iid))
                pid, peak = wt.DWORD(), ct.c_float()
                if _call(ext, 14, HRESULT, (P,), ct.byref(pid)) < 0 or not pid.value:
                    continue
                try:
                    iid = GUID.of("c02216f6-8c67-4b5b-9d00-d008e73e0064")
                    meter = _get(ctrl, 0, ct.byref(iid))
                    _call(meter, 3, HRESULT, (P,), ct.byref(peak))
                except OSError:
                    pass
                yield pid.value, peak.value > 0.0001
            except OSError:
                continue
            finally:
                for obj in (meter, ext, ctrl):
                    _release(obj)
    finally:
        _release(sessions)
        _release(manager)


def sessions():
    """All active render endpoints, including apps with no visible window."""
    ole = ct.windll.ole32
    initialized = ole.CoInitializeEx(None, 0) >= 0
    enum, devices = P(), None
    result = {}
    try:
        cls = GUID.of("bcde0395-e52f-467c-8e3d-c4579291692e")
        iid = GUID.of("a95664d2-9614-4f35-a746-de8db63617e6")
        _check(ole.CoCreateInstance(ct.byref(cls), None, 23, ct.byref(iid), ct.byref(enum)), "MMDevice")
        devices = _get(enum, 3, 0, 1)
        count = wt.UINT()
        _check(_call(devices, 3, HRESULT, (P,), ct.byref(count)), "Devices")
        for i in range(count.value):
            device = None
            try:
                device = _get(devices, 4, i)
                for pid, playing in _device_sessions(device):
                    result[pid] = playing or result.get(pid, False)
            except OSError:
                continue
            finally:
                _release(device)
    except OSError:
        pass
    finally:
        _release(devices)
        _release(enum)
        if initialized:
            ole.CoUninitialize()
    return result


def volume(value):
    return max(0, min(200, value)) if type(value) is int else 100


def preset(items):
    """Persist only executable paths and levels. PID and birth are session-local."""
    paths, saved = set(), []
    for app in items:
        path = app.get("path")
        if not path or os.path.normcase(path) in paths:
            raise ValueError("Для набора выберите по одному процессу каждой программы.")
        paths.add(os.path.normcase(path))
        saved.append({"path": path, "volume": volume(app.get("volume"))})
    if not 1 <= len(saved) <= MAX_APPS:
        raise ValueError("Выберите от одного до четырёх приложений.")
    return saved


def restore_preset(saved, available):
    """A missing or ambiguous match must never fall back to another program."""
    by_path = {}
    for item in available:
        if item and item.get("path"):
            by_path.setdefault(os.path.normcase(item["path"]), []).append(item)
    selected, unavailable = {}, []
    for entry in saved[:MAX_APPS]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        matches = by_path.get(os.path.normcase(entry["path"]), [])
        if len(matches) == 1:
            app = matches[0]
            selected[app["pid"]] = dict(app, volume=volume(entry.get("volume")))
        else:
            unavailable.append(Path(entry["path"]).name)
    return selected, unavailable


def selection(items):
    """Pass only process identities and levels to the capture worker."""
    unique = {}
    for item in items:
        if item and item.get("pid", 0) > 0 and item.get("birth"):
            source = dict(pid=item["pid"], birth=item["birth"])
            if "volume" in item:
                source["volume"] = volume(item["volume"])
            unique[item["pid"]] = source
    if len(unique) > MAX_APPS:
        raise ValueError("Можно выбрать до четырёх приложений")
    return list(unique.values())


def mix(blocks, levels=None):
    """Mix stereo in a wide accumulator and clip only the final sum."""
    out = np.zeros(BLOCK, np.float32)
    for i, block in enumerate(blocks):
        if block is None:
            continue
        level = levels[i] if levels is not None else 100
        if level == 100:
            out += block
        elif level:
            out += block * np.float32(level / 100)
    np.rint(out, out=out)
    return np.clip(out, -32768, 32767, out=out).astype(np.int16)


class Mixer:
    def __init__(self, parent, warn):
        self.parent, self.warn = parent, warn
        self.readers = {}
        self.levels = []

    def configure(self, mode, apps):
        sources = selection(apps) if mode in ("app", "apps") else ([mode] if mode else [])
        wanted, levels = {}, []
        for source in sources:
            is_app = isinstance(source, dict)
            key = (source["pid"], source["birth"]) if is_app else source
            levels.append(source.get("volume", 100) if is_app else 100)
            wanted[key] = self.readers.get(key) or Input(source, self.parent, self.warn)
        for key in self.readers.keys() - wanted.keys():
            self.readers[key].stop.set()
        self.readers, self.levels = wanted, levels

    def take(self):
        return mix((reader.take() for reader in self.readers.values()), self.levels)

    def close(self):
        self.configure("", [])


class Input:
    """One reader per process or device. A stalled reader cannot block another."""
    def __init__(self, source, parent, warn):
        self.source, self.parent, self.warn = source, parent, warn
        self.stop = threading.Event()
        self.blocks = deque(maxlen=6)
        self.pending = bytearray()
        self.thread = threading.Thread(target=self._run, daemon=True, name="audio-input")
        self.thread.start()

    def _push(self, data):
        self.pending.extend(data)
        while len(self.pending) >= BLOCK * 2:
            chunk = self.pending[:BLOCK * 2]
            del self.pending[:BLOCK * 2]
            self.blocks.append(np.frombuffer(chunk, np.int16))

    def _run(self):
        target = isinstance(self.source, dict)
        handle = None
        k = ct.windll.kernel32
        try:
            if not target and self.source != "system":
                return self._device()
            if target:
                pid = self.source["pid"]
                k.OpenProcess.restype = wt.HANDLE
                handle = k.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
                info = process(pid)
                if (not handle or pid == self.parent or not info
                        or info["birth"] != self.source["birth"]):
                    self.warn("Выбранная программа недоступна")
                    return
            cap = LoopbackCapture(self.source["pid"] if target else self.parent, include=target)
            try:
                cap.open()
                while not self.stop.is_set():
                    data = cap.read()
                    if handle and k.WaitForSingleObject(handle, 0) != 258:  # WAIT_TIMEOUT while alive
                        self.blocks.clear()
                        self.warn("Программа закрылась, её звук отключён")
                        break
                    if data:
                        self._push(data)
            finally:
                cap.close()
        except Exception as exc:
            if not self.stop.is_set():
                self.warn(f"Источник звука недоступен ({exc})")
        finally:
            if handle:
                k.CloseHandle(handle)

    def _device(self):
        import av
        resampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)
        with av.open(f"audio={self.source}", format="dshow", options={"audio_buffer_size": "50"}) as dev:
            for frame in dev.decode(audio=0):
                if self.stop.is_set():
                    break
                for out in resampler.resample(frame):
                    self._push(out.to_ndarray().tobytes())

    def take(self):
        try:
            return self.blocks.popleft()
        except IndexError:
            return None
