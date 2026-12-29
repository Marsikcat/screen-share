"""Managed room commands and per-channel history on authenticated room links."""
import hashlib
from PySide6.QtCore import QTimer

from .store import Store, UID_RE, author_of


class Channels:
    def channel_peers(self, cid):
        return [u for u in list(self.mesh.peers_map) if self.store.accessible(cid, u)]

    def _open_private(self, ch):
        if not ch or not ch.get("members") or ch["kind"] != "text" or ch["id"] in self.private:
            return
        cid = ch["id"]
        path = self.s.room_dir() / "private" / hashlib.sha256(cid.encode()).hexdigest()[:32]
        path.mkdir(parents=True, exist_ok=True)
        self.private[cid] = Store(path, self.me, self._sign, self._verify, self.access, ch)

    def _private_sync(self, uid, cid):
        if cid in self.private and self.store.accessible(cid, uid) and self.store.channel(cid):
            self.mesh.send(uid, {"t": "pv", "ch": cid, "v": self.private[cid].vector(), "ask": True})

    def _private_receive(self, uid, msg):
        cid = msg.get("ch")
        if not isinstance(cid, str) or cid not in self.private or not self.store.channel(cid):
            return
        if not self.store.accessible(cid, uid):
            return
        st = self.private[cid]
        if msg["t"] == "pv" and isinstance(msg.get("v"), dict):
            vec = {u: n for u, n in msg["v"].items() if type(n) is int and n >= 0}
            if msg.get("ask"):
                self.mesh.send(uid, {"t": "pv", "ch": cid, "v": st.vector()})
            missing = st.missing_for(vec)
            for i in range(0, len(missing), 100):
                self.mesh.send(uid, {"t": "pe", "ch": cid, "e": missing[i:i + 100]})
        elif msg["t"] == "pe" and isinstance(msg.get("e"), list):
            fresh = [ev for e in msg["e"][:100] if (ev := st.add(e))]
            if fresh:
                for other in self.channel_peers(cid):
                    if other != uid:
                        self.mesh.send(other, {"t": "pe", "ch": cid, "e": fresh})
                for ev in fresh:
                    self._on_event(ev, live=len(msg["e"]) < 5, store=st)

    def can_remove(self, msg):
        return msg["author"] == self.me or (not msg["ch"].startswith("dm:") and
                self.access.can_moderate(self.me, msg["author"]))

    def set_role(self, uid, role):
        if not self.access.managed or self.me == uid:
            return
        if role == "banned":
            return self._manage("role", target=uid, role=role)
        if self.access.is_owner(self.me):
            return self._publish("role", target=uid, role=role)

    def _manage(self, op, **data):
        if not self.access.managed:
            return self._publish(op, **data)
        if self.access.owner == self.me:
            return self._command(self.me, op, data)
        if not self.mesh.send(self.access.owner, {"t": "manage", "op": op, "data": data}):
            self.toast.emit("Для этого действия владелец должен быть в сети", "info")

    def _command(self, actor, kind, data):
        # A delegate can request a specific operation. Only the owner's device can
        # sign it, after checking the current roles. Never sign arbitrary payloads.
        if self.access.owner != self.me or not isinstance(data, dict):
            return
        if actor != self.me and self.access.role(actor) not in ("moderator", "admin"):
            return
        target = data.get("target", "")
        if not isinstance(target, str):
            return
        if kind == "role" and data.get("role") == "banned" and UID_RE.fullmatch(target):
            if self.access.can_moderate(actor, target):
                return self._publish("role", target=target, role="banned")
        if kind == "remove":
            st = self.store_of_msg(target)
            msg = st.msg_by_id.get(target)
            if (msg and st not in self.dms.values() and self.store.accessible(msg["ch"], actor)
                    and self.access.can_moderate(actor, author_of(target))):
                return self._publish("remove", store=st, target=target)
        if not self.access.can_manage(actor):
            return
        name = data.get("name")
        if kind == "ch_new" and isinstance(name, str):
            members = data.get("members")
            if members is not None:
                if not isinstance(members, list) or not all(isinstance(u, str) and UID_RE.fullmatch(u)
                        and u not in self.access.banned for u in members):
                    return
                members = sorted(set(members) | {self.me, actor})
                if len(members) > 64:
                    return
            return self._publish("ch_new", name=name, kind=data.get("kind"),
                                 **({"members": members} if members else {}))
        if not self.store.accessible(target, actor):
            return
        if kind == "ch_del":
            return self._publish("ch_del", target=target)
        if kind == "ch_ren" and isinstance(name, str) and isinstance(data.get("topic"), str):
            return self._publish("ch_ren", target=target, name=name, topic=data["topic"])

    def _roles_changed(self):
        excluded = self.access.banned
        self.mesh.reinstate_from = self.access.owner if self.me in excluded else None
        self.mesh.excluded = excluded
        if self.me in excluded:
            self.leave_voice(quiet=True)
            self.party.leave()
            self.toast.emit("Вас исключили из комнаты", "info")
        for uid, peer in list(self.mesh.peers_map.items()):
            if uid in excluded or self.me in excluded:
                if self.call and self.call["uid"] == uid:
                    self.end_call(False)
                self._set_state(uid, None)
                # Let the queued signed ban reach the remote before closing.
                QTimer.singleShot(350, lambda p=peer: p.conn.close(0, b"room access revoked"))
        if self.me not in excluded:
            for ch in self.store.channel_list("text"):
                self._open_private(ch)
        self.channels_changed.emit()
        self.members_changed.emit()
