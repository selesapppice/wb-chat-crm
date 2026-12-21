from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import json
import re
import signal
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page

from app.adspower_capture import install_adspower_capture
from app.config import get_settings


SELLER_HOME = "https://seller.wildberries.ru/"
HEARTBEAT_SECONDS = 30


class BridgeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Cabinet:
    account_id: str
    profile_id: str
    expected_entity: str
    registered_sid: str | None = None
    profile_version: int | None = None


def _normal(value: str) -> str:
    return re.sub(r"[^а-яa-z0-9]", "", value.casefold().replace("ё", "е"))


class AdsPowerLocal:
    def __init__(self, base_url: str, api_key: str, *, headless: bool) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "local.adspower.net"} or parsed.port != 50325 or parsed.username or parsed.password:
            raise BridgeError("adspower_local_url_required")
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.headless = headless

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            response = await client.request(method, self.base_url + path, headers=self.headers, **kwargs)
        try:
            data = response.json()
        except ValueError as exc:
            raise BridgeError("adspower_invalid_response") from exc
        if response.status_code != 200 or int(data.get("code", -1)) != 0:
            raise BridgeError("adspower_request_failed")
        return data

    async def endpoint(self, profile_id: str) -> str | None:
        data = await self._request("GET", "/api/v1/browser/active", params={"user_id": profile_id})
        payload = data.get("data") or {}
        if str(payload.get("status") or "").casefold() != "active":
            return None
        return str(((payload.get("ws") or {}).get("puppeteer")) or "") or None

    async def start(self, profile_id: str) -> str:
        endpoint = await self.endpoint(profile_id)
        if endpoint:
            return endpoint
        data = await self._request(
            "POST",
            "/api/v2/browser-profile/start",
            json={
                "profile_id": profile_id,
                "last_opened_tabs": "0",
                "proxy_detection": "0",
                "headless": "1" if self.headless else "0",
            },
        )
        endpoint = str(((data.get("data") or {}).get("ws") or {}).get("puppeteer") or "")
        if not endpoint:
            raise BridgeError("adspower_endpoint_missing")
        return endpoint


async def _connect(playwright: Any, endpoint: str) -> Any:
    parsed = urlsplit(endpoint)
    if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"} or not parsed.port or parsed.username or parsed.password:
        raise BridgeError("adspower_local_cdp_required")
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            return await playwright.chromium.connect_over_cdp(endpoint, timeout=45_000)
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                await asyncio.sleep(attempt + 1)
    raise BridgeError("adspower_cdp_unavailable") from last_error


def _context(browser: Any) -> Any:
    if len(browser.contexts) != 1:
        raise BridgeError("adspower_context_ambiguous")
    return browser.contexts[0]


def _page(context: Any) -> Any:
    return next((page for page in context.pages if not page.is_closed() and _seller_page(page.url)), None)


def _seller_page(url):
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.hostname == "seller.wildberries.ru"


async def _supplier_id(context: Any, page: Any) -> str:
    values = {
        str(item.get("value") or "")
        for item in await context.cookies(page.url)
        if item.get("name") == "x-supplier-id"
    }
    values.discard("")
    if len(values) != 1:
        raise BridgeError("wb_supplier_id_missing")
    return next(iter(values))


async def _pair(client: httpx.AsyncClient, secret: str, account_id: str, supplier_id: str,
                confirmation_lock=None, *, allow_new=True, profile_version=None) -> None:
    status = await client.get("/api/internal-wb/status", headers={"x-wb-bridge-secret": secret})
    if status.status_code != 200:
        raise BridgeError("crm_bridge_unavailable")
    bindings = status.json().get("accounts", [])
    existing = next((row for row in bindings if row.get("account_id") == account_id), None)
    if existing:
        if existing.get("supplier_id") != supplier_id:
            raise BridgeError("wb_supplier_pair_mismatch")
        if not existing.get("needs_profile_confirmation"):
            return
    if any(row.get("supplier_id") == supplier_id and row.get("account_id") != account_id for row in bindings):
        raise BridgeError("wb_supplier_paired_to_other_account")
    if not allow_new:
        raise BridgeError("crm_existing_binding_required")
    sid_fingerprint = hashlib.sha256(supplier_id.encode("utf-8")).hexdigest()[:12]
    async with confirmation_lock or asyncio.Lock():
        print(f"Кабинет CRM: {account_id}; отпечаток SID WB: {sid_fingerprint}")
        answer = await asyncio.to_thread(input, "После сверки имени кабинета в AdsPower введите ПРИВЯЗАТЬ: ")
    if answer.strip() != "ПРИВЯЗАТЬ":
        raise BridgeError("wb_supplier_pair_not_confirmed")
    payload = {"account_id": account_id, "supplier_id": supplier_id, "confirm": True}
    if profile_version is not None:
        payload["profile_version"] = profile_version
    response = await client.post(
        "/api/internal-wb/pair",
        headers={"x-wb-bridge-secret": secret},
        json=payload,
    )
    if response.status_code != 200:
        raise BridgeError("crm_pair_failed")


class Attachment:
    """Health and request provenance of one native subscription in one AdsPower connection."""

    def __init__(self, browser, context, page, cabinet, endpoint, supplier_id, *, owns_page=True):
        self.browser, self.context, self.page = browser, context, page
        self.cabinet, self.endpoint, self.supplier_id = cabinet, endpoint, supplier_id
        self.ended = False
        self.changed = asyncio.Event()
        self.generation = 0
        self.unsubscribe = None
        self.profile_verified = False
        self.owns_page = owns_page
        self.bindings = [(browser, "disconnected", self.disconnect), (context, "close", self.disconnect),
                         (page, "close", self.wake)]
        for owner, event, callback in self.bindings:
            owner.on(event, callback)

    def wake(self, *_):
        self.changed.set()

    def disconnect(self, *_):
        self.ended = True
        self.profile_verified = False
        self.generation += 1
        self.wake()

    def connected(self):
        return (not self.ended and self.browser.is_connected()
                and len(self.browser.contexts) == 1 and self.browser.contexts[0] is self.context)

    async def confirm_supplier(self, frame=None):
        if not self.connected():
            self.disconnect()
            return False
        page = frame.page if frame is not None else _page(self.context)
        if page is None:
            self.generation += 1
            return False
        try:
            # A request is checked using the actual initiating document's cookie scope.
            value = await _supplier_id(self.context, frame if frame is not None else page)
        except Exception:
            self.generation += 1
            return False
        if value != self.supplier_id:
            self.disconnect()
            return False
        return self.connected() and not page.is_closed() and _seller_page(page.url)

    def request_scope_problem(self, request):
        if not self.profile_verified or not self.connected():
            return "start_profile_unavailable"
        try:
            frame = request.frame
            page = frame.page
        except Exception:
            return "start_frame_unavailable"
        if page.context is not self.context or page.is_closed():
            return "start_foreign_context"
        if not _seller_page(page.url):
            return "start_other_page"
        if not _seller_page(frame.url):
            return "start_other_frame"
        return None

    async def at_start(self, request, generation, note):
        try:
            problem = self.request_scope_problem(request)
            if generation != self.generation or problem:
                note(problem or "start_generation_changed")
                return None
            # An individual request header can wait for CDP ExtraInfo until the response.
            # Establish the contemporaneous Seller identity independently of that immutable header.
            if await self.confirm_supplier(request.frame) and generation == self.generation and not self.request_scope_problem(request):
                note("start_sid_verified")
                return generation
            note("start_sid_unconfirmed")
        except Exception:
            note("start_check_failed")
        return None

    async def at_end(self, request, stamp):
        return (stamp is not None and not self.request_scope_problem(request) and stamp == self.generation
                and await self.confirm_supplier(request.frame) and stamp == self.generation and not self.request_scope_problem(request))

    async def healthy(self, ads):
        if not self.unsubscribe or not self.connected():
            return False
        try:
            endpoint = await ads.endpoint(self.cabinet.profile_id)
        except Exception:
            self.profile_verified = False
            self.generation += 1
            return False
        if endpoint != self.endpoint:
            self.disconnect()
            return False
        self.profile_verified = await self.confirm_supplier()
        return self.profile_verified

    async def close(self):
        self.disconnect()
        for owner, event, callback in self.bindings:
            with suppress(Exception):
                owner.remove_listener(event, callback)
        if self.unsubscribe:
            await self.unsubscribe()
        # Only the tab created by this invocation belongs to the bridge.
        if self.owns_page and self.browser.is_connected() and not self.page.is_closed():
            with suppress(Exception):
                await self.page.close()
        with suppress(Exception):
            await self.browser.close()  # connect_over_cdp disconnects its own transport.


async def attach_one(
    playwright: Any,
    ads: AdsPowerLocal,
    cabinet: Cabinet,
    crm: httpx.AsyncClient,
    secret: str,
    discovery: bool,
    confirmation_lock=None,
    active_only=False,
    order_diagnostic=None,
) -> Attachment:
    if not _normal(cabinet.expected_entity):
        raise BridgeError("wb_entity_not_configured")
    existing_page_only = active_only or cabinet.registered_sid is not None
    endpoint = await ads.endpoint(cabinet.profile_id) if existing_page_only else await ads.start(cabinet.profile_id)
    if not endpoint:
        raise BridgeError("adspower_profile_not_open")
    browser = await _connect(playwright, endpoint)
    page = None
    attached = None
    try:
        context = _context(browser)
        # Отдельная вкладка моста сохраняет текущую страницу сотрудника.
        if existing_page_only:
            page = _page(context)
            if page is None:
                raise BridgeError("wb_seller_page_not_open")
        else:
            page = await context.new_page()
            page.set_default_timeout(15_000)
            await page.goto(SELLER_HOME, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(8_000)
        body = _normal(await page.locator("body").inner_text(timeout=15_000))
        if _normal(cabinet.expected_entity) not in body:
            raise BridgeError("wb_entity_mismatch")
        supplier_id = await _supplier_id(context, page)
        if cabinet.registered_sid and cabinet.registered_sid != supplier_id.strip().lower():
            raise BridgeError("wb_supplier_pair_mismatch")
        await _pair(crm, secret, cabinet.account_id, supplier_id, confirmation_lock,
                    allow_new=not active_only, profile_version=cabinet.profile_version)
        attached = Attachment(browser, context, page, cabinet, endpoint, supplier_id, owns_page=not existing_page_only)
        if not await attached.confirm_supplier():
            raise BridgeError("wb_supplier_pair_mismatch")
        async def ingest(payload):
            if cabinet.profile_version is not None:
                payload = {**payload, "profile_version": cabinet.profile_version}
            response = await crm.post("/api/internal-wb/ingest", headers={"x-wb-bridge-secret": secret}, json=payload)
            if response.status_code != 200:
                if payload["source_key"] == "order_feed_internal" and order_diagnostic:
                    codes = {403:"crm_forbidden", 413:"crm_size_rejected", 422:"crm_validation_rejected"}
                    order_diagnostic(codes.get(response.status_code, "crm_other_status"))
                raise BridgeError("crm_ingest_failed")
            receipt = response.json()
            if not isinstance(receipt, dict) or receipt.get("ok") is not True or type(receipt.get("created")) is not bool:
                if payload["source_key"] == "order_feed_internal" and order_diagnostic:
                    order_diagnostic("crm_invalid_receipt")
                raise BridgeError("crm_ingest_failed")
            return "accepted" if receipt["created"] else "duplicate"
        attached.unsubscribe = await install_adspower_capture(
            context, account_id=cabinet.account_id, supplier_id=supplier_id, bridge_secret="", enabled=True,
            discovery=discovery, ingest_callback=ingest, request_guard=attached, order_diagnostic=order_diagnostic)
        if order_diagnostic:
            order_diagnostic("monitor_ready")
        return attached
    except BaseException:
        if attached:
            await attached.close()
        else:
            if not existing_page_only and page is not None and not page.is_closed():
                with suppress(Exception):
                    await page.close()
            with suppress(Exception):
                await browser.close()
        raise


def cabinets(selected: str) -> list[Cabinet]:
    settings = get_settings()
    candidates = [
        Cabinet("zhelezoglo", settings.adspower_profile_zhelezoglo.strip(), settings.adspower_entity_zhelezoglo.strip()),
        Cabinet("darashina", settings.adspower_profile_darashina.strip(), settings.adspower_entity_darashina.strip()),
        Cabinet("pobeda", settings.adspower_profile_pobeda.strip(), settings.adspower_entity_pobeda.strip()),
    ]
    return [item for item in candidates if item.profile_id and (item.account_id in settings.active_account_ids if selected == "all" else selected == item.account_id)]


async def registered_cabinets(crm, secret: str, selected: str) -> list[Cabinet]:
    if selected != "all" and not re.fullmatch(r"wb_[0-9a-f]{32}", selected):
        return []
    response = await crm.get("/api/internal-wb/registered-profiles", headers={"x-wb-bridge-secret": secret})
    if response.status_code == 404 and selected == "all":
        return []  # Older local CRM versions provide only the original profiles.
    if response.status_code != 200:
        raise BridgeError("crm_bridge_unavailable")
    result = []
    try:
        for row in response.json()["profiles"]:
            account_id = row["account_id"]
            if selected == "all":
                if row["paired"] is not True:
                    continue
            elif selected != account_id:
                continue
            sid = UUID(row["supplier_id"])
            version = row["profile_version"]
            if (account_id != "wb_" + sid.hex or type(version) is not int or version < 1
                    or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", row["profile_id"])
                    or not isinstance(row["entity_name"], str) or not _normal(row["entity_name"])):
                raise BridgeError("crm_profile_invalid")
            result.append(Cabinet(account_id, row["profile_id"], row["entity_name"], str(sid), version))
    except (KeyError, ValueError, AttributeError, TypeError) as exc:
        raise BridgeError("crm_profile_invalid") from exc
    return result


class Heartbeat:
    def __init__(self, crm, secret, attachment):
        self.crm, self.secret, self.attachment = crm, secret, attachment
        self.session = None
        self.sequence = 0

    async def send(self, *, detached=False):
        if self.session is None:
            if detached:
                return
            self.session = str(uuid4())
            self.sequence = 0
        payload = {"account_id": self.attachment.cabinet.account_id, "supplier_id": self.attachment.supplier_id,
                   "session_id": self.session, "sequence": self.sequence}
        version = getattr(self.attachment.cabinet, "profile_version", None)
        if version is not None:
            payload["profile_version"] = version
        if detached:
            payload.update(sequence=self.sequence + 1, state="detached")
        try:
            response = await self.crm.post("/api/internal-wb/heartbeat", headers={"x-wb-bridge-secret": self.secret},
                                           json=payload, timeout=5)
            if response.status_code == 409:
                self.session = None  # The next heartbeat begins with a fresh profile and SID check.
            elif response.status_code == 403:
                self.attachment.disconnect()
            elif response.status_code == 200 and response.json().get("ok") is True:
                self.sequence += 1
        except (httpx.HTTPError, ValueError):
            pass  # Lost responses retry the same sequence, without manufacturing a fresh observation.
        finally:
            if detached:
                self.session = None


async def monitor_attachment(attached, ads, crm, secret, interval=HEARTBEAT_SECONDS):
    heartbeat = Heartbeat(crm, secret, attached)
    try:
        while not attached.ended:
            attached.changed.clear()
            if await attached.healthy(ads):
                await heartbeat.send()
            else:
                # The last verified beat must expire as an interruption, not as a voluntary shutdown.
                heartbeat.session = None
            if not attached.ended:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(attached.changed.wait(), interval)
    except asyncio.CancelledError:
        if heartbeat.session and not attached.ended:
            with suppress(asyncio.TimeoutError):
                if await asyncio.wait_for(attached.healthy(ads), 3):
                    await heartbeat.send(detached=True)
        raise
    finally:
        await attached.close()


def _crm_origin(settings):
    host = settings.host.strip().lower()
    if host in {"0.0.0.0", "127.0.0.1", "localhost"}:
        host = "127.0.0.1"
    elif host in {"::", "::1", "[::1]"}:
        host = "[::1]"
    else:
        raise BridgeError("crm_loopback_url_required")
    return f"http://{host}:{settings.port}"


async def run(selected: str, *, active_only=False, diagnose_order_feed=False) -> None:
    from playwright.async_api import async_playwright
    settings = get_settings()
    if not settings.enable_internal_wb_capture or not settings.wb_internal_bridge_secret:
        raise BridgeError("crm_bridge_not_configured")
    selected_cabinets = cabinets(selected)
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key, headless=settings.adspower_start_headless)
    stop = asyncio.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        try:
            asyncio.get_running_loop().add_signal_handler(name, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    async with async_playwright() as playwright, httpx.AsyncClient(base_url=_crm_origin(settings), timeout=15, trust_env=False) as crm:
        selected_cabinets.extend(await registered_cabinets(crm, settings.wb_internal_bridge_secret, selected))
        if not selected_cabinets:
            raise BridgeError("adspower_profiles_not_configured")
        confirmation_lock = asyncio.Lock()
        async def watch(cabinet):
            attached = None
            try:
                counts = Counter()
                def order_diagnostic(code):
                    counts[code] += 1
                    print(json.dumps({"order_feed_event":code,"count":counts[code]}), flush=True)
                require_bound = active_only or (selected == "all" and cabinet.registered_sid is not None)
                attached = await attach_one(playwright, ads, cabinet, crm, settings.wb_internal_bridge_secret,
                                            settings.internal_wb_discovery, confirmation_lock, require_bound,
                                            order_diagnostic if diagnose_order_feed else None)
                print(json.dumps({"account": cabinet.account_id, "state": "attached", "entity_confirmed": True}))
                await monitor_attachment(attached, ads, crm, settings.wb_internal_bridge_secret)
                print(json.dumps({"account": cabinet.account_id, "state": "connection_lost"}))
            except Exception as exc:
                reason = str(exc) if isinstance(exc, BridgeError) and re.fullmatch(r"[a-z0-9_]{1,60}", str(exc)) else "bridge_unavailable"
                print(json.dumps({"account": cabinet.account_id, "state": "unavailable", "reason": reason}))
            return attached is not None
        tasks = [asyncio.create_task(watch(cabinet)) for cabinet in selected_cabinets]
        stopped = asyncio.create_task(stop.wait())
        group = asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.wait([group, stopped], return_when=asyncio.FIRST_COMPLETED)
            if group.done() and not stop.is_set() and not any(value is True for value in group.result()):
                raise BridgeError("no_selected_profile_attached")
        finally:
            stopped.cancel()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(group, stopped, return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальный read-only мост AdsPower → WB CRM")
    parser.add_argument("--account", default="all", help="Все подтверждённые профили (all), имя пилота или ID кабинета wb_…")
    parser.add_argument("--active-only", action="store_true",
                        help="Только подключиться к уже открытому Seller в работающем профиле, не открывая вкладок")
    parser.add_argument("--diagnose-order-feed", action="store_true", help="Счётчики этапов одного маршрута заказов без данных запроса")
    args = parser.parse_args()
    if args.account not in ("all", "zhelezoglo", "darashina", "pobeda") and not re.fullmatch(r"wb_[0-9a-f]{32}", args.account):
        parser.error("Проверьте ID кабинета в настройках CRM")
    if args.diagnose_order_feed and args.account == "all":
        parser.error("Для диагностики выберите один кабинет через --account")
    asyncio.run(run(args.account, active_only=args.active_only, diagnose_order_feed=args.diagnose_order_feed))


if __name__ == "__main__":
    main()
