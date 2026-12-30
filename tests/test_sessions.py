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


def test_activity_and_channel_controls(clients):
    import time
    _, left, right = clients
    a, b = left.active, right.active
    received = []
    a.notify.connect(lambda *args: received.append(args))
    original = a.store.create("msg", ch=GENERAL, text="Планы")
    def incoming(text, live=True, reply=None):
        msg = b.store.create("msg", ch=GENERAL, text=text, reply=reply)
        a._on_event(a.store.add(msg), live)
        return msg
    a.s["notify_mentions_only"] = True
    incoming("обычная запись")
    assert not received
    incoming("мой ответ", reply=original["id"])
    assert len(received) == 1
    assert a.s["inbox"][0]["kind"] == "reply"
    a.s["channel_alerts"] = {GENERAL: ["silent", 0]}
    incoming("@Алиса секрет")
    assert len(received) == 1 and len(a.s["inbox"]) == 2
    assert "секрет" not in repr(a.s["inbox"])
    a.s["channel_alerts"] = {GENERAL: ["all", time.time()+3]}
    incoming("сообщение")
    assert len(received) == 1
    a.s["channel_alerts"] = {GENERAL: ["all", time.time()-2]}
    incoming("сообщение")
    assert len(received) == 2
    incoming("@Алиса пропущенное", live=False)
    assert len(received) == 2 and len(a.s["inbox"]) == 3
    a.s["snooze_until"] = time.time()+50
    incoming("@Алиса запись")
    assert len(received) == 2 and len(a.s["inbox"]) == 4
    msg = incoming("@Алиса удаляемое")
    deletion = b.store.create("del", target=msg["id"])
    a._on_event(a.store.add(deletion), True)
    assert not any(n["id"] == msg["id"] for n in a.s["inbox"])
    other = left.enter("Вторая", "ba"*16)
    assert not other.s["inbox"] and not other.s["channel_alerts"] and other.snoozed()


def test_missed_calls(clients):
    _, left, right = clients
    a, b = left.active, right.active
    a._ring(b.me, "1"*32, "incoming")
    a.receive_call(b.me, dict(id="1"*32, action="end"))
    assert [r["kind"] for r in a.s["inbox"]] == ["call"]
    a._ring(b.me, "2"*32, "incoming")
    a.end_call()  # explicitly rejected
    assert len(a.s["inbox"]) == 1
    a._ring(b.me, "3"*32, "incoming")
    a.call["since"] -= 50
    a.call_tick()
    assert len(a.s["inbox"]) == 2
    a._ring(b.me, "4"*32, "incoming")
    a.call_disconnected(b.me)
    assert len(a.s["inbox"]) == 3


def test_search_snapshots_and_filters(clients):
    from marincall.finder import snapshot, find
    _, left, right = clients
    a, b = left.active, right.active
    st = a.store
    first = st.create("msg", ch=GENERAL, text="Старое слово")
    st.create("edit", target=first["id"], text="Новая фраза")
    gone = st.create("msg", ch=GENERAL, text="Удалено")
    st.create("del", target=gone["id"])
    attachment = {"id":"a"*32, "name":"Игры.mp4", "type":"video/mp4", "size":1000}
    movie = b.store.create("msg", ch=GENERAL, text="Фильм", files=[attachment])
    st.add(movie)
    rows = snapshot(a)
    assert len(find(rows)) == 2 and not find(rows,"старое")
    assert find(rows,"фраза",author=a.me)[0][0]["id"] == first["id"]
    assert find(rows,"игры",author=b.me,kind="video",gallery=True)[0][1] == attachment
    assert find(rows,kind="audio") == find(rows,kind="image") == []
    assert not find(rows, since=movie["ts"]+500) and not find(rows, until=first["ts"])
    assert not find(rows, cancelled=lambda: True)
    st.create("msg", ch=GENERAL, text="Потом")
    assert len(find(rows)) == 2 and len(find(snapshot(a))) == 3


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
    from marincall.permissions import managed_secret
    secret = managed_secret(alice)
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
            a2.set_role(bob, "admin")
            await until(lambda: b2.access.role(bob) == "admin")
            b2.create_channel("text", "Проект", [alice])
            await until(lambda: a2.private and b2.private)
            private = next(iter(a2.private))
            a2.send_message(private, "тайна")
            await until(lambda: b2.store_for(private).visible_messages(private))
            assert not b2.store.visible_messages(private)
            b2.send_message(private, "принято")
            await until(lambda: len(a2.store_for(private).visible_messages(private)) == 2)
            a2.set_role(bob, "banned")
            await until(lambda: bob not in a2.mesh.peers_map and bob in b2.access.banned)
            assert bob in ar.mesh.peers_map and bob not in ar.access.banned
            a2.set_role(bob, "member")
            a2.mesh.dial(bob, addrs=roots[1].ep.bound_sockets())
            await until(lambda: bob in a2.mesh.peers_map and bob not in b2.access.banned)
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
            nonce = a.direct.call["id"]
            a.direct.mesh.peers_map[bob].conn.close(0, b"test outage")
            await until(lambda: a.direct.reconnecting and b.direct.reconnecting)
            assert not a.direct.voice.targets and not b.direct.voice.targets
            a.direct.receive_call(bob, {"action": "resumed", "id": "0"*32})
            assert a.direct.reconnecting
            a.direct.call_tick()
            await until(lambda: a.direct.voice.targets == [bob] and b.direct.voice.targets == [alice])
            assert a.direct.call["id"] == nonce and not a.direct.reconnecting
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


def managed_pair(clients):
    from marincall.permissions import managed_secret
    _, a, b = clients
    secret = managed_secret(a.base.uid)
    owner = a.enter("Дом", secret)
    owner.set_room_name("Дом")
    other = b.enter("Комната друга", secret)
    other._on_received(owner.me, {"t": "ev", "e": list(owner.store.events.values())})
    return owner, other


def test_bound_owner_and_permissions(clients):
    from marincall.permissions import managed_secret
    from marincall.store import canonical
    a, b = managed_pair(clients)
    assert a.access.owner == b.access.owner == a.me
    assert a.access.role(b.me) == "member"
    assert b.store.create("role", target=b.me, role="admin") is None
    fake = dict(id=b.me + ":1", a=b.me, s=1, ts=1, k="role", target=b.me, role="admin")
    fake["sig"] = b._sign(b.store.scope + canonical(fake)).hex()
    assert a.store.add(fake) is None
    assert not a._command(b.me, "ch_new", {"kind": "text", "name": "нет"})
    grant = a.set_role(b.me, "admin")
    assert a.access.can_manage(b.me)
    b._on_received(a.me, {"t": "ev", "e": [grant]})
    assert b.access.can_manage(b.me)
    assert a._command(b.me, "ch_new", {"kind": "voice", "name": "Общий"})
    assert not a._command(b.me, "role", {"role": "banned", "target": a.me})
    other = a.book.enter("Та же пара", managed_secret(a.me))
    assert not other.store.add(grant)
    assert a.store.add(grant) is None
    newer = a.set_role(b.me, "moderator")
    assert not a.access.can_manage(b.me)
    assert not a.access.can_moderate(b.me, a.me)
    assert a.access.can_moderate(b.me, "d"*64)
    assert not a._command(b.me, "ch_del", {"target": GENERAL})
    third = b.book.enter("архив", managed_secret(b.me))
    assert not third.store.add(grant)
    b._on_received(a.me, {"t": "ev", "e": [newer]})
    assert Rooms(b.book.base).all[b.s.room_id()].access.role(b.me) == "moderator"


def test_exclusion_and_reentry(clients):
    a, b = managed_pair(clients)
    hello = b.mesh.make_hello(a.me)
    assert a.mesh._hello_ok(b.me, hello)
    assert not a.mesh._hello_ok(b.me, dict(hello, managed=False))
    b.send_message(GENERAL, "проверка")
    msg = next(iter(b.store.msg_by_id))
    a._on_received(b.me, {"t": "ev", "e": [b.store.events[msg]]})
    a.delete_message(msg)
    assert not a.store.visible_messages(GENERAL)
    deny = a.set_role(b.me, "banned")
    assert not a.mesh._hello_ok(b.me, hello)
    assert not a._may_serve(b.me, "1"*32)
    assert a.access.role(b.me) == "banned"
    allow = a.set_role(b.me, "member")
    assert a.mesh._hello_ok(b.me, hello)
    b._on_received(a.me, {"t": "ev", "e": [deny]})
    assert b.me in b.mesh.excluded
    hello = a.mesh.make_hello(b.me)
    assert b.mesh._hello_ok(a.me, hello) and hello["decision"] == allow
    b.mesh.peers_map[a.me] = SimpleNamespace(hello=hello)
    b._on_peer_up(a.me)
    b._on_received(a.me, {"t": "ev", "e": [allow, deny]})
    assert b.access.role(b.me) == "member"


def test_selective_history_and_files(clients, monkeypatch):
    a, b = managed_pair(clients)
    stranger = "d"*64
    event = a.create_channel("text", "Команда", members=[b.me])
    cid = event["id"]
    b._on_received(a.me, {"t": "ev", "e": [event]})
    assert b.channel(cid) and a.store.accessible(cid, b.me)
    assert not a.store.accessible(cid, stranger)
    sent = []
    monkeypatch.setattr(a.mesh, "send", lambda uid, obj: sent.append((uid, obj)) or True)
    a.mesh.peers_map = {b.me: SimpleNamespace(hello={}), stranger: SimpleNamespace(hello={})}
    a.send_message(cid, "секрет")
    a.create_poll(cid, "кто?", ["один", "два"])
    a.send_typing(cid)
    fid = "a"*32
    a._send_prepared(cid, "личный файл", [{"id": fid, "name": "a", "size": 0}], None)
    assert a._may_serve(b.me, fid) and not a._may_serve(stranger, fid)
    b._send_prepared(GENERAL, "другая ссылка", [{"id": fid, "name": "a", "size": 0}], None)
    a._on_received(b.me, {"t": "ev", "e": b.store.missing_for(a.store.vector())})
    assert not a._may_serve(stranger, fid)
    assert not a.store.visible_messages(cid)
    assert "секрет" not in repr(a.store.missing_for({}))
    assert sent and all(u == b.me for u, obj in sent if obj["t"] != "ev")
    messages = [obj for _, obj in sent if obj["t"] == "pe"]
    sent.clear()
    a._on_received(stranger, {"t": "pv", "ch": cid, "v": {}})
    assert not sent
    a._on_received(b.me, {"t": "pv", "ch": cid, "v": {}})
    assert sent[0][1]["t"] == "pe"
    b._on_received(a.me, sent[0][1])
    assert len(b.store_for(cid).visible_messages(cid)) == 3
    assert len(b.search("секрет")) == 1
    mid = b.store_for(cid).visible_messages(cid)[0]["id"]
    b.toggle_reaction(mid, "⭐")
    assert b.store_for(cid).reactions_of(mid)["⭐"] == [b.me]
    assert not b.store.add(messages[0]["e"][0])
    assert Rooms(b.book.base).active.search("секрет")
    hidden = a.create_channel("text", "Один", members=[])
    b._on_received(a.me, {"t": "ev", "e": [hidden]})
    assert not b.channel(hidden["id"]) and hidden["id"] not in b.private
    second = a.create_channel("text", "Вторая группа", members=[stranger])
    a._send_prepared(second["id"], "те же байты", [{"id": fid, "name": "a", "size": 0}], None)
    assert a._may_serve(b.me, fid) and a._may_serve(stranger, fid)
    assert a._private_sources(fid) == {stranger, b.me}
    a.delete_channel(second["id"])
    assert a._private_sources(fid) == {b.me} and not a._may_serve(stranger, fid)
    voice = a.create_channel("voice", "Секрет", members=[b.me])["id"]
    a.join_voice(voice)
    a._set_state(stranger, {"voice": voice, "streaming": True})
    a._set_state(b.me, {"voice": voice})
    assert a.voice.targets == [b.me]
    assert a.public_state(stranger)["voice"] is None and not a._hello_payload()["state"]
    assert a.public_state(b.me)["voice"] == voice
    a.leave_voice()


def test_timeout_and_explicit_hangup(clients):
    _, a, b = clients
    c, peer = a.active, b.active.me
    for explicit in (True, False):
        nonce = secrets.token_hex(16)
        c._ring(peer, nonce, "incoming")
        c.accept_call()
        c._on_peer_down(peer)
        assert c.reconnecting and "Переподключение" in c.call_status()
        c._set_state(peer, {"voice": "call:" + nonce})
        assert not c.states[peer]["voice"]
        if explicit:
            c.end_call()
        else:
            c.call["until"] = 0
            c.call_tick()
        c.receive_call(peer, {"action": "resume", "id": nonce})
        assert not c.call and not c.my_voice


def test_image_budget():
    from marincall.resources import ImageCache
    cache = ImageCache(12)
    px = SimpleNamespace(width=lambda: 1, height=lambda: 1, depth=lambda: 32)
    for x in range(3):
        cache[x] = px
    assert cache.get(0) is px
    cache[3] = px
    assert cache.get(1) is None and cache.used == 12
    cache.resize(4)
    assert cache.get(3) is px and cache.used == 4
    cache[3] = px
    assert cache.used == 4
    cache.clear()
    assert cache.used == 0
