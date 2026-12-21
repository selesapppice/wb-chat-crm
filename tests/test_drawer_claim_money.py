import json
from test_drawer_history import drawer as drawer
from app.models import ReturnSnapshot
from app.case_services import case_card_payload

def test_archive_value_is_visible_only_for_exact_order_and_not_as_payment(drawer):
    db, chat = drawer
    db.add(ReturnSnapshot(account_id="pilot",request_number="archive",rid="order",
        source="internal_archive",read_only=True,
        raw_json=json.dumps({"ID":"archive","srID":"order","nmID":123,"price":1328,"currencyCode":"643"})))
    db.commit()
    ctx = case_card_payload(db,chat,return_number="archive")["case_context"]
    assert ctx["return_claim_price"] == 1328
    assert ctx["return_claim_currency"] == "RUB"
    assert ctx["return_amount"] is None
    assert ctx["return_operations"] == []
    assert not ctx["return_is_actionable"]
    chat.raw_json=json.dumps({"goodCard":{"rid":"different-order","nmID":123}})
    db.commit()
    ctx=case_card_payload(db,chat)["case_context"]
    assert ctx["return_claim_price"] is None
