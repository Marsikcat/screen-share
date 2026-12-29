"""Resumable content-addressed transfers over the room's authenticated iroh connections."""
import base64
import hashlib
import mimetypes
import re
import tempfile
import threading
import time
from pathlib import Path

from .config import FILES_DIR, AUTO_FILE, MAX_FILE

FILE_CHUNK = 192 * 1024


def fingerprint(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()[:32]


class Transfers:
    def import_file(self, path):
        path = Path(path)
        tmp = None
        try:
            if path.stat().st_size > MAX_FILE:
                raise ValueError
            h = hashlib.sha256()
            with path.open("rb") as f, tempfile.NamedTemporaryFile(dir=FILES_DIR, delete=False, suffix=".import") as out:
                tmp = Path(out.name)
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    if out.tell() + len(chunk) > MAX_FILE:
                        raise ValueError
                    h.update(chunk)
                    out.write(chunk)
                size = out.tell()
            fid = h.hexdigest()[:32]
            if not (FILES_DIR / fid).exists():
                tmp.replace(FILES_DIR / fid)
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            return {"id": fid, "name": path.name[:120], "size": size, "type": ctype}
        except ValueError:
            self.toast.emit(f"«{path.name}» больше 512 МБ", "error")
        except OSError:
            self.toast.emit(f"Не удалось сохранить «{path.name}». Проверьте свободное место", "error")
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    def partial(self, fid):
        return FILES_DIR / f"{self.s.room_id()}-{fid}.part"

    def request_file(self, fid, prefer=None, only=None, limit=None):
        if not re.fullmatch(r"[0-9a-f]{32}", fid) or self.file_path(fid) or fid in self.downloads:
            return
        if limit is not None:
            self._limits[fid] = min(MAX_FILE, max(0, limit))
        if only:
            self._private_files[fid] = only
        only = only or self._private_files.get(fid)
        if self.direct and (not only or not self.book.accepted(only)):
            return
        asked = self.wanted.setdefault(fid, set())
        peers = [u for u in list(self.mesh.peers_map) if u not in asked and (only is None or u == only)]
        private = self._private_sources(fid)
        if private is not None and not only:
            peers = [u for u in peers if u in private]
        if prefer in peers:
            peers.remove(prefer)
            peers.insert(0, prefer)
        if not peers:
            return
        path = self.partial(fid)
        off = path.stat().st_size if path.exists() else 0
        if off >= self._limits.get(fid, AUTO_FILE):
            off = 0
        uid = peers[0]
        asked.add(uid)
        self.downloads[fid] = {"from": uid, "path": path, "got": off, "at": time.monotonic(),
                               "start": time.monotonic(), "offset": off, "speed": 0}
        self.mesh.send(uid, {"t": "file_get", "id": fid, "off": off})

    @staticmethod
    def _references(st, fid, author=None):
        for mid, msg in st.msg_by_id.items():
            if mid in st.deleted or (author and msg["author"] != author):
                continue
            if any(f["id"] == fid for f in msg["files"]):
                return True
            if any(v[2]["image"] == fid for v in st.embeds.get(mid, {}).values()):
                return True
        return False

    def _private_sources(self, fid):
        # The same bytes can be shared in multiple channels with different audiences.
        # A deleted channel no longer grants access, even if its log is still on disk.
        matches = [cid for cid, st in self.private.items() if self._references(st, fid)]
        if not matches or self._references(self.store, fid, author=self.me):
            return None
        return {uid for cid in matches for uid in self.channel_peers(cid)}

    def _may_serve(self, uid, fid):
        if uid in self.access.banned or self.me in self.access.banned:
            return False
        # A reference written by another peer cannot grant them access to a
        # cached private attachment. Only our own explicit re-share can do that.
        private = [cid for cid, st in self.private.items() if self._references(st, fid)]
        if any(self.store.accessible(cid, uid) for cid in private):
            return True
        if private:
            return (fid in (self.s.get("avatar"), self.s.get("banner"))
                    or self._references(self.store, fid, author=self.me)
                    or uid in self.dms and self._references(self.dms[uid], fid, author=self.me))
        # A hash from an unrelated room is not permission to read the shared cache.
        if fid in (self.s.get("avatar"), self.s.get("banner")):
            return True
        if not self.direct and (fid in self.mail.blob_ids() or fid in self.store.sound_files()
                                or any(a[2] == fid for a in (*self.store.avatars.values(), *self.store.banners.values()))):
            return True
        return any(st is not None and self._references(st, fid) for st in (self.store, self.dms.get(uid)))

    def _serve_file(self, uid, fid, offset=0):
        path = self.file_path(fid) if re.fullmatch(r"[0-9a-f]{32}", fid) else None
        key = uid, fid
        if not path or not self._may_serve(uid, fid) or not isinstance(offset, int) or offset < 0:
            self.mesh.send(uid, {"t": "file_missing", "id": fid})
            return
        if key in self._uploads or len(self._uploads) >= 16:
            return
        self._uploads.add(key)

        def run():
            try:
                size = path.stat().st_size
                with path.open("rb") as f:
                    off = offset if offset < size else 0
                    f.seek(off)
                    while True:
                        chunk = f.read(FILE_CHUNK)
                        if not chunk and off < size:
                            break
                        if not self.mesh.send(uid, {"t": "file", "id": fid, "off": off, "size": size,
                                                    "data": base64.b64encode(chunk).decode(),
                                                    "end": off + len(chunk) >= size}):
                            break
                        off += len(chunk)
                        if off >= size:
                            break
            except OSError:
                self.mesh.send(uid, {"t": "file_missing", "id": fid})
            finally:
                self._uploads.discard(key)
        threading.Thread(target=run, daemon=True).start()

    def _restart_download(self, fid, retry=True):
        dl = self.downloads.pop(fid, None)
        if dl and retry:
            self.wanted.setdefault(fid, set()).discard(dl["from"])
        self.request_file(fid)

    def _check_downloads(self):
        for fid, dl in list(self.downloads.items()):
            if time.monotonic() - dl["at"] > 30 and not dl.get("verifying"):
                self._restart_download(fid)

    def _receive_chunk(self, uid, msg):
        fid = str(msg.get("id", ""))
        dl = self.downloads.get(fid)
        if not dl or dl["from"] != uid or dl.get("verifying"):
            return
        try:
            size, off = int(msg["size"]), int(msg["off"])
            data = base64.b64decode(msg["data"], validate=True)
        except (TypeError, ValueError, KeyError, OverflowError):
            return
        if off == 0 and dl["got"] == dl["offset"]:  # older sender starts at zero
            dl["got"] = dl["offset"] = 0
        if (off != dl["got"] or not 0 <= size <= self._limits.get(fid, AUTO_FILE) or
                size != dl.get("size", size) or off + len(data) > size or len(data) > FILE_CHUNK
                or (not data and size) or bool(msg.get("end")) != (off + len(data) == size)):
            self._restart_download(fid, retry=False)
            return
        try:
            with dl["path"].open("ab" if off else "wb") as f:
                f.write(data)
        except OSError:
            self.downloads.pop(fid, None)
            self.toast.emit("Не удалось записать файл. Проверьте свободное место", "error")
            return
        dl.update(got=off + len(data), size=size, at=time.monotonic())
        dl["speed"] = (dl["got"] - dl["offset"]) / max(0.1, dl["at"] - dl["start"])
        if msg.get("end"):
            dl["verifying"] = True

            def check():
                try:
                    valid = fingerprint(dl["path"]) == fid
                except OSError:
                    valid = False
                self._checked.emit(fid, dl, valid)
            threading.Thread(target=check, daemon=True).start()

    def finish_file(self, fid, dl, valid):
        if self.downloads.get(fid) is not dl:
            return
        self.downloads.pop(fid)
        try:
            if not valid:
                dl["path"].unlink(missing_ok=True)
                self.toast.emit("Файл повреждён. Повторите загрузку", "error")
                self.request_file(fid)
                return
            dl["path"].replace(FILES_DIR / fid)
        except OSError:
            self.toast.emit("Не удалось сохранить файл", "error")
            return
        self._limits.pop(fid, None)
        self.wanted.pop(fid, None)
        self.file_ready.emit(fid)
        if fid in self.mail.blobs:
            self._unseal(fid)
        if fid in self._avatar_files:
            self._avatar_files.pop(fid)
            self.members_changed.emit()
