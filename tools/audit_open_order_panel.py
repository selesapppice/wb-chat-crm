"""Inspect order requests from an open Seller chat and save a local screenshot."""
import asyncio,json
from urllib.parse import urlsplit
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from playwright.async_api import async_playwright
from adspower_bridge import AdsPowerLocal,_connect,_supplier_id,cabinets
from app.account_registry import expected_supplier_id
from app.config import get_settings

async def main():
 settings=get_settings()
 if set(settings.active_account_ids)!={'zhelezoglo'} or settings.can_send_messages:
  raise ValueError('readonly_pilot_required')
 engine=create_engine('sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true')
 with Session(engine) as db: expected=expected_supplier_id(db,'zhelezoglo')
 engine.dispose()
 if not expected: raise ValueError('binding_required')
 ads=AdsPowerLocal(settings.adspower_api_url,settings.adspower_api_key,headless=settings.adspower_start_headless)
 endpoint=await ads.endpoint(cabinets('zhelezoglo')[0].profile_id)
 if not endpoint:
  print('profile_inactive');return
 async with async_playwright() as pw:
  browser=await _connect(pw,endpoint)
  try:
   if len(browser.contexts)!=1: raise ValueError('ambiguous_context')
   context=browser.contexts[0]
   pages=[p for p in context.pages if urlsplit(p.url).hostname=='seller.wildberries.ru'
     and urlsplit(p.url).path=='/chat-with-clients']
   if len(pages)!=1:
    print(json.dumps({'matching_pages':len(pages)}));return
   page=pages[0]
   async def verify():
    if (await _supplier_id(context,page)).strip().lower()!=expected.strip().lower():
     raise ValueError('cabinet_mismatch')
   await verify()
   observations=[]
   async def capture(response):
    url=urlsplit(response.url)
    if url.hostname not in ('seller-chat.wildberries.ru','seller-reviews.wildberries.ru'): return
    if '/orders/positions/' not in url.path and '/feedbacks/chats/' not in url.path: return
    item={'host':url.hostname,'route':url.path.rsplit('/',1)[0]+'/{id}','http':response.status}
    if response.ok:
     try:
      data=await response.json()
      item['keys']=sorted(data) if isinstance(data,dict) else []
      if isinstance(data,dict):
       item['business_error']=data.get('error') is True
       value=data.get('data')
       item['data_keys']=sorted(value) if isinstance(value,dict) else []
     except Exception: item['json_unreadable']=True
    observations.append(item)
   tasks=[]
   def schedule(response): tasks.append(asyncio.create_task(capture(response)))
   page.on('response',schedule)
   try:
    await page.get_by_role('button',name='О заказе',exact=True).click(timeout=10000)
    await page.wait_for_timeout(5000)
    if tasks: await asyncio.gather(*tasks)
    await page.screenshot(path='D:/WB_CRM/Temp/seller-order-panel-20261209.png')
   finally: page.remove_listener('response',schedule)
   result={'sid_verified':True,'responses':observations,'screenshot_saved':True}
   await verify()
   print(json.dumps(result,ensure_ascii=False))
  finally: await browser.close()

if __name__=='__main__': asyncio.run(main())
