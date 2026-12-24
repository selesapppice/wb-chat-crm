import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.case_services import case_card_payload, _apply_official_feedback_page
from app.config import Settings
from app.database import Base
from app.fg_analytics import seller_sample_rows
from app.models import (Account, CabinetRegistration, InternalWbAccountBinding, ReviewSnapshot, Chat,
                        OrderSnapshot, SellerFeedbackSnapshot)
from app.review_f12 import F12_KEY, f12_projection
from app.seller_review_links import ACCOUNT, attach_links, collect_links, save_registered_links

STAMP = "2026-12-07T00:10:00+00:00"
LINK = {"f": ("123", "order-1", STAMP)}


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for name in (ACCOUNT, "other"):
            session.add(Account(id=name, name=name, token_env="test"))
            session.add(ReviewSnapshot(account_id=name, feedback_id="f", nm_id="123", rating=3,
                                       raw_json='{"id":"f","productDetails":{"nmId":123},"text":"original"}'))
        session.add(InternalWbAccountBinding(account_id=ACCOUNT, supplier_id="sid"))
        session.add(Chat(id=1, wb_chat_id="c", account_id=ACCOUNT, article="123",
                         raw_json='{"goodCard":{"rid":"order-1","nmID":123}}'))
        session.add(OrderSnapshot(account_id=ACCOUNT, rid="order-1", nm_id="123", chat_id=1))
        session.commit()
        yield session
    engine.dispose()


def test_real_card_and_official_refresh(db):
    row = db.query(ReviewSnapshot).filter_by(account_id=ACCOUNT).one()
    seen = row.last_seen_at
    assert attach_links(db, "sid", LINK)["added"] == 1
    db.flush()
    assert row.last_seen_at == seen and row.rating == 3
    assert json.loads(row.raw_json)["text"] == "original"
    assert not db.query(ReviewSnapshot).filter_by(account_id="other").one().rid
    assert attach_links(db, "sid", LINK)["unchanged"] == 1
    assert not seller_sample_rows(db, [ACCOUNT], SimpleNamespace(start=None, end=None))
    assert case_card_payload(db, db.get(Chat, 1))["review"]["feedback_id"] == "f"
    _apply_official_feedback_page(db, ACCOUNT, [{"id": "f", "productDetails": {"nmId": 123},
                                                "productValuation": 4, "text": "updated"}], True)
    db.flush()
    assert row.rid == "order-1" and f12_projection(row.raw_json)["rid_observed_at"] == STAMP
    assert case_card_payload(db, db.get(Chat, 1))["review"]["feedback_id"] == "f"


@pytest.mark.parametrize("raw", ['{"srid":"different"}', '{"id":"another"}', 'broken', '[]',
                                 '{"productDetails":{"nmId":456}}', '{"productDetails":{"nmID":456}}',
                                 '{"srID":"other"}', '{"nmId":456}',
                                 '{"_f12_observation":{"source":"seller_internal_fetch","rid_nm_id":"456"}}'])
def test_conflicts(db, raw):
    row = db.query(ReviewSnapshot).filter_by(account_id=ACCOUNT).one()
    row.raw_json = raw
    assert not attach_links(db, "sid", LINK)["added"]
    assert not row.rid and row.raw_json == raw


@pytest.mark.parametrize("conflict", [
    {"productDetails": {"nmID": 456}},
    {"_f12_observation": {"source": "seller_internal_fetch", "productInfo": {"wbArticle": 456}}},
    {"_f12_observation": {"source": "seller_internal_fetch", "rid": "order-1", "feedbackInfo": {"rid": "other"}}},
    {"srID": "other"}, {"id": "other"},
])
def test_stored_review_with_conflicting_identity_cannot_attach_or_set_status(db, conflict):
    from app.case_services import _update_linked_chat_status

    row = db.query(ReviewSnapshot).filter_by(account_id=ACCOUNT).one()
    row.rid, row.status, row.current_text = "order-1", "visible", "wrong review"
    row.raw_json = json.dumps(conflict)
    db.flush()
    chat = db.get(Chat, 1)
    payload = case_card_payload(db, chat)
    assert payload["review"]["feedback_id"] is None
    assert payload["case_context"]["review_rating"] is None
    assert not _update_linked_chat_status(db, row)


def test_official_srid_alias_attaches_but_unrelated_nested_id_does_not(db):
    chat = db.get(Chat, 1)
    item = {"id": "f", "productDetails": {"nmId": 123}, "answer": {"rid": "order-1"}}
    _apply_official_feedback_page(db, ACCOUNT, [item], True)
    db.flush()
    assert case_card_payload(db, chat)["review"]["feedback_id"] is None
    _apply_official_feedback_page(db, ACCOUNT, [{**item, "srID": "order-1"}], True)
    db.flush()
    assert case_card_payload(db, chat)["review"]["feedback_id"] == "f"


def test_cross_article_supplement_cannot_fill_missing_article_of_original(db):
    row = db.query(ReviewSnapshot).filter_by(account_id=ACCOUNT).one()
    row.rid, row.nm_id, row.current_text = "order-1", None, "original"
    row.raw_json = '{"childFeedbackId":"second"}'
    db.add(ReviewSnapshot(account_id=ACCOUNT, feedback_id="second", nm_id="456", current_text="other product"))
    db.flush()
    payload = case_card_payload(db, db.get(Chat, 1))
    assert payload["review"]["current_version"] == "original"


def test_mismatched_binding_article_and_missing(db):
    with pytest.raises(ValueError):
        attach_links(db, "other", LINK)
    assert not attach_links(db, "sid", {"f": ("99", "order-1", STAMP)})["added"]
    assert attach_links(db, "sid", {"unknown": LINK["f"]})["missing_in_crm"] == 1


class Pages:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.request, self.calls, self.ok = self, [], True

    async def get(self, url, **kwargs):
        assert kwargs["max_redirects"] == 0
        self.calls.append(parse_qs(urlsplit(url).query)["isAnswered"][0])
        return self

    async def json(self):
        return next(self.pages)

    async def dispose(self):
        pass


def page(fid, rid, cursor=""):
    return {"data": {"feedbacks": [{"id": fid, "feedbackInfo": {"rid": rid, "userName": "private"},
                                    "productInfo": {"nmId": 123}}], "pages": {"next": cursor}}}


async def verified():
    return True


@pytest.mark.parametrize("case", ["another_account", "article", "rid", "duplicate", "demo"])
def test_stale_chat_pointers_do_not_receive_a_review_status(db, case):
    from app.case_services import _update_linked_chat_status

    attach_links(db, "sid", LINK)
    row = db.query(ReviewSnapshot).filter_by(account_id=ACCOUNT).one()
    row.status = "visible"
    chat = db.get(Chat, 1)
    if case == "another_account":
        chat.account_id = "other"
    elif case == "article":
        chat.article = "99"
    elif case == "rid":
        chat.raw_json = '{"goodCard":{"rid":"elsewhere"}}'
    elif case == "duplicate":
        db.add(ReviewSnapshot(account_id=ACCOUNT, feedback_id="second", rid=row.rid))
    else:
        chat.is_demo = True
    db.flush()
    previous = chat.review_status
    assert not _update_linked_chat_status(db, row)
    assert chat.review_status == previous


def test_v2_article_scope_and_both_lists():
    class ArticlePages(Pages):
        async def get(self, url, **kwargs):
            u = urlsplit(url)
            q = parse_qs(u.query)
            assert u.hostname == "seller-reviews.wildberries.ru" and u.path.endswith("/api/v2/feedbacks")
            assert q["searchText"] == ["123"] and q["dateFrom"] == ["1514754000000"]
            assert q["sortOrder"] == ["dateDesc"] and q["limit"] == ["100"]
            assert int(q["dateTo"][0]) > 1514754000000
            if len(self.calls) == 1:
                assert q["cursor"] == ["next"]
            return await super().get(url, **kwargs)

    def example(fid, article, cursor=""):
        data = page(fid, "order-"+fid, cursor)
        data["data"]["feedbacks"][0]["productInfo"] = {"wbArticle": article}
        return data

    ctx = ArticlePages([example("a", 123, "next"), example("b", 456), example("c", "123")])
    links, stats = asyncio.run(collect_links(ctx, {}, verified, nm_id="123", pause=0))
    assert ctx.calls == ["false", "false", "true"]
    assert set(links) == {"a","c"} and stats["other_article"] == 1
    assert links["a"][:2] == ("123","order-a")


def test_both_lists_and_conflict():
    ctx = Pages([page("f", "order-1", "next"), page("other", "order-2"), page("f", "different")])
    links, stats = asyncio.run(collect_links(ctx, {}, verified, pause=0))
    assert ctx.calls == ["false", "false", "true"]
    assert list(links) == ["other"] and stats["conflicts"] == 1 and "private" not in repr(links)


@pytest.mark.parametrize("pages", [[page("f", "r", "same")]*2, [{}], [{"error": True}]])
def test_bad_pagination(pages):
    with pytest.raises(ValueError):
        asyncio.run(collect_links(Pages(pages), {}, verified, pause=0))


def test_changed_sid_after_response():
    sequence = iter([True, False])

    async def verify():
        return next(sequence)

    with pytest.raises(ValueError, match="supplier_changed"):
        asyncio.run(collect_links(Pages([page("f", "r")]), {}, verify, pause=0))


SID = "00000000-0000-0000-0000-000000000001"
REGISTERED = "wb_" + SID.replace("-", "")
PROFILE = ("browser", 2, SID)


@pytest.mark.parametrize("open_tab", [True, False])
def test_profile_requires_matching_seller_before_navigation(open_tab):
    from tools import sync_seller_feedback_fg as collector
    from adspower_bridge import BridgeError

    seller_url = collector.SELLER_HOME + "dashboard"
    pages = [SimpleNamespace(url=seller_url if open_tab else "about:blank")]
    values = []

    async def cookies(url):
        assert url == (seller_url if open_tab else collector.SELLER_HOME)
        return [{"name": "x-supplier-id", "value": v} for v in values]

    context = SimpleNamespace(pages=pages, cookies=cookies)
    with pytest.raises(BridgeError):
        asyncio.run(collector.verify_seller_context(context, SID))
    values.append("other")
    with pytest.raises(ValueError, match="seller_sid_mismatch"):
        asyncio.run(collector.verify_seller_context(context, SID))
    values.append(SID)
    with pytest.raises(BridgeError):
        asyncio.run(collector.verify_seller_context(context, SID))
    values.remove("other")
    asyncio.run(collector.verify_seller_context(context, SID))


@pytest.fixture
def registered(db, monkeypatch):
    from tools import sync_seller_feedback_fg as collector
    settings = Settings(_env_file=None, app_mode="live", database_url="sqlite://")
    monkeypatch.setattr(collector, "SessionLocal", sessionmaker(db.get_bind(), autoflush=False))
    monkeypatch.setattr(collector, "get_settings", lambda: settings)
    db.add_all([
        Account(id=REGISTERED, name="Test", token_env="TEST"),
        CabinetRegistration(account_id=REGISTERED, supplier_id=SID, adspower_profile_id="browser",
                            adspower_profile_version=2, confirmed_profile_version=2),
        InternalWbAccountBinding(account_id=REGISTERED, supplier_id=SID),
        ReviewSnapshot(account_id=REGISTERED, feedback_id="f", nm_id="123", rating=4, current_text="saved",
                       raw_json=json.dumps({"id": "f", "productDetails": {"nmId": 123}, F12_KEY: {
                           "source": "seller_internal_fetch", "observed_at": STAMP, "childFeedbackId": "child",
                           "feedbackInfo": {"isHidden": False}, "productInfo": {"name": "Book"}}})),
        Chat(id=2, wb_chat_id="test", account_id=REGISTERED, article="123",
             raw_json='{"goodCard":{"rid":"order-1","nmID":123}}'),
        OrderSnapshot(account_id=REGISTERED, rid="order-1", nm_id="123", chat_id=2),
    ])
    db.commit()
    return collector


def article_page(rid="order-1", article=123, **extra):
    return {"data": {"feedbacks": [{"id": "f", "feedbackInfo": {"rid": rid, "userName": "private"},
                                    "productInfo": {"wbArticle": article}, "valuation": 5, **extra}]}}


def run_article(collector, ctx, verify=verified):
    return asyncio.run(collector.collect_article(ctx, {}, "123", 123456,
                                                registered=(REGISTERED, PROFILE), check_seller=verify))


def test_registered_fg_reuses_both_pages_and_preserves_existing_evidence(db, registered):
    ctx = Pages([article_page(), article_page()])
    assert run_article(registered, ctx)
    assert ctx.calls == ["false", "true"]
    counts = db.query(SellerFeedbackSnapshot).one()
    assert (counts.account_id, counts.total_count, counts.counted_count, counts.pages) == (REGISTERED, 1, 1, 2)
    assert json.loads(counts.counted_stars_json) == [0, 0, 0, 0, 1]
    row = db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).one()
    assert (row.rid, row.current_text, row.rating) == ("order-1", "saved", 4)
    assert "private" not in row.raw_json
    projection = f12_projection(row.raw_json)
    assert projection["feedbackInfo"] == {"isHidden": False, "rid": "order-1"}
    assert projection["productInfo"] == {"name": "Book", "nmId": "123"}
    assert projection["observed_at"] == STAMP and projection["childFeedbackId"] == "child"
    assert projection["rid"] == row.rid and projection["rid_observed_at"]
    assert not db.query(ReviewSnapshot).filter(ReviewSnapshot.account_id != REGISTERED, ReviewSnapshot.rid.is_not(None)).count()
    assert case_card_payload(db, db.get(Chat, 2))["review"]["feedback_id"] == "f"
    assert case_card_payload(db, db.get(Chat, 1))["review"]["feedback_id"] is None


@pytest.mark.parametrize("second", [
    article_page("other"), article_page(article="456"), article_page(productInfo={"nmId": 123}),
    article_page(productInfo={"wbArticle": "123", "nmId": 999}), article_page(feedbackID="another"),
    article_page(rid="redacted"), article_page(srid="other"),
])
def test_registered_fg_rejects_conflicting_identifiers_without_changing_counters(db, registered, second):
    assert run_article(registered, Pages([article_page(), second]))
    assert db.query(SellerFeedbackSnapshot).one().complete
    assert db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).one().rid is None


@pytest.mark.parametrize("conflict", ["article", "feedback", "f12_article", "f12_rid", "existing_rid", "missing"])
def test_registered_fg_never_replaces_disputed_or_missing_reviews(db, registered, conflict):
    row = db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).one()
    raw = json.loads(row.raw_json)
    if conflict == "article":
        row.nm_id = "456"
    if conflict == "feedback":
        raw["id"] = "different"
    if conflict == "f12_article":
        raw[F12_KEY]["productInfo"]["wbArticle"] = 456
    if conflict == "f12_rid":
        raw[F12_KEY]["feedbackInfo"]["rid"] = "other"
    if conflict == "existing_rid":
        row.rid = "prior"
    if conflict == "missing":
        row.feedback_id = "different"
    row.raw_json = json.dumps(raw)
    before = row.rid, row.raw_json
    db.commit()
    assert run_article(registered, Pages([article_page(), article_page()]))
    assert db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).count() == 1
    assert (row.rid, row.raw_json) == before


@pytest.mark.parametrize("expected", [("browser", 1, SID), ("browser", 2, "wrong-sid"), ("other", 2, SID)])
def test_registered_link_writer_rechecks_browser_version_and_supplier(db, registered, expected):
    with pytest.raises(ValueError, match="seller_profile_changed"):
        asyncio.run(save_registered_links(registered.SessionLocal, registered.get_settings(), (REGISTERED, expected), LINK))
    assert db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).one().rid is None


def test_partial_or_changed_seller_does_not_save_links(db, registered):
    assert not run_article(registered, Pages([article_page(), {"error": True}]))
    checks = iter([True, True, False])

    async def verify():
        return next(checks)

    with pytest.raises(ValueError, match="seller_session_changed"):
        run_article(registered, Pages([article_page(), article_page()]), verify)
    assert not db.query(SellerFeedbackSnapshot).count()
    assert not db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).one().rid


def test_registered_fg_commit_survives_a_binding_change_before_local_link_save(db, registered, monkeypatch):
    async def change_profile(sessions, settings, target, claims):
        with sessions.begin() as writer:
            writer.get(CabinetRegistration, REGISTERED).adspower_profile_version += 1
        return await save_registered_links(sessions, settings, target, claims)

    monkeypatch.setattr(registered, "save_registered_links", change_profile)
    assert run_article(registered, Pages([article_page(), article_page()]))
    assert db.query(SellerFeedbackSnapshot).one().total_count == 1
    assert db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).one().rid is None


def test_registered_fg_does_not_rewrite_a_successful_link(db, registered):
    assert run_article(registered, Pages([article_page(), article_page()]))
    row = db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).one()
    before = row.raw_json, row.updated_at, row.last_seen_at
    db.commit()
    assert run_article(registered, Pages([article_page(), article_page()]))
    assert (row.raw_json, row.updated_at, row.last_seen_at) == before


def test_scheduled_seller_reads_coexist_only_with_chat_writes(db, registered):
    from app.models import CabinetWritePermission
    from app.product_result_sync import paired_accounts, profile

    settings = registered.get_settings()
    settings.public_origin = "https://crm.example.com"
    settings.require_existing_database = True
    settings.adspower_api_url = "http://127.0.0.1:50325"
    settings.allow_send_messages = True
    db.add(CabinetWritePermission(account_id=REGISTERED, kind="chat", enabled=True))
    db.commit()

    def eligible():
        reader = settings.model_copy(update={"allow_send_messages": False})
        return paired_accounts(registered.SessionLocal, reader, feedback_reader=True)

    assert eligible() == [REGISTERED]
    assert profile(db, settings, REGISTERED) is None
    assert paired_accounts(registered.SessionLocal, settings.model_copy(update={"allow_send_messages": False})) == []
    assert run_article(registered, Pages([article_page(), article_page()]))
    assert settings.allow_send_messages
    settings.allow_review_answers = True
    assert not eligible()
    settings.allow_review_answers = False
    settings.require_existing_database = False
    assert not eligible()
    settings.require_existing_database = True
    db.add(CabinetWritePermission(account_id=REGISTERED, kind="review", enabled=True))
    db.commit()
    assert not eligible()


@pytest.mark.parametrize("condition", ["confirmed", "unknown", "conflict", "multiple", "already-set"])
def test_seller_link_and_status_recovery(db, registered, condition):
    from app.product_result_sync import reconcile_chat_statuses
    review = db.query(ReviewSnapshot).filter_by(account_id=REGISTERED).one()
    review.status = "Виден"
    review.status_explicit = condition != "unknown"
    if condition == "conflict":
        db.get(Chat, 2).article = "other"
    if condition == "multiple":
        db.add(ReviewSnapshot(account_id=REGISTERED, feedback_id="another", rid="order-1", nm_id="123"))
    if condition == "already-set":
        db.get(Chat, 2).review_status = "Сохранён"
    db.commit()

    assert run_article(registered, Pages([article_page(), article_page()]))
    expected = {"confirmed": "Виден", "already-set": "Сохранён"}.get(condition)
    db.expire_all()
    assert db.get(Chat, 2).review_status == expected
    if condition == "confirmed":
        db.get(Chat, 2).review_status = None
        db.commit()
    asyncio.run(reconcile_chat_statuses(registered.SessionLocal, registered.get_settings()))
    db.expire_all()
    assert db.get(Chat, 2).review_status == expected
    assert db.get(Chat, 1).review_status is None
