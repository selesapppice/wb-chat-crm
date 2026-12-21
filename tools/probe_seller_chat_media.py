"""Bounded read-only Seller history probe; prints schema/counts, never messages or credentials."""
import asyncio
import argparse
from collections import Counter
import json
import re
from urllib.parse import urlsplit
from uuid import UUID

from playwright.async_api import async_playwright
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from adspower_bridge import AdsPowerLocal, _connect, _supplier_id, cabinets
from app.account_registry import expected_supplier_id
from app.config import get_settings
from app.customer_media import _attachment, _chat_entries
from app.models import Chat, Message
from app.seller_chat_media import shard_chat_id


ROOT = "https://seller.wildberries.ru/"
CHAT = "https://seller-chat.wildberries.ru/ns/sellers-chat-srv-1/chat"


def candidates(db, candidate_index=0):
    query = select(Chat.wb_chat_id, Message.wb_event_id, Message.raw_json).join(
        Message, (Chat.id == Message.chat_id) & (Chat.account_id == Message.account_id)
    ).where(Chat.account_id == "zhelezoglo", Chat.is_demo.is_(False)).order_by(Message.occurred_at.desc())
    seen = set()
    for chat_id, event_id, raw in db.execute(query):
        if chat_id in seen:
            continue
        try:
            data = json.loads(raw or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if any(not (entry.original or entry.download_id) for kind, item in _chat_entries(data)
               for entry in [_attachment(item, kind, chat=True)]):
            seen.add(chat_id)
            if len(seen) <= candidate_index:
                continue
            return chat_id, event_id
    return None


async def main(*, check_official=False, apply=False, candidate_index=0):
    if not 0 <= candidate_index <= 29:
        raise ValueError("candidate_index_out_of_bounds")
    settings = get_settings()
    if set(settings.active_account_ids) != {"zhelezoglo"} or settings.can_send_messages:
        raise ValueError("local_readonly_pilot_required")
    engine = create_engine("sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true")
    with Session(engine) as db:
        expected = expected_supplier_id(db, "zhelezoglo")
        target = candidates(db, candidate_index)
        saved_events = dict(db.execute(select(Message.wb_event_id, Message.raw_json).join(
            Chat, (Chat.id == Message.chat_id) & (Chat.account_id == Message.account_id)
        ).where(Chat.account_id == "zhelezoglo", Chat.wb_chat_id == target[0])).all()) if target else {}
    engine.dispose()
    if not expected or not target:
        print("no_confirmed_candidate")
        return
    internal_id = shard_chat_id(target[0])
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key,
                        headless=settings.adspower_start_headless)
    endpoint = await ads.endpoint(cabinets("zhelezoglo")[0].profile_id)
    if not endpoint:
        print("profile_inactive")
        return
    async with async_playwright() as pw:
        browser = await _connect(pw, endpoint)
        page = None
        try:
            if len(browser.contexts) != 1:
                raise ValueError("ambiguous_browser_context")
            context = browser.contexts[0]
            credentials = {}
            async def capture(request):
                if urlsplit(request.url).hostname != "seller-chat.wildberries.ru":
                    return
                try:
                    headers = await request.all_headers()
                except Exception:
                    return
                for key in ("authorizev3", "root-version", "user-agent"):
                    if headers.get(key):
                        credentials[key] = headers[key]
            context.on("request", capture)
            page = await context.new_page()
            await page.goto(ROOT, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(8000)
            async def verify():
                if (await _supplier_id(context, page)).strip().lower() != expected.strip().lower():
                    raise ValueError("cabinet_mismatch")
            await verify()
            if not credentials.get("authorizev3"):
                print("session_header_missing")
                return
            headers = {**credentials, "content-type": "application/json", "origin": ROOT.rstrip("/"), "referer": ROOT}
            # The Seller bundle v5.13.0 uses POST for this read-only history request.
            response = await context.request.post(CHAT + "/v2/seller/chat/history", headers=headers,
                data={"chatID": internal_id, "limit": 50, "offset": 0}, max_redirects=0, timeout=30000)
            await verify()
            result = {"status": response.status, "sid_verified": True}
            if not response.ok:
                result["body_type"] = response.headers.get("content-type", "").split(";")[0]
                print(json.dumps(result))
                return
            data = await response.json()
            events = data.get("events", []) if isinstance(data, dict) else []
            shapes = Counter()
            matched = sources = uuids = 0
            target_uuid_sources = 0
            chat_ids = set()
            event_shapes = Counter()
            image_data_shapes = Counter()
            download = None
            uuid_senders = Counter()
            potential_recoveries = 0
            for event in events:
                if not isinstance(event, dict):
                    continue
                chat_ids.add(event.get("chatID"))
                value = str(event.get("eventID") or "")
                is_target = value == target[1] or "1:" + value == target[1]
                # Dry run on detached JSON only: compare every exact event, not only the first gap.
                from app.customer_media import fill_missing_media
                from app.seller_chat_media import _media
                raw_saved = saved_events.get(value) or saved_events.get("1:" + value)
                projected = _media(event)
                if raw_saved and projected and event.get("chatID") == internal_id:
                    saved = json.loads(raw_saved)
                    if isinstance(saved, dict) and fill_missing_media(saved, [{"message": projected}]):
                        potential_recoveries += 1
                matched += is_target
                event_shapes[(len(value), bool(re.fullmatch(r"[0-9a-f-]{36}", value))) ] += 1
                for kind, item in _chat_entries(event):
                    if not isinstance(item, dict):
                        continue
                    shapes[kind, ",".join(sorted(item))] += 1
                    entry = _attachment(item, kind, chat=True)
                    sources += bool(entry.original or entry.download_id)
                    uuids += bool(item.get("imageUUID") or item.get("fileUUID"))
                    if is_target:
                        target_uuid_sources += bool(item.get("imageUUID") or item.get("fileUUID"))
                    if item.get("imageUUID") or item.get("fileUUID"):
                        sender = event.get("sender")
                        uuid_senders[str(sender.get("type")) if isinstance(sender, dict) else "unknown"] += 1
                    extra = item.get("imageData")
                    image_data_shapes[",".join(sorted(extra)) if isinstance(extra, dict) else type(extra).__name__] += 1
                    value = item.get("imageUUID")
                    if value and download is None:
                        try:
                            download = str(UUID(value))
                        except (ValueError, TypeError, AttributeError):
                            pass
            result.update(events=len(events), target_matched=matched, all_chat_ids_match=chat_ids == {internal_id},
                          recognized_sources=sources, uuid_sources=uuids,
                          target_uuid_sources=target_uuid_sources,
                          potential_recovery_events=potential_recoveries,
                          uuid_senders=dict(uuid_senders),
                          attachment_shapes=[(str(k), n) for k, n in shapes.items()],
                          image_data_shapes=dict(image_data_shapes),
                          event_id_shapes=[(str(k), n) for k, n in event_shapes.items()])
            if download and chat_ids == {internal_id}:
                await verify()
                media = await context.request.get(CHAT + "/v1/seller/download", headers={**headers, "fileID": download},
                                                  max_redirects=0, timeout=30000)
                await verify()
                result["download_status"] = media.status
                if media.status == 200:
                    body = await media.body()
                    if len(body) <= 32 * 1024 * 1024:
                        from app.media_delivery import media_type
                        try:
                            result["download_mime"] = media_type(body)
                            result["download_bytes"] = len(body)
                            if check_official:
                                from app.media_delivery import MediaDelivery
                                from fastapi import HTTPException
                                engine = create_engine("sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true")
                                try:
                                    with Session(engine) as db:
                                        official = await MediaDelivery(None)._chat_file(db, settings, "zhelezoglo", download)
                                    result["official_download_same_bytes"] = official == body
                                    result["official_download_mime"] = media_type(official)
                                except HTTPException as error:
                                    result["official_download_error_status"] = error.status_code
                                finally:
                                    engine.dispose()
                        except Exception:
                            result["download_format"] = "unrecognized"
                elif media.status == 201:
                    moderation = await media.json()
                    result["moderation_keys"] = sorted(moderation) if isinstance(moderation, dict) else []
            if apply and chat_ids == {internal_id} and matched:
                import sqlite3
                from contextlib import closing
                from datetime import datetime
                from pathlib import Path
                from app.seller_chat_media import save_seller_chat_media
                await verify()
                backup = Path("D:/WB_CRM/Data") / ("before-seller-chat-media-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".db")
                with closing(sqlite3.connect("file:D:/WB_CRM/Data/crm_chats.db?mode=ro", uri=True)) as source:
                    with closing(sqlite3.connect(backup)) as destination:
                        source.backup(destination)
                        if destination.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                            raise ValueError("backup_verification_failed")
                await verify()
                engine = create_engine("sqlite:///D:/WB_CRM/Data/crm_chats.db", connect_args={"timeout": 15})
                try:
                    with Session(engine) as db, db.begin():
                        result["saved"] = save_seller_chat_media(db, "zhelezoglo", expected, target[0], data)
                    result["backup"] = str(backup)
                finally:
                    engine.dispose()
            print(json.dumps(result, ensure_ascii=False))
        finally:
            if page:
                await page.close()
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-official", action="store_true", help="Compare one recovered image with the official download API")
    parser.add_argument("--apply", action="store_true", help="Back up local SQLite and fill exact matched attachments in one chat")
    parser.add_argument("--candidate-index", type=int, default=0, help="One of the thirty most recent chats with missing media, zero-based")
    args = parser.parse_args()
    asyncio.run(main(check_official=args.check_official, apply=args.apply, candidate_index=args.candidate_index))
