import asyncio
import json
import pytest

from app.adspower_capture import _clean, install_adspower_capture
from app.internal_bridge import sanitize


class Page:
    def __init__(self):
        self.scripts = []
        self.bindings = {}
        self.events = {}

    def add_init_script(self, source):
        self.scripts.append(source)

    def expose_binding(self, name, callback):
        self.bindings[name] = callback

    def on(self, name, callback):
        self.events[name] = callback


def test_fetch_capture_redacts_buyer_identity_but_preserves_review_fields():
    response = {"feedbackInfo": {"userName": "Имя", "buyerID": 123,
                                 "feedbackText": "Текст отзыва"},
                "productInfo": {"name": "Товар", "supplierArticle": "A-1"}}
    for cleaner in (_clean, sanitize):
        cleaned = cleaner(response)
        assert cleaned["feedbackInfo"]["userName"] == "[personal-data-redacted]"
        assert cleaned["feedbackInfo"]["buyerID"] == "[personal-data-redacted]"
        assert cleaned["feedbackInfo"]["feedbackText"] == "Текст отзыва"
        assert cleaned["productInfo"]["name"] == "Товар"


def test_capture_is_installed_into_adspower_before_navigation():
    page = Page()
    asyncio.run(install_adspower_capture(page, account_id="pobeda", supplier_id="sid", bridge_secret="x" * 32, enabled=True, discovery=True, queue_limit=17))
    assert len(page.scripts) == 1
    assert "window.fetch" in page.scripts[0]
    assert "sid" in page.scripts[0]
    assert '"discovery": true' in page.scripts[0]
    assert '"queueLimit": 17' in page.scripts[0]


def test_capture_is_off_by_default_and_requires_complete_binding():
    page = Page()
    asyncio.run(install_adspower_capture(page, account_id="", supplier_id="", bridge_secret="", enabled=False))
    assert page.scripts == []
    with pytest.raises(ValueError, match="capture_config_incomplete"):
        asyncio.run(install_adspower_capture(page, account_id="pobeda", supplier_id="", bridge_secret="x", enabled=True))


def test_adspower_keeps_crm_transport_out_of_page_context():
    page = Page()
    received = []
    asyncio.run(install_adspower_capture(page, account_id="pobeda", supplier_id="sid", bridge_secret="", enabled=True, discovery=True, ingest_callback=received.append))
    assert page.bindings == {}
    assert received == []
    assert "response" in page.events
    assert page.scripts == []  # Native observer leaves the page's own fetch/XHR handlers intact.


def test_native_playwright_transport_classifies_confirmed_review_and_archive_responses():
    class Request:
        def __init__(self, method="GET", body=None):
            self.method = method
            self.post_data_json = body
            self.post_data = json.dumps(body) if body is not None else None

    class Response:
        def __init__(self, url, payload, method="GET", body=None):
            self.url = url
            self.request = Request(method, body)
            self.headers = {"content-type": "application/json"}
            self._body = json.dumps(payload).encode()

        async def body(self):
            return self._body

        async def header_value(self, key):
            assert key == "content-type"
            return self.headers[key]

    async def scenario():
        page = Page()
        received = []
        await install_adspower_capture(
            page, account_id="pobeda", supplier_id="sid", bridge_secret="",
            enabled=True, discovery=False, ingest_callback=received.append,
        )
        page.events["response"](Response(
            "https://seller-reviews.wildberries.ru/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks",
            {"data": {"feedbacks": []}},
        ))
        page.events["response"](Response(
            "https://seller-reviews.wildberries.ru/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/questions",
            {"data": {"questions": []}},
        ))
        page.events["response"](Response(
            "https://seller.wildberries.ru/ns/api/suppliers-product-checking/api/v3/claims/getClaimIDs",
            {"result": {"claimIDs": ["c1"]}}, "POST", {"params": {"isArchive": True}},
        ))
        await asyncio.sleep(0)
        page.events["response"](Response(
            "https://seller.wildberries.ru/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects",
            {"result": {"claims": [{"ID": "c1"}]}}, "POST", {"params": {"claimIDs": ["c1"]}},
        ))
        page.events["response"](Response(
            "https://seller-content.wildberries.ru/ns/orders-api/content-analytics/api/v1/order-feed/orders",
            {"data": {"orders": [{"order": {"id": "feed-1"}}]}}, "POST", {"limit": 50},
        ))
        await asyncio.sleep(0.02)
        return received

    received = asyncio.run(scenario())
    assert [item["source_key"] for item in received] == [
        "feedback_internal", "questions_internal", "return_archive_index", "return_archive_internal", "order_feed_internal",
    ]
    assert received[-1]["passive_observation"] is True
