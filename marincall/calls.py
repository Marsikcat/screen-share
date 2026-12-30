"""One-to-one ringing and consent. The transport authenticates the peer identity."""
import secrets
import re
import time


RESUME_WINDOW = 45


class Calls:
    @property
    def reconnecting(self):
        return bool(self.call and "until" in self.call)

    def call_status(self):
        if self.reconnecting:
            left = max(0, int(self.call["until"] - time.monotonic() + 0.99))
            return f"Переподключение · {left} с"
        return "На связи"

    def call_disconnected(self, uid):
        if not self.call or self.call["uid"] != uid:
            return
        if not self.in_call_with(uid):
            self.end_call(False)
        elif not self.reconnecting:
            self.call.update(until=time.monotonic() + RESUME_WINDOW, next=0)
            self.voice.set_peers([])
            self._connection_changed()

    def _connection_changed(self):
        self.voice_changed.emit()
        if self.book:
            self.book.audio_changed.emit()

    def _resume_tick(self):
        now = time.monotonic()
        uid = self.call["uid"]
        if now >= self.call["until"] or (self.direct and not self.book.accepted(uid)):
            self.end_call()
            self.toast.emit("Не удалось восстановить звонок", "info")
        elif now >= self.call["next"]:
            self.call["next"] = now + 3
            if uid in self.mesh.peers_map:
                self._signal_call("resume")
            else:
                hints = (self.s["known_peers"] or {}).get(uid, {})
                self.mesh.dial(uid, hints.get("relay"), hints.get("addrs") or [])

    def call_peer(self, uid):
        if uid not in self.mesh.peers_map or uid in self.s.get("blocked", []):
            self.toast.emit("Собеседник сейчас не в сети", "info")
            return
        if self.direct and not self.book.accepted(uid):
            return
        if self.call or (self.book and any(c.call for c in self.book.all.values())):
            self.toast.emit("Уже идёт звонок", "info")
            return
        self._ring(uid, secrets.token_hex(16), "outgoing")
        self._signal_call("invite")

    def _ring(self, uid, nonce, phase):
        self.call = dict(uid=uid, id=nonce, phase=phase, since=time.monotonic(), next=0)
        self._call_changed()

    def _call_changed(self):
        if self.book:
            self.book.call_changed.emit(self)

    def _signal_call(self, action):
        self.mesh.send(self.call["uid"], {"t": "call", "action": action, "id": self.call["id"]})

    def receive_call(self, uid, msg):
        nonce = msg.get("id")
        action = msg.get("action")
        if not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce):
            return
        if action in ("resume", "resumed"):
            if not self.in_call_with(uid) or self.call["id"] != nonce:
                if action == "resume":
                    self.mesh.send(uid, {"t": "call", "id": nonce, "action": "end"})
                return
            if self.reconnecting and time.monotonic() >= self.call["until"]:
                self.end_call()
                return
            if action == "resume":
                self._signal_call("resumed")
            if self.reconnecting or action == "resume":
                self.call.pop("until", None)
                self._broadcast_state()
                self._connection_changed()
            return
        if action == "invite":
            now = time.monotonic()
            busy = self.call or self.do_not_disturb() or (
                self.book and any(c.call for c in self.book.all.values()))
            if busy and now - self._rings.get(uid, -100) >= 10:
                self._rings[uid] = now
                self.record_notice("call", uid, nonce)
            if busy or now - self._rings.get(uid, -100) < 10:
                self.mesh.send(uid, {"t": "call", "id": nonce, "action": "busy"})
                return
            self._rings[uid] = now
            self._ring(uid, nonce, "incoming")
        elif self.call and self.call["id"] == nonce and self.call["uid"] == uid:
            if action == "accept" and self.call["phase"] == "outgoing":
                self._connect_call()
            elif action in ("end", "busy"):
                self.end_call(notify=False)
                self.toast.emit("Собеседник занят" if action == "busy" else "Звонок завершён", "info")

    def accept_call(self):
        if self.call and self.call["phase"] == "incoming":
            self._signal_call("accept")
            self._connect_call()

    def _connect_call(self):
        if self.book:
            self.book.activate(self)
        if self.my_voice:
            self.leave_voice(quiet=True)
        self.call["phase"] = "active"
        self.join_voice("call:" + self.call["id"])
        self._call_changed()

    def end_call(self, notify=True, missed=False):
        if not self.call:
            return
        if self.call["phase"] == "incoming" and (missed or not notify):
            self.record_notice("call", self.call["uid"], self.call["id"])
        if notify:
            self._signal_call("end")
        was_active = self.call["phase"] == "active"
        self.call = None
        if was_active:
            self.leave_voice()
        self._call_changed()
        self.channels_changed.emit()

    def call_tick(self):
        if self.reconnecting:
            self._resume_tick()
        elif self.call and self.call["phase"] != "active":
            now = time.monotonic()
            if now - self.call["since"] >= 40:
                self.end_call(missed=True)
                self.toast.emit("Нет ответа", "info")
            elif now >= self.call["next"]:
                self.call["next"] = now + 3
                target = self.book.active if self.book else self
                if self.call["phase"] != "incoming" or not self.snoozed():
                    target.voice.play("ring" if self.call["phase"] == "incoming" else "dial")

    def in_call_with(self, uid):
        return bool(self.call and self.call["phase"] == "active" and self.call["uid"] == uid)

    def public_state(self, uid):
        state = self._my_state()
        if (self.my_voice and self.my_voice.startswith("call:") and (self.reconnecting or not self.in_call_with(uid))
                or self._private_voice() and not self.store.accessible(self.my_voice, uid)):
            state.update(voice=None, speaking=False, camera=False, streaming=False, share_paused=False)
        return state
