"""Two peers exchanging real co-watch messages without opening a network or audio device."""
from types import SimpleNamespace

import pytest

from marincall.party import Party


def pair(cid):
    store = SimpleNamespace(msg_by_id={
        "a": dict(ch=cid, files=[dict(id="1", type="video/mp4")]),
        "b": dict(ch=cid, files=[dict(id="2", type="video/mp4")]),
        "c": dict(ch="elsewhere", files=[dict(id="3", type="video/mp4")]),
        "d": dict(ch=cid, files=[dict(id="4", type="image/png")]),
    }, deleted=set())
    clients = {}
    sent = []

    def make(me, other):
        def send(uid, msg):
            sent.append(uid)
            if uid in clients:
                clients[uid].receive(me, msg)
        private = cid.startswith("dm:")
        core = SimpleNamespace(me=me, dm_peer={cid: other} if private else {},
                               channel=lambda ch: dict(kind="dm" if private else "text") if ch == cid else None,
                               store_for=lambda ch: store,
                               mesh=SimpleNamespace(peers_map={other: True, "outside": True}, history={}, send=send))
        clients[me] = Party(core)
        return clients[me]

    host, guest = make("alice", "bob"), make("bob", "alice")
    host.start(cid, ["a", "1"])
    assert not guest.host and (cid, "alice") in guest.offers
    guest.join(cid, "alice")
    assert guest.queue == [["a", "1"]]
    return host, guest, sent


@pytest.mark.parametrize("cid", ["d:text:general", "dm:pair"])
def test_party(cid):
    host, guest, sent = pair(cid)
    guest.command("toggle")
    assert not host.playing
    host.command("toggle")
    assert guest.playing
    host.command("seek", 4.25)
    assert 4.25 <= guest.position() < 4.5
    host.command("toggle")
    assert not guest.playing
    host.command("permissions", True)
    guest.command("add", ["b", "2"])
    assert host.queue == [["a", "1"], ["b", "2"]]
    host.command("next")
    assert guest.playing and guest.queue == [["b", "2"]]
    reactions = []
    guest.reaction.connect(lambda uid, emoji: reactions.append((uid, emoji)))
    host.command("react", "😂")
    assert reactions == [("alice", "😂")]
    host.leave()
    assert not guest.host and not guest.offers
    if cid.startswith("dm:"):
        assert "outside" not in sent


def test_reject_wrong_channel_uninvited_controls_and_non_video():
    host, guest, _ = pair("dm:pair")
    packet = dict(ch=host.cid, sid=host.sid, op="command", action="toggle")
    host.receive("bob", packet)
    host.receive("outside", dict(packet, op="join"))
    assert not host.playing and "outside" not in host.members
    host.command("add", ["c", "3"])
    host.command("add", ["d", "4"])
    assert host.queue == [["a", "1"]]
    guest.receive("outside", dict(packet, op="end"))
    assert guest.host
    for value in (float("nan"), -1, "bad", 10 ** 400):
        guest.receive("alice", dict(packet, op="state", pos=value, play=True, queue=host.queue, count=2))
    assert not guest.playing
    guest.leave()
    assert not host.members


def test_queue_removed_message_and_host_timeout():
    host, guest, _ = pair("room")
    host.command("add", ["b", "2"])
    host.core.store_for("room").deleted.add("a")
    host.tick()
    assert guest.queue == [["b", "2"]] and not guest.playing
    guest.last -= 20
    guest.tick()
    assert guest.host is None
