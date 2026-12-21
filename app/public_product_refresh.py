"""Refresh only observed public URLs for existing pilot chats; commit a complete pass."""
import asyncio
import json
from pathlib import Path
from datetime import datetime,timezone
import httpx
from sqlalchemy import select
from .models import Chat
from .account_registry import expected_supplier_id
from .public_product import validate_url,project_public_card
from .seller_product_details import save_product_details

async def refresh_public(sessions, *, sources=None, transport=None, pause=1.5):
    sources = sources if sources is not None else json.loads(Path(__file__).with_name("public_product_sources.json").read_text(encoding="utf-8"))
    with sessions() as db:
        sid=expected_supplier_id(db,"zhelezoglo")
        if not sid:raise ValueError("public_product_scope")
        wanted=set(db.scalars(select(Chat.article).where(Chat.account_id=="zhelezoglo",Chat.is_demo.is_(False))))
    facts=[]
    async with httpx.AsyncClient(timeout=25,follow_redirects=False,trust_env=False,transport=transport) as client:
        for nm,url in sources.items():
            if nm not in wanted:continue
            if facts:await asyncio.sleep(pause)
            async with client.stream("GET",validate_url(url,nm)) as response:
                if response.status_code!=200:raise RuntimeError(f"seller_http_{response.status_code}")
                chunks=[];size=0
                async for chunk in response.aiter_bytes():
                    size+=len(chunk)
                    if size>2_000_000:raise ValueError("public_product_size")
                    chunks.append(chunk)
                facts.append(project_public_card(json.loads(b"".join(chunks)),nm))
    with sessions.begin() as db:
        if expected_supplier_id(db,"zhelezoglo")!=sid:raise ValueError("public_product_scope_changed")
        count=save_product_details(db,"zhelezoglo",sid,wanted,"public",facts,datetime.now(timezone.utc))
        if count!=len(facts):raise ValueError("public_product_incomplete")
    return count
