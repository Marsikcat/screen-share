"""Ephemeral co-watching. The host orders commands; participants play local attachments."""
import math
import secrets
import time

from PySide6.QtCore import QObject, Signal

from .video import is_video

REACTIONS = ("👍", "❤️", "😂", "😮", "👏")
MAX_QUEUE = 24


def seconds(val):
    if type(val) in (float, int) and 0 <= val <= 86400 and math.isfinite(val):
        return float(val)
    return None


class Party(QObject):
    changed = Signal()
    offers_changed = Signal()
    reaction = Signal(str, str)

    def __init__(self, core):
        super().__init__()
        self.core = core
        self.offers = {}     # (channel, host) -> (session id, last advertisement)
        self.host = self.sid = self.cid = None
        self.queue = []
        self.members = set()
        self.shared = self.playing = False
        self.anchor = (0, 0)
        self.last = self.sent = 0
        self.recent = {}

    @property
    def owner(self):
        return self.host == self.core.me

    @property
    def controls(self):
        return self.owner or self.shared

    def position(self):
        pos, start = self.anchor
        return pos + (time.monotonic() - start if self.playing else 0)

    def _anchor(self, pos, play):
        self.anchor = (pos, time.monotonic())
        self.playing = play

    def resolve(self, ref):
        if not isinstance(ref, (list, tuple)) or len(ref) != 2 or not all(isinstance(s, str) for s in ref):
            return None
        mid, fid = ref
        store = self.core.store_for(self.cid)
        msg = store.msg_by_id.get(mid)
        if not msg or mid in store.deleted or msg["ch"] != self.cid:
            return None
        for meta in msg["files"]:
            if meta["id"] == fid and is_video(meta):
                return msg, meta

    def _send(self, uid, op, **data):
        if self.cid in getattr(self.core, "private", {}) and not self.core.store.accessible(self.cid, uid):
            return
        if self.cid.startswith("dm:") and self.core.dm_peer.get(self.cid) != uid:
            return
        self.core.mesh.send(uid, dict(t="party", op=op, sid=self.sid, ch=self.cid, **data))

    def _announce(self, op="offer"):
        for uid in list(self.core.mesh.peers_map):
            self._send(uid, op)

    def _sync(self):
        if self.owner:
            for uid in list(self.members):
                self._send(uid, "state", queue=list(self.queue), pos=self.position(), play=self.playing,
                           shared=self.shared, count=len(self.members) + 1)
        self.changed.emit()

    def start(self, cid, ref, pos=0.0):
        self.leave()
        self.cid = cid
        if not self.resolve(ref):
            self.cid = None
            return
        self.host, self.sid = self.core.me, secrets.token_hex(12)
        self.queue = [ref]
        self.count = 1
        self._anchor(pos, False)
        self._announce()
        self.changed.emit()

    def join(self, cid, uid):
        offer = self.offers.get((cid, uid))
        if not offer:
            return
        self.leave()
        self.cid, self.host, self.sid = cid, uid, offer[0]
        self.count = 1
        self.last = time.monotonic()
        self._send(uid, "join")
        self.changed.emit()

    def leave(self):
        if not self.host:
            return
        if self.owner:
            self._announce("end")
        else:
            self._send(self.host, "leave")
        self.host = self.cid = self.sid = None
        self.members.clear()
        self.queue = []
        self.shared = self.playing = False
        self.recent.clear()
        self.changed.emit()

    def command(self, op, value=None, sender=None):
        if not self.host or not self.queue:
            return
        if not self.owner:
            if self.controls or op == "react":
                self._send(self.host, "command", action=op, value=value)
            return
        if op == "react":
            if value not in REACTIONS:
                return
            uid = sender or self.core.me
            for other in list(self.members):
                self._send(other, "reaction", author=uid, emoji=value)
            self.reaction.emit(uid, value)
            return
        if sender and not self.shared:
            return
        if op == "permissions" and not sender:
            self.shared = bool(value)
        elif op == "toggle":
            self._anchor(self.position(), not self.playing)
        elif op == "seek" and seconds(value) is not None:
            self._anchor(value, self.playing)
        elif op == "add" and len(self.queue) < MAX_QUEUE and self.resolve(value) and value not in self.queue:
            self.queue.append(value)
        elif op == "next":
            if len(self.queue) > 1:
                self.queue.pop(0)
                self._anchor(0, True)
            else:
                self._anchor(0, False)
        elif op == "remove" and type(value) is int and 0 < value < len(self.queue):
            self.queue.pop(value)
        else:
            return
        self._sync()

    def receive(self, uid, msg):
        cid, sid, op = msg.get("ch"), msg.get("sid"), msg.get("op")
        if not isinstance(cid, str) or not isinstance(sid, str) or not 1 <= len(sid) <= 48:
            return
        channel = self.core.channel(cid)
        if not channel or channel["kind"] not in ("text", "dm"):
            return
        if cid in getattr(self.core, "private", {}) and not self.core.store.accessible(cid, uid):
            return
        if cid.startswith("dm:") and self.core.dm_peer.get(cid) != uid:
            return
        now = time.monotonic()
        if op == "offer":
            old = self.offers.get((cid, uid))
            self.offers[cid, uid] = sid, now
            if not old or old[0] != sid:
                self.offers_changed.emit()
            if uid == self.host and sid == self.sid and cid == self.cid and now - self.last > 3:
                self._send(uid, "join")
            return
        if op == "end" and self.offers.get((cid, uid), (None,))[0] == sid:
            del self.offers[cid, uid]
            self.offers_changed.emit()
        if cid != self.cid or sid != self.sid:
            return
        if self.owner:
            if op in ("join", "leave"):
                (self.members.add if op == "join" else self.members.discard)(uid)
                self.count = 1 + len(self.members)
                self._sync()
            elif uid in self.members and op == "command":
                if now - self.recent.get(uid, 0) >= 0.1:
                    self.recent[uid] = now
                    self.command(msg.get("action"), msg.get("value"), uid)
        elif uid == self.host:
            if op == "end":
                self.leave()
            elif op == "state":
                queue, pos, count = msg.get("queue"), seconds(msg.get("pos")), msg.get("count")
                if not isinstance(queue, list) or not 0 < len(queue) <= MAX_QUEUE or pos is None:
                    return
                if not all(self.resolve(ref) for ref in queue) or type(count) is not int:
                    return
                self.queue, self.last, self.count = queue, now, max(1, min(999, count))
                self.shared = msg.get("shared") is True
                play = msg.get("play") is True
                stats = self.core.mesh.history.get(uid)
                lag = min(0.5, (stats[-1]["rtt"] or 0) / 2000) if stats else 0
                self._anchor(pos + lag if play else pos, play)
                self.changed.emit()
            elif op == "reaction" and msg.get("emoji") in REACTIONS and isinstance(msg.get("author"), str):
                self.reaction.emit(msg["author"][:64], msg["emoji"])

    def tick(self):
        now = time.monotonic()
        for key, (_, when) in list(self.offers.items()):
            if now - when > 12:
                del self.offers[key]
                self.offers_changed.emit()
        if not self.host:
            return
        if not self.core.channel(self.cid) or (not self.owner and now - self.last > 15):
            self.leave()
        elif self.owner and now - self.sent >= 2:
            self.sent = now
            self.members.intersection_update(self.core.mesh.peers_map)
            self.count = 1 + len(self.members)
            previous = self.queue[0]
            self.queue = [ref for ref in self.queue if self.resolve(ref)]
            if not self.queue:
                self.leave()
                return
            if previous != self.queue[0]:
                self._anchor(0, False)
            self._announce()
            self._sync()
