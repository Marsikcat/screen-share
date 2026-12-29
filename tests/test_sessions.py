"""Exercise room routing on loopback only. No device, relay or cloud is opened."""
import asyncio
import base64
import hashlib
import secrets
from types import SimpleNamespace

import iroh
import pytest
from PySide6.QtCore import QCoreApplication

from marincall import net, config, rooms, presence
from marincall.config import Settings
from marincall.rooms import Rooms
from marincall.voice import VoiceEngine

GENERAL = "d:text:general"


@pytest.fixture
def clients(tmp_path, monkeypatch):
    app = QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(VoiceEngine, "start_input", lambda self: None)
    monkeypatch.setattr(VoiceEngine, "stop_input", lambda self: None)

    def room_dir(s):
        folder = tmp_path / s.uid[:8] / s.room_id()[:10]
        folder.mkdir(parents=True, exist_ok=True)
        return folder
    monkeypatch.setattr(rooms.RoomSettings, "room_dir", room_dir)
    monkeypatch.setattr(Settings, "save", lambda self: None)
    secret = secrets.token_hex(16)

    def make(name):
        s = Settings()
        s.update(name=name, secret_key=secrets.token_hex(32), network_mode="lan", room_secret=secret,
                 rooms={}, active_room="", sounds=False, link_previews=False, contacts={}, blocked=[],
                 firebase_enabled=False, direct={"room": "Друзья"}, known_peers={})
        s._ensure_identity()
        return Rooms(s)
    return app, make("Алиса"), make("Борис")


def test_independent_rooms(clients):
    _, a, _ = clients
    first = a.active
    first.s["drafts"][GENERAL] = "только здесь"
    first.send_message(GENERAL, "первая")
    second = a.enter("Вторая", "ef"*16)
    assert not second.store.visible_messages(GENERAL) and not second.s["drafts"].get(GENERAL)
    second.send_message(GENERAL, "вторая")
    assert a.active is second and second.mesh.router is a.direct.mesh
    first.set_profile("Имя", "#aabbcc")
    assert second.s["name"] == "Имя"
    restored = Rooms(a.base)
    assert restored.active.store.visible_messages(GENERAL)[0]["text"] == "вторая"
    restored.activate(restored.all[first.s.room_id()])
    assert restored.active.s["drafts"][GENERAL] == "только здесь"
    assert restored.active.store.visible_messages(GENERAL)[0]["text"] == "первая"


def test_route_and_friend_call(clients):
    app, a, b = clients
    alice, bob = a.base.uid, b.base.uid
    ar, br = a.active, b.active
    secret = secrets.token_hex(16)
    a2, b2 = a.enter("Вторая", secret), b.enter("Вторая", secret)

    async def until(predicate):
        for _ in range(300):
            app.processEvents()
            if predicate():
                return
            await asyncio.sleep(.02)
        pytest.fail("No answer from loopback peer")

    async def run():
        loop = asyncio.get_running_loop()
        iroh.iroh_ffi.uniffi_set_event_loop(loop)
        roots = [r.direct.mesh for r in (a, b)]
        for m in roots:
            m.loop = loop
            m.running = True
            m.ep = await iroh.Endpoint.bind(iroh.EndpointOptions(
                preset=iroh.preset_minimal(), alpns=[net.ALPN], bind_addr="127.0.0.1:0",
                secret_key=bytes.fromhex(m.s["secret_key"])))
            m.my_addr = {"relay": None, "addrs": m.ep.bound_sockets()}
            for room in m.routes.values():
                if room is not m:
                    room._attach_loop()
            m._spawn(m._accept_loop())
        try:
            for c in (ar, a2):
                c.mesh.dial(bob, addrs=roots[1].ep.bound_sockets())
            await until(lambda: all(bob in c.mesh.peers_map for c in (ar, a2)) and
                        all(alice in c.mesh.peers_map for c in (br, b2)))
            ar.send_message(GENERAL, "123")
            a2.send_message(GENERAL, "456")
            await until(lambda: all(c.store.visible_messages(GENERAL) for c in (br, b2)))
            assert [x["text"] for x in br.store.visible_messages(GENERAL)] == ["123"]
            assert [x["text"] for x in b2.store.visible_messages(GENERAL)] == ["456"]
            a.request(b.personal_id())
            await until(lambda: alice in b.base["contacts"])
            assert b.base["contacts"][alice]["state"] == "incoming"
            assert alice not in b.direct.online()
            b.decide(alice, "accepted")
            await until(lambda: a.accepted(bob))
            a.leave(ar)
            b.leave(br)
            a.enter("Другая", secrets.token_hex(16))
            a.leave(a2)
            cid = a.direct.open_dm(bob)
            a.direct.send_message(cid, "без общей комнаты")
            await until(lambda: alice in b.direct.dms and b.direct.dms[alice].visible_messages(cid))
            assert not b2.dms
            a.direct.call_peer(bob)
            await until(lambda: b.direct.call)
            assert not b.direct.my_voice and not a.direct.my_voice
            b.direct.accept_call()
            await until(lambda: a.direct.voice.targets == [bob] and b.direct.voice.targets == [alice])
            assert a.direct.my_voice == b.direct.my_voice
            assert a.direct.public_state("f"*64)["voice"] is None
            b.direct.end_call()
            await until(lambda: not a.direct.call)
            assert not a.direct.voice.targets and not b.direct.my_voice
            a.decide(bob, "block")
            assert not a.accepted(bob)
            await until(lambda: alice not in b.direct.mesh.peers_map)
        finally:
            for m in roots:
                await m._shutdown()
            await asyncio.sleep(.1)
    asyncio.run(run())


def test_poll_and_thread(clients):
    _, a, b = clients
    c, d = a.active, b.active
    assert not c.create_poll(GENERAL, "?", ["One", "one"])
    assert c.create_poll(GENERAL, "Когда?", ["сегодня", "завтра"])
    mid = c.store.visible_messages(GENERAL)[0]["id"]
    for ev in reversed(list(c.store.events.values())):
        d.store.add(ev)
    c.vote(mid, 0)
    d.vote(mid, 1)
    for ev in d.store.events.values():
        c.store.add(ev)
    assert c.store.poll_result(mid)[1] == [1, 1]
    c.vote(mid, 1)
    assert c.store.poll_result(mid)[1] == [0, 2]
    c.vote(mid, 1)
    assert c.store.poll_result(mid)[1] == [0, 1]
    assert not d.store.create("poll_new", target=mid, options=["x", "y"])
    c.send_message(GENERAL, "ответ", reply=mid)
    reply = c.store.visible_messages(GENERAL)[1]["id"]
    c.send_message(GENERAL, "вложенный", reply=reply)
    c.send_message("d:text:media", "другой канал", reply=mid)
    c.delete_message(reply)
    assert [m["text"] for m in c.store.thread(mid)] == ["📊 Когда?", "вложенный"]


def test_resume_and_verify(clients, monkeypatch):
    app, a, b = clients
    c = a.active
    uid = b.base.uid
    c.mesh.peers_map[uid] = SimpleNamespace(hello={})
    sent = []
    monkeypatch.setattr(c.mesh, "send", lambda u, m: sent.append(m))
    data = secrets.token_bytes(2000)
    fid = hashlib.sha256(data).hexdigest()[:32]
    c.partial(fid).write_bytes(data[:123])
    c.request_file(fid, only=uid, limit=config.MAX_FILE)
    assert sent[-1]["off"] == 123

    def send(start, end):
        c._receive_chunk(uid, {"id": fid, "off": start, "size": len(data), "end": end == len(data),
                               "data": base64.b64encode(data[start:end]).decode()})
    send(123, 800)
    c._restart_download(fid)
    assert sent[-1]["off"] == 800
    send(800, len(data))
    import time
    for _ in range(100):
        app.processEvents()
        if c.file_path(fid):
            break
        time.sleep(.005)
    assert c.file_path(fid).read_bytes() == data
    assert not c._may_serve(uid, fid)
    assert config.MAX_FILE == 512 * 1024**2


def test_activity_and_blocking(clients):
    _, a, b = clients
    uid = b.base.uid
    assert presence.game_name("CS2.exe") == "Counter-Strike 2"
    assert not presence.game_name("notes.exe")
    assert presence.game_name("GAME.exe", "game.exe") == "game"
    a.decide(uid, "block")
    a.active._on_received(uid, {"t": "call", "action": "invite", "id": "1"*32})
    assert not a.active.call
    a.decide(uid, "unblock")
    a.active.receive_call(uid, {"action": "invite", "id": "2"*32})
    a.active.call["since"] -= 50
    a.active.call_tick()
    assert a.active.call is None


def test_one_microphone_while_browsing(clients):
    _, a, _ = clients
    first = a.active
    cid = first.store.channel_list("voice")[0]["id"]
    first.join_voice(cid)
    second = a.enter("Вторая", "ea"*16)
    assert a.talking() is first
    second.join_voice(cid)
    assert a.talking() is second and first.my_voice is None
    second.leave_voice()
    assert a.talking() is None


def test_animated_profile(tmp_path):
    from PIL import Image
    from marincall.ui.profile import prepare
    path = tmp_path / "source.gif"
    frames = [Image.new("RGB", (200, 150), color=color) for color in ("red", "blue", "green")]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=80, loop=0)
    for banner, size in ((True, (720, 240)), (False, (256, 256))):
        out = prepare(path, banner)
        try:
            with Image.open(out) as image:
                assert image.size == size and image.n_frames == 3
        finally:
            out.unlink()


def test_custom_sounds_without_output(clients):
    _, a, _ = clients
    voice = a.active.voice
    a.base.update(sounds=True, effect_volume=50)
    a.base["effect_files"]["ring"] = "-"
    voice.play("ring")
    assert not voice._fx
    a.base["effect_files"]["ring"] = ""
    voice.play("ring")
    assert len(voice._fx) == 1


def test_large_file_over_old_limit(clients, tmp_path, monkeypatch):
    """Real file producer and receiver, different sender path, simulated interrupted receiver."""
    import queue
    import time
    from marincall.transfers import fingerprint
    app, a, b = clients
    src, dst = a.active, b.active
    path = tmp_path / "large.bin"
    with path.open("wb") as file:
        file.write(secrets.token_bytes(64))
        file.truncate(26 * 1024**2)
    fid = fingerprint(path)
    monkeypatch.setattr(src, "file_path", lambda key: path if key == fid else None)
    a_id, b_id = a.base.uid, b.base.uid
    dst.mesh.peers_map[a_id] = SimpleNamespace(hello={})
    meta = {"id": fid, "size": path.stat().st_size, "name": path.name, "type": "application/octet-stream"}
    src._publish("msg", ch=GENERAL, text="", files=[meta])
    packets = queue.Queue(maxsize=6)

    def send(uid, packet):
        packets.put(packet, timeout=4)
        return True
    monkeypatch.setattr(src.mesh, "send", send)
    monkeypatch.setattr(dst.mesh, "send", lambda uid, msg: src._on_received(b_id, msg))
    dst._on_received(a_id, {"t": "ev", "e": list(src.store.events.values())})
    assert not dst.downloads and not dst.file_path(fid)
    with path.open("rb") as file:
        dst.partial(fid).write_bytes(file.read(1 << 20))
    dst.request_file(fid, prefer=a_id, limit=meta["size"])
    assert dst.downloads[fid]["offset"] == 1 << 20
    while True:
        packet = packets.get(timeout=5)
        assert packet["t"] == "file"
        dst._on_received(a_id, packet)
        if packet["end"]:
            break
    for _ in range(300):
        app.processEvents()
        if dst.file_path(fid):
            break
        time.sleep(.01)
    assert dst.file_path(fid).stat().st_size == meta["size"]
    assert fingerprint(dst.file_path(fid)) == fid
    assert not dst.partial(fid).exists()
