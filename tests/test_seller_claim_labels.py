from types import SimpleNamespace
from app.return_workspace import claim_fields, claim_status_label

def test_observed_archive_codes_and_buyout_are_not_delivery():
    raw = {"status":1,"statusEx":1,"userReasonID":19,"delivery_dt":"2026-02-24T18:41:35"}
    row = SimpleNamespace(account_id="zhelezoglo",request_number="claim",rid="rid",
                          source="internal_archive",read_only=True,status="1",refreshed_at=None)
    fields = claim_fields(row,raw,raw)
    assert fields["status_label"] == "Отклонена"
    assert fields["reason"] == "Брак: Сломался при использовании"
    assert fields["buyout_at"] == raw["delivery_dt"] and fields["delivery_at"] is None
    assert fields["read_only"]
    assert claim_fields(row,dict(raw,userReasonID=10),raw)["reason"] == "Брак"
    assert claim_status_label(row,{"status":2,"statusEx":10}) == "Одобрена"
    approved = dict(raw,status=2,statusEx=10)
    assert claim_fields(row,approved,approved)["status_detail_label"] == "Одобрено с возвратом продавцу"
    assert claim_status_label(row,{"status":2,"statusEx":99}) is None
    row.source = "official"
    assert claim_status_label(row,{"status":0,"statusEx":10}) == "На рассмотрении"
    original = dict(raw, _crm_seller={"source":"seller_internal_fetch",
                    "fields":{"ID":"claim","srID":"rid","delivery_dt":raw["delivery_dt"]}})
    fields = claim_fields(row,original,original)
    assert fields["buyout_at"] == raw["delivery_dt"] and fields["delivery_at"] is None
    original["delivery_dt"] = "2026-03-01T10:00:00"
    fields = claim_fields(row,original,original)
    assert fields["delivery_at"] == original["delivery_dt"] and fields["buyout_at"] is None
