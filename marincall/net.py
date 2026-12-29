"""
Networking on iroh (Rust QUIC): peers are dialled by public key, not by IP.

- Identity is our ed25519 key; the QUIC/TLS handshake authenticates every peer
  and encrypts everything on the wire.
- Finding peers: LAN broadcast (Radmin VPN carries it too), invite codes, and
  remembered peers (relay URL + addresses) for the internet. iroh punches
  through NAT and, when it can't, relays the (still end-to-end encrypted)
  traffic through n0's public relays.
- One connection per peer: a bidirectional stream of JSON lines (chat sync,
  presence, signalling), datagrams for voice, one-way streams for screen share.
- Before anything else both sides prove they know the room secret with an
  HMAC bound to both public keys.
"""

import asyncio
import collections
import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import subprocess
import threading
import time

import iroh
from PySide6.QtCore import QObject, Signal

from .config import DISCOVERY_PORT, PEER_PORT, PROTOCOL
from .store import UID_RE

APP_ID = "moydiscord"
ALPN = b"moydiscord/3"
MAX_LINE = 4 * 1024 * 1024
DGRAM_VOICE = 1
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
IPV4 = r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})"


def _run(cmd):
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=5, creationflags=NO_WINDOW).stdout
        return out.decode("cp866", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def interfaces():
    """[(ip, broadcast)] for every IPv4 adapter, Radmin VPN (26.x) first."""
    res = []
    text = _run(["ipconfig"])
    for m in re.finditer(r"IPv4[^:\n]*:\s*" + IPV4 + r"[^\n]*\n[^\n:]*:\s*" + IPV4, text):
        ip, mask = m.group(1), m.group(2)
        if ip.startswith(("127.", "169.254.")):
            continue
        try:
            bcast = str(ipaddress.IPv4Network(f"{ip}/{mask}", strict=False).broadcast_address)
        except ValueError:
            bcast = None
        res.append((ip, bcast))
    return sorted(res, key=lambda x: (not x[0].startswith("26."), x[0]))


def local_ips():
    return [ip for ip, _ in interfaces()]


def radmin_neighbours():
    return list(dict.fromkeys(re.findall(r"\b(26\.\d+\.\d+\.\d+)\b", _run(["arp", "-a"]))))


# ── invites ─────────────────────────────────────────────────────────
# Compact binary, base58 (no look-alike characters, double-click selects all of it):
#   [version][public key: 32][relay len][relay label][kind][room][checksum: 2]
# kind 0 = open room, followed by its name; kind 1 = closed room, followed by its secret.
# No IP addresses: iroh exchanges them itself through the relay while punching NAT,
# and on a LAN the broadcast finds the peer anyway.
INVITE_PREFIX = "marin-"
LEGACY_PREFIX = "moyd-"        # codes made before the rename
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
N0_RELAY = re.compile(r"^https://([a-z0-9-]+)\.relay\.n0\.iroh\.link\.?/?$")


def b58encode(data):
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + out


def b58decode(text):
    n = 0
    for ch in text:
        n = n * 58 + B58.index(ch)
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return b"\0" * (len(text) - len(text.lstrip("1"))) + body


def cloud_code(secret):
    """Firebase can locate the peers, so this code only carries the closed-room key."""
    check = hashlib.sha256(b"MarinCall room" + secret).digest()[:3]
    return "mc-" + b58encode(secret + check)


def parse_cloud_code(code):
    text = "".join(code.split())
    if text.startswith("mc-") and len(text) <= 52:
        try:
            data = b58decode(text[3:])
            if len(data) in (19, 35) and cloud_code(data[:-3]) == text:
                return data[:-3].hex()
        except ValueError:
            pass
    raise ValueError("проверьте короткий код MarinCall")


def make_invite(peer_id, relay, room=None, secret=None):
    """An invite into an open room (by name) or a closed one (by secret)."""
    m = N0_RELAY.match(relay or "")
    label = (m.group(1) if m else (relay or "")).encode()
    body = bytes([1]) + bytes.fromhex(peer_id) + bytes([len(label)]) + label
    body += bytes([1]) + secret if secret else bytes([0]) + room.encode()
    return INVITE_PREFIX + b58encode(body + hashlib.sha256(body).digest()[:2])


def parse_invite(code):
    code = "".join(str(code).split())
    prefix = next((p for p in (INVITE_PREFIX, LEGACY_PREFIX) if code.startswith(p)), None)
    if not prefix:
        raise ValueError("это не код приглашения MarinCall")
    try:
        raw = b58decode(code[len(prefix):])
        body, check = raw[:-2], raw[-2:]
        if hashlib.sha256(body).digest()[:2] != check or body[0] != 1:
            raise ValueError
        peer_id = body[1:33].hex()
        n = body[33]
        label = body[34:34 + n].decode()
        kind, rest = body[34 + n], body[35 + n:]
        relay = (label if "://" in label else f"https://{label}.relay.n0.iroh.link./") if label else None
        if kind == 1 and len(rest) in (16, 32):
            room, secret = None, rest.hex()
        elif kind == 0 and rest:
            room, secret = rest.decode()[:32], None
        else:
            raise ValueError
    except (ValueError, IndexError, UnicodeDecodeError):
        raise ValueError("код приглашения повреждён — скопируйте его целиком") from None
    return {"peer": {"id": peer_id, "relay": relay, "addrs": []}, "room": room, "secret": secret}


class LineReader:
    def __init__(self, recv):
        self.recv = recv
        self.buf = b""

    async def next(self):
        while b"\n" not in self.buf:
            try:
                chunk = await self.recv.read(65536)
            except iroh.IrohError:
                return None
            if not chunk:
                return None
            self.buf += chunk
            if len(self.buf) > MAX_LINE:
                return None
        line, self.buf = self.buf.split(b"\n", 1)
        return line


class Peer:
    def __init__(self, conn, send, recv, outgoing):
        self.conn, self.send, self.recv = conn, send, recv
        self.uid = conn.remote_id().to_bytes().hex()
        self.outgoing = outgoing
        self.hello = {}
        self.queue = asyncio.Queue()
        self.slots = threading.BoundedSemaphore(6)
        self.voice_until = 0.0
        self.last_stats = None
        self.tasks = []
        self.replaced = False
        self.closed = False

    def sample(self, now):
        data = self.conn.stats()
        prev, self.last_stats = self.last_stats, (now, data)
        state = self.path()
        up = down = loss = 0.0
        if prev is not None:
            t, old = prev
            scale = 8 / max(0.1, now - t) / 1e6
            up = max(0, data.udp_tx_bytes - old.udp_tx_bytes) * scale
            down = max(0, data.udp_rx_bytes - old.udp_rx_bytes) * scale
            sent = data.udp_tx_datagrams - old.udp_tx_datagrams
            lost = data.lost_packets - old.lost_packets
            loss = max(0, min(100, 100 * lost / sent)) if sent > 0 else 0
        return dict(rtt=state["rtt"], relay=state["via_relay"], up=up, down=down, loss=loss)

    def path(self):
        """The path in use: via_relay (bool), via (remote address), rtt (ms)."""
        try:
            for p in self.conn.paths():
                if p.is_selected:
                    return {"via_relay": p.is_relay, "via": p.remote_addr, "rtt": p.rtt_ms}
        except Exception:
            pass
        return {"via_relay": False, "via": "", "rtt": None}


CAMERA_MAGIC = b"MCAM1\n"     # first bytes of a camera stream; a screen share starts with TS (0x47)


class OutStream:
    """Screen share (or camera) to one viewer: a one-way QUIC stream fed from any thread. If
    the viewer can't keep up, the oldest chunks are dropped instead of piling up delay."""

    def __init__(self, mesh, uid, limit=1_500_000, header=b""):
        self.mesh, self.uid, self.limit, self.header = mesh, uid, limit, header
        self.chunks = collections.deque()
        self.size = 0
        self.dropped = 0
        self.closed = False
        self.failed = False          # ended by itself (an error, the peer was not there): reopen it
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self.wake = None

    def push(self, data):
        with self.lock:
            self.chunks.append(data)
            self.size += len(data)
            while self.size > self.limit and len(self.chunks) > 1:
                self.size -= len(self.chunks.popleft())
                self.dropped += 1
        if self.wake is not None:
            self.mesh.loop.call_soon_threadsafe(self.wake.set)

    def close(self):
        self.closed = True
        if self.wake is not None:
            self.mesh.loop.call_soon_threadsafe(self.wake.set)

    async def run(self):
        self.wake = asyncio.Event()
        peer = self.mesh.peers_map.get(self.uid)
        if not peer:
            self.failed = not self.closed
            return
        try:
            stream = await peer.conn.open_uni()
            if hasattr(stream, "set_priority"):
                await stream.set_priority(-1)
            if self.chunks:
                self.wake.set()
            if self.header:
                await stream.write_all(self.header)
            while not self.closed:
                await self.wake.wait()
                self.wake.clear()
                while True:
                    with self.lock:
                        batch, n = [], 0
                        limit = 12 * 1024 if time.monotonic() < peer.voice_until else 64 * 1024
                        while self.chunks and n < limit:
                            c = self.chunks.popleft()
                            batch.append(c)
                            n += len(c)
                        self.size -= n
                    if not batch:
                        break
                    await stream.write_all(b"".join(batch))
                    await asyncio.sleep(0)
            await stream.finish()
        except Exception:
            self.failed = not self.closed


class Mesh(QObject):
    peer_up = Signal(str)
    peer_down = Signal(str)
    received = Signal(str, dict)
    discovery_changed = Signal()
    addr_changed = Signal()
    error = Signal(str)

    def __init__(self, settings, hello_fn):
        super().__init__()
        self.s = settings
        self.me = settings.uid
        self.excluded = frozenset()
        self.reinstate_from = None
        self.role_event = None
        self.managed = False
        self.hello_fn = hello_fn
        self.lock = threading.RLock()
        self.peers_map = {}
        self.history = {}
        self.seen = {}               # LAN announcements: uid -> {ip, port, name, first, last}
        self.dialing = set()
        self.attempts = {}           # uid -> (last attempt, relay rotation index)
        self.loop = None
        self.ep = None
        self.port = PEER_PORT
        self.my_addr = {"relay": None, "addrs": []}
        self.relays = []
        self.running = False
        self.on_voice = None         # callback(uid, bytes) — called on the network thread
        self.on_stream = None        # callback(uid, bytes | None) — None when the stream ends
        self.on_camera = None        # the same for camera streams
        self._stopped = threading.Event()
        self._ifaces, self._neighbours = [], []
        self.router = self
        self.routes = {settings.room_id(): self}
        self.contacts = False
        self._tasks = set()          # the loop keeps only weak references to tasks: we hold them

    def _spawn(self, coro):
        """create_task that cannot be garbage-collected halfway through."""
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ── lifecycle ───────────────────────────────────────────────────
    def attach(self, root, contacts=False):
        """One endpoint and one asyncio loop per identity. Each room owns its QUIC connections."""
        self.router = root
        self.contacts = contacts
        root.routes = {**root.routes, self.s.room_id(): self}
        if root.ep and root.running:
            root.loop.call_soon_threadsafe(self._attach_loop)

    def _attach_loop(self):
        root = self.router
        if self.running or self not in root.routes.values():
            return
        self.loop, self.ep, self.port = root.loop, root.ep, root.port
        self.my_addr, self.relays = root.my_addr, root.relays
        self.running = True
        self._maintainer = self._spawn(self._maintain())
        self.addr_changed.emit()

    def detach(self):
        root = self.router
        root.routes = {k: v for k, v in root.routes.items() if v is not self}
        self.running = False
        if self.loop and self.loop.is_running():
            def close():
                for p in list(self.peers_map.values()):
                    p.conn.close(0, b"bye")
                for task in tuple(self._tasks):
                    task.cancel()
            self.loop.call_soon_threadsafe(close)

    def start(self):
        if self.router is not self:
            return
        self.running = True
        threading.Thread(target=self._thread_main, daemon=True, name="iroh").start()
        if not os.environ.get("MOYDISCORD_NO_LAN"):       # tests: force the internet path
            threading.Thread(target=self._discover, daemon=True, name="discovery").start()

    def stop(self):
        if self.loop and self.loop.is_running():
            # _shutdown clears `running` itself once connections are closed, so the loop
            # doesn't stop underneath it
            fut = asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)
            try:
                fut.result(timeout=4)
            except Exception:
                pass
        self.running = False
        self._stopped.wait(2)

    def _thread_main(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        finally:
            self._stopped.set()

    async def _main(self):
        iroh.iroh_ffi.uniffi_set_event_loop(asyncio.get_running_loop())
        internet = self.s["network_mode"] == "internet"
        err = None
        for bind in (f"0.0.0.0:{PEER_PORT}", "0.0.0.0:0"):
            try:
                preset = iroh.preset_n0() if internet else iroh.preset_minimal()
                self.ep = await iroh.Endpoint.bind(iroh.EndpointOptions(
                    preset=preset, alpns=[ALPN], bind_addr=bind,
                    secret_key=bytes.fromhex(self.s["secret_key"])))
                break
            except iroh.IrohError as e:
                err = e
        if self.ep is None:
            self.error.emit(f"Не удалось запустить сеть: {err.message() if err else '?'}")
            return
        for sock in self.ep.bound_sockets():
            if sock.startswith("0.0.0.0:"):
                self.port = int(sock.rsplit(":", 1)[1])
        if internet:
            self.relays = iroh.RelayMode.default_mode().relay_map().urls()
        self._refresh_addr()
        for mesh in self.routes.values():
            if mesh is not self:
                mesh._attach_loop()
        tasks = [self._spawn(self._accept_loop()), self._spawn(self._maintain())]
        while self.running:
            await asyncio.sleep(0.5)
        for t in tasks:
            t.cancel()

    async def _shutdown(self):
        for mesh in self.routes.values():
            if mesh is not self:
                mesh.running = False
        for p in [peer for mesh in self.routes.values() for peer in list(mesh.peers_map.values())]:
            try:
                p.conn.close(0, b"bye")
            except Exception:
                pass
        if self.ep:
            try:
                await asyncio.wait_for(self.ep.close(), 2)
            except Exception:
                pass
        self.running = False

    def _refresh_addr(self):
        a = self.ep.addr()
        new = {"relay": a.relay_url(), "addrs": a.direct_addresses()[:8]}
        if new != self.my_addr:
            self.my_addr = new
            self.addr_changed.emit()

    # ── hello & room proof ──────────────────────────────────────────
    def _proof(self, a_hex, b_hex):
        return hmac.new(self.s.room_secret(), b"moydiscord-proof" + bytes.fromhex(a_hex) + bytes.fromhex(b_hex),
                        hashlib.sha256).hexdigest()

    def make_hello(self, remote):
        decision = self.role_event(remote) if self.role_event else None
        return {"t": "hello", "decision": decision, "app": APP_ID, "proto": PROTOCOL, "uid": self.me,
                "room": self.s.room_id(), "proof": self._proof(self.me, remote),
                "addr": self.my_addr, "managed": self.managed, **self.hello_fn()}

    def _hello_ok(self, remote, hello):
        return (isinstance(hello, dict) and hello.get("app") == APP_ID and hello.get("proto") == PROTOCOL
                and remote not in self.excluded and (self.me not in self.excluded or remote == self.reinstate_from)
                and hello.get("managed", False) is self.managed
                and hello.get("uid") == remote and hello.get("room") == self.s.room_id()
                and hmac.compare_digest(str(hello.get("proof", "")), self._proof(remote, self.me)))

    @staticmethod
    def _line(obj):
        return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode()

    # ── connections ─────────────────────────────────────────────────
    async def _accept_loop(self):
        while self.running:
            try:
                inc = await self.ep.accept_next()
            except Exception:
                break
            if inc is None:
                break
            self._spawn(self._incoming(inc))

    async def _incoming(self, inc):
        conn = None
        try:
            conn = await asyncio.wait_for((await inc.accept()).connect(), 15)
            bi = await asyncio.wait_for(conn.accept_bi(), 15)
            await self._handshake(conn, bi.send(), bi.recv(), outgoing=False)
        except Exception:
            self._drop(conn)

    def dial(self, uid, relay=None, addrs=()):
        """Thread-safe: try to connect to a peer we know by key (+ hints where it might be)."""
        if self.loop and self.running:
            if self.s["network_mode"] != "internet":
                relay = None
            self.loop.call_soon_threadsafe(self._spawn, self._dial(uid, relay, list(addrs)))

    async def _dial(self, uid, relay, addrs):
        if (not self.running or uid in self.excluded or uid in self.s.get("blocked", [])
                or self.me in self.excluded and uid != self.reinstate_from):
            return
        if uid == self.me or uid in self.dialing or uid in self.peers_map or not self.ep:
            return
        self.dialing.add(uid)
        conn = None
        try:
            target = iroh.EndpointAddr(iroh.EndpointId.from_bytes(bytes.fromhex(uid)), relay, addrs)
            conn = await asyncio.wait_for(self.ep.connect(target, ALPN), 20)
            bi = await conn.open_bi()
            await self._handshake(conn, bi.send(), bi.recv(), outgoing=True)
        except Exception:
            self._drop(conn)
        finally:
            self.dialing.discard(uid)

    def _drop(self, conn):
        """A connection that never became a peer (no hello in time, an error): close it now
        rather than let it linger until QUIC's idle timeout."""
        if conn is None:
            return
        with self.lock:
            if any(p.conn is conn for p in self.peers_map.values()):
                return
        try:
            conn.close(1, b"handshake failed")
        except Exception:
            pass

    async def _handshake(self, conn, send, recv, outgoing):
        peer = Peer(conn, send, recv, outgoing)
        if peer.uid in self.s.get("blocked", []):
            conn.close(1, b"unavailable")
            return
        if outgoing:
            await send.write_all(self._line(self.make_hello(peer.uid)))
        reader = LineReader(recv)
        raw = await asyncio.wait_for(reader.next(), 15)
        try:
            hello = json.loads(raw) if raw else None
        except ValueError:
            hello = None
        room = self if outgoing else self.routes.get(str(hello.get("room", ""))) if isinstance(hello, dict) else None
        if (not room or not room.running or not room._hello_ok(peer.uid, hello) or
                (room.contacts and peer.uid not in room.s.get("contacts", {}) and len(room.peers_map) >= 128)):
            conn.close(1, b"wrong room")
            return
        if not outgoing:
            await send.write_all(self._line(room.make_hello(peer.uid)))
        await room._connected(peer, hello, reader, outgoing)

    async def _connected(self, peer, hello, reader, outgoing):
        conn = peer.conn
        peer.hello = hello
        if self.contacts and self.loop:
            def expire_unknown():
                if self.peers_map.get(peer.uid) is peer and peer.uid not in self.s["contacts"]:
                    peer.conn.close(0, b"no request")
            self.loop.call_later(15, expire_unknown)
        with self.lock:
            old = self.peers_map.get(peer.uid)
            if old is not None and not old.closed:
                # both sides dialled at once: keep the link opened by the lower key
                initiator = self.me if outgoing else peer.uid
                if initiator != min(self.me, peer.uid):
                    conn.close(0, b"duplicate")
                    return
                old.replaced = True
                old.conn.close(0, b"duplicate")
            self.peers_map[peer.uid] = peer
            self.attempts.pop(peer.uid, None)
        peer.tasks = [self._spawn(c) for c in (
            self._read_lines(peer, reader), self._write_lines(peer),
            self._read_datagrams(peer), self._accept_streams(peer))]
        self.peer_up.emit(peer.uid)
        try:
            await peer.conn.closed()
        except Exception:
            pass
        await self._closed(peer)

    async def _closed(self, peer):
        peer.closed = True
        for t in peer.tasks:
            t.cancel()
        with self.lock:
            gone = self.peers_map.get(peer.uid) is peer
            if gone:
                del self.peers_map[peer.uid]
        if gone and not peer.replaced:
            self.peer_down.emit(peer.uid)

    async def _read_lines(self, peer, reader):
        while True:
            line = await reader.next()
            if line is None:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("t") != "ping":
                if msg.get("t") == "hello":
                    peer.hello = msg
                self.received.emit(peer.uid, msg)
        peer.conn.close(0, b"stream closed")

    async def _write_lines(self, peer):
        while True:
            try:
                obj = await asyncio.wait_for(peer.queue.get(), 15)
            except asyncio.TimeoutError:
                obj = {"t": "ping"}
            if obj is None:
                break
            try:
                await peer.send.write_all(self._line(obj))
                if obj.get("t") in ("file", "mail") and time.monotonic() < peer.voice_until:
                    await asyncio.sleep(0.018)
            except Exception:
                peer.conn.close(1, b"write failed")
                break
            finally:
                if obj.get("t") == "file":
                    peer.slots.release()

    async def _read_datagrams(self, peer):
        while True:
            try:
                data = await peer.conn.read_datagram()
            except Exception:
                break
            if data and data[0] == DGRAM_VOICE and self.on_voice:
                self.on_voice(peer.uid, data[1:])

    async def _accept_streams(self, peer):
        while True:
            try:
                rs = await peer.conn.accept_uni()
            except Exception:
                break
            self._spawn(self._read_stream(peer.uid, rs))

    async def _read_stream(self, uid, rs):
        handler = None
        head = b""
        try:
            while True:
                chunk = await rs.read(64 * 1024)
                if not chunk:
                    break
                if handler is None:          # which kind of stream is it? (a camera says so first)
                    head += chunk
                    if len(head) < len(CAMERA_MAGIC) and CAMERA_MAGIC.startswith(head):
                        continue
                    if head.startswith(CAMERA_MAGIC):
                        handler, chunk = "camera", head[len(CAMERA_MAGIC):]
                    else:
                        handler, chunk = "screen", head
                callback = self.on_camera if handler == "camera" else self.on_stream
                if callback and chunk:
                    callback(uid, chunk)
        except Exception:
            pass
        callback = self.on_camera if handler == "camera" else self.on_stream
        if callback:
            callback(uid, None)

    # ── sending (any thread) ────────────────────────────────────────
    def send(self, uid, obj):
        if uid in self.excluded or self.me in self.excluded:
            return False
        peer = self.peers_map.get(uid)
        if peer and self.loop:
            if obj.get("t") == "file":  # file producer threads only, never block the UI
                while not peer.slots.acquire(timeout=0.25):
                    if peer.closed or not self.running:
                        return False
            self.loop.call_soon_threadsafe(peer.queue.put_nowait, obj)
            return True
        return False

    def broadcast(self, obj, exclude=None):
        for uid in list(self.peers_map):
            if uid != exclude:
                self.send(uid, obj)

    def send_datagram(self, uid, data):
        """Voice: unreliable, unordered, lowest latency. Safe from the audio thread."""
        peer = self.peers_map.get(uid)
        if peer:
            try:
                peer.voice_until = time.monotonic() + 0.25
                peer.conn.send_datagram(bytes([DGRAM_VOICE]) + data)
            except Exception:
                pass

    def open_stream(self, uid, header=b""):
        out = OutStream(self, uid, header=header)
        if self.loop:
            self.loop.call_soon_threadsafe(self._spawn, out.run())
        return out

    # ── queries ─────────────────────────────────────────────────────
    def hello(self, uid):
        """What a connected peer said about itself ({} if not connected) — cheap, unlike peers(),
        which also asks each connection for its path."""
        peer = self.peers_map.get(uid)
        return peer.hello if peer is not None else {}

    def sample(self):
        now = time.monotonic()
        for uid in set(self.history) - set(self.peers_map):
            del self.history[uid]
        for uid, peer in list(self.peers_map.items()):
            try:
                current = peer.sample(now)
            except Exception:
                continue
            self.history.setdefault(uid, collections.deque(maxlen=60)).append(current)

    def peers(self):
        with self.lock:
            return {u: {**p.hello, **p.path()} for u, p in self.peers_map.items()}

    def discovered(self):
        now = time.time()
        with self.lock:
            return {u: dict(v) for u, v in self.seen.items() if now - v["last"] < 15}

    def my_card(self):
        """What goes into peer exchange about us."""
        return {"id": self.me, "relay": self.my_addr["relay"], "addrs": self.my_addr["addrs"],
                "name": self.s["name"]}

    # ── reconnecting to known peers ─────────────────────────────────
    async def _maintain(self):
        while self.running:
            await asyncio.sleep(2)
            try:
                if self.router is self:
                    self._refresh_addr()
                elif self.my_addr != self.router.my_addr:
                    self.my_addr = self.router.my_addr
                    self.addr_changed.emit()
            except Exception:
                pass
            now = time.time()
            for uid, info in list(self.seen.items()):
                if uid in self.peers_map or now - info["last"] > 15:
                    continue
                # the lower key dials first; the other side steps in if that fails (one-way firewall)
                if self.me < uid or now - info["first"] > 6:
                    self._spawn(self._dial(uid, None, [f"{info['ip']}:{info['port']}"]))
            if self.s["network_mode"] != "internet":
                continue
            room = self.s.room_id()
            for uid, info in list((self.s["known_peers"] or {}).items()):
                if uid in self.peers_map or uid in self.dialing or info.get("room") != room:
                    continue
                if self.contacts and self.s["contacts"].get(uid, {}).get("state") in (None, "incoming"):
                    continue
                last, idx = self.attempts.get(uid, (0, 0))
                if now - last < min(25, 2 ** min(idx, 5)):
                    continue
                # try the relay it last used, then rotate through the others
                relays = [info.get("relay")] + [r for r in self.relays if r != info.get("relay")]
                relay = relays[idx % len(relays)] if relays else None
                self.attempts[uid] = (now, idx + 1)
                self._spawn(self._dial(uid, relay, info.get("addrs") or []))

    # ── LAN discovery (plain UDP broadcast, works over Radmin VPN too) ──
    def _announcement(self):
        return json.dumps({"app": APP_ID, "proto": PROTOCOL, "id": self.me, "room": self.s.room_id(),
                           "port": self.port, "name": self.s["name"]}).encode()

    def _discover(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            sock.bind(("0.0.0.0", DISCOVERY_PORT))
        except OSError as e:
            self.error.emit(f"Порт обнаружения {DISCOVERY_PORT} занят: {e.strerror or e}")
            return
        sock.settimeout(0.5)
        next_announce = next_ifaces = 0.0
        while self.running:
            now = time.time()
            if now >= next_ifaces:
                self._ifaces = interfaces()
                self._neighbours = radmin_neighbours()
                next_ifaces = now + 20
            if now >= next_announce and self.ep is not None:
                for room in self.routes.values():
                    if not room.contacts:
                        room._ifaces, room._neighbours = self._ifaces, self._neighbours
                        room._announce(sock)
                next_announce = now + 2
            try:
                data, (ip, _) = sock.recvfrom(4096)
            except (socket.timeout, ConnectionResetError):
                continue
            except OSError:
                break
            for room in self.routes.values():
                if not room.contacts:
                    room._on_announcement(sock, data, ip)
        sock.close()

    def _announce(self, sock, only=None):
        payload = self._announcement()
        targets = [only] if only else (["255.255.255.255"] + [b for _, b in self._ifaces if b]
                                       + self._neighbours)
        for t in dict.fromkeys(targets):
            try:
                sock.sendto(payload, (t, DISCOVERY_PORT))
            except OSError:
                pass

    def _on_announcement(self, sock, data, ip):
        try:
            msg = json.loads(data)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        uid = str(msg.get("id", ""))
        if msg.get("app") != APP_ID or msg.get("proto") != PROTOCOL or uid == self.me or not UID_RE.match(uid):
            return
        if not isinstance(msg.get("port"), int) or not 1 <= msg["port"] <= 65535:
            return
        if self.router.contacts and self.s.get("contacts", {}).get(uid, {}).get("state") in ("accepted", "outgoing"):
            with self.router.lock:
                now = time.time()
                found = self.router.seen.setdefault(uid, {"first": now})
                found.update(ip=ip, port=msg["port"], last=now, name=str(msg.get("name", ""))[:32])
        if msg.get("room") != self.s.room_id():
            return
        now = time.time()
        with self.lock:
            entry = self.seen.get(uid)
            fresh = entry is None or now - entry["last"] > 15
            self.seen[uid] = {"ip": ip, "port": msg["port"], "name": str(msg.get("name", ""))[:32],
                              "first": now if fresh else entry["first"], "last": now}
        if fresh:
            self._announce(sock, only=ip)   # answer directly so they find us without waiting
            self.discovery_changed.emit()
