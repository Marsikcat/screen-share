"""Authority is bound to the invitation. Only the owner commits management decisions."""
import hashlib
import re
import secrets

MAGIC = b"MC12"
ROLES = {"owner": "Владелец", "admin": "Администратор", "moderator": "Модератор",
         "member": "Участник", "banned": "Исключён"}
RANK = {"owner": 3, "admin": 2, "moderator": 1, "member": 0, "banned": -1}
MANAGEMENT = {"room", "ch_new", "ch_ren", "ch_del", "role", "remove"}


def _tag(prefix, uid):
    return hashlib.sha256(prefix + bytes.fromhex(uid)).digest()[:16]


def managed_secret(owner):
    prefix = MAGIC + secrets.token_bytes(12)
    return (prefix + _tag(prefix, owner)).hex()


class Permissions:
    def __init__(self, settings):
        secret = settings.room_secret() if settings.room_closed() else b""
        self.managed = len(secret) == 32 and secret.startswith(MAGIC)
        self.secret = secret
        self.me = settings.uid
        self.owner = self.me if self.is_owner(self.me) else None
        self.grants = {}
        self.banned = frozenset()
        self.scope = ("MarinCall/room/" + settings.room_id() + "/").encode() if self.managed else b""

    def is_owner(self, uid):
        return bool(self.managed and isinstance(uid, str) and re.fullmatch("[0-9a-f]{64}", uid)
                    and self.secret[16:] == _tag(self.secret[:16], uid))

    def role(self, uid):
        if self.is_owner(uid):
            return "owner"
        return self.grants.get(uid, (0, "member"))[1]

    def can_manage(self, uid):
        return not self.managed or self.role(uid) in ("owner", "admin")

    def can_moderate(self, actor, target):
        return self.managed and RANK[self.role(actor)] > RANK[self.role(target)] >= 0

    def apply(self, ev):
        if self.managed and self.is_owner(ev["a"]):
            self.owner = ev["a"]
            if ev["k"] == "role":
                uid = ev["target"]
                if uid != self.owner and ev["s"] > self.grants.get(uid, (0,))[0]:
                    self.grants[uid] = ev["s"], ev["role"]
                    self.banned = frozenset(u for u, (_, role) in self.grants.items() if role == "banned")
