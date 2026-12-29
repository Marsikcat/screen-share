"""Private room discovery, real Firebase rules (opt-in), and offline delivery."""
import base64
import copy
import json
import os
import secrets
import time

import pytest
from nacl.exceptions import CryptoError

from marincall import cloud, firebase, mailbox, net

CONFIG = {"databaseURL": "https://demo-marincall.firebaseio.com", "apiKey": "AIza" + "a" * 35}
RELAY = "https://euw1-1.relay.n0.iroh.link./"


class Memory:
    def __init__(self):
        self.items = {}

    def request(self, method, path, body=None, **query):
        if method == "PATCH":
            self.items.update({path + "/" + key: copy.deepcopy(item) for key, item in body.items()})
        elif path.endswith("/cards"):
            return {k.split("/")[-1]: {**v, "at": int(time.time()) * 1000}
                    for k, v in self.items.items() if k.startswith(path + "/")}
        elif "/post/" in path:
            key, tag = path.rsplit("/", 1)
            return self.items[key][tag]
        else:
            return self.items.get(path)


def new(client, secret):
    return cloud.Directory(client, secret, secrets.token_hex(32))


def sample(name="Алиса"):
    return {"name": name, "status": "idle", "relay": RELAY, "addrs": ["127.0.0.1:12", "10.0.0.1:123"]}


def test_only_public_configuration():
    assert firebase.config({**CONFIG, "private_key": "do not import"}) == CONFIG
    for bad in ("http://test.firebaseio.com", "https://test.firebaseio.com.other.org",
                "https://bad.io/a.firebaseio.com", "https://local:123", "https://example.com"):
        with pytest.raises(ValueError):
            firebase.config({**CONFIG, "databaseURL": bad})
    with pytest.raises(ValueError):
        firebase.config({**CONFIG, "apiKey": "invalid"})
    assert cloud.public_addrs(["127.0.0.1:2", "1.1.1.1:80", "10.0.0.1:99", "[::1]:90",
                               "host:80", "8.8.8.8:0", "224.1.1.1:500"]) == ["1.1.1.1:80"]


@pytest.mark.parametrize("size", [16, 32])
def test_invite(size):
    secret = secrets.token_bytes(size)
    code = net.cloud_code(secret)
    assert net.parse_cloud_code(code) == secret.hex()
    with pytest.raises(ValueError):
        net.parse_cloud_code(code + "X")


def test_signed_room_and_expiry(monkeypatch):
    client, secret = Memory(), secrets.token_bytes(16)
    a, b = new(client, secret), new(client, secret)
    when = int(time.time())
    a.publish("alice", (sample(), [], [], []), when)
    raw = json.dumps(client.items, ensure_ascii=False)
    assert all(x not in raw for x in ("Алиса", secret.hex(), a.me, RELAY))
    peers, updates = b.poll()
    assert peers[a.me]["name"] == "Алиса" and peers[a.me]["addrs"] == []
    assert peers[a.me]["relay"] == RELAY and updates == [(a.me, [], [], [])]
    assert b.poll()[1] == [] and new(client, secrets.token_bytes(16)).poll() == ({}, [])
    item = client.items[a.room + "/cards/alice"]
    # A legitimate room member still cannot reassign somebody else's card to a different slot.
    with pytest.raises(CryptoError):
        b._read_card("other", item)
    forged = b._unwrap(item["box"])
    forged["name"] = "Борис"
    item["box"] = b._wrap(forged)
    assert new(client, secret).poll() == ({}, [])
    monkeypatch.setattr(time, "time", lambda: when + cloud.LIFETIME + 5)
    assert not b.poll()[0]


def test_room_only_metadata():
    def make(n, k):
        return {"a": "test", "s": n, "k": k, "ts": n, "id": f"test:{n}"}
    events = [make(1, "profile"), make(2, "msg"), make(3, "profile"), make(4, "room"),
              make(5, "ch_new"), make(6, "edit"), {**make(7, "profile"), "a": "other"}]
    assert [ev["s"] for ev in cloud.metadata(events, "test")] == [3, 4, 5]


def test_targeted_mail():
    client, secret = Memory(), secrets.token_bytes(16)
    a, b, outsider = [new(client, secret) for _ in range(3)]
    payload = b"private message"
    env = mailbox.make_envelope(b.me, mailbox.Keys.seal(b.me, payload))
    a.publish("alice", (sample(), [], [env], []), int(time.time()))
    assert not outsider.poll()[1][0][2]
    got = b.poll()[1][0][2][0]
    assert got == env
    data = base64.b64decode(got["box"])
    assert mailbox.Keys(bytes(b.key).hex()).open(data) == payload
    assert mailbox.Keys(bytes(outsider.key).hex()).open(data) is None
    a.publish("alice", (sample(), [], [], []), int(time.time()))
    assert client.items[a.room + "/post/alice"] is None


def test_local_modes_never_connect(monkeypatch):
    from PySide6.QtCore import QCoreApplication, QObject

    from marincall.config import Settings
    app = QCoreApplication.instance() or QCoreApplication([])
    core = QObject()
    core.s = Settings()
    service = cloud.Cloud(core)
    monkeypatch.setattr(firebase, "Client", lambda *args: pytest.fail("unexpected network"))
    for enabled, mode, secret in [(True, "lan", "aa"*16), (True, "internet", ""), (False, "internet", "aa"*16)]:
        core.s.update(firebase_enabled=enabled, network_mode=mode, room_secret=secret)
        service.start()
        assert service.directory is None
    service.stop()
    app.processEvents()


@pytest.mark.skipif(os.getenv("MARINCALL_EMULATORS") != "1", reason="requires localhost Auth + RTDB emulators")
def test_emulator(tmp_path):
    a, b = [firebase.Client(CONFIG, str(i), folder=tmp_path, emulator=True) for i in range(2)]
    secret = secrets.token_bytes(16)
    alice, bob = new(a, secret), new(b, secret)
    aid, bid = a.login(), b.login()
    assert aid != bid and firebase.Client(CONFIG, "0", folder=tmp_path, emulator=True).login() == aid
    now = int(time.time())
    env = mailbox.make_envelope(bob.me, mailbox.Keys.seal(bob.me, b"hello"))
    alice.publish(aid, (sample(), [], [env], []), now)
    peers, updates = bob.poll()
    assert alice.me in peers and updates[0][2] == [env]
    assert not bob.poll()[1]
    anonymous = firebase.Client(CONFIG, "2", folder=tmp_path, emulator=True)
    prefix = alice.room + "/"
    with pytest.raises(firebase.CloudError):
        anonymous.request("GET", prefix + "cards", orderBy='"at"', limitToLast=64)
    with pytest.raises(firebase.CloudError):
        b.request("GET", prefix + "cards")
    for path in ("cards/", "state/", "post/"):
        with pytest.raises(firebase.CloudError):
            b.request("PUT", prefix + path + aid, None)
    for data in ({"box": "hi", "at": 1}, {"box": "A"*4100, "at": {".sv": "timestamp"}},
                 {"box": "A", "at": {".sv": "timestamp"}, "x": 1}):
        with pytest.raises(firebase.CloudError):
            b.request("PUT", prefix + "cards/" + bid, data)
    alice.publish(aid, (sample(), [], [], []), now)
    assert not b.request("GET", prefix + "post/" + aid + "/" + bob._tag(bob.me))
    alice.publish(aid, ({**sample(), "status": "offline"}, [], [], []), now)
    assert alice.me not in bob.poll()[0]


@pytest.mark.skipif(os.getenv("MARINCALL_EMULATORS") != "1", reason="requires localhost Auth + RTDB emulators")
def test_offline_then_iroh(tmp_path, monkeypatch):
    """Two separate profiles, no LAN broadcasts, no microphone, no external traffic."""
    import asyncio

    import iroh
    from PySide6.QtCore import QCoreApplication

    from marincall.config import Settings
    from marincall.core import Core

    app = QCoreApplication.instance() or QCoreApplication([])
    secret = secrets.token_hex(16)
    client = firebase.Client
    monkeypatch.setattr(firebase, "Client", lambda cfg, uid: client(cfg, uid, folder=tmp_path, emulator=True))
    monkeypatch.setattr(cloud, "POLL", 0.2)
    monkeypatch.setattr(cloud, "public_addrs", lambda values: [v for v in values if v.startswith("127.0.0.1:")])

    def create(name):
        s = Settings()
        folder = tmp_path / name
        folder.mkdir()
        s.room_dir = lambda: folder
        s.save = lambda: None
        s.update(secret_key=secrets.token_hex(32), name=name, room_secret=secret,
                 firebase_enabled=True, firebase=CONFIG, network_mode="internet", link_previews=False,
                 sounds=False, notify=False, known_peers={})
        s._ensure_identity()
        core = Core(s)
        core.set_profile(name, "#2244aa")
        return core

    a, b = create("Alice"), create("Bob")

    async def until(condition):
        for _ in range(600):
            app.processEvents()
            if condition():
                return
            await asyncio.sleep(0.02)
        pytest.fail(f"{a.cloud.status}, {b.cloud.status}")

    async def check():
        iroh.iroh_ffi.uniffi_set_event_loop(asyncio.get_running_loop())
        cid = a.open_dm(b.me)
        a.create_channel("text", "coffee")
        a.send_message(cid, "offline")
        a.cloud.start()
        await until(lambda: a.cloud.status.startswith("Firebase подключён"))
        a.cloud.stop()
        b.cloud.start()
        await until(lambda: a.me in b.dms and b.dms[a.me].visible_messages(cid))
        assert b.dms[a.me].visible_messages(cid)[0]["text"] == "offline"
        assert b.name_of(a.me) == "Alice"
        assert any(ch["name"] == "coffee" for ch in b.store.channel_list("text"))
        a.cloud.start()
        await until(lambda: not a.mail.own)
        assert a.dm_delivery(cid, a.dms[b.me].visible_messages(cid)[0]) == "delivered"
        assert not a.mesh.peers_map and not b.mesh.peers_map
        for c in (a, b):
            m = c.mesh
            m.loop = asyncio.get_running_loop()
            m.running = True
            opts = iroh.EndpointOptions(preset=iroh.preset_minimal(), alpns=[net.ALPN],
                                        bind_addr="127.0.0.1:0", secret_key=bytes.fromhex(c.s["secret_key"]))
            m.ep = await iroh.Endpoint.bind(opts)
            m.my_addr = {"relay": None, "addrs": m.ep.bound_sockets()}
            m._spawn(m._accept_loop())
            c.cloud.dirty()
        await until(lambda: a.me in b.mesh.peers_map and b.me in a.mesh.peers_map)
        for c in (a, b):
            c.cloud.stop()
        a.send_message(cid, "direct")
        await until(lambda: len(b.dms[a.me].visible_messages(cid)) == 2)
        assert [m["text"] for m in b.dms[a.me].visible_messages(cid)] == ["offline", "direct"]

    async def run():
        try:
            await check()
        finally:
            for c in (a, b):
                c.cloud.stop()
                if c.mesh.ep:
                    await c.mesh._shutdown()
            await asyncio.sleep(0.1)
    asyncio.run(run())


def test_idle_publication_and_expired_posts():
    client = Memory()
    d = new(client, secrets.token_bytes(16))
    now = int(time.time())
    e = mailbox.make_envelope(d.me, mailbox.Keys.seal(d.me, b"example"))
    snapshot = (sample(), [], [e], [])
    d.publish("alice", snapshot, now)
    before = copy.deepcopy(client.items)
    d.publish("alice", snapshot, now + 5)
    assert before == client.items
    d.publish("alice", snapshot, now + 1 + mailbox.TTL_MS // 1000)
    assert client.items[d.room + "/post/alice"] is None
    assert not d.post_digests
