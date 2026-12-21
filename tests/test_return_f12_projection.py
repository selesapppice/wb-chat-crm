import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import case_services
from app.config import Settings
from app.database import Base
from app.internal_adapters import CLAIMS_PATH, _apply_returns
from app.models import Account, InternalWbAccountBinding, InternalWbObservation, LocalDataMigration, ReturnSnapshot
from app.return_f12 import SELLER_KEY, backfill_return_seller, migrate_return_seller, return_display_raw, safe_return_media, seller_return_fields
from app.workspace_modules import workspace_returns


AT = datetime(2026, 12, 3, 5, tzinfo=timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False, expire_on_commit=False) as session:
        for account in ("pobeda", "darashina", "zhelezoglo"):
            session.add(Account(id=account, name=account, token_env="TEST"))
            session.add(InternalWbAccountBinding(account_id=account, supplier_id=account+"-sid"))
        session.commit()
        yield session
    engine.dispose()


def fetch(db, rows, at=AT, archive=False, account="pobeda"):
    return _apply_returns(db, account, {"result": {"claims": rows}}, at, archive=archive)


def get(db, account="pobeda"):
    return db.scalars(select(ReturnSnapshot).where(ReturnSnapshot.account_id == account)).one()


@pytest.mark.parametrize("official_first", [False, True])
def test_seller_and_official_observations_keep_their_own_authority(db, monkeypatch, official_first):
    # Field merge scenario uses a fake provider with verified paging capability.
    monkeypatch.setattr("app.wb_case_client.wb_quota_tier", lambda _: "personal")
    class Client:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def list_return_claims(self, *, is_archive):
            return [] if is_archive else [{"id": "C", "srid": "R", "reason": "Из API", "actions": ["approve1"]}]

    def official():
        asyncio.run(case_services.sync_return_cache(db, Settings(_env_file=None, app_mode="live"), "pobeda", "test-token"))

    monkeypatch.setattr(case_services, "WBCaseClient", Client)
    if official_first:
        official()
    claim = {"ID": "C", "srID": "R", "userReason": "Из Fetch", "imtName": "Лампа", "status": 7,
             "price": 1234, "currencyCode": 643, "actions": ["rejectcustom"], "token": "private-key",
             "autoApproveAt": "2027-01-01T10:00:00Z", "photos": ["//basket.wbbasket.ru/path",
             "https://evil.example/asset", "https://basket.wbbasket.ru/path?token=private-key"]}
    assert fetch(db, [claim, {**claim, "sizeName": "S"}], archive=True) == 1
    db.commit()
    if not official_first:
        official()
    row = get(db)
    raw = json.loads(row.raw_json)
    display = return_display_raw(raw, request_number="C", rid="R")
    assert row.source == "official" and raw["actions"] == ["approve1"] and raw["_crm_archive"] is False
    assert raw[SELLER_KEY]["source"] == "seller_internal_fetch" and raw[SELLER_KEY]["archive"] is True
    assert display["imtName"] == "Лампа" and display["sizeName"] == "S"
    assert display["photos"] == ["//basket.wbbasket.ru/path"] and display["reason"] == "Из API"
    assert all(k not in display for k in ("userReason", "status", "autoApproveAt", "price", "currencyCode"))
    assert "private-key" not in row.raw_json and "evil.example" not in row.raw_json
    assert "actions" not in raw[SELLER_KEY]["fields"]
    assert fetch(db, [claim], archive=True) == 0


def test_official_aliases_win_in_the_journal_and_allow_missing_fields(db):
    wb_video = "https://basket.wbbasket.ru/path/wb.mp4"
    official = {"id": "C", "nm_id": 12, "imt_name": "Название WB", "size_name": "M", "video_paths": [wb_video]}
    row = ReturnSnapshot(account_id="zhelezoglo", request_number="C", source="official", read_only=False,
                         raw_json=json.dumps(official), status="В работе")
    db.add(row)
    db.flush()
    fetch(db, [{"ID": "C", "nmID": 12, "imtName": "Старое название", "sizeName": "S",
                "videoPaths": ["https://basket.wbbasket.ru/path/seller.mp4"], "userComment": "Комментарий"}], account="zhelezoglo")
    display = return_display_raw(row.raw_json, request_number="C")
    assert not set(("nmID", "imtName", "sizeName", "videoPaths")).intersection(display)
    assert all(display[key] == value for key, value in official.items())
    item = workspace_returns(db, "zhelezoglo", request_number="C")["items"][0]
    assert (item["nm_id"], item["product_name"], item["size_name"]) == ("12", "Название WB", "M")
    assert item["videos"] == [wb_video] and item["comment"] == "Комментарий"


def test_sparse_and_late_fields_and_conflicting_identity(db):
    fetch(db, [{"ID": "C", "srID": "R", "userComment": "Новая", "dtUpdate": "2026-12-03T08:00:00+03:00"}])
    fetch(db, [{"ID": "C", "userComment": "Старая", "imtName": "Лампа"}], AT-timedelta(hours=2))
    fetch(db, [{"ID": "C", "userComment": "Устаревший ответ WB", "dtUpdate": "2026-12-01T12:00:00Z",
                "sizeName": "L"}], AT+timedelta(days=1))
    fetch(db, [{"ID": "C", "srID": "other", "imtName": "Другой кабинет"}], account="darashina")
    db.commit()
    row = get(db)
    fields = seller_return_fields(row.raw_json, request_number="C", rid="R")
    assert fields["imtName"] == "Лампа" and fields["userComment"] == "Новая" and fields["sizeName"] == "L"
    assert get(db, "darashina").rid == "other"
    assert seller_return_fields(row.raw_json, request_number="C", rid="other") == {}
    fetch(db, [{"ID": "C", "srID": "conflict", "userComment": "Не смешивать"}], AT+timedelta(days=2))
    assert seller_return_fields(row.raw_json, request_number="C") == {} and row.rid is None


def test_archived_public_media_is_recovered_from_v1_and_limited_to_the_observed_route(db):
    photo = "https://st.aestatic.net/chat-public/aa/bb/00000000-0000-4000-8000-000000000001"
    video = photo[:-1] + "2"
    for unsafe in (photo.replace("https:", "http:"), photo.replace("st.aestatic.net", "other.aestatic.net"),
                   photo.replace(".net/", ".net.example/"), photo.replace("chat-public", "chat-private"),
                   photo + "/extra", photo + "?token=private", photo + "#asset", photo.replace("/aa/", "/../"),
                   photo.replace("/aa/", "/%61%61/"), photo.replace("https://", "https://user@"), photo[:-1]):
        assert safe_return_media(unsafe) is None
    old_claim = {"id": "C", "_crm_archive": True, SELLER_KEY: {"source": "seller_internal_fetch",
                 "archive": True, "fields": {"ID": "C"}, "observed_at": AT.isoformat()}}
    db.add_all([
        ReturnSnapshot(account_id="zhelezoglo", request_number="C", source="official", raw_json=json.dumps(old_claim)),
        LocalDataMigration(name="return_seller_projection_v1"),
        InternalWbObservation(event_id="legacy-media", event_hash="archive", account_id="zhelezoglo",
            supplier_id="zhelezoglo-sid", source_key="return_archive_internal", host="seller.wildberries.ru",
            path=CLAIMS_PATH, method="POST", request_json='{"passive_observation":true}', observed_at=AT,
            response_json=json.dumps({"result": {"claims": [{"ID": "C", "photos": [photo, photo],
                                                              "videoPaths": [video]}]}})),
    ])
    db.commit()
    migrate_return_seller(db)
    db.commit()
    item = workspace_returns(db, "zhelezoglo", request_number="C")["items"][0]
    assert (item["photos"], item["videos"]) == ([photo], [video])
    assert backfill_return_seller(db)["claims_restorable"] == 0


def test_offline_migration_replays_only_paired_passive_claims_and_is_idempotent(db):
    official = {"id": "C", "actions": ["approve1"], "srid": "R"}
    for account in ("pobeda", "darashina"):
        db.add(ReturnSnapshot(account_id=account, request_number="C", rid="R", status="В работе",
                              source="official", read_only=False, raw_json=json.dumps(official)))
    def event(tag, time, data, *, passive=True, supplier="pobeda-sid"):
        db.add(InternalWbObservation(event_id=tag, event_hash=tag, account_id="pobeda", supplier_id=supplier,
               source_key="return_internal", host="seller.wildberries.ru", path=CLAIMS_PATH, method="POST",
               request_json=json.dumps({"passive_observation": passive}), observed_at=time,
               response_json=json.dumps({"result": {"claims": [data, data]}})))
    event("first", AT, {"ID": "C", "imtName": "Товар", "photos": ["//basket.wbbasket.ru/p"]})
    event("second", AT+timedelta(hours=1), {"ID": "C", "imtName": "Новое имя", "userComment": "Комментарий"})
    event("other", AT+timedelta(hours=2), {"ID": "C", "imtName": "Чужой"}, supplier="wrong")
    event("write", AT+timedelta(hours=3), {"ID": "C", "imtName": "Мутация"}, passive=False)
    db.commit()
    expected = {"observations_scanned": 2, "claims_matched": 1, "claims_restorable": 1, "official_restorable": 1}
    assert backfill_return_seller(db, account_id="pobeda") == expected and SELLER_KEY not in get(db).raw_json
    migrate_return_seller(db)
    db.commit()
    row = get(db)
    raw = json.loads(row.raw_json)
    assert {k:v for k,v in raw.items() if k != SELLER_KEY} == official
    assert (row.source, row.status, row.read_only) == ("official", "В работе", False)
    assert return_display_raw(raw)["imtName"] == "Новое имя" and return_display_raw(raw)["photos"] == ["//basket.wbbasket.ru/p"]
    assert SELLER_KEY not in get(db, "darashina").raw_json
    saved = row.raw_json
    assert backfill_return_seller(db)["claims_restorable"] == 0
    migrate_return_seller(db)
    db.commit()
    assert get(db).raw_json == saved and db.query(LocalDataMigration).count() == 1
