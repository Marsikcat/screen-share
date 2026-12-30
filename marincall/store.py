"""
Serverless chat state.

Every change (message, edit, reaction, new channel…) is an event in its
author's append-only log: id "<uid>:<seq>". Peers replicate logs by
exchanging version vectors ({author: highest contiguous seq}) and sending
what the other side lacks, so anyone who was offline catches up from
whoever is online. State is rebuilt from events with last-writer-wins rules,
so every peer converges to the same result regardless of arrival order.

Authors are ed25519 public keys and every event carries the author's
signature, so a peer relaying history cannot forge or alter someone else's
messages. History from 2.x (unsigned, short ids) is kept as a local,
read-only archive and is not replicated.
"""

import bisect
from functools import partial
import hashlib
import json
import re
import time

from . import history
from .config import MAX_TEXT
from .permissions import MANAGEMENT, ROLES

UID_RE = re.compile(r"^[0-9a-f]{64}$")           # ed25519 public key
LEGACY_UID_RE = re.compile(r"^[0-9a-f]{24}$")    # 2.x random ids
SIG_RE = re.compile(r"^[0-9a-f]{128}$")
FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# message and channel ids are "<author>:<seq>" — longer than the 64-hex key itself.
# 3.0–3.2 cut them to 64 characters, which broke replies, reactions, edits, deletes and
# messages in user-created channels.
ID_LIMIT = 96
KINDS = {"msg", "edit", "del", "react", "ch_new", "ch_ren", "ch_del", "profile", "room", "avatar",
         "pin", "embed", "sound", "poll_new", "vote", "banner", "role", "remove"}
FUTURE_KIND_RE = re.compile(r"^[a-z_]{1,16}$")
FUTURE_LIMIT = 8192             # bytes: an event of a kind from a newer version, kept as it is

# Fixed ids so every peer has the same starter channels without coordination.
DEFAULT_CHANNELS = [
    ("d:text:general", "text", "общий", "Болтаем обо всём"),
    ("d:text:media", "text", "медиа", "Картинки, видео, ссылки"),
    ("d:voice:general", "voice", "Общий", ""),
    ("d:voice:games", "voice", "Игровой", ""),
]


def now_ms():
    return int(time.time() * 1000)


EARLIEST = 2 * 86400 * 1000         # 3 Jan 1970: Windows cannot format times before the epoch


def shown_ts(ts):
    """Where a message sits in the chat. The author's clock decides — unless it is in the future
    (a PC with a wrong date): then it is "now", or such a message would stick to the bottom
    forever and push the «read» mark past every real message after it."""
    return max(EARLIEST, min(ts, now_ms() + 60_000))


def display_name(name):
    """Names people choose are shown as text: Qt would render «<b>…</b>» in a label as markup."""
    return str(name).replace("<", "‹").replace(">", "›")


def author_of(event_id):
    return str(event_id).split(":", 1)[0]


def clean(value, limit):
    return str(value or "").strip()[:limit]


def text_channel_name(value):
    value = " ".join(str(value or "").split()).lower().replace(" ", "-")
    return re.sub(r"-{2,}", "-", value).strip("-")[:32]


def canonical(ev):
    """The exact bytes that get signed: the normalised event without its signature."""
    body = {k: v for k, v in ev.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def validate(ev, legacy=False, need_sig=True, suffix=""):
    """Normalise an event; None if it is malformed. Signatures are checked by Store.add."""
    if not isinstance(ev, dict):
        return None
    a, s, k = str(ev.get("a", "")), ev.get("s"), ev.get("k")
    if not (LEGACY_UID_RE if legacy else UID_RE).match(a) or not isinstance(s, int) or s < 1:
        return None
    if not isinstance(k, str) or ev.get("id") != f"{a}:{s}{suffix}" or not isinstance(ev.get("ts"), int):
        return None
    if k not in KINDS:
        # a kind from a newer version: keep it and pass it on unchanged, so its author's log
        # has no gap here (3.5 and older dropped them and re-asked for them on every connect)
        if legacy or not isinstance(k, str) or not FUTURE_KIND_RE.match(k) or not need_sig \
                or not SIG_RE.match(str(ev.get("sig", ""))):
            return None
        try:
            if len(json.dumps(ev, ensure_ascii=False)) > FUTURE_LIMIT:
                return None
        except (TypeError, ValueError):
            return None
        return dict(ev)
    out = {"id": ev["id"], "a": a, "s": s, "k": k, "ts": ev["ts"]}
    if not legacy and need_sig:
        if not SIG_RE.match(str(ev.get("sig", ""))):
            return None
        out["sig"] = ev["sig"]
    if k == "msg":
        out["ch"] = clean(ev.get("ch"), ID_LIMIT)
        out["text"] = clean(ev.get("text"), MAX_TEXT)
        out["reply"] = clean(ev.get("reply"), ID_LIMIT) or None
        files = []
        for f in (ev.get("files") or [])[:10]:
            if isinstance(f, dict) and FILE_ID_RE.match(str(f.get("id", ""))):
                files.append({"id": f["id"], "name": clean(f.get("name"), 120) or "file",
                              "size": int(f.get("size") or 0), "type": clean(f.get("type"), 100)})
        out["files"] = files
        if not out["ch"] or not (out["text"] or files):
            return None
    elif k in ("edit", "del", "react", "ch_ren", "ch_del", "pin"):
        out["target"] = clean(ev.get("target"), ID_LIMIT)
        if not out["target"]:
            return None
        if k == "edit":
            out["text"] = clean(ev.get("text"), MAX_TEXT)
        elif k == "react":
            out["emoji"] = clean(ev.get("emoji"), 16)
            out["on"] = bool(ev.get("on"))
            if not out["emoji"]:
                return None
        elif k == "ch_ren":
            out["name"] = clean(ev.get("name"), 32)
            out["topic"] = clean(ev.get("topic"), 200)
        elif k == "pin":
            out["on"] = bool(ev.get("on"))
    elif k == "role":
        target, role = ev.get("target"), ev.get("role")
        if not isinstance(target, str) or not UID_RE.fullmatch(target) or not isinstance(role, str) or role not in ROLES or role == "owner":
            return None
        out.update(target=target, role=role)
    elif k == "remove":
        out["target"] = clean(ev.get("target"), ID_LIMIT)
        if not out["target"]:
            return None
    elif k == "ch_new":
        if "members" in ev:
            members = ev["members"]
            if not isinstance(members, list) or not 1 <= len(members) <= 64 or not all(
                    isinstance(u, str) and UID_RE.fullmatch(u) for u in members) or a not in members:
                return None
            out["members"] = sorted(set(members))
        out["kind"] = "voice" if ev.get("kind") == "voice" else "text"
        out["name"] = clean(ev.get("name"), 32)
        if not out["name"]:
            return None
    elif k == "profile":
        out["name"] = clean(ev.get("name"), 32)
        out["color"] = clean(ev.get("color"), 7)
    elif k == "room":
        out["name"] = clean(ev.get("name"), 48)
    elif k in ("poll_new", "vote"):
        out["target"] = clean(ev.get("target"), ID_LIMIT)
        if not out["target"]:
            return None
        if k == "poll_new":
            values = ev.get("options")
            if author_of(out["target"]) != a or not isinstance(values, list) or not 2 <= len(values) <= 10:
                return None
            if any(not isinstance(x, str) or not x.strip() or len(x) > 80 for x in values):
                return None
            out["options"] = [x.strip() for x in values]
            if len(set(x.casefold() for x in out["options"])) != len(values):
                return None
        else:
            index = ev.get("index")
            if type(index) is not int or not -1 <= index < 10:
                return None
            out["index"] = index
    elif k in ("avatar", "banner"):          # a picture from the shared files, "" = back to the letter
        fid = str(ev.get("file") or "")
        if fid and not FILE_ID_RE.match(fid):
            return None
        out["file"] = fid
    elif k == "embed":           # a link preview, made by the message's author
        out["target"] = clean(ev.get("target"), ID_LIMIT)
        out["url"] = clean(ev.get("url"), 500)
        out["title"] = clean(ev.get("title"), 200)
        out["desc"] = clean(ev.get("desc"), 300)
        out["site"] = clean(ev.get("site"), 60)
        fid = str(ev.get("image") or "")
        if fid and not FILE_ID_RE.match(fid):
            return None
        out["image"] = fid
        if not out["target"] or not out["url"].startswith(("http://", "https://")) \
                or not (out["title"] or fid):
            return None
    elif k == "sound":           # the soundboard: add a sound (file), or remove one (target)
        fid = str(ev.get("file") or "")
        if fid and not FILE_ID_RE.match(fid):
            return None
        out["file"] = fid
        out["name"] = clean(ev.get("name"), 32)
        out["emoji"] = clean(ev.get("emoji"), 16)
        out["target"] = clean(ev.get("target"), ID_LIMIT)
        if not ((fid and out["name"]) or out["target"]):
            return None
    return out


def _decode(line, legacy=False, suffix=""):
    try:
        return validate(json.loads(line), legacy=legacy, suffix=suffix)
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return None


class Store:
    def __init__(self, room_dir, me, sign, verify, access=None, private=None):
        """sign(bytes) -> 64-byte signature; verify(author_hex, bytes, sig_bytes) -> bool."""
        self.access = access
        self.private = private
        self.scope = access.scope if access else b""
        self.suffix = ""
        if private:
            self.scope += private["id"].encode() + b"/"
            self.suffix = ":" + hashlib.sha256(self.scope).hexdigest()[:16]
        self.me = me
        self.sign, self.verify = sign, verify
        self.log_path = room_dir / "events3.jsonl"
        self.legacy_path = room_dir / "events.jsonl"      # 2.x history
        self.events = history.Events()
        self.history = history.History(self.log_path, self.suffix, partial(_decode, suffix=self.suffix))
        self._check_tail = True
        self._visible = {}
        self._highest, self._vector = {}, {}
        self.seqs = {}              # author -> set of seqs we hold
        self.channels = {}
        self._pending_channels = {}  # another author's Firebase snapshot can arrive first
        self.messages = {}          # channel id -> [msg] sorted by key
        self.msg_by_id = {}
        self.edits = {}             # msg id -> (ts, event id, text)
        self.deleted = set()
        self.reactions = {}         # msg id -> {emoji: {uid: (ts, event id, on)}}
        self.pins = {}              # msg id -> (ts, event id, pinned, by whom) — last one wins
        self.profiles = {}          # uid -> {name, color, _v}
        self.polls, self.votes, self.replies, self.banners = {}, {}, {}, {}
        self.avatars = {}           # uid -> (ts, event id, file id or "")
        self.embeds = {}            # msg id -> {url: (ts, event id, card)}
        self.sounds = {}            # sound id (its event id) -> {id, name, emoji, file, by, ts}
        self._sounds_removed = set()
        self.room_name = (0, "", "")
        for i, (cid, kind, name, topic) in enumerate(DEFAULT_CHANNELS):
            self.channels[cid] = {"id": cid, "kind": kind, "name": name, "topic": topic,
                                  "order": i, "deleted": False, "_v": (0, "")}
        self._load()

    # ── persistence ─────────────────────────────────────────────────
    def _load(self):
        for path, legacy in ((self.legacy_path, True), (self.log_path, False)):
            if not path.exists():
                continue
            if not legacy and path.stat().st_size >= history.INDEX_AFTER:
                for ev, ref in self.history.entries():
                    if ev["id"] not in self.events and self._permitted(ev):
                        self._apply(ev, ref)
            else:
                with path.open("rb") as f:
                    for line in f:
                        ev = _decode(line, legacy, self.suffix)
                        if ev and ev["id"] not in self.events and self._permitted(ev):
                            self._apply(ev)

    def _append(self, ev):
        with self.log_path.open("a+b") as f:
            if self._check_tail and f.tell():
                # Keep the new event separate if a crash left a torn last record.
                f.seek(-1, 2)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            self._check_tail = False
            offset = f.tell()
            f.write((json.dumps(ev, ensure_ascii=False) + "\n").encode())
        if ev["k"] == "msg" and offset >= history.INDEX_AFTER:
            return self.history, offset, self.history.flags(ev)
        return None

    # ── replication ─────────────────────────────────────────────────
    def vector(self):
        """Highest seq per author with no gaps below it."""
        return self._vector.copy()

    def batches_for(self, vec, limit=300):
        """Read only missing payloads. Bound memory when a new peer needs the whole log."""
        batch = []
        for author in sorted(self._vector):
            seen = vec.get(author, 0)
            if type(seen) is not int or seen < 0:
                seen = 0
            highest = self._highest[author]
            if seen >= highest:
                continue
            if highest == self._vector[author]:
                seqs = range(seen + 1, highest + 1)
            else:
                seqs = sorted(n for n in self.seqs[author] if n > seen)
            for seq in seqs:
                batch.append(self.events[f"{author}:{seq}{self.suffix}"])
                if len(batch) == limit:
                    yield batch
                    batch = []
        if batch:
            yield batch

    def missing_for(self, vec):
        return [ev for batch in self.batches_for(vec) for ev in batch]

    def _permitted(self, ev):
        if not self.scope:
            return ev["k"] not in ("role", "remove") and "members" not in ev
        if self.private:
            if ev["a"] not in self.private["members"] or ev["k"] not in (
                    "msg", "react", "edit", "del", "remove", "embed", "pin", "poll_new", "vote"):
                return False
            if ev["k"] == "msg" and ev["ch"] != self.private["id"]:
                return False
        return ev["k"] not in MANAGEMENT or self.access.is_owner(ev["a"])

    def add(self, ev):
        """Store an event from the network. Returns the normalised event if it was new and
        genuinely signed by its author."""
        try:
            ev = validate(ev, suffix=self.suffix)
        except (ValueError, KeyError, TypeError, OverflowError):
            return None
        if not ev or ev["id"] in self.events or not self._permitted(ev):
            return None
        if self.scope and ev["a"] in self.access.banned:
            return None
        if not self.verify(ev["a"], self.scope + canonical(ev), bytes.fromhex(ev["sig"])):
            return None
        ref = self._append(ev)
        self._apply(ev, ref)
        return ev

    def create(self, event_kind, **payload):
        seq = self._highest.get(self.me, 0) + 1
        ev = validate({"id": f"{self.me}:{seq}{self.suffix}", "a": self.me, "s": seq, "k": event_kind,
                       "ts": now_ms(), **payload}, need_sig=False, suffix=self.suffix)
        if not ev:
            return None
        ev["sig"] = self.sign(self.scope + canonical(ev)).hex()
        return self.add(ev)

    # ── state rebuild ───────────────────────────────────────────────
    def _apply(self, ev, ref=None):
        if self.scope and not self.private:
            self.access.apply(ev)
        uid, seq = ev["a"], ev["s"]
        seqs = self.seqs.setdefault(uid, set())
        seqs.add(seq)
        if len(uid) == 64:
            self._highest[uid] = max(seq, self._highest.get(uid, 0))
            contiguous = self._vector.get(uid, 0)
            while contiguous + 1 in seqs:
                contiguous += 1
            self._vector[uid] = contiguous
        k, v = ev["k"], (ev["ts"], ev["id"])
        self.events.rows[ev["id"]] = ev
        if k == "msg":
            ts = shown_ts(ev["ts"])
            if ref:
                log, offset, flags = ref
                msg = history.Message(log, offset, ev["id"], uid, ev["ch"], ts, ev["reply"], flags)
                self.events.rows[ev["id"]] = msg
            else:
                msg = {"id": ev["id"], "author": uid, "ch": ev["ch"], "ts": ts,
                       "text": ev["text"], "reply": ev["reply"], "files": ev["files"]}
            rows = self.messages.setdefault(ev["ch"], [])
            if not rows or self.sort_key(rows[-1]) <= (ts, ev["id"]):
                rows.append(msg)
            else:
                bisect.insort(rows, msg, key=self.sort_key)
            self._visible.pop(ev["ch"], None)
            self.msg_by_id[msg["id"]] = msg
            if msg["reply"]:
                self.replies.setdefault(msg["reply"], set()).add(msg["id"])
        elif k == "poll_new":
            target = ev["target"]
            old = self.polls.get(target)
            if ev["a"] == author_of(target) and (not old or ev["s"] < old["s"]):
                self.polls[target] = ev
        elif k == "vote":
            voters = self.votes.setdefault(ev["target"], {})
            if ev["s"] > voters.get(ev["a"], (0,))[0]:
                voters[ev["a"]] = ev["s"], ev["index"]
        elif k == "edit":
            if author_of(ev["target"]) == ev["a"]:
                cur = self.edits.get(ev["target"])
                if cur is None or v > cur[:2]:
                    self.edits[ev["target"]] = (*v, ev["text"])
        elif k in ("del", "remove"):
            if k == "remove" or author_of(ev["target"]) == ev["a"]:
                self.deleted.add(ev["target"])
                self._visible.clear()
        elif k == "react":
            per = self.reactions.setdefault(ev["target"], {}).setdefault(ev["emoji"], {})
            cur = per.get(ev["a"])
            if cur is None or v > cur[:2]:
                per[ev["a"]] = (*v, ev["on"])
        elif k == "ch_new":
            name = display_name(text_channel_name(ev["name"]) if ev["kind"] == "text" else ev["name"])
            self.channels[ev["id"]] = {"id": ev["id"], "kind": ev["kind"], "name": name or "канал",
                                       "topic": "", "order": ev["ts"], "deleted": False, "_v": v}
            if "members" in ev:
                self.channels[ev["id"]]["members"] = ev["members"]
            for pending in self._pending_channels.pop(ev["id"], {}).values():
                self._apply_channel_change(pending)
        elif k in ("ch_ren", "ch_del"):
            ch = self.channels.get(ev["target"])
            if ch:
                self._apply_channel_change(ev)
            else:
                pending = self._pending_channels.setdefault(ev["target"], {})
                prev = pending.get(k)
                if prev is None or v > (prev["ts"], prev["id"]):
                    pending[k] = ev
        elif k == "profile":
            cur = self.profiles.get(ev["a"])
            if cur is None or v > cur["_v"]:
                self.profiles[ev["a"]] = {"name": display_name(ev["name"]), "color": ev["color"], "_v": v}
        elif k == "room":
            if v > self.room_name[:2]:
                self.room_name = (*v, display_name(ev["name"]))
        elif k in ("avatar", "banner"):
            images = self.avatars if k == "avatar" else self.banners
            cur = images.get(ev["a"])
            if cur is None or v > cur[:2]:
                images[ev["a"]] = (*v, ev["file"])
        elif k == "pin":                 # anyone in the room may pin, as in a small Discord server
            cur = self.pins.get(ev["target"])
            if cur is None or v > cur[:2]:
                self.pins[ev["target"]] = (*v, ev["on"], ev["a"])
        elif k == "embed":
            if author_of(ev["target"]) == ev["a"]:
                per = self.embeds.setdefault(ev["target"], {})
                cur = per.get(ev["url"])
                if cur is None or v > cur[:2]:
                    per[ev["url"]] = (*v, {key: ev[key] for key in ("url", "title", "desc", "site", "image")})
        elif k == "sound":               # anyone may add or remove one, like pins
            if ev["target"]:
                self._sounds_removed.add(ev["target"])
                self.sounds.pop(ev["target"], None)
            elif ev["id"] not in self._sounds_removed:
                self.sounds[ev["id"]] = {"id": ev["id"], "name": display_name(ev["name"]),
                                         "emoji": ev["emoji"] or "🔊",
                                         "file": ev["file"], "by": ev["a"], "ts": ev["ts"]}

    def _apply_channel_change(self, ev):
        ch = self.channels[ev["target"]]
        version = ev["ts"], ev["id"]
        if ev["k"] == "ch_del":
            ch["deleted"] = True
        elif version > ch["_v"]:
            name = text_channel_name(ev["name"]) if ch["kind"] == "text" else ev["name"]
            ch["name"] = display_name(name) or ch["name"]
            ch["topic"] = ev.get("topic", ch["topic"])
            ch["_v"] = version

    # ── queries ─────────────────────────────────────────────────────
    @staticmethod
    def sort_key(msg):
        return (msg["ts"], msg["id"])

    def accessible(self, cid, uid):
        if self.scope and uid in self.access.banned:
            return False
        ch = self.channels.get(cid)
        return bool(ch and not ch["deleted"] and ("members" not in ch or uid in ch["members"]))

    def channel_list(self, kind):
        chans = [c for c in self.channels.values() if c["kind"] == kind and self.accessible(c["id"], self.me)]
        return sorted(chans, key=lambda c: (c["order"], c["id"]))

    def channel(self, cid):
        ch = self.channels.get(cid)
        return ch if self.accessible(cid, self.me) else None

    def visible_messages(self, cid):
        rows = self.messages.get(cid, [])
        if not self.deleted:
            return rows
        if cid not in self._visible:
            self._visible[cid] = [m for m in rows if m["id"] not in self.deleted]
        return self._visible[cid]

    def may_mention(self, msg):
        return not isinstance(msg, history.Message) or msg.flags & 2 or msg.id in self.edits

    def text_of(self, msg):
        edit = self.edits.get(msg["id"])
        return edit[2] if edit else msg["text"]

    def is_edited(self, msg):
        return msg["id"] in self.edits

    def reactions_of(self, mid):
        out = {}
        for emoji, users in self.reactions.get(mid, {}).items():
            on = [uid for uid, st in users.items() if st[2]]
            if on:
                out[emoji] = on
        return out

    def embeds_of(self, mid):
        """Link cards of a message, in the order they were made."""
        return [e[2] for e in sorted(self.embeds.get(mid, {}).values(), key=lambda e: e[:2])]

    def sound_list(self):
        return sorted(self.sounds.values(), key=lambda x: (x["ts"], x["id"]))

    def sound_files(self):
        return {x["file"] for x in list(self.sounds.values())}

    def is_pinned(self, mid):
        pin = self.pins.get(mid)
        return bool(pin and pin[2]) and mid not in self.deleted

    def pinned(self, cid):
        """Pinned messages of a channel, the most recently pinned first."""
        msgs = [m for m in self.messages.get(cid, []) if self.is_pinned(m["id"])]
        return sorted(msgs, key=lambda m: self.pins[m["id"]][:2], reverse=True)

    def search(self, query, cid=None, limit=200):
        """Messages whose text (or attached file name) has every word of `query`, newest first."""
        words = [w for w in query.casefold().split() if w]
        if not words:
            return []
        out = []
        for ch in ([cid] if cid else list(self.messages)):
            for m in self.messages.get(ch, []):
                if m["id"] in self.deleted:
                    continue
                hay = " ".join([self.text_of(m), *(f["name"] for f in m["files"])]).casefold()
                if all(w in hay for w in words):
                    out.append(m)
        out.sort(key=self.sort_key, reverse=True)
        return out[:limit]

    def last_ts(self, cid):
        msgs = self.messages.get(cid)
        return msgs[-1]["ts"] if msgs else 0

    def thread(self, mid):
        root = self.msg_by_id.get(mid)
        if root is None:
            return []
        pending, seen, rows = [mid], set(), []
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            m = self.msg_by_id[key]
            if m["ch"] == root["ch"]:
                if key not in self.deleted:
                    rows.append(m)
                pending.extend(self.replies.get(key, ()))
        return sorted(rows, key=self.sort_key)

    def poll_result(self, mid):
        poll = self.polls.get(mid)
        if not poll or mid not in self.msg_by_id or mid in self.deleted:
            return None
        counts = [0] * len(poll["options"])
        voters = self.votes.get(mid, {})
        for _, index in voters.values():
            if 0 <= index < len(counts):
                counts[index] += 1
        return poll["options"], counts, voters.get(self.me, (0, -1))[1]

    def avatar_of(self, uid):
        return (self.avatars.get(uid) or (0, "", ""))[2]

    def display_room_name(self, fallback):
        return self.room_name[2] or fallback
