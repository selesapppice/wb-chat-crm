"""Use the real chat composer with an in-memory browser transport and no live CRM."""

from base64 import b64decode
from email import policy
from email.parser import BytesParser
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright


APP = Path(__file__).resolve().parents[1] / "app"
ORIGIN = "https://fixture.invalid"
INTENT = {"account_id": "demo", "wb_chat_id": "wb-1", "restore_epoch": "bad61a97-8050-4df3-9233-413c609e5d60"}
PDF = {"name": "инструкция.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-1.4\n%%EOF\n"}


@pytest.fixture
def composer(chromium):
    template = Environment(loader=FileSystemLoader(APP / "templates"), autoescape=True).get_template("index.html")
    html = template.render(request={"state": {}}, local_state_scope="user-1", allowed=["chats"],
                           url_for=lambda name, path: f"/{name}/{path}", operation_types={})
    scripts = {"app.js", "chat-attachments.js", "customer-media.js", "cabinet-picker.js", "return-decision.js"}
    posts, errors = [], []

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc == "fixture.invalid":
            if req.method == "GET" and url.path == "/":
                return route.fulfill(content_type="text/html", body=html)
            if req.method == "GET" and url.path.startswith("/static/"):
                name = Path(url.path).name
                source = APP / "static" / name
                if name == "app.js":
                    body = source.read_text(encoding="utf-8").rstrip()
                    assert body.endswith("start();")
                    return route.fulfill(content_type="text/javascript", body=body.removesuffix("start();"))
                if name.endswith(".js") and name not in scripts:
                    return route.fulfill(content_type="text/javascript", body="")
                return route.fulfill(path=source)
            if req.method == "GET" and url.path == "/api/chats/1/send-intent":
                return route.fulfill(json=INTENT)
            if req.method == "POST" and url.path == "/api/chats/1/messages":
                posts.append(req)
                return route.fulfill(json={"simulated": True})
        errors.append((req.method, req.url))
        route.abort()

    with chromium.new_context(viewport={"width": 1440, "height": 900}, service_workers="block") as context:
        page = context.new_page()
        page.set_default_timeout(4000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", intercept)
        page.goto(ORIGIN)
        assert not errors
        page.evaluate("""() => {
            bindEvents();
            loadChats = async () => renderConversation();
            document.querySelector(".chat-grid").classList.add("mobile-chat-open");
            window.selectChat = (id, canSend = true) => {
                state.accountId = "demo";
                state.accounts = [{id:"demo", can_send_messages:canSend}];
                state.activeChat = {id, account_id:"demo", wb_chat_id:"wb-"+id,
                    account_name:"Кабинет", buyer_name:"Покупатель", messages:[]};
                renderConversation();
            };
            selectChat(1);
        }""")
        yield page, posts
        assert not errors


@pytest.fixture(scope="module")
def chromium():
    with sync_playwright() as pw:
        with pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH")) as browser:
            yield browser


def photo(page, name, mime):
    data = page.evaluate("mime => document.createElement('canvas').toDataURL(mime).split(',')[1]", mime)
    return {"name": name, "mimeType": mime, "buffer": b64decode(data)}


def choose(page, action, field, files):
    page.locator("#attachButton").click()
    expect(page.locator("#attachmentMenu")).to_be_visible()
    with page.expect_file_chooser() as picker:
        page.locator(action).click()
    assert picker.value.is_multiple()
    assert picker.value.element.get_attribute("id") == field
    picker.value.set_files(files)
    expect(page.locator("#attachmentMenu")).to_be_hidden()


def transfer(page, event, file):
    selector = "#messageInput" if event == "paste" else ".composer-box"
    page.locator(selector).evaluate("""(el, [type, name, mime, bytes]) => {
        const data = new DataTransfer();
        data.items.add(new File([new Uint8Array(bytes)], name, {type:mime}));
        const init = {bubbles:true, cancelable:true};
        el.dispatchEvent(type === "paste" ? new ClipboardEvent(type, {...init, clipboardData:data})
                                          : new DragEvent(type, {...init, dataTransfer:data}));
    }""", [event, file["name"], file["mimeType"], list(file["buffer"])])


def test_picker_previews_and_chat_switch(composer):
    page, posts = composer
    photos = [photo(page, "фото.jpg", "image/jpeg"), photo(page, "длинноеимя" * 12 + ".png", "image/png")]
    choose(page, "#attachPhoto", "attachmentPhotos", photos)
    choose(page, "#attachDocument", "attachmentDocuments", [PDF])
    remove = page.locator(".attachment-remove")
    expect(remove).to_have_count(3)
    page.wait_for_function("""() => {
        const images = document.querySelectorAll('#attachmentList img');
        return images.length === 2 && [...images].every(img => img.naturalWidth > 0);
    }""")
    for width in (1440, 320):
        page.set_viewport_size({"width": width, "height": 800})
        expect(page.locator("#attachmentTray")).to_be_visible()
        assert page.evaluate("""() => ['.composer-box', '#attachmentTray', '#sendButton', '#attachButton'].every(s => {
            const el = document.querySelector(s), rect = el.getBoundingClientRect();
            return rect.width > 0 && rect.left >= 0 && rect.right <= innerWidth && el.scrollWidth <= el.clientWidth + 1;
        })""")
    remove.nth(1).click()
    expect(remove).to_have_count(2)
    expect(page.locator("#attachmentList")).not_to_contain_text(photos[1]["name"])
    page.evaluate("selectChat(1)")
    expect(remove).to_have_count(2)
    page.evaluate("selectChat(2)")
    expect(page.locator("#attachmentTray")).to_be_hidden()
    page.evaluate("selectChat(1)")
    expect(remove).to_have_count(0)
    assert not posts


def test_drop_paste_clear_and_read_only(composer):
    page, posts = composer
    png = photo(page, "скриншот.png", "image/png")
    transfer(page, "drop", {"name": "bad.txt", "mimeType": "text/plain", "buffer": b"test"})
    expect(page.locator("#attachmentError")).to_contain_text("PDF")
    expect(page.locator("#attachmentTray")).to_be_hidden()
    transfer(page, "drop", PDF)
    transfer(page, "paste", png)
    expect(page.locator(".attachment-remove")).to_have_count(2)
    page.locator("#clearAttachments").click()
    expect(page.locator("#attachmentTray")).to_be_hidden()
    page.evaluate("selectChat(1, false)")
    expect(page.locator("#attachButton")).to_be_disabled()
    expect(page.locator("#sendButton")).to_be_disabled()
    transfer(page, "drop", PDF)
    transfer(page, "paste", png)
    expect(page.locator(".attachment-remove")).to_have_count(0)
    assert page.evaluate("WbChatAttachments.files(state.activeChat).length") == 0
    assert not posts


def test_attachment_limits(composer):
    page, posts = composer
    mb = 1024 * 1024
    for size, count, accepted, error in [(5 * mb + 1, 1, 0, "5 МБ"), (5 * mb, 7, 6, "30 МБ"), (10, 101, 100, "100")]:
        page.locator(".composer-box").evaluate("""(box, [size, count]) => {
            const data = new DataTransfer(), bytes = new Blob([new Uint8Array(size)]);
            for (let i=0; i<count; i++) data.items.add(new File([bytes], i + '.pdf', {type:'application/pdf'}));
            box.dispatchEvent(new DragEvent('drop', {dataTransfer:data, bubbles:true, cancelable:true}));
        }""", [size, count])
        expect(page.locator("#attachmentError")).to_contain_text(error)
        expect(page.locator(".attachment-remove")).to_have_count(accepted)
        if accepted:
            page.locator("#clearAttachments").click()
    assert not posts


def test_multipart_with_and_without_caption_then_plain_text(composer):
    page, posts = composer
    png = photo(page, "фото.png", "image/png")
    editor = page.locator("#messageInput")
    send = page.locator("#sendButton")
    request_ids = set()
    for caption, files in [("Проверьте инструкцию", [png, PDF]), ("", [PDF])]:
        for file in files:
            transfer(page, "drop", file)
        editor.fill(caption)
        with page.expect_request("**/api/chats/1/messages"):
            send.click()
        expect(page.locator("#attachmentTray")).to_be_hidden()
        expect(editor).to_have_value("")
        expect(send).to_be_enabled()
        req = posts[-1]
        content_type = req.headers["content-type"]
        assert content_type.startswith("multipart/form-data; boundary=")
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + req.post_data_buffer)
        fields, uploads = {}, []
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            data = part.get_payload(decode=True)
            if name == "file":
                uploads.append({"name": part.get_filename(), "mimeType": part.get_content_type(), "buffer": data})
            else:
                fields[name] = data.decode()
        assert uploads == files
        request_ids.add(UUID(fields.pop("request_id")))
        assert fields == {"text": caption, **INTENT}
    editor.fill("Только текст")
    with page.expect_request("**/api/chats/1/messages"):
        editor.press("Control+Enter")
    expect(editor).to_have_value("")
    assert len(posts) == 3
    assert posts[-1].headers["content-type"].startswith("application/json")
    body = posts[-1].post_data_json
    request_ids.add(UUID(body.pop("request_id")))
    assert body == {"text": "Только текст", **INTENT}
    assert len(request_ids) == 3
