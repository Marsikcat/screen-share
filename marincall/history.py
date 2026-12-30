"""Rebuildable byte offsets for append-only JSONL history. The logs stay authoritative."""
from collections import OrderedDict
from collections.abc import Mapping
import hashlib
import json
import os
import threading

INDEX_AFTER = 128 * 1024
CACHE_ROWS = 128
FIELDS = ("id", "author", "ch", "ts", "reply", "text", "files")


class Message(Mapping):
    """Metadata for sorting, unread counts and reply links. Bodies are fetched on demand."""
    __slots__ = ("log", "offset", "id", "author", "ch", "ts", "reply", "flags")

    def __init__(self, log, offset, mid, author, ch, ts, reply, flags):
        self.log, self.offset, self.id, self.author = log, offset, mid, author
        self.ch, self.ts, self.reply, self.flags = ch, ts, reply, flags

    def __getitem__(self, key):
        if key == "files" and not self.flags & 1:
            return []
        if key in ("text", "files"):
            return self.log.read(self.offset, self.id)[key]
        if key in FIELDS:
            return getattr(self, key)
        raise KeyError(key)

    def __iter__(self):
        return iter(FIELDS)

    def __len__(self):
        return len(FIELDS)


class Events(Mapping):
    def __init__(self):
        self.rows = {}

    def __iter__(self):
        return iter(self.rows)

    def __len__(self):
        return len(self.rows)

    def __contains__(self, key):
        return key in self.rows

    def __getitem__(self, key):
        row = self.rows[key]
        return row.log.read(row.offset, key) if isinstance(row, Message) else row

    def metadata(self):
        return (ev for ev in self.rows.values() if not isinstance(ev, Message))


def _digest(stream, size):
    stream.seek(0)
    digest = hashlib.sha256()
    while size:
        block = stream.read(min(size, 1024 * 1024))
        if not block:
            raise OSError("history truncated")
        digest.update(block)
        size -= len(block)
    return digest.hexdigest()


class History:
    def __init__(self, path, suffix, decode):
        self.path, self.suffix, self.decode = path, suffix, decode
        self.index = path.with_suffix(".idx")
        self.cache = OrderedDict()
        self.lock = threading.Lock()
        self.reader = None

    def read(self, offset, mid):
        with self.lock:
            if offset in self.cache:
                self.cache.move_to_end(offset)
                return self.cache[offset]
            if self.reader is None:
                self.reader = self.path.open("rb")
            self.reader.seek(offset)
            event = self.decode(self.reader.readline())
            if not event or event["id"] != mid or event["k"] != "msg":
                raise ValueError("History changed on disk")
            self.cache[offset] = event
            if len(self.cache) > CACHE_ROWS:
                self.cache.popitem(last=False)
            return event

    def close(self):
        with self.lock:
            if self.reader:
                self.reader.close()
                self.reader = None
            self.cache.clear()

    def _restore(self, stream, size):
        try:
            checksum, data = self.index.read_bytes().split(b"\n", 1)
            if hashlib.sha256(data).hexdigest().encode() != checksum:
                return None
            version, suffix, end, digest, strings, rows = json.loads(data)
            if (version == 1 and suffix == self.suffix and 0 < end <= size
                    and _digest(stream, end) == digest):
                return end, strings, rows
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            pass
        return None

    def _save(self, stream, size, strings, rows):
        tmp = self.index.with_suffix(".idx.tmp")
        try:
            data = json.dumps([1, self.suffix, size, _digest(stream, size), strings, rows],
                              separators=(",", ":")).encode()
            tmp.write_bytes(hashlib.sha256(data).hexdigest().encode() + b"\n" + data)
            os.replace(tmp, self.index)
        except OSError:
            pass  # read-only folders and unavailable caches still work

    def entries(self):
        with self.path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            end, strings, rows = self._restore(stream, size) or (0, [], [])
            for row in rows:
                offset = row[0]
                if len(row) == 1:
                    # Always read decisions, edits etc. from their original events.
                    stream.seek(offset)
                    if event := self.decode(stream.readline()):
                        yield event, None
                else:
                    _, ai, seq, ts, ci, reply, flags = row
                    uid = strings[ai]
                    yield dict(id=f"{uid}:{seq}{self.suffix}", a=uid, s=seq, ts=ts,
                               k="msg", ch=strings[ci], reply=reply), (self, offset, flags)
            if end == size:
                return
            ids = {s: i for i, s in enumerate(strings)}
            stream.seek(end)
            while stream.tell() < size:
                offset = stream.tell()
                line = stream.readline()
                if not line:
                    return
                ev = self.decode(line)
                if ev and ev["k"] == "msg":
                    ai = ids.setdefault(ev["a"], len(ids))
                    ci = ids.setdefault(ev["ch"], len(ids))
                    flags = self.flags(ev)
                    rows.append((offset, ai, ev["s"], ev["ts"], ci, ev["reply"], flags))
                    yield ev, (self, offset, flags)
                elif ev:
                    rows.append((offset,))
                    yield ev, None
            if line.endswith(b"\n"):
                self._save(stream, size, list(ids), rows)

    @staticmethod
    def flags(ev):
        return int(bool(ev["files"])) | (2 if "@" in ev["text"] else 0)
