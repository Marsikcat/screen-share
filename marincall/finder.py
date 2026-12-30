"""Query an immutable snapshot of the accessible channels off the Qt GUI thread."""
from heapq import merge

from . import audio, video


def attachment_kind(file):
    if file.get("type", "").startswith("image/"):
        return "image"
    if video.is_video(file):
        return "video"
    if audio.is_voice(file) or file.get("type", "").startswith("audio/"):
        return "audio"
    return "file"


def snapshot(core, cid=None):
    """Only take references to immutable message rows. Keep live dicts on the GUI thread."""
    channels = []
    for store in [core.store, *core.private.values(), *core.dms.values()]:
        edits = store.edits.copy()
        for ch in list(store.messages):
            if (not cid or ch == cid) and core.channel(ch) and core.store_for(ch) is store:
                channels.append((tuple(store.visible_messages(ch)), edits))
    return channels


def _rows(channels):
    def newest(messages, edits):
        for msg in reversed(messages):
            yield msg, edits.get(msg["id"])
    return merge(*(newest(messages, edits) for messages, edits in channels),
                 key=lambda row: (row[0]["ts"], row[0]["id"]), reverse=True)


def find(channels, query="", author=None, since=0, until=0, kind="", gallery=False, limit=30,
         offset=0, cancelled=lambda: False):
    words = query.casefold().split()
    results = []
    for msg, edit in _rows(channels):
        if cancelled() or msg["ts"] < since:
            break
        if until and msg["ts"] >= until or author and msg["author"] != author:
            continue
        files = msg["files"]
        matching = [f for f in files if not kind or kind == "any" or attachment_kind(f) == kind]
        if (kind or gallery) and not matching:
            continue
        if words:
            text = (edit[2] if edit else msg["text"]).casefold()
            if gallery:
                matching = [f for f in matching if all(w in text or w in f["name"].casefold() for w in words)]
            else:
                hay = " ".join([text, *(f["name"].casefold() for f in matching)])
                if not all(w in hay for w in words):
                    continue
        for meta in matching if gallery else [None]:
            if offset:
                offset -= 1
                continue
            results.append((msg, meta))
            if len(results) >= limit:
                return results
    return results
