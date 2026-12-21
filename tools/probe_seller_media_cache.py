"""Read existing Seller CacheStorage for exact missing events; never fetch or mutate."""
import asyncio
import json
from urllib.parse import urlsplit
from playwright.async_api import async_playwright
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from adspower_bridge import AdsPowerLocal, _connect, _supplier_id, cabinets
from app.account_registry import expected_supplier_id
from app.config import get_settings
from app.customer_media import _attachment, _chat_entries
from app.models import Chat, Message

async def main():
    settings = get_settings()
    if set(settings.active_account_ids) != {"zhelezoglo"} or settings.can_send_messages:
        raise ValueError("readonly_pilot_required")
    engine = create_engine("sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true")
    with Session(engine) as db:
        expected = expected_supplier_id(db, "zhelezoglo")
        targets = []
        query = select(Chat.wb_chat_id, Message.wb_event_id, Message.raw_json).join(
            Message, (Chat.id == Message.chat_id) & (Chat.account_id == Message.account_id)
        ).where(Chat.account_id == "zhelezoglo", Chat.is_demo.is_(False))
        for chat_id, event_id, raw in db.execute(query):
            try:
                data = json.loads(raw or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict) and any(not (a.original or a.download_id)
                for kind, item in _chat_entries(data) for a in [_attachment(item, kind, chat=True)]):
                targets.append([chat_id, event_id])
    engine.dispose()
    if not expected:
        raise ValueError("binding_missing")
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key,
                        headless=settings.adspower_start_headless)
    endpoint = await ads.endpoint(cabinets("zhelezoglo")[0].profile_id)
    if not endpoint:
        print("profile_inactive")
        return
    async with async_playwright() as pw:
        browser = await _connect(pw, endpoint)
        try:
            if len(browser.contexts) != 1:
                raise ValueError("ambiguous_context")
            context = browser.contexts[0]
            page = next((p for p in context.pages if urlsplit(p.url).hostname == "seller.wildberries.ru"), None)
            if page is None:
                raise ValueError("seller_page_missing")
            async def verify():
                if (await _supplier_id(context, page)).strip().lower() != expected.strip().lower():
                    raise ValueError("cabinet_mismatch")
            await verify()
            result = await page.evaluate("""async targets => {
              const names = await caches.keys();
              const out = {caches:names.length, entries:0, historyResponses:0,
                matchedEvents:0, matchedMediaSources:0, imageCacheEntries:0, cachedEvents:0, responseShapes:[], truncated:false};
              const ids = new Set(targets.filter(Boolean).map(t=>t[1].replace(/^1:/,'')));
              for (const name of names) {
                const cache = await caches.open(name);
                const keys = await cache.keys();
                out.entries += keys.length;
                if (name.includes('CachedImage')) out.imageCacheEntries += keys.length;
                for (const key of keys) {
                  if (!key.url.includes('/seller/chat/history')) continue;
                  if (out.historyResponses >= 200) {out.truncated=true;break;}
                  const response = await cache.match(key);
                  if (!response) continue;
                  const body = await response.text();
                  if(body.length > 5000000) {out.truncated=true;continue;}
                  let data;try{data=JSON.parse(body)}catch{continue}
                  out.historyResponses++;
                  out.responseShapes.push(Array.isArray(data)?'array':Object.keys(data));
                  const events = Array.isArray(data) ? data : (data.events || data.data?.events || []);
                  for (const event of events) {
                    out.cachedEvents++;
                    if(!ids.has(String(event.eventID || '').replace(/^1:/,''))) continue;
                    const target=targets.find(t=>t && t[1].replace(/^1:/,'') === String(event.eventID).replace(/^1:/,''));
                    if(!target || !target[0].endsWith(String(event.chatID))) continue;
                    out.matchedEvents++;
                    const a=event.message?.attachments || {};
                    for(const item of [...(a.images || []),...(a.files || [])])
                      if(item.url || item.imageUUID || item.fileUUID) out.matchedMediaSources++;
                  }
                }
              }
              out.indexedDBCount=(await indexedDB.databases()).length;
              return out;
            }""", targets)
            await verify()
            print(json.dumps({"sid_verified": True, **result}, ensure_ascii=False))
        finally:
            await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
