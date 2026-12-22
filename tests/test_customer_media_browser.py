"""Render only synthetic pilot records. Intercept every file request before the network."""
from urllib.parse import urlsplit
import base64
import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, secret_store, services, workspace_modules
from app.config import Settings
from app.customer_media import message_attachments
from app.database import Base
from app.models import Account, Chat, Message, ProductSnapshot, ReturnSnapshot, ReviewSnapshot
from app.negative_feedback import get_negative_db
from app.reporting import get_report_db
from app.review_catalog import product_cover


ACCOUNT = "zhelezoglo"
BUYER_NAME = "Вера"
ORIGIN = "http://127.0.0.1:8169"
PHOTO = "https://feedbackphotos01.wbbasket.ru/synthetic/review.jpg"
CLAIM = "https://claim-basket-03.wbbasket.ru/synthetic/return.jpg"
STREAM = "https://videofeedback2.wbbasket.ru/synthetic/index.m3u8"
PRODUCT_PHOTO = "https://basket-01.wbbasket.ru/vol0/part0/100/images/c516x688/1.webp"
PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")


def test_manual_chat_files_and_customer_galleries(tmp_path, monkeypatch, sign_in_pilot):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    url = f"sqlite:///{tmp_path / 'media.sqlite3'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        db.add(Account(id=ACCOUNT, name="Фотолавка «Луч»", enabled=True, token_env="TEST"))
        db.add(Chat(id=1, account_id=ACCOUNT, wb_chat_id="test-chat", buyer_name=BUYER_NAME, article="100",
                    raw_json=json.dumps({"goodCard": {"rid": "test-order", "nmID": 100}})))
        db.add(ProductSnapshot(account_id=ACCOUNT, nm_id="100",
                               card_json=json.dumps({"nm_id": 100, "photo_url": PRODUCT_PHOTO})))
        attachments = {"images": [{"url": "https://chat-basket-02.wbbasket.ru/synthetic/chat.jpg"}],
                       "files": [{"downloadID": "57d41707-bc04-41eb-992e-5e038bd4cd44", "name": "test.pdf"},
                                 {"name": "Без ссылки"}]}
        db.add(Message(id=1, account_id=ACCOUNT, chat_id=1, wb_event_id="test-message", sender="buyer",
                       raw_json=json.dumps({"message": {"attachments": attachments}})))
        db.add(ReviewSnapshot(id=2, account_id=ACCOUNT, feedback_id="test-feedback", rid="test-order", nm_id="100",
                              rating=5, current_text="Прикрепила фото и видео распаковки.", media_json=json.dumps({
                                  "photos": [{"fullSizeUrl": PHOTO}], "video": {"link": STREAM}})))
        db.add(ReturnSnapshot(id=3, account_id=ACCOUNT, request_number="test-claim", rid="test-order",
                              source="internal", read_only=True, raw_json=json.dumps({
                                  "photos": [CLAIM], "videoPaths": [CLAIM + ".mp4", STREAM], "nmID": 100})))
        db.flush()
        message = db.get(Message, 1)
        photo, document, _ = message_attachments(message)
        photo_url = photo.view(message, "chat")["url"]
        pdf_url = document.view(message, "chat")["url"]
        cover_key, _ = product_cover(db.get(ReviewSnapshot, 2), "100", {"photo_url": PRODUCT_PHOTO})
        covers = {f"/api/media/{ACCOUNT}/{record}/{cover_key}" for record in ("review/2", "return/3")}

    def database():
        with sessions() as db:
            yield db

    for dependency in (main.get_db, workspace_modules.get_workspace_db, get_negative_db, get_report_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    settings = Settings(_env_file=None, database_url=url, active_accounts=ACCOUNT, app_mode="live",
                        wb_token_zhelezoglo="", backup_enabled=False, enable_internal_wb_capture=False)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    monkeypatch.setattr(secret_store, "STORE_DIR", tmp_path / "empty")
    monkeypatch.setattr(services, "load_token", lambda *_: None)
    client = TestClient(main.app, base_url=ORIGIN)
    cookie = sign_in_pilot(client, sessions)
    traffic, product_traffic, covers_loaded, errors = [], [], [], []
    product_image = {"fail": False}

    def serve(route):
        request, parts = route.request, urlsplit(route.request.url)
        if request.method == "GET" and request.url == PRODUCT_PHOTO:
            product_traffic.append(parts.path)
            if product_image["fail"]:
                return route.fulfill(status=503, headers={"cache-control": "no-store"}, body="")
            return route.fulfill(content_type="image/png", headers={"cache-control": "no-store"}, body=PIXEL)
        if parts.netloc != urlsplit(ORIGIN).netloc or request.method != "GET":
            errors.append((request.method, parts.hostname, parts.path))
            return route.abort()
        if parts.path in covers:
            covers_loaded.append(parts.path)
            return route.fulfill(content_type="image/png", body=PIXEL)
        if parts.path.startswith("/api/media/"):
            traffic.append(parts.path)
            if parts.path == photo_url:
                return route.fulfill(content_type="image/png", body=PIXEL)
            if parts.path == pdf_url:
                return route.fulfill(content_type="text/plain", body="synthetic attachment")
            return route.fulfill(status=503, body="")
        client.cookies.clear()  # Verify the browser's cookie, not a fallback from TestClient.
        response = client.get(parts.path + "?" + parts.query, headers=request.all_headers(), follow_redirects=False)
        headers = dict(response.headers)
        headers.pop("content-length", None)
        route.fulfill(status=response.status_code, body=response.content, headers=headers)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(service_workers="block")
        context.add_cookies([cookie])
        context.route("**/*", serve)
        page = context.new_page()
        page.set_default_timeout(6000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN + "/")
        expect(page.locator("#chatList .chat-product-photo")).to_have_count(1)
        page.wait_for_function("() => document.querySelector('#chatList .chat-product-photo')?.naturalWidth > 0")
        assert product_traffic
        # Only the chat photo renders inline. Documents still require an explicit click.
        files = page.locator("#messages .customer-file")
        expect(files).to_have_count(2)
        expect(page.locator("#messages .chat-album .chat-photo.loaded")).to_have_attribute("href", photo_url)
        expect(page.locator("#messages img")).to_have_attribute("src", ORIGIN + photo_url)
        assert traffic == [photo_url]
        expect(files.locator(".media-unavailable")).to_contain_text("ссылка недоступна")
        expect(page.locator("#messages video, #messages .customer-file img")).to_have_count(0)
        # A source can arrive for an existing message with no change in date or ID.
        from app.chat_cards import mark_media_changed
        with sessions.begin() as db:
            attachments["files"][1]["downloadID"] = "3cd500f9-453c-40c0-ab07-5ae0f517b242"
            db.get(Message, 1).raw_json = json.dumps({"message": {"attachments": attachments}})
            mark_media_changed(db.get(Chat, 1))
        page.evaluate("() => loadChats({allowCache:false, silent:true})")
        expect(files.locator(".media-unavailable")).to_have_count(0)
        expect(files.locator('a[href^="/api/media/zhelezoglo/chat/1/"]')).to_have_count(2)
        expect(page.locator("#messages .chat-photo.loaded")).to_have_attribute("href", photo_url)
        assert traffic == [photo_url]
        traffic.clear()
        page.locator("#orderButton").click()
        page.wait_for_function("() => document.querySelector('#drawerProductImage')?.naturalWidth > 0")
        expect(page.locator("#drawerProductImage")).to_be_visible()
        expect(page.locator("#productApiState")).to_contain_text("Фото загружается с CDN WB")
        page.locator('[data-order-tab="photo"]').click()
        panel = page.locator('[data-order-panel="photo"]')
        expect(panel.locator("img, video")).to_have_count(0)
        expect(panel.locator('#drawerReviewMedia a[href^="/api/media/zhelezoglo/review/2/"]')).to_have_count(1)
        expect(panel.locator('#drawerReturnMedia a[href^="/api/media/zhelezoglo/return/3/"]')).to_have_count(2)
        expect(panel.locator('#drawerPhotos a[href^="/api/media/zhelezoglo/chat/1/"]')).to_have_count(3)
        expect(panel.locator('a[href$=".m3u8"]')).to_have_count(2)
        assert not traffic and not errors
        with page.expect_popup() as opened:
            panel.get_by_role("link", name="test.pdf").click()
        expect(opened.value.locator("body")).to_have_text("synthetic attachment")
        opened.value.close()
        assert traffic == [pdf_url]
        traffic.clear()
        page.locator('[data-close="orderDrawer"]').first.click()

        page.goto(ORIGIN + "/workspace?section=reviews")
        page.locator("[data-open-review]").wait_for()
        expect(page.locator("img.review-cover")).to_have_attribute("src", f"/api/media/{ACCOUNT}/review/2/{cover_key}")
        expect(page.locator(".review-attachment")).to_have_count(0)
        page.locator("[data-open-review]").click()
        review = page.locator(".review-detail")
        expect(review.locator('a[href^="/api/media/zhelezoglo/review/2/"]')).to_have_count(1)
        expect(review.locator(".media-original")).to_have_attribute("href", PHOTO)
        expect(review.locator('a[href$=".m3u8"]')).to_have_attribute("href", STREAM)
        assert not traffic and not errors
        page.locator('[data-section="returns"]').click()
        # Leave the hover-expanded navigation before opening the first claim.
        page.locator("#content").hover()
        page.locator("[data-open-return]").wait_for()
        expect(page.locator("img.return-cover")).to_have_attribute("src", f"/api/media/{ACCOUNT}/return/3/{cover_key}")
        expect(page.locator(".return-media")).to_have_count(0)
        assert not traffic and not errors
        page.locator("[data-open-return]").click()
        gallery = page.locator(".return-media")
        expect(gallery.locator("video")).to_have_attribute("preload", "none")
        expect(gallery.locator('a[href$=".m3u8"]')).to_have_count(1)
        expect(gallery.locator(".return-photo small")).to_have_text("Предпросмотр недоступен")
        expect(gallery.locator(".media-original").first).to_have_attribute("href", CLAIM)
        assert len(traffic) == 1 and traffic[0].startswith("/api/media/zhelezoglo/return/3/")
        assert set(covers_loaded) == covers
        assert not errors
        assert page.evaluate("""url => WbCustomerMedia.entries({media: {photos: [{fullSizeUrl: url}]}},
                              'review')[0].href""", PHOTO) == PHOTO
        assert page.evaluate("""url => WbCustomerMedia.entries({media_files: [
            {kind: 'photo', url: null, original_url: url},
            {kind: 'file', url: '/api/other', original_url: 'https://chat-basket-01.wbbasket.ru.evil.invalid/x'},
            {kind: 'file', url: null, original_url: url + '?private=1'}]}, 'review').map(file => file.href)""",
                             PHOTO) == [PHOTO, "", ""]
        for width, height in ((653, 904), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            page.goto(ORIGIN + "/")
            card = page.locator('#chatList [data-chat-id="1"]')
            expect(card).to_be_visible()
            expect(page.locator("#conversation")).to_be_hidden()
            assert page.locator("#chatList").bounding_box()["height"] >= 200
            card.click()
            expect(page.locator("#conversation")).to_be_visible()
            expect(page.locator(".inbox")).to_be_hidden()
            expect(page.locator("#mobileChatBack")).to_be_visible()
            assert page.locator("#messages").bounding_box()["height"] >= 150
            page.locator("#orderButton").click()
            expect(page.locator("#orderDrawer")).to_be_visible()
            page.reload()
            expect(page.locator("#orderDrawer")).to_be_visible()
            page.locator('[data-close="orderDrawer"]').first.click()
            expect(page.locator("#conversation")).to_be_visible()
            page.locator("#mobileChatBack").click()
            expect(page.locator(".inbox")).to_be_visible()
            expect(page.locator("#conversation")).to_be_hidden()
            expect(card).to_be_focused()
            page.goto(ORIGIN + "/?account_id=zhelezoglo&chat_id=1")
            expect(page.locator("#mobileChatBack")).to_be_visible()
            expect(page.locator("#conversation")).to_be_visible()
        product_image["fail"] = True
        previous_requests = len(product_traffic)
        page.goto(ORIGIN + "/")
        page.wait_for_function("""() => {
            const card = document.querySelector('#chatList .chat-card');
            return card && !card.querySelector('.chat-product-photo');
        }""")
        assert len(product_traffic) > previous_requests
        expect(page.locator("#chatList .chat-product-photo")).to_have_count(0)
        expect(page.locator("#chatList .chat-avatar")).to_have_text(BUYER_NAME[0])
        assert not errors
        browser.close()
    client.close()
    engine.dispose()
