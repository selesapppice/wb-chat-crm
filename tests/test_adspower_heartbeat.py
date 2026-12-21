"""Exercise native subscription and health transitions without a real profile or network."""
import asyncio
import os
from types import SimpleNamespace
from uuid import UUID

import pytest

import adspower_bridge as bridge
from app.adspower_capture import install_adspower_capture


class Surface:
    def __init__(self):
        self.listeners = {}

    def on(self, name, fn):
        self.listeners.setdefault(name, []).append(fn)

    def remove_listener(self, name, fn):
        self.listeners[name].remove(fn)

    def emit(self, name, *args):
        for fn in list(self.listeners.get(name, [])):
            fn(*args)


class Page(Surface):
    def __init__(self, context):
        super().__init__()
        self.context, self.url, self.closed = context, bridge.SELLER_HOME, False
        context.pages.append(self)

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True
        self.emit("close", self)

    def locator(self, name):
        assert name == "body"
        return self

    async def inner_text(self, **kwargs):
        return "Тестовый кабинет"


class Context(Surface):
    def __init__(self):
        super().__init__()
        self.pages, self.sid = [], "seller-a"

    async def cookies(self, url):
        assert url == bridge.SELLER_HOME
        return [{"name":"x-supplier-id", "value": self.sid}, {"name":"unrelated", "value":"never-send"}]


class Browser(Surface):
    def __init__(self, context):
        super().__init__()
        self.contexts, self.connected = [context], True

    def is_connected(self):
        return self.connected

    async def close(self):
        self.connected = False
        self.emit("disconnected", self)


class Ads:
    async def endpoint(self, profile):
        return "ws://localhost:9222/devtools/browser/" + profile


class CRM:
    def __init__(self):
        self.signals = []
        self.codes = []

    async def post(self, url, *, json, headers, timeout):
        assert url == "/api/internal-wb/heartbeat" and headers == {"x-wb-bridge-secret":"local-only"}
        assert set(json) <= {"account_id","supplier_id","session_id","sequence","state"}
        assert "never-send" not in repr(json)
        UUID(json["session_id"])
        self.signals.append(json.copy())
        code = self.codes.pop(0) if self.codes else 200
        return SimpleNamespace(status_code=code, json=lambda: {"ok":True,"accepted":True})


async def attachment(account, received, *, owns_page=True, diagnostic=None):
    context = Context()
    original = Page(context)
    browser = Browser(context)
    cabinet = bridge.Cabinet(account, "profile-" + account, "Тестовый кабинет")
    attached = bridge.Attachment(browser,context,original,cabinet,await Ads().endpoint(cabinet.profile_id),
                                 context.sid,owns_page=owns_page)
    attached.unsubscribe = await install_adspower_capture(context, account_id=account,
        supplier_id=context.sid, bridge_secret="", enabled=True, ingest_callback=received.append, request_guard=attached,
        order_diagnostic=diagnostic)
    return attached


async def wait_for(check):
    for _ in range(300):
        if check():
            return
        await asyncio.sleep(.002)
    raise AssertionError("Expected local signal was not received")


def test_two_live_profiles_partial_disconnect_and_shutdown_leave_staff_tabs_open():
    async def check():
        crm = CRM()
        active = [await attachment(account,[]) for account in ("first","second")]
        a,b = active
        staff = Page(a.context)
        employee_window = Page(b.context)
        tasks = [asyncio.create_task(bridge.monitor_attachment(item,Ads(),crm,"local-only",.02)) for item in active]
        def beats(account):
            return [x for x in crm.signals if x["account_id"] == account and "state" not in x]
        try:
            await wait_for(lambda: beats("first") and beats("second"))
            assert beats("first")[0]["sequence"] == beats("second")[0]["sequence"] == 0
            assert beats("first")[0]["session_id"] != beats("second")[0]["session_id"]
            await a.page.close()
            await wait_for(lambda: len(beats("first")) >= 2)
            assert not staff.closed  # Native observer still covers the other Seller tab.
            await staff.close()
            a.wake()
            await wait_for(lambda: not a.profile_verified)
            assert not any(x.get("state")=="detached" and x["account_id"]=="first" for x in crm.signals)
            previous = len(beats("first"))
            other_count = len(beats("second"))
            await wait_for(lambda: len(beats("second")) > other_count)
            assert len(beats("first")) == previous
            new_employee_window = Page(a.context)
            a.wake()
            await wait_for(lambda: len(beats("first")) > previous)
            assert beats("first")[-1]["sequence"] == 0 and beats("first")[-1]["session_id"] != beats("first")[0]["session_id"]
            await a.browser.close()
            await tasks[0]
            assert not tasks[1].done() and not new_employee_window.closed
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert not employee_window.closed and b.page.closed
        assert crm.signals[-1].get("state") == "detached"
        assert not b.context.listeners["response"] and not b.context.listeners["request"]
    asyncio.run(check())


def test_heartbeat_expired_session_rest_rechecks_exact_profile_and_pair():
    async def check():
        a = await attachment("first",[])
        crm = CRM()
        crm.codes = [200,409,200]
        task = asyncio.create_task(bridge.monitor_attachment(a,Ads(),crm,"local-only",.01))
        await wait_for(lambda: len(crm.signals) >= 3)
        assert [x["sequence"] for x in crm.signals[:3]] == [0,1,0]
        assert crm.signals[0]["session_id"] != crm.signals[2]["session_id"]
        a.context.sid = "different"
        a.wake()
        await task
        assert a.ended and "state" not in crm.signals[-1]  # The original session will expire with a warning.
        assert all(x["supplier_id"]=="seller-a" for x in crm.signals)
        b = await attachment("second",[])
        b.endpoint = "ws://localhost:9222/devtools/browser/previous"
        assert not await b.healthy(Ads()) and b.ended
        await b.close()
    asyncio.run(check())


def test_inflight_response_scoped_to_supplier_and_confirmed_origin():
    class Request:
        resource_type="fetch"
        method="GET"
        url="https://seller-reviews.wildberries.ru/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks"
        def __init__(self, page, supplied=None):
            self.frame=SimpleNamespace(page=page,url=page.url)
            self.supplied=supplied
        async def header_value(self,key):
            assert key=="x-supplier-id"
            return self.supplied

    class Response:
        async def header_value(self, key):
            assert key == "content-type"
            return "application/json"
        def __init__(self, request):
            self.request,self.url=request,request.url
            self.began,self.release=asyncio.Event(),asyncio.Event()
        async def body(self):
            self.began.set()
            await self.release.wait()
            return b'{"data":{"feedbacks":[]}}'

    async def check():
        received=[]
        a=await attachment("first",received)
        assert await a.healthy(Ads())
        good=Request(a.page)
        a.context.emit("request",good)
        await asyncio.sleep(.005)
        response=Response(good)
        response.release.set()
        a.context.emit("response",response)
        await wait_for(lambda: len(received)==1)
        # Request with no observed beginning, different request-specific SID, and foreign tab.
        for req, report_start in ((Request(a.page),False),(Request(a.page,"different"),True),
                                  (Request(Page(Context())),True)):
            if report_start:
                a.context.emit("request",req)
                await asyncio.sleep(.005)
            resp=Response(req)
            resp.release.set()
            a.context.emit("response",resp)
        # Supplier changes during an already confirmed request while body read is outstanding.
        outstanding=Request(a.page,"seller-a")
        a.context.emit("request",outstanding)
        await asyncio.sleep(.005)
        late=Response(outstanding)
        a.context.emit("response",late)
        await late.began.wait()
        a.context.sid="seller-b"
        late.release.set()
        await wait_for(lambda: a.ended)
        assert len(received)==1 and received[0]["account_id"]=="first"
        a.context.sid="seller-a"
        assert not await a.healthy(Ads())  # A confirmed switch needs a new, explicit attachment.
        await a.close()
    asyncio.run(check())


def test_active_only_uses_existing_tab_and_detaches_without_navigating_or_closing_it(monkeypatch):
    async def check():
        context=Context()
        page=Page(context)
        browser=Browser(context)
        async def connect(*_):
            return browser
        monkeypatch.setattr(bridge,"_connect",connect)
        class Bound:
            async def get(self,*args,**kwargs):
                return SimpleNamespace(status_code=200,json=lambda:{"accounts":[{"account_id":"a","supplier_id":"seller-a"}]})
        attached=await bridge.attach_one(None, Ads(), bridge.Cabinet("a","profile","Тестовый кабинет"),
                                         Bound(),"local-only",False,active_only=True)
        assert await attached.healthy(Ads()) and attached.page is page
        await attached.close()
        assert not page.closed and len(context.pages)==1 and not browser.connected
    asyncio.run(check())


def test_heartbeat_only_targets_local_crm():
    assert bridge._crm_origin(SimpleNamespace(host="0.0.0.0",port=8810))=="http://127.0.0.1:8810"
    with pytest.raises(bridge.BridgeError):
        bridge._crm_origin(SimpleNamespace(host="external.test",port=8810))


def test_native_fetch_and_xhr_on_existing_and_new_page_in_an_offline_browser(monkeypatch):
    from app import adspower_capture
    playwright = pytest.importorskip("playwright.async_api")
    origin = "https://seller.synthetic.test"
    monkeypatch.setattr(bridge, "_seller_page", lambda url: url.startswith(origin + "/"))
    monkeypatch.setattr(adspower_capture, "ALLOWED_HOSTS", {"seller.synthetic.test"})

    async def check():
        received = []
        async with playwright.async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
            context = await browser.new_context(offline=True, service_workers="block")
            try:
                # All document and data requests resolve in memory inside the isolated browser.
                async def respond(route):
                    if not route.request.url.startswith(origin + "/"):
                        return await route.abort()
                    if route.request.resource_type == "document":
                        return await route.fulfill(content_type="text/html", body="<title>Fixture</title>")
                    await asyncio.sleep(.08)
                    await route.fulfill(content_type="application/json", body='{"fixture":true}')
                await context.route("**/*", respond)
                await context.add_cookies([{"name":"x-supplier-id", "value":"seller-a", "url":origin}])
                page = await context.new_page()
                await page.goto(origin)
                account = bridge.Cabinet("a","profile","test")
                a = bridge.Attachment(browser,context,page,account,await Ads().endpoint("profile"),"seller-a",owns_page=False)
                a.unsubscribe = await install_adspower_capture(context, account_id="a",supplier_id="seller-a",
                    bridge_secret="",enabled=True,discovery=True,ingest_callback=received.append,request_guard=a)
                assert await a.healthy(Ads())
                await page.evaluate("fetch('/observed').then(r=>r.json())")
                other = await context.new_page()
                await other.goto(origin)
                await other.evaluate("""new Promise((resolve,reject) => {
                    const xhr=new XMLHttpRequest(); xhr.open('GET','/observed-xhr');
                    xhr.setRequestHeader('x-supplier-id','seller-a'); xhr.onload=resolve; xhr.onerror=reject; xhr.send();
                })""")
                await wait_for(lambda: len(received) == 2)
                await other.evaluate("fetch('/wrong',{headers:{'X-Supplier-ID':'different'}}).then(r=>r.json())")
                await asyncio.sleep(.05)
                assert [item["request"]["path"] for item in received] == ["/observed","/observed-xhr"]
                await a.unsubscribe()
            finally:
                await browser.close()
    asyncio.run(check())


def test_order_feed_start_sid_is_independent_of_late_request_header():
    class Request:
        resource_type = "fetch"
        method = "POST"
        url = "https://seller-content.wildberries.ru/ns/orders-api/content-analytics/api/v1/order-feed/orders"
        post_data_json = {"limit": 10}

        def __init__(self, page, header=None):
            self.frame = SimpleNamespace(page=page, url=page.url)
            self.header = header
            self.header_called, self.extra_info = asyncio.Event(), asyncio.Event()

        async def header_value(self, key):
            assert key == "x-supplier-id"
            self.header_called.set()
            await self.extra_info.wait()
            return self.header

    class Response:
        def __init__(self, request):
            self.request, self.url = request, request.url
        async def header_value(self, key):
            assert key == "content-type"
            return "application/json"
        async def body(self):
            return b'{"data":{"orders":[]}}'

    async def check():
        received, metrics = [], []
        a = await attachment("first", received, diagnostic=metrics.append)
        assert await a.healthy(Ads())
        try:
            request = Request(a.page)
            a.context.emit("request", request)
            await wait_for(lambda: "start_sid_verified" in metrics)
            assert not request.header_called.is_set()
            a.context.emit("response", Response(request))
            await request.header_called.wait()
            assert not received
            request.extra_info.set()
            await wait_for(lambda: len(received) == 1)
            assert metrics == ["start_seen", "start_sid_verified", "response_seen", "request_sid_absent",
                               "body_wait", "crm_ingest_started", "crm_accepted"]

            # Genuine start-SID latency cannot be replaced by a post-response cookie read.
            gate = asyncio.Event()
            normal = a.confirm_supplier
            async def delay_sid(frame=None):
                await gate.wait()
                return await normal(frame)
            a.confirm_supplier = delay_sid
            late = Request(a.page)
            a.context.emit("request", late)
            a.context.emit("response", Response(late))
            gate.set()
            late.extra_info.set()
            await wait_for(lambda: "late_start_without_request_sid" in metrics)
            assert len(received) == 1
        finally:
            await a.close()
    asyncio.run(check())
