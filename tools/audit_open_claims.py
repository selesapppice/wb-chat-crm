"""Read only the already open pilot claims page; output no buyer content."""
import asyncio,json,re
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
     and urlsplit(p.url).path=='/suppliers-product-verification/customer-claims/under-consideration']
   if len(pages)!=1:
    print(json.dumps({'matching_pages':len(pages)}));return
   page=pages[0]
   async def verify():
    if (await _supplier_id(context,page)).strip().lower()!=expected.strip().lower():
     raise ValueError('cabinet_mismatch')
   await verify()
   body=await page.locator('body').inner_text(timeout=10000)
   result={'sid_verified':True,'empty_phrases':[x for x in ('Заявок нет','Нет заявок','Ничего не найдено','Пока нет заявок') if x.casefold() in body.casefold()],
    'decision_buttons':await page.get_by_role('button',name=re.compile(r'^(Одобрить|Отклонить)$')).count(),
    'deadline_text_present':bool(re.search(r'автоматически одобрен|до автоодобрения|срок рассмотрения',body,re.I)),
    'error_phrases':[x for x in ('Не удалось загрузить','Что-то пошло не так') if x.casefold() in body.casefold()]}
   await verify()
   print(json.dumps(result,ensure_ascii=False))
  finally: await browser.close()

if __name__=='__main__': asyncio.run(main())
