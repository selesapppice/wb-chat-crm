import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.case_services import case_card_payload, _apply_official_feedback_page
from app.database import Base
from app.fg_analytics import seller_sample_rows
from app.models import Account, InternalWbAccountBinding, ReviewSnapshot, Chat, OrderSnapshot
from app.review_f12 import f12_projection
from app.seller_review_links import ACCOUNT, attach_links, collect_links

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
                                 '{"productDetails":{"nmId":456}}'])
def test_conflicts(db, raw):
    row = db.query(ReviewSnapshot).filter_by(account_id=ACCOUNT).one()
    row.raw_json = raw
    assert not attach_links(db, "sid", LINK)["added"]
    assert not row.rid and row.raw_json == raw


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
