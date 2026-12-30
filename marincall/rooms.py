"""Multiple live room sessions and a contact-only route on a single iroh endpoint."""
import copy
import re
import secrets

from PySide6.QtCore import QObject, Signal

from .config import DATA, DEFAULTS, Settings
from .core import Core
from .net import N0_RELAY, parse_cloud_code, parse_invite
from .store import UID_RE, display_name

DIRECT = "contacts-v1"
SCOPED = ("room", "room_secret", "known_peers", "last_channel", "last_voice", "read",
          "drafts", "dm_seen", "dm_delivered", "inbox", "channel_alerts")


class RoomSettings(Settings):
    """Keep global preferences on the original Settings, and room state in one row."""
    def __init__(self, base, row, direct=False):
        self.base, self.row, self.direct = base, row, direct
        for key in SCOPED:
            row.setdefault(key, copy.deepcopy(DEFAULTS[key]))

    def __getitem__(self, key):
        return (self.row if key in SCOPED else self.base)[key]

    def __setitem__(self, key, value):
        (self.row if key in SCOPED else self.base)[key] = value

    def get(self, key, default=None):
        return (self.row if key in SCOPED else self.base).get(key, default)

    def setdefault(self, key, default=None):
        return (self.row if key in SCOPED else self.base).setdefault(key, default)

    def __contains__(self, key):
        return key in self.row or key in self.base

    def save(self):
        if not self.direct and self.base.get("active_room") == self.room_id():
            self.base.update({key: self.row[key] for key in SCOPED})
        self.base.save()

    def room_id(self):
        return DIRECT if self.direct else super().room_id()

    def room_dir(self):
        if self.direct:
            folder = DATA / "contacts"
            folder.mkdir(parents=True, exist_ok=True)
            return folder
        if self.row.get("unique_folder") and not self.room_closed():
            folder = DATA / "rooms" / ("open-" + self.room_id())
            folder.mkdir(parents=True, exist_ok=True)
            return folder
        return super().room_dir()


class Rooms(QObject):
    changed = Signal()
    switched = Signal(object)
    added = Signal(object)
    call_changed = Signal(object)
    audio_changed = Signal()

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.running = False
        self.all = {}
        self.direct = self._add(RoomSettings(base, base.setdefault("direct", {"room": "Друзья"}), True))
        if not base["rooms"]:
            row = {k: base[k] for k in SCOPED}
            base["rooms"][base.room_id()] = row
            base["legacy_room_id"] = base.room_id()
        for row in list(base["rooms"].values()):
            self._add(RoomSettings(base, row))
        self.active = self.all.get(base["active_room"]) or next(c for c in self.all.values() if not c.direct)
        base["active_room"] = self.active.s.room_id()
        self.active.s.save()

    def _add(self, settings):
        core = Core(settings)
        core.book = self
        core.direct = settings.direct
        if core.direct:
            core.mesh.contacts = True
        else:
            core.mesh.attach(self.direct.mesh)
        self.all[settings.room_id()] = core
        core.room_changed.connect(self.changed)
        core.read_changed.connect(self.changed)
        core.inbox_changed.connect(self.changed)
        core.message_added.connect(self._message)
        self.added.emit(core)
        if self.running:
            core.start(background=True)
        return core

    def _message(self, *args):
        self.changed.emit()

    def start(self):
        self.running = True
        for c in self.all.values():
            c.start(background=c is not self.active)

    def shutdown(self):
        self.running = False
        for c in self.all.values():
            c.end_call()
            c.cloud.closing()
        for c in reversed(list(self.all.values())):
            c.shutdown()

    def talking(self):
        return next((c for c in self.all.values() if c.my_voice), None)

    def activate(self, core):
        if core is self.active:
            return
        old = self.active
        old.party.leave()
        old.preview.paused = True
        old.cameras.set_visible(False)
        old.viewer.show_video = False
        if self.running:
            if not old.my_voice:
                old.voice.shutdown()
            if not core.voice.running:
                core.voice.start()
        self.active = core
        for c in (old, core):
            if c.cloud.directory:
                c.cloud.directory.background = c is not core
        if core.cloud.directory:
            core.cloud.dirty()
        self.base["active_room"] = core.s.room_id()
        core.s.save()
        self.switched.emit(core)
        self.changed.emit()

    def enter(self, name, secret="", peer=None):
        name = " ".join(name.split())[:32]
        if not name:
            raise ValueError("Введите название комнаты")
        s = RoomSettings(self.base, {"room": name, "room_secret": secret})
        rid = s.room_id()
        if rid not in self.all:
            if not secret and rid != self.base.get("legacy_room_id"):
                # The old sanitized filename can be shared by different open room names.
                # Preserve the old directory for the original room only.
                s.row["unique_folder"] = True
            self.base["rooms"][rid] = s.row
            self._add(s)
        c = self.all[rid]
        if peer:
            c._remember(peer["id"], peer)
            c.mesh.dial(peer["id"], peer.get("relay"), peer.get("addrs") or [])
        self.activate(c)
        c.cloud.dirty()
        c.s.save()
        return c

    def join(self, code):
        if code.strip().startswith("mc-"):
            from .firebase import project
            if not self.base["firebase_enabled"] or self.base["network_mode"] != "internet" or not project(self.base):
                raise ValueError("Включите Firebase в настройках сети")
            return self.enter("Комната друга", parse_cloud_code(code))
        inv = parse_invite(code)
        if inv["peer"]["id"] == self.base.uid:
            raise ValueError("Это ваше собственное приглашение")
        return self.enter(inv["room"] or "Комната друга", inv["secret"] or "", inv["peer"])

    def leave(self, core):
        if core.direct or len(self.all) <= 2:
            return
        if self.active is core:
            self.activate(next(c for c in self.all.values() if c not in (core, self.direct)))
        core.end_call()
        core.leave_voice(quiet=True)
        rid = core.s.room_id()
        self.all.pop(rid)
        self.base["rooms"].pop(rid, None)
        core.shutdown()
        self.base.save()
        self.changed.emit()

    def refresh_cloud(self):
        for core in self.all.values():
            if not core.direct:
                core.cloud.start()

    def sync_profile(self, origin):
        for c in self.all.values():
            if c is not origin:
                c.sync_profile()
                c._broadcast_state()
                c.members_changed.emit()

    def unread(self, c):
        ids = [ch["id"] for ch in c.store.channel_list("text")] + [cid for _, cid in c.dm_list()]
        n = sum(c.unread(cid)[0] for cid in ids)
        if c.direct:
            n += sum(p["state"] == "incoming" for p in self.base["contacts"].values())
        return n

    def personal_id(self):
        relay = N0_RELAY.fullmatch(self.direct.mesh.my_addr.get("relay") or "")
        return self.base.uid + ("@" + relay[1] if relay else "")

    def request(self, text):
        uid, _, home = text.strip().lower().partition("@")
        if not UID_RE.fullmatch(uid) or uid == self.base.uid or uid in self.base["blocked"]:
            raise ValueError("Проверьте ID друга и список блокировок")
        if home and not re.fullmatch("[a-z0-9-]{1,63}", home):
            raise ValueError("Некорректный ID")
        known = self.base["contacts"].get(uid, {})
        if known.get("state") in ("accepted", "incoming"):
            return
        self.base["contacts"][uid] = {"state": "outgoing", "name": known.get("name", uid[:10]),
                                      "nonce": secrets.token_hex(12)}
        addr = {"relay": f"https://{home}.relay.n0.iroh.link./" if home else None}
        for c in self.all.values():
            hello = c.mesh.hello(uid)
            if hello:
                addr.update(hello.get("addr") or {})
                addr["name"] = hello.get("name")
                break
        self.direct._remember(uid, addr)
        self.direct.mesh.dial(uid, addr.get("relay") if self.base["network_mode"] == "internet" else None,
                              addr.get("addrs") or [])
        self.contact_up(uid)
        self._changed()

    def _changed(self):
        self.base.save()
        for core in self.all.values():
            core.members_changed.emit()
        self.changed.emit()

    def accepted(self, uid):
        return uid not in self.base["blocked"] and self.base["contacts"].get(uid, {}).get("state") == "accepted"

    def contact_up(self, uid):
        row = self.base["contacts"].get(uid)
        if not row:
            return
        c = self.direct
        state = row["state"]
        if state in ("outgoing", "accepted", "removed", "declined"):
            c.mesh.send(uid, {"t": "friend", "action": state, "nonce": row["nonce"]})
        if state == "accepted":
            c._send_dm_vector(uid, ask=True)
            c._send_seen(c.dm_cid(uid))
            c.mesh.send(uid, {"t": "state", "state": c.public_state(uid)})
            for fid in list(c.wanted):
                if c._private_files.get(fid) == uid:
                    c.wanted[fid].discard(uid)
                    c.request_file(fid)

    def decide(self, uid, action):
        c = self.direct
        if uid == c.me or not UID_RE.fullmatch(uid):
            return
        row = self.base["contacts"].get(uid)
        if action == "unblock":
            self.base["blocked"] = [u for u in self.base["blocked"] if u != uid]
        elif action == "block":
            if uid not in self.base["blocked"]:
                self.base["blocked"].append(uid)
            self.base["contacts"].pop(uid, None)
            self.base["friends"] = [u for u in self.base["friends"] if u != uid]
            for core in self.all.values():
                if core.call and core.call["uid"] == uid:
                    core.end_call()
                p = core.mesh.peers_map.get(uid)
                if p:
                    p.conn.close(0, b"bye")
                core.forget_peer(uid)
        elif row and (action == "removed" or
                      (row["state"] == "incoming" and action in ("accepted", "declined"))):
            if action != "accepted" and c.call and c.call["uid"] == uid:
                c.end_call()
            row["state"] = action
            if action != "accepted":
                self.base["friends"] = [u for u in self.base["friends"] if u != uid]
            self.contact_up(uid)
        self._changed()

    def friend_event(self, uid, msg):
        nonce = msg.get("nonce")
        if not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{24}", nonce) or uid in self.base["blocked"]:
            return
        c = self.direct
        rows = self.base["contacts"]
        row = rows.get(uid)
        action = msg.get("action")
        hello = c.mesh.hello(uid)
        name = display_name(str(hello.get("name") or "")[:32]) or uid[:10]
        if action == "outgoing":
            if row and row["state"] == "accepted" and row["nonce"] == nonce:
                self.contact_up(uid)
                return
            if row and row["state"] == "outgoing" and c.me < uid:
                return
            if row and row["nonce"] == nonce:
                if row["state"] in ("removed", "declined"):
                    self.contact_up(uid)
                return
            if not row and sum(r["state"] == "incoming" for r in rows.values()) >= 100:
                return
            rows[uid] = {"state": "incoming", "name": name, "nonce": nonce}
            addr = hello.get("addr")
            c._remember(uid, {**(addr if isinstance(addr, dict) else {}), "name": name})
            c.notify.emit("Заявка в друзья", name, "friends")
            if self.active is not c:
                self.active.toast.emit(f"Заявка в друзья · {name}", "info")
        elif row and row["nonce"] == nonce:
            if action == "accepted" and row["state"] == "outgoing":
                row.update(state="accepted", name=name)
                self.contact_up(uid)
            elif action in ("removed", "declined"):
                c.mesh.send(uid, {"t": "friend", "action": "ack", "nonce": nonce})
                rows.pop(uid)
                c.forget_peer(uid)
                if c.call and c.call["uid"] == uid:
                    c.end_call()
            elif action == "ack" and row["state"] in ("removed", "declined"):
                rows.pop(uid)
                c.forget_peer(uid)
            else:
                return
        self._changed()
