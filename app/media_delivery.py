"""On-demand WB media delivery. Resolve the recorded owner before every cache lookup."""
from __future__ import annotations

import asyncio
import hashlib
import math
import re
from pathlib import Path
from uuid import UUID

import httpx
from fastapi import HTTPException, Response

from .account_registry import official_supplier_id, is_enabled_account
from .customer_media import Attachment, gallery, message_attachments, review_media
from .local_backup import sqlite_database_path
from .media_cache import MediaCache
from .models import Message, ReturnSnapshot, ReviewSnapshot
from .product_report_access import verified_chat_seller
from .question_repository import QuestionSnapshot
from .return_f12 import return_display_raw
from .return_workspace import claim_covers, claim_media
from .review_catalog import product_cards, product_cover
from .review_f12 import review_raw
from .services import account_token
from .wb_rate_limits import WBQuotaWait, acquire_wb_slot, defer_wb_slot, wb_retry_seconds, wb_quota_tier
from .wb_token_identity import TokenIdentityError, check_account_binding


MIB = 1024 * 1024
MAX_FILE = 32 * MIB
CHAT_DOWNLOAD = "https://buyer-chat-api.wildberries.ru/api/v1/seller/download/"


def build_cache(settings):
    db = sqlite_database_path(settings.database_url)
    if db is None or settings.demo_mode:
        return None
    root = settings.media_cache_directory
    if not root:
        parent = Path(settings.backup_directory) if settings.backup_directory else db.parent
        root = parent / "wbcrm_media_cache"
    scope = hashlib.sha256(str(db).encode()).hexdigest()[:20]
    return MediaCache(Path(root) / scope, ttl_seconds=max(0, settings.media_cache_hours) * 3600,
                      max_bytes=max(0, settings.media_cache_mib) * MIB,
                      reserve_bytes=max(0, settings.media_cache_reserve_mib) * MIB)


async def maintain_cache(cache):
    while True:
        await asyncio.to_thread(cache.prune)
        await asyncio.sleep(3600)


def resolve_attachment(db, settings, account_id, source, row_id, key):
    missing = HTTPException(404, "Вложение недоступно. Обновите карточку.")
    if not is_enabled_account(db, account_id, settings.active_account_ids):
        raise missing
    model = {"chat": Message, "return": ReturnSnapshot, "review": ReviewSnapshot, "question": QuestionSnapshot}[source]
    row = db.get(model, row_id)
    if not row or row.account_id != account_id:
        raise missing
    if source == "chat":
        files = message_attachments(row)
    elif source == "question":
        files = ()  # Only the product cover is available for questions.
    elif source == "review":
        media = review_media(row, review_raw(row.raw_json))
        files = gallery(media.get("photos"), media.get("video"))
    else:
        data = return_display_raw(row.raw_json, request_number=row.request_number, rid=row.rid)
        files = gallery(*claim_media(data))
    for item in files:
        if (item.download_id or item.original) and not item.stream and item.key(row, source) == key:
            return item
    if source in ("review", "question"):
        ref = (row.account_id, row.nm_id)
        cover = product_cover(row, row.nm_id, product_cards(db, [ref]).get(ref, {}))
        if cover and key == cover[0]:
            return Attachment("photo", original=cover[1])
    if source == "return":
        for _, cover_key, url in claim_covers(db, [row]):
            if key == cover_key:
                return Attachment("photo", original=url)
    raise missing


def media_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[4:8] == b"ftyp" and len(data) >= 12:
        return "image/avif" if data[8:12] in (b"avif", b"avis") else "video/mp4"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    raise HTTPException(415, "WB вернул неподдерживаемый формат вложения.")


def _byte_range(header, size):
    match = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", header)
    if match and any(match.groups()):
        first, last = match.groups()
        start = int(first) if first else max(0, size - int(last))
        end = min(int(last), size - 1) if first and last else size - 1
        if start <= end:
            return start, end
    raise HTTPException(416, "Запрошенная часть файла недоступна.", headers={"Content-Range": f"bytes */{size}"})


def media_response(data, range_header, cache_status):
    mime = media_type(data)
    headers = {"Accept-Ranges": "bytes", "X-CRM-Media": cache_status, "X-Content-Type-Options": "nosniff",
               "Cross-Origin-Resource-Policy": "same-origin", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": "default-src 'none'; media-src 'self'; img-src 'self'; frame-ancestors 'none'"}
    if mime == "application/pdf":
        headers["Content-Disposition"] = 'attachment; filename="attachment.pdf"'
    if range_header:
        start, end = _byte_range(range_header, len(data))
        headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
        return Response(data[start:end + 1], status_code=206, media_type=mime, headers=headers)
    return Response(data, media_type=mime, headers=headers)


async def _read_file(url, token=""):
    # Authenticated requests have one fixed origin and never follow redirects to a CDN.
    headers = {"Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = token
    try:
        async with asyncio.timeout(40), httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as client:
            async with client.stream("GET", url, headers=headers) as result:
                if result.status_code == 202:
                    raise HTTPException(409, "WB проверяет файл. Попробуйте открыть его позже.")
                if result.status_code == 429:
                    delay = result.headers.get("Retry-After", "")
                    wait = math.ceil(wb_retry_seconds(result.headers, 1)) if token else (int(delay) if delay.isascii() and delay.isdigit() and len(delay) <= 6 else 60)
                    raise HTTPException(429, "WB ограничил частоту запросов.", headers={"Retry-After": str(max(wait, 1))})
                if result.status_code != 200:
                    raise HTTPException(502, "WB не предоставил файл. Проверьте доступ к вложению.")
                if result.headers.get("content-encoding", "identity").lower() != "identity":
                    raise HTTPException(415, "Неподдерживаемое кодирование файла.")
                size = result.headers.get("content-length")
                if size and (len(size) > 12 or not size.isdecimal() or int(size) > MAX_FILE):
                    raise HTTPException(413, "Размер файла превышает 32 МБ.")
                body = bytearray()
                async for chunk in result.aiter_bytes(65536):
                    if len(body) + len(chunk) > MAX_FILE:
                        raise HTTPException(413, "Размер файла превышает 32 МБ.")
                    body.extend(chunk)
                if size and len(body) != int(size):
                    raise HTTPException(502, "WB передал файл не полностью.")
                return bytes(body)
    except (TimeoutError, httpx.HTTPError) as exc:
        raise HTTPException(502, "Не удалось получить файл от WB. Повторите попытку позже.") from exc


class MediaDelivery:
    def __init__(self, cache):
        self.cache = cache
        self.locks = [asyncio.Lock() for _ in range(64)]
        self.transfers = asyncio.Semaphore(3)

    async def _chat_file(self, db, settings, account_id, download_id):
        token = account_token(settings, account_id)
        if not token:
            raise HTTPException(409, "Для скачивания вложения требуется токен чатов WB.")
        try:
            supplier = official_supplier_id(db, account_id)
            if not check_account_binding(token, supplier):
                raise TokenIdentityError("wb_token_cabinet_binding_missing")
        except TokenIdentityError as exc:
            raise HTTPException(403, "Проверьте привязку API-токена к кабинету.") from exc
        tier = wb_quota_tier(token)
        if tier == "test":
            raise HTTPException(403, "Вложения чата WB недоступны для тестового токена.")
        # Reuse the chat seller proof. A tier claim alone cannot raise the download limit.
        # Legacy account names have no wb_ prefix, so use their verified binding.
        seller_key = account_id if account_id.startswith("wb_") else "wb_" + UUID(supplier.strip()).hex
        verified = settings is not None and await verified_chat_seller(token, seller_key, settings)
        interval = 1.05 if verified else 360.05
        try:
            await acquire_wb_slot(token, "chat:download", interval)
        except WBQuotaWait as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": str(exc.seconds)}) from None
        try:
            return await _read_file(CHAT_DOWNLOAD + download_id, token)
        except HTTPException as exc:
            if exc.status_code == 429:
                wait = wb_retry_seconds(exc.headers or {}, interval)
                defer_wb_slot(token, "chat:download", wait)
                raise HTTPException(429, exc.detail, headers={"Retry-After": str(math.ceil(wait))}) from None
            raise

    async def serve(self, db, settings, account_id, source, row_id, key, range_header=None, *, cache_only=False):
        item = resolve_attachment(db, settings, account_id, source, row_id, key)
        if settings.demo_mode:
            raise HTTPException(404, "В деморежиме загрузка вложений WB отключена.")
        async with self.locks[int(key[:2], 16) % len(self.locks)], self.transfers:
            if self.cache:
                data = await asyncio.to_thread(self.cache.get, key, read_only=True) if cache_only else await asyncio.to_thread(self.cache.get, key)
                if data:
                    return media_response(data, range_header, "hit")
            if cache_only:
                raise HTTPException(404, "Вложение не сохранено в локальном кэше. Загрузка в режиме просмотра отключена.")
            if item.download_id:
                data = await self._chat_file(db, settings, account_id, item.download_id)
            else:
                data = await _read_file(item.original)
            mime = media_type(data)
            if item.kind != "file" and not mime.startswith("image/" if item.kind == "photo" else "video/"):
                raise HTTPException(415, "Формат вложения не совпадает с данными WB.")
            stored = False
            if self.cache and mime != "application/pdf":
                stored = await asyncio.to_thread(self.cache.put, key, data)
            return media_response(data, range_header, "stored" if stored else "bypass")
