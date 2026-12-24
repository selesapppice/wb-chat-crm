from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from .chat_uploads import ChatUpload
from .wb_rate_limits import acquire_wb_slot, defer_wb_slot, wb_retry_seconds, wb_quota_tier


class WBAPIError(RuntimeError):
    pass


def network_error_message(label: str, url: str, exc: httpx.RequestError) -> str:
    """Describe the network failure without including request headers or credentials."""
    host = urlparse(url).hostname or url.split("/", 1)[0] or "WB API"
    detail = str(exc).strip().replace("\n", " ")[:240]
    if isinstance(exc, (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)):
        reason = "истекло время ожидания"
    elif isinstance(exc, httpx.ProxyError):
        reason = "ошибка прокси"
    elif isinstance(exc, httpx.ConnectError):
        reason = "не удалось установить соединение (DNS, интернет, VPN, прокси или файрвол)"
    else:
        reason = "сетевая ошибка"
    suffix = f": {detail}" if detail else ""
    return f"{label}: {reason}; адрес {host}{suffix}"


@dataclass(slots=True)
class EventPage:
    events: list[dict[str, Any]]
    next_cursor: str | None


def check_wb_response_flags(payload: Any, *, write: bool = False) -> None:
    """Check only WB envelopes. Fields on individual rows describe the item itself."""
    pending = [payload]
    while pending:
        obj = pending.pop()
        if write and obj is False:
            raise WBAPIError("WB не подтвердил операцию")
        if not isinstance(obj, dict):
            continue
        if (obj.get("error") or obj.get("errors") or obj.get("success") is False
                or obj.get("ok") is False or str(obj.get("status", "")).lower() in ("failed", "error")):
            raise WBAPIError("WB не подтвердил операцию")
        # No recursion through records. GET may legitimately return a boolean
        # under data/result, while a false acknowledgement rejects a write.
        for key in ("data", "result"):
            if key in obj:
                pending.append(obj[key])


def _read_result(payload: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    """Check both WB envelope levels before accepting any rows or a new cursor."""
    if not isinstance(payload, dict):
        raise WBAPIError("Чаты WB: неизвестный формат ответа")
    result = payload.get("result", payload)
    if not isinstance(result, (list, dict)):
        raise WBAPIError("Чаты WB: отсутствует результат запроса")
    envelopes = [payload]
    if result is not payload and isinstance(result, dict):
        envelopes.append(result)
    check_wb_response_flags(payload)
    return result, envelopes


def _identifier(row: dict[str, Any], keys: tuple[str, ...], limit: int) -> str | None:
    value = next((row[k] for k in keys if row.get(k) not in (None, "")), None)
    if value is None:
        return None
    if type(value) is int and value > 0:
        value = str(value)
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > limit:
        raise WBAPIError("Чаты WB: некорректный идентификатор в записи")
    return value


def _read_rows(result, envelopes, *, events: bool) -> list[dict[str, Any]]:
    field, count_key = ("events", "totalEvents") if events else ("chats", "totalChats")
    rows = result if isinstance(result, list) else result.get(field, result.get("data"))
    for obj in envelopes:
        if count_key in obj:
            count = obj[count_key]
            if type(count) is not int or count < 0:
                raise WBAPIError("Чаты WB: некорректное количество записей")
            if rows is None and events and count == 0:
                rows = []
            if not isinstance(rows, list) or count != len(rows):
                raise WBAPIError("Чаты WB: количество записей не совпадает с ответом")
    if not isinstance(rows, list):
        raise WBAPIError("Чаты WB: ответ не содержит списка записей")
    chat_keys = ("chatID", "chatId", "chat_id", "id")
    for row in rows:
        if not isinstance(row, dict):
            raise WBAPIError("Чаты WB: получена повреждённая запись")
        nested = row.get("chat") if events else None
        nested_id = _identifier(nested, chat_keys, 180) if isinstance(nested, dict) else None
        if not nested_id and not _identifier(row, chat_keys, 180):
            raise WBAPIError("Чаты WB: запись без идентификатора чата")
        if events:
            # The repository generates a stable digest if WB omitted the event ID.
            _identifier(row, ("eventID", "eventId", "event_id", "id"), 200)
    return rows


def _next_cursor(envelopes) -> str | None:
    cursor = None
    for obj in envelopes:
        value = obj.get("next")
        if value is None:
            continue
        if type(value) is int and value >= 0:
            value = str(value)
        # Numeric WB cursors also arrive as strings. Never stringify malformed JSON.
        if (not isinstance(value, str) or not value or len(value) > 500
                or not value.isascii() or not value.isdecimal()):
            raise WBAPIError("Чаты WB: некорректная позиция следующей страницы")
        if cursor is not None and cursor != value:
            raise WBAPIError("Чаты WB: противоречивые позиции следующей страницы")
        cursor = value
    return cursor


class WBChatClient:
    def __init__(self, token: str, base_url: str, timeout: float = 25.0) -> None:
        self.token = token.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._verified_chat_reads = False
        self._verified_chat_send: tuple[str, str] | None = None
        self._tier = wb_quota_tier(self.token)
        self._minimum_interval = 1.05 if self._tier in ("personal", "service") else 3600.05

    async def verify_chat_reads(self, account_id, settings):
        from .product_report_access import CHAT_API, verified_for_chat_reads

        self._verified_chat_send = None
        self._verified_chat_reads = self.base_url == CHAT_API and await verified_for_chat_reads(
            self.token, account_id, settings)

    async def verify_chat_send(self, account_id, settings) -> None:
        """Verify pacing for refreshing replySign and sending one chat reply."""
        from .product_report_access import CHAT_API, verified_chat_seller

        self._verified_chat_reads = False
        self._verified_chat_send = None
        token, base_url = self.token, self.base_url
        if base_url == CHAT_API and await verified_chat_seller(token, account_id, settings):
            self._verified_chat_send = (token, base_url)

    async def __aenter__(self) -> "WBChatClient":
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout)
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": self.token, "Accept": "application/json"}

    def _safe_error_text(self, value: str) -> str:
        text = value.replace(self.token, "[токен скрыт]") if self.token else value
        return text[:700]

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if self._tier == "test":
            raise WBAPIError("Для чатов рабочего кабинета нужен рабочий токен WB.")
        response: httpx.Response | None = None
        attempts = 4 if method.upper() == "GET" else 1
        group = f'chat:{path.rsplit("/", 1)[-1]}'
        verified_read = (self._verified_chat_reads and method == "GET"
                         and path in ("/api/v1/seller/chats", "/api/v1/seller/events"))
        verified_send = (self._verified_chat_send == (self.token, self.base_url)
                         and (method, path) in (("GET", "/api/v1/seller/chats"),
                                                ("POST", "/api/v1/seller/message")))
        interval = 1.05 if verified_read or verified_send else self._minimum_interval
        for attempt in range(attempts):
            await acquire_wb_slot(self.token, group, interval)
            # WB documents each method separately. CRM also keeps its own
            # conservative pacing between requests to different chat methods.
            await acquire_wb_slot(self.token, "chat:pacing", min(1.05, interval))
            try:
                if self._client is not None:
                    response = await self._client.request(method, path, headers=self.headers, **kwargs)
                else:
                    async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout) as client:
                        response = await client.request(method, path, headers=self.headers, **kwargs)
            except httpx.RequestError as exc:
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(0.8 * (2 ** attempt), 4.0))
                    continue
                raise WBAPIError(network_error_message("Чаты", self.base_url, exc)) from exc
            if response.status_code == 429:
                delay = wb_retry_seconds(response.headers, interval)
                defer_wb_slot(self.token, group, delay)
                if delay <= 4 and attempt + 1 < attempts:
                    continue
            if response.status_code >= 500 and attempt + 1 < attempts:
                await asyncio.sleep(min(0.8 * (2 ** attempt), 4.0))
                continue
            break

        if response is None:
            raise WBAPIError("WB API не вернул ответ")
        if 300 <= response.status_code < 400:
            raise WBAPIError("Чаты WB: вместо данных получено перенаправление")
        if response.status_code >= 400:
            body = self._safe_error_text(response.text)
            raise WBAPIError(f"WB API {response.status_code}: {body}")
        if not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError as exc:
            raise WBAPIError("WB API вернул ответ не в JSON") from exc
        if method.upper() != "GET":
            check_wb_response_flags(payload, write=True)
        return payload if isinstance(payload, dict) else {"result": payload}

    async def list_chats(self) -> list[dict[str, Any]]:
        payload = await self._request("GET", "/api/v1/seller/chats")
        result, envelopes = _read_result(payload)
        return _read_rows(result, envelopes, events=False)

    async def get_events(self, cursor: str | None) -> EventPage:
        params = {"next": cursor} if cursor not in (None, "") else {}
        payload = await self._request("GET", "/api/v1/seller/events", params=params)
        result, envelopes = _read_result(payload)
        rows = _read_rows(result, envelopes, events=True)
        return EventPage(rows, _next_cursor(envelopes))

    async def send_message(self, reply_sign: str, message: str, files: list[ChatUpload] | None = None) -> dict[str, Any]:
        if not reply_sign:
            raise WBAPIError("У чата нет актуального replySign; сначала обновите список чатов")
        data = {"replySign": reply_sign}
        if message:
            data["message"] = message
        if files:
            parts = [("file", (f.name, f.data, f.mime)) for f in files]
            return await self._request("POST", "/api/v1/seller/message", data=data, files=parts)
        return await self._request("POST", "/api/v1/seller/message", data=data)

    async def refresh_reply_sign(self, wb_chat_id: str) -> str:
        """Treat the refreshed WB replySign as an opaque value."""
        for chat in await self.list_chats():
            raw_id = next(
                (chat.get(key) for key in ("chatID", "chatId", "chat_id", "id") if chat.get(key) not in (None, "")),
                None,
            )
            if str(raw_id or "") != str(wb_chat_id):
                continue
            reply_sign = next(
                (chat.get(key) for key in ("replySign", "reply_sign") if chat.get(key) not in (None, "")),
                None,
            )
            if reply_sign is not None:
                return str(reply_sign)
        raise WBAPIError("WB не вернул актуальный replySign для выбранного чата; обновите диалоги")
