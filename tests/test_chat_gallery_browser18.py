"""Isolated browser coverage for inline WB albums and Moscow midnight."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright


def test_chat_album_and_day_boundaries():
    static = Path(__file__).resolve().parents[1] / "app" / "static"
    requests, errors = [], []

    def fixture(route):
        if route.request.resource_type == "document":
            route.fulfill(content_type="text/html", body="""<!doctype html><html lang="ru" data-crm-user-scope="user-1">
            <main><section class="conversation"><div id="messages" class="messages"
            style="height:600px"></div></section></main></html>""")
        else:
            requests.append(route.request.url)
            if "/chat/99/" in route.request.url:
                route.fulfill(status=404, body="")
            else:
                route.fulfill(content_type="image/svg+xml",
                    body='<svg xmlns="http://www.w3.org/2000/svg" width="300" height="400"><rect width="300" height="400" fill="#759abf"/></svg>')

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        p = browser.new_page(viewport={"width":850, "height":700}, timezone_id="America/New_York")
        p.on("pageerror", lambda exc: errors.append(str(exc)))
        p.route("**/*", fixture)
        p.goto("https://fixture.invalid/")
        for name in ("app.css","chat-workspace-layout.css","support-themes.css","customer-photo-viewer.css"):
            p.add_style_tag(path=str(static/name))
        for name in ("cabinet-picker.js","customer-media.js","app.js"):
            p.add_script_tag(content=(static/name).read_text(encoding="utf-8").rstrip().removesuffix("start();"))
        p.evaluate("""() => {
            const file = (id,i) => ({kind:"photo", url:"/api/media/a/chat/"+id+"/"+String(i).repeat(64)});
            window.demoChat = {id:1,account_id:"a",messages:[
              {id:1,sender:"buyer",text:"Вопрос",occurred_at:"2026-12-17T20:59:59Z"},
              {id:2,sender:"seller",text:"Инструкция",occurred_at:"2026-12-17T21:00:00Z",
                 media_files:Array.from({length:9},(_,i)=>file(2,i))},
              {id:3,sender:"seller",text:"Готово",occurred_at:"2026-12-17T21:01:00Z"}]};
            state.activeChat=demoChat;
            window.file=file;
            renderMessageHistory(demoChat);
        }""")
        p.wait_for_function("document.querySelectorAll('.chat-photo.loaded').length===9", timeout=5500)
        assert len(requests)==9 and all(url.startswith("https://fixture.invalid/api/media/a/chat/2/") for url in requests)
        assert p.locator(".chat-day").all_text_contents() == ["17 декабря 2026 г.", "18 декабря 2026 г."]
        assert p.locator(".chat-day + .message-row").evaluate_all("els=>els.map(el=>el.dataset.messageId)") == ["1","2"]
        p.evaluate("""() => {
            demoChat.messages.unshift({id:4,sender:"buyer",text:"Ещё",occurred_at:"2026-12-17T20:00:00Z"});
            renderMessageHistory(demoChat);
        }""")
        assert p.locator(".chat-day").count()==2
        assert p.locator(".chat-photo.loaded").count()==9 and len(requests)==9
        assert p.locator(".chat-photo").evaluate_all("els=>new Set(els.map(e=>e.offsetTop)).size")==3
        p.locator(".chat-photo").nth(4).click(timeout=2500)
        assert p.locator("dialog .cpv-count").inner_text(timeout=2000)=="5 из 9"
        p.keyboard.press("ArrowRight")
        assert p.locator(".cpv-count").inner_text()=="6 из 9"
        p.keyboard.press("Escape")
        p.locator("dialog").wait_for(state="detached",timeout=2000)
        p.locator("main").evaluate("n=>n.className='chat-grid mobile-chat-open'")
        p.set_viewport_size({"width":320,"height":680})
        assert p.locator("#messages").evaluate("n=>n.scrollWidth<=n.clientWidth")
        assert p.locator(".chat-photo").first.evaluate("n=>n.offsetWidth>=40")
        p.evaluate("""() => {
            demoChat.messages=[{id:99, sender:"buyer",occurred_at:null,media_files:[file(99,1),
                {...file(99,3),kind:"file",name:"Инструкция.pdf"}, {...file(99,5),url:file(99,5).url.replace("/a/","/other/")}]}];
            renderMessageHistory(demoChat);
        }""")
        p.get_by_text("Открыть фото", exact=True).wait_for(timeout=2500)
        assert p.locator(".chat-day").count()==0
        assert p.locator(".attachment-pill a").inner_text()=="Инструкция.pdf"
        assert p.locator(".media-unavailable").count()==1
        assert not errors
        browser.close()
