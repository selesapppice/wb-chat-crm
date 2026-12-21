from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager, nullcontext
import logging
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .config import Settings
from .account_registry import official_supplier_id, reserve_registry_write
from .chat_delivery import record_committed
from .chat_read_coverage import begin_read_coverage, reconcile_unread
from .customer_media import fill_missing_media, has_media_source
from .case_services import cache_order_batch, cache_order_from_chat
from .chat_cards import mark_media_changed, project_cards, retain_opening_card
from .models import Account, CabinetReadActivation, Chat, Message, SyncLog, utcnow
from .repositories import AccountRepository
from .report_follow_up import open_report_follow_ups
from .secret_store import TokenStoreError, load_token
from .wb_rate_limits import wb_http_status, WBQuotaWait, wb_quota_tier
from .wb_client import WBChatClient
from .wb_token_identity import TokenIdentityError, check_account_binding, declared_seller_id, seller_and_expiry


ACCOUNT_SPECS = (
    ("zhelezoglo", "ИП Железогло М. В.", "WB_TOKEN_ZHELEZOGLO"),
    ("darashina", "ИП Дарашина Е. В.", "WB_TOKEN_DARASHINA"),
    ("pobeda", "ИП Победа С. С.", "WB_TOKEN_POBEDA"),
)


@dataclass(frozen=True)
class AccountCredential:
    state: str
    token: str = field(default="", repr=False)

    @property
    def stored(self) -> bool | None:
        return None if self.state == "unreadable" else self.state != "missing"


def environment_token(settings: Settings, account_id: str) -> str:
    return {
        "zhelezoglo": settings.wb_token_zhelezoglo,
        "darashina": settings.wb_token_darashina,
        "pobeda": settings.wb_token_pobeda,
    }.get(account_id, "").strip()


def account_credential(settings: Settings, account_id: str) -> AccountCredential:
    configured = environment_token(settings, account_id)
    if not configured:
        try:
            configured = load_token(account_id) or ""
        except (OSError, TokenStoreError):
            return AccountCredential("unreadable")
    if not configured:
        return AccountCredential("missing")
    if account_id.startswith("wb_"):
        try:
            claimed_id = declared_seller_id(configured)
        except TokenIdentityError as exc:
            return AccountCredential("expired" if str(exc) == "wb_token_expired" else "invalid")
        if account_id != "wb_" + claimed_id.replace("-", ""):
            return AccountCredential("mismatch")
    return AccountCredential("available", configured)


def legacy_token_owners(settings: Settings, account_id: str) -> set[str]:
    # A disabled cabinet or an environment override still owns its historical credentials.
    owners = set()
    for token in (environment_token(settings, account_id), load_token(account_id)):
        if token:
            try:
                owners.add(seller_and_expiry(token)[0])
            except TokenIdentityError:
                continue
    return owners


def official_credential(session: Session, settings: Settings, account_id: str) -> AccountCredential:
    credential = account_credential(settings, account_id)
    if not credential.token:
        return credential
    try:
        if not check_account_binding(credential.token, official_supplier_id(session, account_id)):
            return AccountCredential("unbound")
    except TokenIdentityError as exc:
        state = {"wb_token_expired": "expired", "wb_token_other_cabinet": "mismatch"}.get(str(exc), "invalid")
        return AccountCredential(state)
    if wb_quota_tier(credential.token) == "test":
        return AccountCredential("test_token")
    return credential


def account_token(settings: Settings, account_id: str) -> str:
    return account_credential(settings, account_id).token


def ensure_accounts(session: Session, settings: Settings) -> None:
    for account_id, name, token_env in ACCOUNT_SPECS:
        account = session.get(Account, account_id)
        token = official_credential(session, settings, account_id).token if not settings.demo_mode else ""
        activation = session.get(CabinetReadActivation, account_id)
        enabled = account_id in settings.active_account_ids or bool(
            not settings.demo_mode and activation and activation.enabled and account and account.enabled
        )
        if account is None:
            account = Account(
                id=account_id,
                name=name,
                token_env=token_env,
                enabled=enabled,
                status="demo" if settings.demo_mode else ("ready" if token else "not_configured"),
            )
            session.add(account)
        else:
            account.enabled = enabled
            account.name = name
            account.token_env = token_env
            if settings.demo_mode or not token or account.status in {"demo", "not_configured", "syncing"}:
                # Last completed WB errors and successes survive restarting the local
                # scheduler. An interrupted worker is no longer actively syncing.
                account.status = "demo" if settings.demo_mode else ("ready" if token else "not_configured")
    session.commit()


def seed_demo_data(session: Session, settings: Settings) -> None:
    if not settings.demo_mode:
        return
    for account_id, _, _ in ACCOUNT_SPECS:
        if account_id not in settings.active_account_ids:
            continue
        exists = session.scalar(select(Chat.id).where(Chat.account_id == account_id).limit(1))
        if exists:
            continue
        _seed_account_chats(session, account_id)
    session.commit()


def _seed_account_chats(session: Session, account_id: str) -> None:
    now = utcnow()
    if account_id == "zhelezoglo":
        rows = [
            {
                "wb_chat_id": "shared-chat-001",
                "buyer_name": "Марина",
                "article": "92817463",
                "seller_article": "VNO2-BL",
                "product": "Вентилятор настольный VNO2",
                "review_status": "Статус не определён",
                "messages": [
                    ("buyer", "Не могу включить прибор, кнопка как будто не работает.", -31),
                    ("seller", "Удерживайте кнопку включения три секунды после зарядки.", -23),
                    ("buyer", "Спасибо, всё получилось!", -15),
                ],
            },
            {
                "wb_chat_id": "zhelezoglo-002",
                "buyer_name": "Оксана",
                "article": "861519993",
                "seller_article": "CHAIN-18",
                "product": "Цепная пила аккумуляторная",
                "review_status": "Статус не определён",
                "messages": [("buyer", "Потребуется всего пару минут: хочу прислать фото комплектации.", -8)],
            },
        ]
    else:
        rows = [
            {
                "wb_chat_id": "shared-chat-001",
                "buyer_name": "Алёна",
                "article": "13480414",
                "seller_article": "ARCTIC-WH",
                "product": "Мини-кондиционер Arctic Air",
                "review_status": "Статус не определён",
                "messages": [
                    ("buyer", "Пришёл чёрный цвет вместо белого. Можно заменить?", -18),
                    ("buyer", "Фото товара и упаковки приложила.", -16),
                ],
            },
            {
                "wb_chat_id": f"{account_id}-002",
                "buyer_name": "Светлана",
                "article": "30491827",
                "seller_article": "FD1-BL",
                "product": "Фен дорожный FD1",
                "review_status": "Статус не определён",
                "messages": [("buyer", "Можно использовать этот фен в другой стране?", -6)],
            },
        ]

    for chat_index, row in enumerate(rows):
        message_rows = row.pop("messages")
        chat = Chat(
            account_id=account_id,
            reply_sign=f"demo-sign-{account_id}-{chat_index}",
            unread=1 if chat_index else 0,
            updated_at=now + timedelta(minutes=chat_index),
            raw_json="{}",
            is_demo=True,
            **row,
        )
        session.add(chat)
        session.flush()
        for message_index, (sender, text, minutes) in enumerate(message_rows):
            session.add(
                Message(
                    account_id=account_id,
                    chat_id=chat.id,
                    wb_event_id=f"demo-{account_id}-{chat_index}-{message_index}",
                    sender=sender,
                    text=text,
                    occurred_at=now + timedelta(minutes=minutes),
                    delivery_status="sent" if sender == "seller" else "received",
                    raw_json="{}",
                )
            )
            chat.preview = text


def _pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def _known_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and len(value) in (10, 13) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) in (int, float):
        timestamp = value / 1000 if value > 10_000_000_000 else value
        try:
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        candidate = value.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(candidate)
            return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _parse_datetime(value: Any) -> datetime:
    return _known_datetime(value) or utcnow()


def _datetime_identity(value: datetime | None) -> str | None:
    """SQLite возвращает naive UTC, а WB parser — aware UTC; для diff это одна дата."""
    if value is None:
        return None
    return value.replace(tzinfo=None).isoformat(timespec="microseconds")


def _wb_timestamp(data: dict[str, Any], *fallback_keys: str, default: Any = None) -> Any:
    """WB хранит актуальное время чатов и событий в addTimestamp."""
    return _pick(data, "addTimestamp", *fallback_keys, default=default)


def _safe_error(exc: Exception, token: str) -> str:
    value = str(exc)
    return value.replace(token, "[токен скрыт]") if token else value


def _chat_id(data: dict[str, Any]) -> str:
    return str(_pick(data, "chatID", "chatId", "chat_id", "id", default=""))


def _event_chat_id(data: dict[str, Any]) -> str:
    chat = data.get("chat")
    if isinstance(chat, dict):
        nested = _chat_id(chat)
        if nested:
            return nested
    return _chat_id(data)


def _stable_event_id(account_id: str, event: dict[str, Any]) -> str:
    explicit = _pick(event, "eventID", "eventId", "event_id", "id")
    if explicit not in (None, ""):
        return str(explicit)
    digest = hashlib.sha256(
        (account_id + json.dumps(event, ensure_ascii=False, sort_keys=True, default=str)).encode("utf-8")
    ).hexdigest()
    return f"generated-{digest}"


def _sender(event: dict[str, Any]) -> str:
    raw = str(_pick(event, "sender", "senderType", "source", default="buyer")).lower()
    if raw in {"seller", "employee", "wb", "store", "operator"}:
        return "seller"
    if raw in {"system", "service"}:
        return "system"
    return "buyer"


def _event_text(event: dict[str, Any]) -> str:
    value = _pick(event, "message", "text", "body", default="")
    if isinstance(value, dict):
        value = _pick(value, "text", "message", default="")
    return str(value or "")


def _explicit_event_senders(event):
    # WB source identifies the client platform, not the author. Require an
    # explicit sender; preserve rejection of conflicting legacy role aliases.
    senders = {str(event[k]).strip().lower() for k in ("sender", "senderType")
               if event.get(k) not in (None, "")}
    source = str(event.get("source") or "").strip().lower()
    platforms = {"android", "ios", "rusite", "seller-portal", "seller-public-api"}
    if source and source not in platforms:
        senders.add(source)
    if not any(event.get(k) for k in ("sender", "senderType")):
        return set()
    return senders


def _original_media_event(event, chat_id, row):
    """Do not use the permissive display fallbacks for replay identity."""
    if not isinstance(event, dict) or str(event.get("eventType") or "message").lower() != "message":
        return False
    nested = event.get("chat")
    if nested is not None and not isinstance(nested, dict):
        return False
    def refs(obj, keys):
        return {str(obj[k]) for k in keys if obj.get(k) not in (None, "")}
    chat_keys = ("chatID", "chatId", "chat_id")
    chats = refs(event, chat_keys) | refs(nested or {}, (*chat_keys, "id"))
    ids = refs(event, ("eventID", "eventId", "event_id"))
    senders = _explicit_event_senders(event)
    allowed = {"buyer": {"buyer", "client", "customer"}, "seller": {"seller", "employee", "store", "operator"}}
    return (ids == {row.wb_event_id} and chats == {chat_id} and bool(senders)
            and senders <= allowed.get(row.sender, set()) and _event_text(event) == row.text)


def _refresh_replayed_media(session, account_id, replays, chats_by_wb_id):
    changed = set()
    ids = list(replays)
    if ids:
        # The first copy may have been received on an earlier page in this same batch.
        session.flush()
    for start in range(0, len(ids), 500):
        rows = session.scalars(select(Message).where(
            Message.account_id == account_id, Message.wb_event_id.in_(ids[start:start + 500]),
            Message.delivery_status == "received",
        ))
        for row in rows:
            try:
                saved = json.loads(row.raw_json or "{}")
            except (TypeError, ValueError):
                continue
            copies = []
            for chat_id, incoming in replays[row.wb_event_id]:
                if (chats_by_wb_id[chat_id].id != row.chat_id
                        or not _original_media_event(saved, chat_id, row)
                        or not _original_media_event(incoming, chat_id, row)):
                    continue
                fields = ("addTime", "eventDate", "createdAt", "date", "timestamp")
                original_time = _known_datetime(_wb_timestamp(saved, *fields))
                replay_time = _known_datetime(_wb_timestamp(incoming, *fields))
                if original_time and replay_time and original_time != replay_time:
                    continue
                copies.append(incoming)
            if copies and fill_missing_media(saved, copies, allow_absent=not row.attachment_url):
                row.raw_json = json.dumps(saved, ensure_ascii=False)
                if row.chat_id not in changed:
                    mark_media_changed(row.chat)
                changed.add(row.chat_id)
    return changed


def _confirmed_buyer_message(event: dict, wb_chat_id: str) -> bool:
    # Unknown senders historically display as buyers. That fallback must never
    # reopen an employee's report. A service event or a bare chat summary cannot either.
    senders = _explicit_event_senders(event)
    if not senders or any(s not in {"buyer", "client", "customer"} for s in senders):
        return False
    if event.get("eventType") and str(event["eventType"]).lower() != "message":
        return False
    chat_ref = str(_pick(event, "chatID", "chatId", "chat_id", default=""))
    nested = event.get("chat")
    nested_ref = _chat_id(nested) if isinstance(nested, dict) else ""
    if {s for s in (chat_ref, nested_ref) if s} != {wb_chat_id}:
        return False
    if not _pick(event, "eventID", "eventId", "event_id", "id"):
        return False
    message = _pick(event, "message", "text", "body")
    content = _pick(message, "text", "message") if isinstance(message, dict) else message
    if isinstance(content, str) and content.strip():
        return True
    attachments = event.get("files") or event.get("attachments")
    if isinstance(message, dict):
        attachments = message.get("attachments") or message.get("files") or attachments
    if isinstance(attachments, dict):
        return any(attachments.get(k) for k in ("files", "images", "videos"))
    return isinstance(attachments, list) and bool(attachments)


def _good_card(data: dict[str, Any]) -> dict[str, Any]:
    value = data.get("goodCard") or data.get("good") or data.get("product")
    return value if isinstance(value, dict) else {}


def _apply_product_fields(chat: Chat, data: dict[str, Any]) -> None:
    good_card = _good_card(data)
    chat.article = str(
        _pick(good_card, "nmID", "nmId", default=_pick(data, "nmID", "nmId", "article", default=chat.article or ""))
    ) or None
    chat.seller_article = str(
        _pick(
            good_card,
            "vendorCode",
            "supplierArticle",
            default=_pick(data, "vendorCode", "supplierArticle", default=chat.seller_article or ""),
        )
    ) or None
    chat.product = str(
        _pick(
            good_card,
            "productName",
            "subjectName",
            "goodName",
            "title",
            "name",
            default=_pick(data, "productName", "subjectName", "goodName", "title", default=chat.product or ""),
        )
    ) or None


_sqlite_chat_writer = threading.Lock()


@contextmanager
def _chat_write(session: Session):
    """Serialise local SQLite imports only. Never wait for WB while holding this lock."""
    lock = _sqlite_chat_writer if session.get_bind().dialect.name == "sqlite" else nullcontext()
    with lock:
        try:
            yield
        except BaseException:
            session.rollback()
            raise


async def sync_account(session: Session, settings: Settings, account_id: str) -> dict[str, Any]:
    account = session.get(Account, account_id)
    if account is None:
        raise ValueError("Неизвестный кабинет")
    if not account.enabled:
        return {"status": "disabled", "chats": 0, "events": 0}
    if settings.demo_mode:
        account.status = "demo"
        account.last_error = None
        session.commit()
        return {"status": "demo", "chats": 0, "events": 0}
    credential = official_credential(session, settings, account_id)
    token = credential.token
    if not token:
        account.status = "not_configured" if credential.state == "missing" else "unavailable"
        account.last_error = ("Добавьте API-токен WB в Настройки → Интеграции по API" if credential.state == "missing"
                              else "Проверьте SID кабинета и его API-токен в настройках интеграции.")
        session.commit()
        return {"status": account.status, "chats": 0, "events": 0, "warning": account.last_error}

    status_code = wb_http_status(account.last_error)
    if status_code in (429, 401, 403):
        latest = session.scalar(select(SyncLog).where(SyncLog.account_id == account_id)
                                .order_by(SyncLog.started_at.desc(), SyncLog.id.desc()).limit(1))
        attempted_at = latest.finished_at or latest.started_at if latest else None
        if attempted_at is not None:
            attempted_at = attempted_at if attempted_at.tzinfo else attempted_at.replace(tzinfo=timezone.utc)
            pause = timedelta(hours=3 if status_code == 429 else 24)
            if utcnow() - attempted_at < pause:
                session.rollback()
                return {"status": "backoff", "chats": 0, "events": 0,
                        "warning": "Доступ к Chat API временно недоступен; сохранённые данные доступны"}

    with _chat_write(session):
        log = SyncLog(account_id=account_id)
        session.add(log)
        account.status = "syncing"
        account.last_error = None
        session.commit()

    def interrupted() -> dict[str, Any]:
        log.status = "interrupted"
        log.finished_at = utcnow()
        log.error = "Настройки кабинета изменились во время загрузки."
        if account.enabled and account.status == "syncing":
            account.status = "ready"
        session.commit()
        return {"status": "interrupted", "chats": 0, "events": 0}

    chats_received = 0
    events_received = 0
    changed_chat_ids: set[int] = set()
    try:
        repository = AccountRepository(session, account_id)
        full_snapshot = repository.needs_snapshot("chat_snapshot", settings.chat_snapshot_refresh_minutes)
        wb_events: list[dict[str, Any]] = []
        events_error: str | None = None
        interruption = None
        cursor = account.sync_cursor
        final_cursor = cursor
        visited = {cursor}
        async with WBChatClient(token, settings.wb_chat_api_base_url) as client:
            if account_id.startswith("wb_") and settings.database_url.startswith("sqlite:////"):
                await client.verify_chat_reads(account_id, settings)
            wb_chats = await client.list_chats() if full_snapshot else []
            for _ in range(20):
                try:
                    page = await client.get_events(cursor)
                except Exception as exc:
                    # No data arrived. A local quota wait must not advance last_sync_at.
                    if isinstance(exc, WBQuotaWait) and not full_snapshot and not wb_events:
                        raise
                    interruption = "page_read"
                    events_error = _safe_error(exc, token)[:1000] or "Не удалось прочитать страницу событий WB"
                    break
                wb_events.extend(page.events)
                next_cursor = page.next_cursor
                # WB's next is a timestamp. Do not rewind even if the last page is empty.
                backwards = (next_cursor and cursor and next_cursor.isascii() and cursor.isascii()
                             and next_cursor.isdecimal() and cursor.isdecimal()
                             and int(next_cursor) < int(cursor))
                if backwards or (next_cursor != cursor and next_cursor is not None and next_cursor in visited):
                    interruption = "page_position"
                    events_error = "WB вернул предыдущую страницу событий. Позиция чтения сохранена."
                    break
                if page.events and (not next_cursor or next_cursor == cursor):
                    interruption = "page_position"
                    events_error = "WB не указал новую позицию после непустой страницы событий."
                    break
                if next_cursor is not None:
                    final_cursor = next_cursor
                if not page.events:
                    break
                cursor = next_cursor
                visited.add(cursor)
                # A WB page can contain 3000 events. Save full pages and the matching
                # cursor together, then yield the SQLite writer to other cabinets.
                if len(wb_events) >= 3000:
                    interruption = "page_limit"
                    events_error = "Загрузка истории продолжится со следующей страницы."
                    break
            else:
                # Only an empty terminal page confirms that we caught up to the feed.
                interruption = "page_limit"
                events_error = "Сохранено 20 страниц. Загрузка истории продолжится со следующей страницы."

        event_rows = [
            (event, wb_chat_id, _stable_event_id(account_id, event))
            for event in wb_events if (wb_chat_id := _event_chat_id(event))
        ]
        needed = None if full_snapshot else {wb_chat_id for _, wb_chat_id, _ in event_rows}
        incoming_ids = list({event_id for _, _, event_id in event_rows})

        # Все сетевые ожидания закончены. Только теперь начинаем короткую запись в SQLite,
        # чтобы интерфейс не зависал на время загрузки следующих страниц WB.
        session.rollback()
        with _chat_write(session):
            reserve_registry_write(session)
            session.refresh(account)
            if not account.enabled or official_credential(session, settings, account_id).token != token:
                return interrupted()
            session.execute(delete(Message).where(Message.chat_id.in_(select(Chat.id).where(Chat.account_id == account_id, Chat.is_demo.is_(True)))))
            session.execute(delete(Chat).where(Chat.account_id == account_id, Chat.is_demo.is_(True)))
            chats_by_wb_id = repository.chats_by_wb_id(needed)

            from .chat_activity import snapshot as message_snapshot
            undated_new = set()
            snapshot_changes = set()
            for raw_chat in wb_chats:
                wb_chat_id = _chat_id(raw_chat)
                if not wb_chat_id:
                    continue
                chat = chats_by_wb_id.get(wb_chat_id)
                if chat is None:
                    chat = Chat(account_id=account_id, wb_chat_id=wb_chat_id)
                    session.add(chat)
                    chats_by_wb_id[wb_chat_id] = chat
                    is_new_chat = True
                    before = None
                else:
                    is_new_chat = False
                    before = (
                        chat.buyer_name,
                        chat.article,
                        chat.seller_article,
                        chat.product,
                        _datetime_identity(chat.updated_at),
                    )
                chat.reply_sign = str(_pick(raw_chat, "replySign", "reply_sign", default=chat.reply_sign or "")) or None
                chat.buyer_name = str(_pick(raw_chat, "clientName", "buyerName", "userName", "name", default=chat.buyer_name))
                _apply_product_fields(chat, raw_chat)
                stamp, brief = message_snapshot(raw_chat)
                if stamp is not None and (is_new_chat or chat.updated_at is None
                                          or stamp >= chat.updated_at.replace(tzinfo=None)):
                    if chat.updated_at is None or chat.updated_at.replace(tzinfo=None) != stamp:
                        chat.updated_at = stamp.replace(tzinfo=timezone.utc)
                    if brief is not None:
                        chat.preview = brief
                    undated_new.discard(wb_chat_id)
                elif is_new_chat:
                    undated_new.add(wb_chat_id)
                chat.raw_json = json.dumps(retain_opening_card(chat, raw_chat), ensure_ascii=False, default=str)
                chat.is_demo = False
                after = (
                    chat.buyer_name,
                    chat.article,
                    chat.seller_article,
                    chat.product,
                    _datetime_identity(chat.updated_at),
                )
                if is_new_chat or before != after:
                    snapshot_changes.add(wb_chat_id)
                chats_received += 1

            for _, wb_chat_id, _ in event_rows:
                if wb_chat_id not in chats_by_wb_id:
                    chat = Chat(account_id=account_id, wb_chat_id=wb_chat_id, is_demo=False)
                    undated_new.add(wb_chat_id)
                    session.add(chat)
                    chats_by_wb_id[wb_chat_id] = chat
            session.flush()
            changed_chat_ids.update(chats_by_wb_id[key].id for key in snapshot_changes)

            existing_ids: set[str] = set()
            for start in range(0, len(incoming_ids), 500):
                batch = incoming_ids[start:start + 500]
                existing_ids.update(
                    session.scalars(
                        select(Message.wb_event_id).where(
                            Message.account_id == account_id,
                            Message.wb_event_id.in_(batch),
                        )
                    ).all()
                )

            begin_read_coverage(session, account_id)
            message_chat_ids = set()
            incoming_messages = []
            latest_buyer_messages: dict[int, Message] = {}
            delivery_samples = []
            received_batch_at = utcnow()
            media_replays = {}
            opening_events = []
            for event, wb_chat_id, event_id in event_rows:
                if event_id in existing_ids:
                    if has_media_source(event):
                        media_replays.setdefault(event_id, []).append((wb_chat_id, event))
                    continue
                existing_ids.add(event_id)
                chat = chats_by_wb_id[wb_chat_id]
                _apply_product_fields(chat, event)
                if event.get('isNewChat') is True:
                    opening_events.append((chat.id, event_id, event))
                text = _event_text(event)
                raw_time = _wb_timestamp(event, "addTime", "eventDate", "createdAt", "date", "timestamp")
                source_time = _known_datetime(raw_time)
                occurred_at = source_time or received_batch_at
                files = event.get("files") or event.get("attachments") or []
                attachment = None
                if isinstance(files, list) and files:
                    first = files[0]
                    attachment = str(_pick(first, "url", "downloadUrl", "id", default="")) if isinstance(first, dict) else str(first)
                sender = _sender(event)
                message = Message(
                    account_id=account_id, chat_id=chat.id, wb_event_id=event_id,
                    sender=sender, text=text, occurred_at=occurred_at, attachment_url=attachment or None,
                    raw_json=json.dumps(event, ensure_ascii=False, default=str),
                )
                session.add(message)
                date_only = isinstance(raw_time, str) and len(raw_time) <= 10 and not (
                    len(raw_time) == 10 and raw_time.isascii() and raw_time.isdecimal())
                if (source_time is not None and source_time <= received_batch_at and not date_only
                        and _confirmed_buyer_message(event, wb_chat_id)):
                    delivery_samples.append(message)
                    previous = latest_buyer_messages.get(chat.id)
                    if previous is None or source_time >= previous.occurred_at:
                        latest_buyer_messages[chat.id] = message
                current_time = chat.updated_at
                if source_time is not None and not date_only and (
                        wb_chat_id in undated_new or current_time is None
                        or source_time.replace(tzinfo=None) >= current_time.replace(tzinfo=None)):
                    chat.updated_at, chat.preview = source_time, text
                    undated_new.discard(wb_chat_id)
                elif not chat.preview and text and (source_time is None or date_only):
                    chat.preview = text
                message_chat_ids.add(chat.id)
                incoming_messages.append(message)
                changed_chat_ids.add(chat.id)
                events_received += 1

            changed_chat_ids.update(_refresh_replayed_media(session, account_id, media_replays, chats_by_wb_id))
            if latest_buyer_messages:
                session.flush()
                open_report_follow_ups(session, account_id, latest_buyer_messages)
            # A full list also repairs stale counts in chats without new events.
            changed_chat_ids.update(reconcile_unread(
                session, account_id, chats_by_wb_id.values(), changed=message_chat_ids, incoming=incoming_messages))
            # Полный снимок восстанавливает заказы и у ранее сохранённых чатов.
            # Между снимками проверяем только чаты из событий, включая повторные.
            if opening_events:
                session.flush()
                project_cards(session, account_id, {c.id: c for c in chats_by_wb_id.values()}, opening_events)
            cache_order_batch(session, account_id, chats_by_wb_id.values(), cache_order_from_chat)

            account.sync_cursor = final_cursor
            if full_snapshot:
                repository.mark_snapshot_success("chat_snapshot", changed=bool(changed_chat_ids))
                repository.state("chat_snapshot").last_result_count = chats_received

            account.status = "partial" if events_error else "connected"
            account.last_sync_at = utcnow()
            account.last_error = (
                f"История сообщений загружена частично. {events_error}"
                if events_error else None
            )
            log.status = "partial" if events_error else "success"
            log.error = interruption
            log.chats_received = chats_received
            log.events_received = events_received
            log.finished_at = utcnow()
            samples = [(m.id, m.chat_id, m.occurred_at) for m in delivery_samples]
            engine = session.get_bind()
            session.commit()
        try:
            record_committed(engine, account_id, samples, utcnow(), successful=events_error is None)
        except Exception:
            # A diagnostic error cannot change the outcome of an already committed import.
            logging.getLogger(__name__).warning("Замер скорости сохранения сообщений недоступен")
        return {
            "status": account.status,
            "chats": chats_received,
            "events": events_received,
            "more_events": interruption == "page_limit",
            "changed": len(changed_chat_ids),
            "changed_chat_ids": sorted(changed_chat_ids),
            "repository_mode": "snapshot" if full_snapshot else "incremental",
            "warning": account.last_error,
        }
    except Exception as exc:
        session.rollback()
        with _chat_write(session):
            reserve_registry_write(session)
            account = session.get(Account, account_id)
            log = session.get(SyncLog, log.id)
            # Recheck on failures too. A late 401 must not disable a replacement token.
            if account and log and (not account.enabled or
                                    official_credential(session, settings, account_id).token != token):
                return interrupted()
            safe_error = _safe_error(exc, token)
            if account:
                account.status = "waiting" if isinstance(exc, WBQuotaWait) else "error"
                account.last_error = safe_error[:1000]
            if log:
                log.status = "waiting" if isinstance(exc, WBQuotaWait) else "error"
                log.error = safe_error[:2000]
                log.finished_at = utcnow()
            session.commit()
        raise
