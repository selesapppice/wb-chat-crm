"""Resolve customer attachments from saved WB records, never from a client-provided URL."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from .return_f12 import ARCHIVED_MEDIA, PHOTO_URL, VIDEO_URL
from .review_f12 import review_raw


CDN = re.compile(
    r"(?:(?:chat|claim)-basket-\d+|videofeedback\d+|feedback(?:photos)?\d*)\.wbbasket\.ru"
    r"|mow-feedback-uuid-\d+-cdn-\d+\.geobasket\.ru"
)


def public_media_url(value):
    if not isinstance(value, str) or not value or len(value) > 4000:
        return None
    url = "https:" + value if value.startswith("//") else value
    if ARCHIVED_MEDIA.fullmatch(url):
        return url
    if not url.isascii() or "\\" in url or any(ord(c) < 33 or ord(c) == 127 for c in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (parts.scheme == "https" and CDN.fullmatch(parts.netloc) and parts.path.strip("/")
            and not parts.query and not parts.fragment and ".." not in parts.path.split("/")):
        return url
    return None


@dataclass(frozen=True)
class Attachment:
    kind: str
    original: str | None = None
    download_id: str | None = None
    name: str | None = None

    @property
    def stream(self):
        return bool(self.original and self.original.lower().endswith(".m3u8"))

    def key(self, row, source):
        # A changed attachment at the same array offset must not serve the former file.
        identity = [row.account_id, source, row.id, self.kind, self.download_id or self.original]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def view(self, row, source):
        local = None
        if row.id and (self.original or self.download_id) and not self.stream:
            local = f"/api/media/{row.account_id}/{source}/{row.id}/{self.key(row, source)}"
        return {"url": local, "original_url": self.original, "kind": self.kind,
                "name": self.name, "stream": self.stream}


def _list(value):
    if isinstance(value, list):
        return value
    return [value] if value else []


def _attachment(item, kind, *, chat=False):
    if not isinstance(item, dict):
        return Attachment(kind, public_media_url(item))
    download_id = None
    if chat and isinstance(item.get("downloadID"), str):
        try:
            download_id = str(UUID(item["downloadID"]))
        except ValueError:
            pass
    keys = VIDEO_URL if kind == "video" else PHOTO_URL
    original = next((url for field in (*keys, "downloadUrl") if (url := public_media_url(item.get(field)))), None)
    name = item.get("name")
    return Attachment(kind, original, download_id, name[:200] if isinstance(name, str) else None)


def _chat_entries(event):
    """Keep nested and top-level attachments, without inferring identity from position."""
    # Plain message text is supplied by the customer, even when it looks like JSON.
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    for entries in (message.get("attachments"), message.get("files"), event.get("attachments"), event.get("files")):
        if isinstance(entries, list):
            entries = {"files": entries}
        if not isinstance(entries, dict):
            continue
        for field, kind in (("images", "photo"), ("videos", "video"), ("files", "file")):
            for item in _list(entries.get(field)):
                file_type = item.get("contentType") if isinstance(item, dict) else None
                actual_kind = kind
                if field == "files" and isinstance(file_type, str):
                    actual_kind = {"image": "photo", "video": "video"}.get(file_type.partition("/")[0], kind)
                yield actual_kind, item


def message_attachments(row):
    files = []
    seen = set()
    for kind, item in _chat_entries(review_raw(row.raw_json)):
        entry = _attachment(item, kind, chat=True)
        identity = (kind, entry.download_id or entry.original)
        if identity[1] and identity in seen:
            continue
        seen.add(identity)
        files.append(entry)
    if not files and row.attachment_url:
        files.append(_attachment(row.attachment_url, "file"))
    return files


def _attachment_id(item):
    if not isinstance(item, dict):
        return None
    value = item.get("id")
    if value is None or value == "":
        return None
    return str(value) if type(value) in (int, str) and str(value).strip() else False


def _replay_source(kind, item):
    if isinstance(item, dict) and item.get("contentType"):
        mime = item["contentType"]
        if not isinstance(mime, str):
            return None
        declared = {"image": "photo", "video": "video"}.get(mime.partition("/")[0].lower(), "file")
        if declared != kind:
            return None
    source = _attachment(item, kind, chat=True)
    if (source.stream and kind != "video") or not (source.download_id or source.original):
        return None
    return source


def has_media_source(event):
    return any(_replay_source(kind, item) for kind, item in _chat_entries(event))


def _set_source(item, source):
    # Copy only checked addresses and download IDs. Never promote an opaque id.
    if source.download_id:
        item["downloadID"] = source.download_id
    if source.original:
        item["url"] = source.original


def _restore_absent_media(saved, copies):
    # No previous gallery to match. Require a single, identical attachment
    # across complete, verified replays. Do not overwrite other event fields.
    if not copies or any(len(entries) != 1 for entries in copies):
        return False
    candidates = {(_attachment_id(entries[0][1]), _replay_source(*entries[0])) for entries in copies}
    if len(candidates) != 1:
        return False
    identifier, source = candidates.pop()
    if identifier is False or not source or saved.get("attachments") not in (None, {}, []):
        return False
    item = {}
    _set_source(item, source)
    if source.name:
        item["name"] = source.name
    if identifier is not None:
        item["id"] = identifier
    field = {"photo": "images", "video": "videos", "file": "files"}[source.kind]
    saved["attachments"] = {field: [item]}
    return True


def fill_missing_media(saved, replays, *, allow_absent=False):
    """The caller verifies account, chat, message, sender and content first.

    Match attachments by unique ID, or a single anonymous item on each side.
    Conflicting sources in one sync must not let page order decide the result.
    """
    before = list(_chat_entries(saved))
    copies = [list(_chat_entries(event)) for event in replays]
    if not before:
        return allow_absent and _restore_absent_media(saved, copies)
    changed = False
    for kind, item in before:
        if not isinstance(item, dict):
            continue
        current = _attachment(item, kind, chat=True)
        if current.download_id or current.original:
            continue
        identifier = _attachment_id(item)
        if identifier is False or (identifier is None and len(before) != 1):
            continue
        if sum(_attachment_id(old) == identifier for _, old in before) != 1:
            continue
        possible = set()
        for entries in copies:
            matches = [(k, obj) for k, obj in entries if _attachment_id(obj) == identifier]
            if not matches:
                continue
            if (len(matches) != 1 or matches[0][0] != kind
                    or (identifier is None and len(entries) != 1)):
                possible.clear()
                break
            other = matches[0][1]
            if isinstance(other, dict) and any(
                item.get(k) and other.get(k) and item[k] != other[k]
                for k in ("name", "contentType", "width", "height", "size")
            ):
                possible.clear()
                break
            source = _replay_source(kind, other)
            if source:
                possible.add(source)
        if len(possible) == 1:
            _set_source(item, possible.pop())
            changed = True
    return changed


def review_media(row, raw):
    media = review_raw(row.media_json).copy()
    info = review_raw(raw.get("feedbackInfo"))
    for key, fallback in (("photos", "photoLinks"), ("video", "video")):
        if media.get(key) is not None:
            continue
        value = info.get(key)
        if value is None:
            value = raw.get(fallback)
        if isinstance(value, list) or (key == "video" and isinstance(value, (str, dict))):
            media[key] = value
    return media


def gallery(photos, videos):
    return ([_attachment(item, "photo") for item in _list(photos)]
            + [_attachment(item, "video") for item in _list(videos)])
