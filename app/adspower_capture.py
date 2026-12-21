from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from .question_indicators import read_indicators


SCRIPT = Path(__file__).resolve().parent.parent / "wb_crm_internal_capture.user.js"
ALLOWED_HOSTS = {"seller.wildberries.ru", "seller-reviews.wildberries.ru", "marketplace.wildberries.ru", "seller-content.wildberries.ru"}
CLAIM_INDEX_PATH = "/ns/api/suppliers-product-checking/api/v3/claims/getClaimIDs"
CLAIM_OBJECTS_PATH = "/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects"
REVIEWS_PATH = "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks"
REVIEWS_COMPLAINTS_PATH = REVIEWS_PATH + "/complaints"
QUESTIONS_PATH = "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/questions"
ORDER_FEED_PATH = "/ns/orders-api/content-analytics/api/v1/order-feed/orders"
ORDER_FEED_HOST = "seller-content.wildberries.ru"


def _order_feed(url, method):
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.hostname == ORDER_FEED_HOST and parsed.path == ORDER_FEED_PATH and method == "POST"


def _ignore_event(code):
    pass
SECRET_KEYS = re.compile(r"token|cookie|authoriz|wb-seller-lk|root-version|password|secret", re.I)
PERSONAL_KEYS = re.compile(r"phone|email|address|fio|full.?name|user.?name|buyer.?name|buyer.?id|user.?id|client.?id", re.I)


def _clean(value: Any, depth: int = 0) -> Any:
    if depth > 12:
        return "[max-depth]"
    if isinstance(value, dict):
        return {
            str(key)[:200]: (
                "[redacted]" if SECRET_KEYS.search(str(key)) else
                "[personal-data-redacted]" if PERSONAL_KEYS.search(str(key)) else
                _clean(item, depth + 1)
            )
            for key, item in list(value.items())[:1000]
        }
    if isinstance(value, list):
        return [_clean(item, depth + 1) for item in value[:1000]]
    if isinstance(value, str):
        if re.match(r"^Bearer\s+", value, re.I) or value.count(".") == 2 and len(value) > 80:
            return "[redacted]"
        return value[:20_000] + ("[truncated]" if len(value) > 20_000 else "")
    return value if value is None or isinstance(value, (bool, int, float)) else str(value)


def _post_body(request: Any) -> Any:
    try:
        value = request.post_data_json
        if callable(value):
            value = value()
        return value if isinstance(value, (dict, list)) else None
    except Exception:
        try:
            raw = request.post_data
            return json.loads(raw) if raw else None
        except Exception:
            return None


def _source_key(host: str, path: str, method: str, response: Any, body: Any, archive_ids: set[str]) -> str:
    if method == "POST" and host == "seller-content.wildberries.ru" and path == ORDER_FEED_PATH:
        return "order_feed_internal"
    from .review_capability import PATH as capability_path, HOST as capability_host, SOURCE as capability_source
    if method == "GET" and host == capability_host and path.startswith(capability_path) and path[len(capability_path):]:
        return capability_source
    if method == "GET" and host == "seller-reviews.wildberries.ru" and path in {REVIEWS_PATH, REVIEWS_COMPLAINTS_PATH}:
        return "feedback_internal"
    if method == "GET" and host == "seller-reviews.wildberries.ru" and path == QUESTIONS_PATH:
        return "questions_internal"
    if method == "GET" and host == "marketplace.wildberries.ru" and (
        path.endswith("/portal/orders/new") or path.endswith("/portal/dbs/orders/new")
    ):
        return "order_internal"
    if method == "POST" and host == "seller.wildberries.ru" and path == CLAIM_INDEX_PATH:
        archived = isinstance(body, dict) and isinstance(body.get("params"), dict) and body["params"].get("isArchive") is True
        ids = response.get("result", {}).get("claimIDs", []) if isinstance(response, dict) else []
        if archived and isinstance(ids, list):
            archive_ids.update(str(item) for item in ids)
        return "return_archive_index" if archived else "return_index"
    if method == "POST" and host == "seller.wildberries.ru" and path == CLAIM_OBJECTS_PATH:
        ids = body.get("params", {}).get("claimIDs", []) if isinstance(body, dict) else []
        archived = isinstance(ids, list) and any(str(item) in archive_ids for item in ids)
        return "return_archive_internal" if archived else "return_internal"
    return "discovery"


async def install_adspower_capture(
    page: Any,
    *,
    account_id: str,
    supplier_id: str,
    bridge_secret: str,
    enabled: bool,
    discovery: bool = False,
    queue_limit: int = 50,
    ingest_callback: Any | None = None,
    request_guard: Any | None = None,
    order_diagnostic=None,
):
    """Install passive capture on a page attached to local AdsPower CDP.

    The configuration lives only in the browser process. No WB cookie, seller
    token or API token is passed to the CRM bridge. Disconnecting the bridge
    never stops the AdsPower profile owned by the user.
    """
    if not enabled:
        return
    if not account_id or not supplier_id or (not bridge_secret and ingest_callback is None):
        raise ValueError("capture_config_incomplete")
    if ingest_callback is not None:
        archive_ids: set[str] = set()
        pending: set[asyncio.Task[Any]] = set()
        order_tasks: set[asyncio.Task[Any]] = set()
        starts = weakref.WeakKeyDictionary()
        limit = max(1, min(int(queue_limit), 500))
        semaphore = asyncio.Semaphore(4)
        order_semaphore = asyncio.Semaphore(2)
        diagnostic = order_diagnostic or _ignore_event

        def watch(task, pool):
            pool.add(task)
            task.add_done_callback(pool.discard)
            return task

        def start(request):
            order = _order_feed(request.url, request.method)
            note = diagnostic if order else _ignore_event
            note("start_seen")
            pool = order_tasks if order else pending
            if not request_guard.profile_verified or not request_guard.connected():
                note("start_profile_unavailable")
            elif request.resource_type not in {"fetch", "xhr"}:
                note("start_other_transport")
            elif len(pool) >= (8 if order else limit):
                note("start_queue_full")
            elif urlsplit(request.url).hostname in ALLOWED_HOSTS:
                proof = request_guard.at_start(request, request_guard.generation, note)
                starts[request] = watch(asyncio.create_task(proof), pool)

        async def capture_response(response: Any, proof, checked_before_response: bool, order: bool) -> None:
            note = diagnostic if order else _ignore_event
            async with order_semaphore if order else semaphore:
                stage = "start_check_failed"
                try:
                    request = response.request
                    stamp = await proof if proof is not None else None
                    if request_guard is not None:
                        if stamp is None:
                            return
                        stage = "request_sid_unavailable"
                        supplied = await request.header_value("x-supplier-id")
                        if supplied is not None and supplied != supplier_id:
                            note("request_sid_conflict")
                            return
                        note("request_sid_absent" if supplied is None else "request_sid_matches")
                        if supplied is None and not checked_before_response:
                            note("late_start_without_request_sid")
                            return
                    method = str(request.method or "GET").upper()
                    parsed = urlsplit(response.url)
                    if parsed.hostname not in ALLOWED_HOSTS:
                        return
                    passive_post = method == "POST" and (
                        (parsed.hostname == "seller.wildberries.ru" and parsed.path in {CLAIM_INDEX_PATH, CLAIM_OBJECTS_PATH})
                        or (parsed.hostname == "seller-content.wildberries.ru" and parsed.path == ORDER_FEED_PATH)
                    )
                    if method != "GET" and not passive_post:
                        return
                    stage = "response_headers_unavailable"
                    content_type = str(await response.header_value("content-type") or "").lower()
                    if "json" not in content_type:
                        note("response_not_json")
                        return
                    stage = "body_unavailable"
                    note("body_wait")
                    raw = await response.body()
                    if len(raw) > 2_097_152:
                        note("body_over_limit")
                        return
                    stage = "body_invalid_json"
                    decoded = json.loads(raw)
                    stage = "end_check_failed"
                    if request_guard is not None and not await request_guard.at_end(request, stamp):
                        note("end_identity_changed")
                        return
                    stage = "projection_failed"
                    body = _post_body(request) if method == "POST" else None
                    source_key = _source_key(parsed.hostname or "", parsed.path, method, decoded, body, archive_ids)
                    if source_key == "discovery" and not discovery:
                        return
                    observed_at = datetime.now(timezone.utc).isoformat()
                    indicators = {}
                    if source_key == "questions_internal" and request_guard is not None:
                        # No raw HTML is forwarded. Re-check the same tab/SID after rendering.
                        indicators = await read_indicators(request.frame, decoded)
                        if not await request_guard.at_end(request, stamp):
                            return
                    payload = {
                        "event_id": str(uuid.uuid4()),
                        "account_id": account_id,
                        "supplier_id": supplier_id,
                        "source_key": source_key,
                        "passive_observation": method != "GET",
                        "observed_at": observed_at,
                        "question_indicators": indicators,
                        "request": {
                            "host": parsed.hostname,
                            "path": parsed.path,
                            "method": method,
                            "safe_query": {},
                            "safe_body": _clean(body),
                        },
                        "response": _clean(decoded),
                        "schema_version": 1,
                    }
                    stage = "crm_ingest_failed"
                    note("crm_ingest_started")
                    result = ingest_callback(payload)
                    if inspect.isawaitable(result):
                        result = await result
                    note("crm_duplicate" if result == "duplicate" else "crm_accepted")
                except Exception:
                    note(stage)
                    return

        def schedule(response: Any) -> None:
            order = _order_feed(response.url, response.request.method)
            note = diagnostic if order else _ignore_event
            note("response_seen")
            pool = order_tasks if order else pending
            if len(pool) >= (8 if order else limit):
                note("response_queue_full")
                return
            proof = None
            if request_guard is not None:
                proof = starts.pop(response.request, None)
                # Fast responses need either a completed start check or the immutable supplier header.
                if proof is None:
                    note("response_no_start")
                    return
            watch(asyncio.create_task(capture_response(response, proof, proof is not None and proof.done(), order)), pool)

        if request_guard is not None:
            page.on("request", start)
        page.on("response", schedule)
        async def unsubscribe():
            if request_guard is not None:
                page.remove_listener("request", start)
            page.remove_listener("response", schedule)
            tasks = list(pending | order_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            starts.clear()
        # Context network events already include fetch/XHR in existing and future tabs.
        # A browser-side wrapper would duplicate observers installed by the employee.
        return unsubscribe
    source = SCRIPT.read_text(encoding="utf-8")
    config = json.dumps(
        {
            "enabled": ingest_callback is None,
            "accountId": account_id,
            "supplierId": supplier_id,
            "bridgeSecret": bridge_secret if ingest_callback is None else "",
            "discovery": discovery,
            "queueLimit": max(1, min(int(queue_limit), 500)),
        },
        ensure_ascii=False,
    )
    script_result = page.add_init_script(f"window.__WB_CRM_CAPTURE_CONFIG__={config};\n{source}")
    if inspect.isawaitable(script_result):
        await script_result
