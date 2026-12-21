"""Saved Seller F/G membership, publication-day boundaries and exact review links."""
import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import workspace_modules
from app.database import Base
from app.models import Account, ReviewSnapshot, SellerFeedbackSnapshot
from app.review_f12 import F12_KEY, project_f12_review


A, B = "zhelezoglo", "darashina"
SHARED = "shared/id?and&plus+"
PATH = "/api/workspace/analytics/products/feedbacks"
DAY = {"date_from": "2026-12-02", "date_to": "2026-12-02"}


def seller(feedback_id, published, *, account=A, article="123", rating=5, exclude=None, rid=None, seen=1):
    observed = datetime(2026, 12, 4, seen)
    info = {"rid": rid} if rid else {}
    if exclude is not None:
        info["excludeFromRating"] = exclude
    source = {"id": feedback_id, "valuation": rating, "productInfo": {"wbArticle": article}, "feedbackInfo": info}
    raw = {F12_KEY: project_f12_review(source, observed)}
    return ReviewSnapshot(account_id=account, feedback_id=feedback_id, nm_id=article, rating=rating,
                          review_created_at=datetime.fromisoformat(published) if published else None,
                          last_seen_at=observed, updated_at=observed, raw_json=json.dumps(raw))


@pytest.fixture
def drill(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'feedback-records.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add_all([Account(id=A, name="Первый", token_env="TEST"), Account(id=B, name="Второй", token_env="TEST")])
        db.add_all([
            seller(SHARED, "2026-12-01T21:00:00"), seller("excluded", "2026-12-02T20:59:59.999999", exclude="reason"),
            seller("no-score", "2026-12-02T12:00:00", rating=None), seller("undated", None),
            seller("next-midnight", "2026-12-02T21:00:00"), seller("previous-day", "2026-12-01T20:59:59.999999"),
            seller("old-version", "2026-12-02T10:00:00", rid="same", seen=1),
            seller("new-version", "2026-12-02T22:00:00", rid="same", seen=2),
            seller(SHARED, "2026-12-02T10:00:00", account=B, rating=2),
            seller("different-article", "2026-12-02T10:00:00", article="456"),
            ReviewSnapshot(account_id=A, feedback_id="api-only", nm_id="123", rating=5,
                           review_created_at=datetime(2026, 12, 2), raw_json='{"productDetails":{"nmId":123}}'),
            SellerFeedbackSnapshot(account_id=A, nm_id="123", total_count=2000, counted_count=1999, complete=True),
            SellerFeedbackSnapshot(account_id=A, nm_id="999", total_count=95, counted_count=90, complete=True),
        ])

    def database():
        with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(workspace_modules.router)
    app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[1] / "app/static"), name="static")
    app.dependency_overrides[workspace_modules.get_workspace_db] = database
    with TestClient(app) as client:
        yield client
    engine.dispose()


def query(client, **params):
    return client.get(PATH, params={"account_id": A, "nm_id": "123", "sample": "F", **params})


def test_saved_seller_reviews_page_and_exact_card(drill):
    page1 = query(drill, **DAY, page_size=2).json()
    assert (page1["total"], page1["pages"], page1["has_more"]) == (3, 2, True)
    assert [row["feedback_id"] for row in page1["items"]] == ["excluded", "no-score"]
    assert all(not row["counted"] for row in page1["items"])
    page2 = query(drill, **DAY, page_size=2, page=2).json()
    assert not page2["has_more"]
    assert page2["items"][0]["feedback_id"] == SHARED
    counted = query(drill, sample="G", **DAY).json()
    assert counted["total"] == 1
    assert counted["items"] == page2["items"]
    aggregate = drill.get("/api/analytics/products/fg", params={
        "account_id": A, "article": "123", "period": "custom", **DAY,
    })
    assert aggregate.status_code == 200
    product, = aggregate.json()["items"]
    assert (product["sample"]["total_count"], product["sample"]["counted_count"]) == (page1["total"], counted["total"])
    review, = counted["items"]
    href = urlsplit(review["href"])
    assert href.path == "/workspace" and not href.netloc
    assert parse_qs(href.query) == {"section": ["reviews"], "account_id": [A], "feedback_id": [SHARED]}
    card = drill.get("/api/workspace/reviews", params={"account_id": A, "feedback_id": SHARED}).json()["items"][0]
    assert (card["account_id"], card["feedback_id"], card["nm_id"], card["rating"]) == (A, SHARED, "123", 5)
    other = query(drill, account_id=B, sample="G", **DAY).json()
    assert [(r["account_id"], r["feedback_id"], r["rating"]) for r in other["items"]] == [(B, SHARED, 2)]
    assert other["items"][0]["href"] != review["href"]


def test_unknown_dates_and_aggregate_only_have_no_fabricated_rows(drill):
    all_saved = query(drill).json()
    by_id = {row["feedback_id"]: row for row in all_saved["items"]}
    assert set(by_id) == {SHARED, "excluded", "no-score", "undated", "next-midnight", "previous-day", "new-version"}
    assert by_id["undated"]["published_at"] is None
    assert "undated" not in {r["feedback_id"] for r in query(drill, date_to=DAY["date_to"]).json()["items"]}
    assert "previous-day" not in {r["feedback_id"] for r in query(drill, date_from=DAY["date_from"]).json()["items"]}
    assert query(drill, nm_id="999").json()["items"] == []
    assert query(drill, account_id="all").status_code == 422
    assert query(drill, account_id="unknown").status_code == 404
    assert query(drill, nm_id="").status_code == 422
    assert query(drill, nm_id="000123").status_code == 422
    assert query(drill, sample="full").status_code == 422
    assert query(drill, date_from="2026-12-03", date_to="2026-12-02").status_code == 422


def test_review_card_offers_return_to_exact_analytics_scope(drill):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    origin = "http://127.0.0.1:8123"
    disallowed, errors = [], []
    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != urlsplit(origin).netloc or req.method != "GET":
            disallowed.append((req.method, url.hostname))
            return route.abort()
        response = drill.get(url.path + "?" + url.query)
        return route.fulfill(status=response.status_code, content_type=response.headers.get("content-type"),
                             body=response.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        try:
            page = browser.new_page(service_workers="block")
            page.route("**/*", intercept)
            page.on("pageerror", lambda error: errors.append(str(error)))
            card = "/workspace?" + urlencode({"section": "reviews", "account_id": A, "feedback_id": SHARED})
            for fragment, expected in ((f"from_fg=all&cabinet={B}", "all"), (f"from_fg={A}&cabinet={A}", A),
                                       (f"from_fg={B}&cabinet={A}", None), ("from_fg=all&cabinet=unknown", None), ("", None)):
                page.goto(origin + card + "#" + fragment)
                page.reload()  # A fragment-only navigation need not reload the actual card.
                expect(page.locator("[data-review-list]")).to_be_visible()
                expect(page.locator("[data-draft-editor]")).to_have_attribute("data-source-id", SHARED)
                link = page.get_by_role("link", name="Назад к аналитике")
                if expected is None:
                    expect(link).to_have_count(0)
                else:
                    expect(link).to_be_visible()
                    href = urlsplit(link.get_attribute("href"))
                    assert not href.netloc and href.path == "/workspace" and href.fragment == "seller-fg"
                    assert parse_qs(href.query) == {
                        "section": ["analytics"], "panel": ["products"], "account_id": [expected],
                        "active_cabinet": [parse_qs(fragment)["cabinet"][0]],
                    }
            assert not disallowed and not errors
        finally:
            browser.close()
