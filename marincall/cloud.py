"""Private room directory for iroh. Firebase sees opaque slots and server timestamps.

Each author signs their identity, current addresses and a digest of their metadata.
Only an anonymous Firebase account's own slot is writable. The room capability never
leaves the client. A recipient's post contains existing sealed envelopes only.
"""
import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import threading
import time

from nacl.exceptions import CryptoError
from nacl.secret import SecretBox
from nacl.signing import SigningKey, VerifyKey
from PySide6.QtCore import QObject, QTimer, Signal

from . import firebase, mailbox
from .net import N0_RELAY
from .store import UID_RE, display_name

META = {"room", "profile", "avatar", "banner", "ch_new", "ch_del", "ch_ren", "role"}
POLL = 15
HEARTBEAT = 60
LIFETIME = 150


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _digest(obj):
    return hashlib.sha256(_json(obj)).hexdigest()


def public_addrs(addrs):
    # Never publish LAN addresses or let a Firebase hint direct us to a local service.
    result = []
    for value in addrs[:8] if isinstance(addrs, list) else ():
        if not isinstance(value, str) or "%" in value:
            continue
        try:
            host, port = value.rsplit(":", 1)
            address = ipaddress.ip_address(host.strip("[]"))
            port = int(port)
            if address.is_global and not address.is_multicast and 0 < port < 65536:
                result.append(f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}")
        except ValueError:
            pass
    return result


def metadata(events, me):
    # Only the latest values of each channel property, and never another author's data.
    latest = {}
    for ev in events:
        k = ev["k"]
        if ev["a"] != me or k not in META:
            continue
        key = k, ev["id"] if k == "ch_new" else ev.get("target")
        if key not in latest or (ev["s"] > latest[key]["s"] if k == "role" else
                                 (ev["ts"], ev["id"]) > (latest[key]["ts"], latest[key]["id"])):
            latest[key] = ev
    return sorted(latest.values(), key=lambda e: e["s"])


def _relay(value):
    return value if isinstance(value, str) and N0_RELAY.fullmatch(value) else None


class Directory:
    """One worker per active closed room. Writes are idempotent and can be retried."""
    def __init__(self, client, secret, seed, mail=True):
        self.client = client
        self.room = hmac.digest(secret, b"marincall/firebase/v1/room", "sha256").hex()
        self.box = SecretBox(hmac.digest(secret, b"marincall/firebase/v1/data", "sha256"))
        self.key = SigningKey(bytes.fromhex(seed))
        self.me = bytes(self.key.verify_key).hex()
        self.mail = mail
        self.previous = self.sent = None
        self.published = 0
        self.cursor = 0
        self.versions = {}
        self.live = {}
        self.last_sync = 0
        self.wait = POLL
        self.failures = 0
        self.post_digests = {}
        self.sync_at = {}
        self.overflow = False
        self.stopped = threading.Event()

    def _tag(self, uid):
        return hmac.digest(bytes(self.box), b"mail/" + bytes.fromhex(uid), "sha256").hex()[:32]

    def _wrap(self, data):
        return base64.b64encode(self.box.encrypt(_json(data))).decode()

    def _unwrap(self, data):
        return json.loads(self.box.decrypt(base64.b64decode(data, validate=True)))

    def _signature_body(self, slot, card):
        return b"MarinCall Firebase 1\0" + _json([self.room, slot, card])

    def _read_card(self, slot, entry):
        card = self._unwrap(entry["box"])
        sig = bytes.fromhex(card.pop("sig"))
        uid = card["id"]
        if not UID_RE.fullmatch(uid) or uid == self.me or not UID_RE.fullmatch(card["rev"]):
            return None
        VerifyKey(bytes.fromhex(uid)).verify(self._signature_body(slot, card), sig)
        if abs(entry["at"] / 1000 - card["time"]) > 300:
            return None
        return card

    def publish(self, slot, data, now):
        addr, events, envelopes, receipts = data
        grouped, sizes = {}, {}
        overflow = False
        cutoff = now * 1000 - mailbox.TTL_MS
        # The author can remove only their own stale payloads. Keep signed channel
        # metadata and avoid writing expired envelopes back on a later heartbeat.
        receipts = [r for r in receipts if r.get("ts", 0) >= cutoff]
        for env in envelopes if self.mail else ():
            if env.get("ts", 0) < cutoff:
                continue
            tag = self._tag(env["to"])
            size = sizes.get(tag, 0) + len(_json(env)) + 1
            if size > 380_000 or len(grouped.get(tag, [])) >= 200:
                overflow = True   # still queued locally, will fit once earlier messages are collected
                continue
            sizes[tag] = size
            grouped.setdefault(tag, []).append(env)
        state = {"events": events, "receipts": receipts if self.mail else [],
                 "posts": {tag: _digest(batch) for tag, batch in grouped.items()}}
        while state["receipts"] and len(_json(state["receipts"])) > 90_000:
            state["receipts"] = state["receipts"][max(1, len(state["receipts"]) // 4):]
            overflow = True
        if len(_json(state)) > 190_000:
            # A large room should still have discovery and mail. P2P sync has the complete log.
            state["events"] = [ev for ev in events if ev["k"] in ("room", "profile", "avatar", "role")]
            overflow = True
        rev = _digest(state)
        patch = {}
        if (slot, rev) != self.sent:
            if len(_json(state)) > 190_000:
                raise firebase.CloudError("Объём данных превышает лимит синхронизации комнаты")
            if not self.sent or self.sent[0] != slot or not grouped:
                patch["post/" + slot] = {t: self._wrap(items) for t, items in grouped.items()} or None
            else:
                for t in self.post_digests.keys() | grouped.keys():
                    if self.post_digests.get(t) != state["posts"].get(t):
                        patch[f"post/{slot}/{t}"] = self._wrap(grouped[t]) if t in grouped else None
            patch["state/" + slot] = self._wrap(state)
        card = {"id": self.me, "rev": rev, "relay": _relay(addr.get("relay")),
                "addrs": public_addrs(addr.get("addrs")), "name": addr["name"][:32], "status": addr["status"]}
        if patch or (slot, card) != self.previous or now - self.published >= HEARTBEAT:
            signed = dict(card, time=now)
            signed["sig"] = self.key.sign(self._signature_body(slot, signed)).signature.hex()
            patch["cards/" + slot] = {"at": {".sv": "timestamp"}, "box": self._wrap(signed)}
            if self.stopped.is_set():
                raise InterruptedError
            # One atomic multi-path write. A disconnect cannot leave the new mail unadvertised.
            self.client.request("PATCH", self.room, patch)
            self.sent = slot, rev
            self.post_digests = state["posts"]
            self.published = now
            self.previous = slot, card
        return overflow

    def poll(self):
        params = {"orderBy": '"at"', "limitToLast": 64}
        if self.cursor:
            params["startAt"] = self.cursor  # repeat boundary once to catch same-ms writes
        entries = self.client.request("GET", self.room + "/cards", **params) or {}
        now = int(time.time())
        cursor = self.cursor
        updates = []
        again = False
        for slot, entry in entries.items():
            if self.stopped.is_set():
                raise InterruptedError
            try:
                if not firebase.SLOT.fullmatch(slot) or not isinstance(entry["at"], int):
                    continue
                cursor = max(cursor, entry["at"])
                card = self._read_card(slot, entry)
                if not card:
                    continue
                uid = card["id"]
                if card["status"] == "offline":
                    self.live.pop(uid, None)
                elif -30 <= now - entry["at"] // 1000 <= LIFETIME and card["status"] in ("online", "idle", "dnd"):
                    self.live[uid] = {"time": entry["at"] // 1000, "name": display_name(str(card["name"])[:32]),
                                      "relay": _relay(card.get("relay")), "addrs": public_addrs(card.get("addrs")),
                                      "status": card["status"]}
                if self.versions.get(slot) == card["rev"]:
                    continue
                state = self._unwrap(self.client.request("GET", self.room + "/state/" + slot))
                if _digest(state) != card["rev"]:
                    again = True  # another publication was in flight
                    continue
                tag = self._tag(self.me)
                batch = []
                if self.mail and tag in state["posts"]:
                    post = self.client.request("GET", f"{self.room}/post/{slot}/{tag}")
                    batch = self._unwrap(post)
                    if _digest(batch) != state["posts"][tag]:
                        again = True
                        continue
                receipts = state["receipts"] if self.mail else []
                if all(isinstance(x, list) for x in (state["events"], batch, receipts)):
                    updates.append((uid, state["events"], batch, receipts))
                    self.versions[slot] = card["rev"]
                    self.sync_at[slot] = now
            except (ValueError, KeyError, TypeError, AttributeError, CryptoError, RecursionError, OverflowError):
                continue  # isolate malformed slots from the rest of the room
        self.live = {u: p for u, p in self.live.items() if now - p["time"] <= LIFETIME}
        for key in list(self.sync_at):
            if now - self.sync_at[key] >= 86400:
                self.versions.pop(key, None)
                del self.sync_at[key]
        if not again:
            # Stop downloading the same encrypted card every idle poll. A boundary is
            # re-read once before advancing beyond it, even with a skewed local clock.
            self.cursor = cursor + int(bool(entries) and cursor == self.cursor)
        return dict(self.live), updates


class Cloud(QObject):
    """Qt owns the store and the mesh. The background thread sees immutable snapshots."""
    _result = Signal(object, object)
    changed = Signal(str)

    def __init__(self, core):
        super().__init__(core)
        self.core = core
        self.directory = None
        self.peers = {}
        self.status = "Выключено"
        self._result.connect(self._receive)
        self._timer = QTimer(self, singleShot=True, interval=350, timeout=self._snapshot)
        self._expiry = QTimer(self, interval=5000, timeout=self._expire)

    def start(self):
        self.stop()
        s = self.core.s
        if not s.get("firebase_enabled"):
            return
        if s["network_mode"] != "internet":
            self._status("Выключено в локальном режиме")
            return
        if not s.room_closed():
            self._status("Для поиска через Firebase создайте закрытую комнату или войдите по коду")
            return
        try:
            project = firebase.project(s)
            client = firebase.Client(project, self.core.me)
        except ValueError as exc:
            self._status(str(exc))
            return
        if not s.get("firebase"):
            s.set("firebase", project)  # retain this project's public settings across upgrades
        self._status("Подключаемся к Firebase…")
        self.directory = Directory(client, s.room_secret(), s["secret_key"], s["firebase_mail"])
        self._room_id = s.room_id()
        self._meta = metadata(self.core.store.events.metadata(), self.core.me)
        self._wake = threading.Event()
        self._snapshot()
        self._expiry.start()
        self._worker = threading.Thread(target=self._run, args=(self.directory, self._wake),
                                        name="MarinCall Firebase", daemon=True)
        self._worker.start()

    def stop(self):
        self._timer.stop()
        self._expiry.stop()
        if self.directory:
            self.directory.stopped.set()
            self._wake.set()
            self.directory = None
        if self.peers:
            self.peers = {}
            self.core.members_changed.emit()
        self._status("Выключено")

    def closing(self):
        # Try to send pending envelopes and withdraw our online status while iroh shuts down.
        # A forced exit is covered by the expiry timer and the persistent local mailbox.
        if self.directory and self.core.s["network_mode"] == "internet" and self.core.s.room_id() == self._room_id:
            self._timer.stop()
            self._snapshot(leaving=True)
        else:
            self.stop()

    def _status(self, message):
        if self.status != message:
            self.status = message
            self.changed.emit(message)

    def dirty(self, event=None):
        if self.directory:
            if event:
                self._meta = metadata([*self._meta, event], self.core.me)
            if not self._timer.isActive():
                self._timer.start()

    def _snapshot(self, leaving=False):
        if not self.directory:
            return
        c = self.core
        card = dict(c.mesh.my_card(), status="offline" if leaving else c.my_status())
        self.directory.background = bool(c.book and c.book.active is not c)
        envelopes, receipts = [], []
        if self.directory.mail:
            envelopes = [c.mail.env[i] for i in c.mail.own if i in c.mail.env]
            receipts = [r for r in c.mail.receipts if r["by"] == c.me][-250:]
        self.directory.data = (card, self._meta, envelopes, receipts)
        self._wake.set()

    def _run(self, directory, wake):
        retry = 3
        while not directory.stopped.is_set():
            wake.clear()
            try:
                slot = directory.client.login()
                if directory.stopped.is_set():
                    return
                data = directory.data
                overflow = directory.publish(slot, data, int(time.time()))
                if data[0]["status"] == "offline":
                    return
                peers, updates = directory.poll()
                directory.last_sync = time.time()
                directory.failures = 0
                directory.overflow = overflow
                quiet = not updates and not data[2]
                directory.wait = min(45 if directory.background else 30, directory.wait + 5) if quiet else POLL
                result = (peers, updates, overflow)
                retry = 3
            except firebase.CloudError as exc:
                result = str(exc)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, http.client.HTTPException):
                result = "Firebase недоступен. Повторим подключение автоматически"
            if directory.stopped.is_set():
                return
            self._result.emit(directory, result)
            if isinstance(result, str):
                directory.failures += 1
                directory.stopped.wait(retry)
                retry = min(180, 2 * retry)
            else:
                remaining = HEARTBEAT - (time.time() - directory.published)
                wake.wait(max(1, min(directory.wait, remaining)))

    def diagnostics(self):
        d = self.directory
        if not d:
            return ""
        sync = time.strftime("%H:%M:%S", time.localtime(d.last_sync)) if d.last_sync else "ожидание"
        return (f"Синхронизация {sync} · интервал до {d.wait} с · ошибок подряд {d.failures}\n"
                f"Комната за сеанс · запросов {d.client.requests} · принято {d.client.received / 1024:.1f} КБ · "
                f"отправлено {d.client.sent / 1024:.1f} КБ")

    def _expire(self):
        self._set_peers({u: p for u, p in self.peers.items() if time.time() - p["time"] <= LIFETIME})

    def _set_peers(self, peers):
        before, self.peers = self.peers, peers
        if before.keys() != peers.keys() or any(
                p["status"] != before[u]["status"] or p["name"] != before[u]["name"] for u, p in peers.items()):
            self.core.members_changed.emit()

    def _receive(self, directory, result):
        c = self.core
        if self.directory is not directory or c.s["network_mode"] != "internet" or c.s.room_id() != self._room_id:
            return
        if isinstance(result, str):
            self._status(result)
            return
        peers, updates, overflow = result
        self._set_peers(peers)
        for uid, peer in peers.items():
            if uid in c.s.get("blocked", []):
                continue
            if uid not in c.mesh.peers_map:
                c.mesh.dial(uid, peer["relay"], peer["addrs"])
        # Apply creations before changes, including when a different member renamed a channel.
        events = [ev for uid, items, _, _ in updates for ev in items
                  if isinstance(ev, dict) and ev.get("a") == uid and isinstance(ev.get("k"), str) and ev["k"] in META]
        for ev in sorted(events, key=lambda e: e["k"] != "ch_new"):
            try:
                added = c.store.add(ev)
                if added:
                    c._on_event(added, live=False)
            except (TypeError, ValueError, OverflowError):
                continue
        for uid, _, envelopes, receipts in updates:
            try:
                c._on_receipts(uid, [r for r in receipts if isinstance(r, dict) and r.get("by") == uid])
                c._on_mail(uid, [e for e in envelopes if isinstance(e, dict) and e.get("to") == c.me])
            except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
                continue
        self._status("Часть данных доступна только через iroh" if overflow
                     else f"Firebase подключён · найдено участников: {len(peers)}")
