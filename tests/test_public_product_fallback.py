from datetime import datetime,timezone
from sqlalchemy import select
from tests.test_seller_full_product import sessions as sessions
from app.models import Chat
from app.case_services import case_card_payload
from app.seller_product_details import save_product_details

def test_public_fields_fill_only_missing_after_seller(sessions):
    with sessions.begin() as db:
        save_product_details(db,"zhelezoglo","sid-zhelezoglo",["123"],"detail",
            [{"nmID":123,"title":"Seller title","description":"Seller description"}],datetime.now(timezone.utc))
        save_product_details(db,"zhelezoglo","sid-zhelezoglo",["123"],"public",
            [{"nmID":123,"title":"Public title","description":"Public description",
              "characteristics":[{"name":"Материал","value":"пластик"}]}],datetime.now(timezone.utc))
        chat=db.scalar(select(Chat).where(Chat.account_id=="zhelezoglo",Chat.article=="123"))
        result=case_card_payload(db,chat)
        assert result["card"]["description"]=="Seller description"
        assert result["card"]["characteristics"]==[{"name":"Материал","value":"пластик"}]
        assert result["chat_context"]["product_public_fields"]==["characteristics"]
        assert result["chat_context"]["order_price"] is None
