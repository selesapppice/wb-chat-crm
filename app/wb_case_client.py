from __future__ import annotations

import asyncio
from typing import Any

import httpx

from .wb_client import WBAPIError, check_wb_response_flags, network_error_message
from .wb_rate_limits import acquire_wb_slot, defer_wb_slot, wb_quota_tier, wb_retry_seconds
from .review_answer_evidence import LIST_FILTER_KEY


class IncompleteReturnList(WBAPIError):
    pass


class WBCaseHTTPError(WBAPIError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def pick_nested(value: Any, keys: tuple[str, ...], depth: int = 0) -> Any:
    """Find a nested field across WB response formats."""
    if depth > 6:
        return None
    if isinstance(value, dict):
        for key in keys:
            candidate = value.get(key)
            if candidate not in (None, "", [], {}):
                return candidate
        for candidate in value.values():
            found = pick_nested(candidate, keys, depth + 1)
            if found not in (None, "", [], {}):
                return found
    elif isinstance(value, list):
        for candidate in value[:50]:
            found = pick_nested(candidate, keys, depth + 1)
            if found not in (None, "", [], {}):
                return found
    return None


def feedback_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    check_wb_response_flags(payload)
    data = payload.get("data", payload)
    if isinstance(data, dict):
        value = data.get("feedbacks", data.get("items", data.get("result", [])))
    else:
        value = data
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def communication_page_items(payload: dict, source: str) -> list[dict]:
    check_wb_response_flags(payload)
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data.get(source) if isinstance(data, dict) else None
    if not isinstance(rows, list) or ("error" in payload and payload["error"] is not False):
        raise WBAPIError("WB не подтвердил страницу списка")
    if any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
           or not 1 <= len(row["id"]) <= 180 or row["id"].strip() != row["id"] for row in rows):
        raise WBAPIError("WB вернул строку без корректного идентификатора")
    return rows


def order_items(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int | None]:
    check_wb_response_flags(payload)
    data = payload.get("orders", payload.get("data", payload.get("result")))
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise WBAPIError("WB не подтвердил страницу заказов Marketplace")
    next_value = payload.get("next")
    if (type(next_value) is bool or len(data) > 1000
            or (len(data) == 1000 and next_value in (None, ""))):
        raise WBAPIError("WB вернул некорректную страницу заказов Marketplace")
    if next_value in (None, 0, "0", ""):
        return data, None
    cursor = marketplace_id(next_value)
    if cursor is None:
        raise WBAPIError("WB не подтвердил продолжение списка заказов Marketplace")
    return data, int(cursor)


def marketplace_id(value: Any) -> str | None:
    text = str(value)
    if (type(value) not in (int, str) or not text.isascii() or not text.isdecimal()
            or len(text) > 20 or text.startswith("0")):
        return None
    return text


def scoped_marketplace_orders(orders, known):
    """Reject ambiguous IDs before requesting status, including collisions with unrelated orders."""
    from .return_links import RID, identifiers

    owners = {}
    for rid, saved in known.items():
        if saved.order_id:
            owners.setdefault(saved.order_id, set()).add(rid)
    selected = {}
    conflicts = set()
    for order in orders:
        rids = identifiers(order, RID)
        oid = marketplace_id(order.get("id"))
        if oid:
            owners.setdefault(oid, set()).update(rids)
        if len(rids) != 1:
            conflicts.update(rids.intersection(known))
            continue
        rid = next(iter(rids))
        saved = known.get(rid)
        if not saved:
            continue
        articles = identifiers(order, ("nmId", "nmID", "nm_id"))
        if saved.nm_id:
            articles.add(saved.nm_id)
        if (not oid or identifiers(order, ("id", "orderId", "orderID", "order_id")) != {oid}
                or (saved.order_id and saved.order_id != oid) or len(articles) > 1
                or (rid in selected and selected[rid] != order)):
            conflicts.add(rid)
            continue
        selected[rid] = order
    for rid, order in selected.items():
        if owners[str(order["id"])] != {rid}:
            conflicts.add(rid)
    return {rid: row for rid, row in selected.items() if rid not in conflicts}, bool(conflicts)


def return_claim_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Unwrap current and legacy WB claim lists."""
    check_wb_response_flags(payload)
    value: Any = payload
    for _ in range(4):
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if not isinstance(value, dict):
            return []
        nested = next(
            (value.get(key) for key in ("claims", "items", "result", "data") if value.get(key) is not None),
            None,
        )
        if nested is None or nested is value:
            return []
        value = nested
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _claim_page(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int | None]:
    check_wb_response_flags(payload)
    value = payload
    total = None
    for _ in range(5):
        if isinstance(value, list):
            if any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                   or not item["id"].strip() for item in value):
                raise IncompleteReturnList("WB вернул страницу заявок без ID. Список получен не полностью")
            return value, total
        if not isinstance(value, dict):
            break
        reported = value.get("total")
        if type(reported) is int and reported >= 0:
            total = reported
        value = next((value[k] for k in ("claims", "items", "result", "data") if value.get(k) is not None), None)
    raise IncompleteReturnList("В ответе WB нет списка заявок. Список получен не полностью")


def basic_wb_token(token: str) -> bool:
    # Legacy callers ask whether to use the restrictive schedule.
    return wb_quota_tier(token) not in {"personal", "service"}


def advance_claim_page(seen: set[str], expected: int | None, page: list[dict], total: int | None):
    if total is not None:
        if expected is not None and total != expected:
            raise IncompleteReturnList("WB изменил размер списка во время чтения. Список получен не полностью")
        expected = total
    before = len(seen)
    seen.update(item["id"] for item in page)
    if expected is not None:
        if len(seen) == expected:
            return expected, True
        if len(seen) > expected or not page:
            raise IncompleteReturnList("Число заявок не совпадает с итогом WB. Список получен не полностью")
    elif not page:
        return None, True
    if len(seen) == before:
        raise IncompleteReturnList("WB повторил страницу заявок. Список получен не полностью")
    return expected, False


def sale_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Reject incomplete pages of the official sales and returns report."""
    check_wb_response_flags(payload)
    if not isinstance(payload, dict):
        raise WBAPIError("WB не подтвердил получение отчёта продаж и возвратов")
    value = payload.get("result", payload.get("data"))
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise WBAPIError("WB вернул неполную страницу продаж и возвратов")
    return value


class WBCaseClient:
    """Read WB cases and attempt each staff-confirmed write once."""

    def __init__(
        self,
        token: str,
        feedbacks_base_url: str,
        marketplace_base_url: str,
        returns_base_url: str = "https://returns-api.wildberries.ru",
        statistics_base_url: str = "https://statistics-api.wildberries.ru",
        timeout: float = 30.0,
    ) -> None:
        self.token = token.strip()
        self.feedbacks_base_url = feedbacks_base_url.rstrip("/")
        self.marketplace_base_url = marketplace_base_url.rstrip("/")
        self.returns_base_url = returns_base_url.rstrip("/")
        self.statistics_base_url = statistics_base_url.rstrip("/")
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._tier = wb_quota_tier(self.token)
        self._communication_gets = frozenset()
        self._case_routes = frozenset()

    def verify_case_quota(self, account_id, settings, kind, *, read_only=False):
        """Only pace the selected methods. Background readers never enable short write intervals."""
        from .product_report_access import cached_case_seller, FEEDBACK_API, RETURNS_API

        self._case_routes = frozenset()
        base = self.returns_base_url if kind == "return" else self.feedbacks_base_url
        if (base != (RETURNS_API if kind == "return" else FEEDBACK_API)
                or not cached_case_seller(account_id, self.token, settings, kind)):
            raise WBAPIError("Не удалось подтвердить продавца и адрес API для этой операции WB.")
        routes = {
            "review": (("GET", "feedback"), ("POST", "feedbacks/answer")),
            "question": (("GET", "question"), ("PATCH", "questions")),
            "return": (("GET", "claims"), ("PATCH", "claim")),
        }
        self._case_routes = frozenset((self.token, method, f"{base}/api/v1/{path}") for method, path in routes[kind]
                                      if not read_only or method == "GET")

    def verify_communication_reads(self, account_id, settings):
        from .product_report_access import cached_communication_seller, FEEDBACK_API
        if self.feedbacks_base_url != FEEDBACK_API or not cached_communication_seller(account_id, self.token, settings):
            raise WBAPIError("Не удалось подтвердить кабинет для чтения отзывов WB.")
        self._communication_gets = frozenset(
            FEEDBACK_API + "/api/v1/" + path for path in ("feedbacks", "feedbacks/archive", "feedback", "questions")
        )

    async def __aenter__(self) -> "WBCaseClient":
        self._client = httpx.AsyncClient(timeout=self.timeout, headers=self.headers)
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": self.token, "Accept": "application/json"}

    async def _request(self, method: str, url: str, label: str, *, retry: bool = True, **kwargs: Any) -> dict[str, Any]:
        if self._tier == "test":
            raise WBCaseHTTPError(403, "Тестовый токен не используется для рабочих данных WB.")
        premium = self._tier in ("personal", "service")
        verified_case = (self.token, method, url) in self._case_routes
        if url.startswith(f"{self.feedbacks_base_url}/"):
            group = "feedbacks_questions"
            verified_read = method == "GET" and url in self._communication_gets
            minimum_interval = 0.40 if verified_read or verified_case else 0.35 if premium else 720.05
        elif url.startswith(f"{self.returns_base_url}/"):
            # WB does not confirm independent quotas for listing and deciding claims.
            group = "returns"
            minimum_interval = 3.05 if premium or verified_case else 3600.05
        elif url.startswith(f"{self.statistics_base_url}/"):
            group = "supplier_sales"
            minimum_interval = 60.05 if premium else 7200.05
        else:
            group = "fbs_orders"
            # CRM paces both FBS methods more slowly than the published 200 ms.
            minimum_interval = 1.05
        response: httpx.Response | None = None
        attempts = 1 if not retry or method.upper() == "PATCH" else 3
        for attempt in range(attempts):
            await acquire_wb_slot(self.token, group, minimum_interval)
            try:
                client = self._client
                if client is None:
                    async with httpx.AsyncClient(timeout=self.timeout, headers=self.headers) as temporary:
                        response = await temporary.request(method, url, **kwargs)
                else:
                    response = await client.request(method, url, **kwargs)
            except httpx.RequestError as exc:
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.7 * (attempt + 1))
                    continue
                raise WBAPIError(network_error_message(label, url, exc)) from exc
            if response.status_code == 429:
                delay = wb_retry_seconds(response.headers, minimum_interval)
                if group == "fbs_orders":
                    delay = max(delay, minimum_interval * 10)
                defer_wb_slot(self.token, group, delay)
                if delay <= 4 and attempt + 1 < attempts:
                    continue
            elif 400 <= response.status_code < 500 and group == "fbs_orders":
                defer_wb_slot(self.token, group, minimum_interval * 10)
            elif response.status_code in {500, 502, 503, 504} and attempt + 1 < attempts:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            break
        if response is None:
            raise WBAPIError(f"{label}: WB не вернул ответ")
        if 300 <= response.status_code < 400:
            raise WBAPIError(f"{label}: вместо данных получено перенаправление")
        if response.status_code >= 400:
            if response.status_code in {401, 403}:
                raise WBCaseHTTPError(response.status_code, f"{label}: токен не имеет нужного раздела доступа (WB API {response.status_code})")
            body = response.text
            if self.token:
                body = body.replace(self.token, "[токен скрыт]")
            raise WBCaseHTTPError(response.status_code, f"{label}: WB API {response.status_code}: {body[:500]}")
        if not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError as exc:
            raise WBAPIError(f"{label}: WB вернул ответ не в JSON") from exc
        check_wb_response_flags(payload, write=method.upper() != "GET")
        return payload if isinstance(payload, dict) else {"result": payload}

    async def answer_feedback(self, feedback_id: str, text: str, *, edit: bool = False) -> dict[str, Any]:
        """One official write attempt. A timeout is indeterminate; callers must verify before retrying."""
        answer = text.strip()
        if not feedback_id.strip() or not 2 <= len(answer) <= 5000:
            raise ValueError("Для ответа на отзыв нужны ID и текст длиной от 2 до 5000 символов")
        return await self._request(
            "PATCH" if edit else "POST",
            f"{self.feedbacks_base_url}/api/v1/feedbacks/answer",
            "Ответ на отзыв",
            retry=False,
            json={"id": feedback_id.strip(), "text": answer},
        )

    async def get_feedback(self, feedback_id: str, *, retry: bool = True) -> dict[str, Any]:
        return await self._request(
            "GET", f"{self.feedbacks_base_url}/api/v1/feedback", "Проверка отзыва",
            params={"id": feedback_id}, retry=retry,
        )

    async def answer_question(self, question_id: str, text: str, *, public: bool = True) -> dict[str, Any]:
        """One attempt. WB sends the author-only answer by rejecting the question."""
        answer = text.strip()
        if not question_id.strip() or not 2 <= len(answer) <= 5000:
            raise ValueError("Для ответа на вопрос нужны ID и текст длиной от 2 до 5000 символов")
        return await self._request(
            "PATCH",
            f"{self.feedbacks_base_url}/api/v1/questions",
            "Ответ на вопрос",
            retry=False,
            json={"id": question_id.strip(), "answer": {"text": answer}, "state": "wbRu" if public else "none"},
        )

    async def get_question(self, question_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"{self.feedbacks_base_url}/api/v1/question", "Проверка вопроса",
            params={"id": question_id},
        )

    async def _communication_page(self, source: str, answered: bool, take: int, skip: int,
                                  date_from: int | None, date_to: int | None) -> list[dict]:
        params = {"isAnswered": str(answered).lower(), "take": take, "skip": skip, "order": "dateDesc"}
        if date_from is not None:
            params["dateFrom"] = date_from
        if date_to is not None:
            params["dateTo"] = date_to
        payload = await self._request("GET", f"{self.feedbacks_base_url}/api/v1/{source}",
                                      "Отзывы" if source == "feedbacks" else "Вопросы", retry=False, params=params)
        return communication_page_items(payload, source)

    async def list_feedback_page(self, *, answered: bool, take: int, skip: int,
                                 date_from: int | None = None, date_to: int | None = None) -> list[dict]:
        return await self._communication_page("feedbacks", answered, take, skip, date_from, date_to)

    async def list_question_page(self, *, answered: bool, take: int, skip: int,
                                 date_from: int | None = None, date_to: int | None = None) -> list[dict]:
        return await self._communication_page("questions", answered, take, skip, date_from, date_to)

    async def list_archived_feedback_page(self, *, take: int, skip: int, order: str = "dateDesc") -> list[dict]:
        """The archive has no answered/date filters; do not reuse list lanes."""
        from .feedback_archive import ARCHIVE_WINDOW
        if (type(take) is not int or not 1 <= take <= 5000 or type(skip) is not int or skip < 0
                or skip + take > ARCHIVE_WINDOW or order not in ("dateAsc", "dateDesc")):
            raise ValueError("Invalid archived feedback page bounds")
        payload = await self._request(
            "GET", f"{self.feedbacks_base_url}/api/v1/feedbacks/archive", "Архив отзывов",
            retry=False, params={"take": take, "skip": skip, "order": order},
        )
        rows = communication_page_items(payload, "feedbacks")
        if len(rows) > take:
            raise WBAPIError("Archived feedback page exceeds requested size")
        ids = [row.get("id") for row in rows]
        if any(not isinstance(key, str) or not key.strip() for key in ids) or len(set(ids)) != len(ids):
            raise WBAPIError("Invalid archived feedback identities")
        return rows

    async def list_feedbacks(self, *, max_items: int = 3000) -> list[dict[str, Any]]:
        """Fetch recent reviews from both answered and unanswered lists."""
        result: list[dict[str, Any]] = []
        per_status = max(1, max_items // 2)
        page_size = min(1000, per_status)
        for is_answered in (False, True):
            skip = 0
            status_items = 0
            while status_items < per_status:
                take = min(page_size, per_status - status_items)
                page = await self.list_feedback_page(answered=is_answered, take=take, skip=skip)
                result.extend({**item, LIST_FILTER_KEY: is_answered} for item in page)
                status_items += len(page)
                if len(page) < take or status_items >= per_status:
                    break
                skip += len(page)
        return result[:max_items]

    async def list_active_orders(self, *, max_pages: int = 8, start_next: int = 0) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        self.orders_next = None
        next_value = start_next
        seen = {next_value}
        seen_ids = set()
        for _ in range(max_pages):
            payload = await self._request(
                "GET",
                f"{self.marketplace_base_url}/api/v3/orders",
                "Активные заказы",
                retry=False,
                params={"limit": 1000, "next": next_value},
            )
            page, next_cursor = order_items(payload)
            page_ids = {marketplace_id(item.get("id")) for item in page}
            if None in page_ids or (page and page_ids.issubset(seen_ids)):
                raise WBAPIError("WB вернул неполную или повторную страницу заказов Marketplace")
            seen_ids.update(page_ids)
            result.extend(page)
            if next_cursor is None:
                return result
            if not page or next_cursor in seen:
                raise WBAPIError("WB не подтвердил следующую страницу заказов Marketplace")
            seen.add(next_cursor)
            next_value = next_cursor
        # Persist progress only after this whole batch and its statuses are saved.
        self.orders_next = next_value
        return result

    async def order_statuses(self, order_ids: list[int]) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(order_ids))
        statuses = {}
        for index in range(0, len(ids), 1000):
            batch = ids[index:index + 1000]
            requested = {str(number) for number in batch}
            payload = await self._request(
                "POST", f"{self.marketplace_base_url}/api/v3/orders/status", "Статусы заказов",
                retry=False, json={"orders": batch},
            )
            value = payload.get("orders", payload.get("data"))
            if not isinstance(value, list):
                raise WBAPIError("WB не подтвердил список статусов заказов Marketplace")
            for item in value:
                oid = marketplace_id(item.get("id")) if isinstance(item, dict) else None
                if oid not in requested or (oid in statuses and statuses[oid] != item):
                    raise WBAPIError("WB вернул несовпадающие идентификаторы статусов заказов Marketplace")
                statuses[oid] = item
        return statuses

    async def return_claim_page(self, *, is_archive: bool, offset: int) -> tuple[list[dict[str, Any]], int | None]:
        payload = await self._request(
            "GET", f"{self.returns_base_url}/api/v1/claims", "Возвраты", retry=False,
            params={"is_archive": str(is_archive).lower(), "limit": 200, "offset": offset},
        )
        return _claim_page(payload)

    async def list_return_claims(self, *, is_archive: bool, max_items: int | None = None) -> list[dict[str, Any]]:
        """Read the whole WB window. Offset counts received rows, including overlaps."""
        offset = 0
        expected = None
        by_id = {}
        seen = set()
        while True:
            page, total = await self.return_claim_page(is_archive=is_archive, offset=offset)
            expected, complete = advance_claim_page(seen, expected, page, total)
            by_id.update((item["id"], item) for item in page)
            if max_items is not None and len(by_id) > max_items:
                raise IncompleteReturnList("Превышено запрошенное число заявок. Список получен не полностью")
            if complete:
                return list(by_id.values())
            offset += len(page)

    async def get_return_claim(self, claim_id: str, *, is_archive: bool) -> dict[str, Any] | None:
        payload = await self._request(
            "GET", f"{self.returns_base_url}/api/v1/claims", "Проверка заявки на возврат",
            retry=False, params={"id": claim_id, "is_archive": str(is_archive).lower()},
        )
        matches = [item for item in return_claim_items(payload) if item.get("id") == claim_id]
        return matches[0] if len(matches) == 1 else None

    async def list_sales(self, *, date_from: str) -> list[dict[str, Any]]:
        """Fetch one report page. The next sync cycle resumes pagination."""
        payload = await self._request(
            "GET",
            f"{self.statistics_base_url}/api/v1/supplier/sales",
            "История продаж и возвратов",
            params={"dateFrom": date_from, "flag": 0},
        )
        return sale_items(payload)

    async def answer_return_claim(self, claim_id: str, action: str, comment: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"id": claim_id, "action": action}
        if comment and action in {"rejectcustom", "approvecc1"}:
            body["comment"] = comment
        return await self._request(
            "PATCH",
            f"{self.returns_base_url}/api/v1/claim",
            "Решение по возврату",
            retry=False,
            json=body,
        )
