"""Chat list dates and reconciliation of sent messages with WB history."""

import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def test_chat_dates_and_single_rendering_of_wb_echo():
    static = Path(__file__).resolve().parents[1] / "app" / "static"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        page = browser.new_page(viewport={"width":355,"height":600}, timezone_id="America/New_York")
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="""
          <html lang="ru" data-crm-user-scope="user-1">
          <span id="chatCount"></span><span id="filterCountAll"></span><span id="filterCountUnread"></span>
          <div class="chat-list" id="chatList"></div><div id="messages"></div></html>"""))
        page.goto("http://fixture.invalid/")
        for name in ("app.css","chat-workspace-layout.css","support-themes.css"):
            page.add_style_tag(path=str(static/name))
        page.add_script_tag(path=str(static/"cabinet-picker.js"))
        source = (static/"app.js").read_text(encoding="utf-8").rstrip()
        assert source.endswith("start();")
        page.add_script_tag(content=source.removesuffix("start();"))
        page.evaluate("""() => {
            const chat = {id:1, account_id:"a", account_name:"Кабинет", buyer_name:"Николай",
                updated_at:"2026-12-17T22:04:00Z", unread:3, preview:"Текст", article:"123"};
            Object.assign(state, {chats:[chat], filter:"unread", chatCounts:{all:2, unread:1}, shownTotal:1});
            renderChats();
            window.WbCustomerMedia = {entries:()=>[], chatLinks:()=>""};
            const local = {id:1, delivery_status:"sent", sender:"seller", text:"Проверим",
                           occurred_at:"2026-12-17T22:04:01.100Z"};
            const wb = {...local, id:2, delivery_status:"received", occurred_at:"2026-12-17T22:04:01Z"};
            chat.messages = [wb,local,{...local,id:3,text:"Спасибо"}];
            renderMessageHistory(chat);
            window.pair=[local, wb];
        }""")
        expect(page.locator(".chat-top time")).to_have_text("18.12.26 01:04", use_inner_text=True)
        assert page.locator(".chat-side .unread").inner_text() == "3"
        assert page.locator("#filterCountUnread").inner_text() == "1"
        assert page.locator("#messages .bubble p").all_text_contents() == ["Проверим","Спасибо"]
        assert page.evaluate("""() => {
            const [sent, received] = window.pair;
            const count = (...rows) => visibleChatMessages(rows).length;
            return [count(received, {...received,id:3}), count(sent,{...sent,id:3},received),
                count(sent,received,{...received,id:4},{...sent,id:5}),
                count(sent,{...received,sender:"buyer"}), count(sent,{...received,attachment_url:"file"}),
                count(sent,{...received,seller_portal:true}),
                count(sent,{...received,occurred_at:"2026-12-17T22:06:00Z"})];
        }""") == [2,2,2,2,2,2,2]
        for width in [355, 280]:
            page.set_viewport_size({"width":width,"height":600})
            assert page.locator(".chat-top").evaluate("""row => {
                const name = row.querySelector("strong").getBoundingClientRect();
                const time = row.querySelector("time").getBoundingClientRect();
                return name.right <= time.left && name.width > 20 &&
                    row.querySelector("em").getBoundingClientRect().right <= innerWidth;
            }""")
        browser.close()
