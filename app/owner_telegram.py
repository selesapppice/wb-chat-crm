"""Owner sign-in codes sent by a Telegram bot to the owner's private chat.

The bot token is encrypted with the CRM's existing secret store and is never
returned, logged or put into an error. The CRM only calls sendMessage: it does
not read the bot's updates, does not touch its webhook and never chooses a
recipient by itself. A recipient becomes active only after the owner, signed
in, types back the code that the bot delivered to that chat.

A code is 8 random digits, valid for 5 minutes, bound to one user, one purpose
and (for changes) one browser session; only a salted scrypt hash is stored.
Requesting a new code supersedes the previous one. Each code accepts at most
5 tries and is consumed by a single conditional UPDATE under the SQLite write
lock. A failed or unconfirmed delivery never opens a sign-in.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import socket
import urllib.error
import urllib.parse
import urllib.request

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .models import OwnerCodeChallenge, OwnerTelegramFactor, User, UserAccessEvent
from .secret_store import TokenStoreError, _dpapi

CODE_DIGITS = 8
CODE_TTL = timedelta(minutes=5)
MAX_ATTEMPTS = 5
RESEND_AFTER = timedelta(seconds=30)
SEND_WINDOW = timedelta(minutes=15)
MAX_SENDS = 6
OPEN = ("sent", "uncertain")
PURPOSES = {"login": "вход в CRM", "reauth": "подтверждение изменения защиты", "bind": "подключение этого чата"}
TOKEN_RE = re.compile(r"[0-9]{5,12}:[A-Za-z0-9_-]{30,64}")
PRIVATE_RE = re.compile(r"[1-9][0-9]{4,14}")
CHANNEL_RE = re.compile(r"-100[0-9]{5,15}")
WARNING = ("Код увидит каждый, у кого есть доступ к этому чату Telegram. Telegram не подтверждает, что чат читаете "
           "только вы: используйте личный чат с отдельным ботом CRM и не добавляйте бота в группы.")
CHANNEL_WARNING = ("Коды увидят все участники канала. Telegram не подтверждает, кто его читает. "
                   "Подключайте только закрытый канал, где кроме вас никого нет.")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Delivery:
    status: str  # "sent", "failed" or "uncertain"
    reason: str = ""
    retry_after: int | None = None
    chat_type: str | None = None
    chat_id: str | None = None


class BotApiTransport:
    """sendMessage over HTTPS. Exceptions and responses are reduced to fixed codes."""

    timeout = 10

    def send(self, token: str, chat_id: str, text: str) -> Delivery:
        body = urllib.parse.urlencode({
            "chat_id": chat_id, "text": text, "protect_content": "true",
            "link_preview_options": json.dumps({"is_disabled": True}),
        }).encode("ascii")
        request = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage", data=body,
                                         method="POST", headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # nosec B310 - fixed https host
                status, raw = response.status, response.read(65536)
        except urllib.error.HTTPError as error:
            status = error.code
            try:
                raw = error.read(65536)
            except Exception:
                raw = b""
            finally:
                error.close()
        except (TimeoutError, socket.timeout):
            return Delivery("uncertain", "timeout")
        except urllib.error.URLError as error:
            timed_out = isinstance(getattr(error, "reason", None), (TimeoutError, socket.timeout))
            return Delivery("uncertain", "timeout") if timed_out else Delivery("failed", "network")
        except Exception:
            return Delivery("uncertain", "transport")
        return parse_response(status, raw, chat_id)


def parse_response(status: int, raw: bytes, chat_id: str) -> Delivery:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        data = None
    if not isinstance(data, dict):
        return Delivery("uncertain" if status >= 500 else "failed", "bad_response")
    if status == 200 and data.get("ok") is True and isinstance(data.get("result"), dict):
        chat = data["result"].get("chat") if isinstance(data["result"].get("chat"), dict) else {}
        return Delivery("sent", chat_type=str(chat.get("type") or "") or None,
                        chat_id=str(chat.get("id")) if chat.get("id") is not None else None)
    parameters = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
    retry_after = parameters.get("retry_after")
    retry_after = retry_after if isinstance(retry_after, int) and 0 < retry_after <= 86400 else None
    code = data.get("error_code") if isinstance(data.get("error_code"), int) else status
    reason = {401: "bad_token", 403: "chat_blocked", 400: "bad_chat", 404: "bad_token", 429: "rate_limited"}.get(code, "rejected")
    return Delivery("failed", reason, retry_after=retry_after)


transport = BotApiTransport()

DELIVERY_MESSAGES = {
    "bad_token": "Telegram не принял токен бота.",
    "chat_blocked": "Бот не может написать в этот чат. Откройте чат с ботом и нажмите «Старт».",
    "bad_chat": "Telegram не нашёл такой чат. Проверьте числовой ID.",
    "rate_limited": "Telegram временно ограничил отправку.",
    "wrong_chat": "Это не личный чат с ботом. Укажите свой числовой ID Telegram.",
    "timeout": "Telegram не ответил вовремя: доставка не подтверждена.",
}


def protect_token(user_id: int, token: str) -> str:
    try:
        return _dpapi(token.encode("ascii"), f"owner-telegram-v1:{user_id}", protect=True).hex()
    except (TokenStoreError, OSError, UnicodeError):
        raise HTTPException(503, "Не удалось защитить токен бота. Проверьте хранилище ключей сервера или Windows.") from None


def _token(user_id: int, ciphertext: str) -> str:
    try:
        return _dpapi(bytes.fromhex(ciphertext), f"owner-telegram-v1:{user_id}", protect=False).decode("ascii")
    except (TokenStoreError, OSError, UnicodeError, ValueError, TypeError):
        raise HTTPException(503, "Не удалось открыть токен бота. Используйте резервный код.") from None


def check_recipient(token: str, chat_id: str, kind: str, channel_ack: bool) -> None:
    if not TOKEN_RE.fullmatch(token):
        raise HTTPException(422, "Токен бота должен выглядеть как 123456789:ABC… из @BotFather")
    if kind == "private" and PRIVATE_RE.fullmatch(chat_id):
        return
    if kind == "channel" and CHANNEL_RE.fullmatch(chat_id):
        if not channel_ack:
            raise HTTPException(422, "Подтвердите, что понимаете: коды увидят все участники канала")
        return
    raise HTTPException(422, "Укажите числовой ID личного чата (или закрытого канала, начинается с -100)")


def recipient_kind(chat_id: str) -> str:
    return "channel" if chat_id.startswith("-") else "private"


def factor(db: Session, user_id: int) -> OwnerTelegramFactor | None:
    return db.get(OwnerTelegramFactor, user_id)


def _hash(challenge_id: str, user_id: int, salt: str, code: str) -> str:
    material = f"owner-code-v1:{challenge_id}:{user_id}:{code}".encode("ascii")
    return hashlib.scrypt(material, salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32).hex()


def _event(db: Session, user_id: int, action: str, actor_id: int | None = None) -> None:
    db.add(UserAccessEvent(actor_user_id=actor_id or user_id, subject_user_id=user_id, action=action))


def supersede(db: Session, user_id: int, purposes=tuple(PURPOSES)) -> None:
    db.execute(update(OwnerCodeChallenge).where(
        OwnerCodeChallenge.user_id == user_id, OwnerCodeChallenge.purpose.in_(purposes),
        OwnerCodeChallenge.status.in_(("pending", *OPEN)),
    ).values(status="superseded", resolved_at=utcnow(), pending_token_ciphertext=None))


def _limits(db: Session, user_id: int, now: datetime, purpose: str) -> int | None:
    """Seconds to wait before another code may be sent, or None."""
    row = factor(db, user_id)
    if row is not None and row.send_blocked_until and _utc(row.send_blocked_until) > now:
        return int((_utc(row.send_blocked_until) - now).total_seconds()) + 1
    recent = db.execute(select(OwnerCodeChallenge.created_at, OwnerCodeChallenge.purpose).where(
        OwnerCodeChallenge.user_id == user_id, OwnerCodeChallenge.created_at > now - SEND_WINDOW,
    ).order_by(OwnerCodeChallenge.created_at.desc())).all()
    same = [created for created, kind in recent if kind == purpose]
    if same and _utc(same[0]) > now - RESEND_AFTER:
        return int((_utc(same[0]) + RESEND_AFTER - now).total_seconds()) + 1
    if len(recent) >= MAX_SENDS:
        return int((_utc(recent[MAX_SENDS - 1][0]) + SEND_WINDOW - now).total_seconds()) + 1
    return None


@dataclass
class Issued:
    challenge_id: str
    user_id: int
    code: str
    token: str
    chat_id: str
    purpose: str


def issue(db: Session, user: User, purpose: str, *, session_hash: str | None = None,
          chat_id: str | None = None, token: str | None = None) -> Issued:
    """Create a code under the caller's write lock. The caller commits, then calls deliver()."""
    now = utcnow()
    wait = _limits(db, user.id, now, purpose)
    if wait is not None:
        raise HTTPException(429, {"code": "code_rate_limited", "retry_after": wait,
                                  "message": "Новый код можно запросить позже. Можно ввести резервный код."})
    if purpose == "bind":
        ciphertext = protect_token(user.id, token or "")
    else:
        row = factor(db, user.id)
        if row is None:
            raise HTTPException(409, "Telegram для входа не подключён")
        chat_id, ciphertext, token = row.chat_id, None, _token(user.id, row.token_ciphertext)
    supersede(db, user.id, (purpose,))
    challenge_id, salt = secrets.token_urlsafe(24), secrets.token_hex(16)
    code = f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"
    db.add(OwnerCodeChallenge(
        id=challenge_id, user_id=user.id, purpose=purpose, status="pending", salt=salt,
        code_hash=_hash(challenge_id, user.id, salt, code), attempts=0, session_hash=session_hash,
        pending_chat_id=chat_id if purpose == "bind" else None, pending_token_ciphertext=ciphertext,
        created_at=now, expires_at=now + CODE_TTL,
    ))
    return Issued(challenge_id, user.id, code, token or "", chat_id or "", purpose)


def message_text(code: str, purpose: str) -> str:
    spaced = code[:4] + " " + code[4:]
    return (f"WB CRM: код {spaced} — {PURPOSES[purpose]}. Действует 5 минут. "
            "Никому не сообщайте код. Если вы не входили в CRM, смените пароль владельца.")


def deliver(issued: Issued) -> Delivery:
    """Runs without a database lock. Never retried automatically: Bot API has no idempotency key."""
    result = transport.send(issued.token, issued.chat_id, message_text(issued.code, issued.purpose))
    if not isinstance(result, Delivery) or result.status not in {"sent", "failed", "uncertain"}:
        return Delivery("uncertain", "transport")
    if issued.purpose == "bind" and result.status == "sent":
        expected = "channel" if issued.chat_id.startswith("-") else "private"
        if result.chat_type != expected or (result.chat_id is not None and result.chat_id != issued.chat_id):
            return Delivery("failed", "wrong_chat")
    return result


def record_delivery(db: Session, issued: Issued, result: Delivery) -> None:
    """Under the write lock: only a still-pending challenge changes state."""
    now = utcnow()
    status = result.status if result.status in OPEN else "failed"
    values = {"status": status}
    if status == "failed":
        values.update(resolved_at=now, pending_token_ciphertext=None)
    db.execute(update(OwnerCodeChallenge).where(
        OwnerCodeChallenge.id == issued.challenge_id, OwnerCodeChallenge.status == "pending",
    ).values(**values))
    if result.retry_after:
        row = factor(db, issued.user_id)
        if row is not None:
            row.send_blocked_until = now + timedelta(seconds=result.retry_after)


def delivery_view(issued: Issued, result: Delivery, wait: int | None = None) -> dict:
    view = {"id": issued.challenge_id, "delivery": result.status if result.status in OPEN else "failed",
            "expires_in": int(CODE_TTL.total_seconds()), "retry_after": wait or int(RESEND_AFTER.total_seconds())}
    if result.retry_after:
        view["retry_after"] = result.retry_after
    if result.status != "sent":
        view["message"] = DELIVERY_MESSAGES.get(result.reason, "Telegram не принял сообщение.")
    return view


def open_challenge_view(db: Session, user_id: int, purpose: str, session_hash: str | None = None,
                        *, fresh: bool = True) -> dict | None:
    """The newest usable code for this attempt, so a reload does not trigger another message."""
    now = utcnow()
    row = db.scalar(select(OwnerCodeChallenge).where(
        OwnerCodeChallenge.user_id == user_id, OwnerCodeChallenge.purpose == purpose,
        OwnerCodeChallenge.status.in_(OPEN), OwnerCodeChallenge.expires_at > now,
    ).order_by(OwnerCodeChallenge.created_at.desc()).limit(1))
    if row is None or (session_hash is not None and row.session_hash != session_hash):
        return None
    if fresh and _utc(row.created_at) <= now - RESEND_AFTER:
        return None
    return {"id": row.id, "delivery": row.status, "expires_in": int((_utc(row.expires_at) - now).total_seconds()),
            "retry_after": max(0, int((_utc(row.created_at) + RESEND_AFTER - now).total_seconds()) + 1)}


def consume(db: Session, user: User, challenge_id: str, code: str, purpose: str,
            session_hash: str | None = None) -> OwnerCodeChallenge:
    """Check and consume a code. The caller holds the write lock and commits on success."""
    from .two_factor import _check_limit
    from .user_auth import clear_login_failures, record_login_failure

    key = _check_limit(user)
    now = utcnow()
    row = db.get(OwnerCodeChallenge, challenge_id) if isinstance(challenge_id, str) and len(challenge_id) <= 48 else None
    usable = (row is not None and row.user_id == user.id and row.purpose == purpose and row.status in OPEN
              and (session_hash is None or hmac.compare_digest(row.session_hash or "", session_hash)))
    if usable and _utc(row.expires_at) <= now:
        row.status, row.resolved_at, row.pending_token_ciphertext = "expired", now, None
        usable = False
    if usable:
        row.attempts += 1
        if re.fullmatch(r"[0-9]{8}", code) and hmac.compare_digest(
            _hash(row.id, user.id, row.salt, code), row.code_hash
        ):
            consumed = db.execute(update(OwnerCodeChallenge).where(
                OwnerCodeChallenge.id == row.id, OwnerCodeChallenge.status.in_(OPEN),
                OwnerCodeChallenge.expires_at > now,
            ).values(status="consumed", resolved_at=now, attempts=row.attempts).execution_options(
                synchronize_session=False)).rowcount
            if consumed == 1:
                clear_login_failures(key)
                db.refresh(row)
                return row
        elif row.attempts >= MAX_ATTEMPTS:
            row.status, row.resolved_at, row.pending_token_ciphertext = "locked", now, None
    record_login_failure(key)
    db.commit()  # Keep the spent attempt even though the request fails.
    raise HTTPException(401, "invalid_second_factor")


def new_recovery_codes(user_id: int) -> tuple[list[str], list[str]]:
    from .two_factor import _backup_hash
    codes = [secrets.token_hex(10).upper() for _ in range(8)]
    return (["-".join(c[i:i + 5] for i in range(0, 20, 5)) for c in codes], [_backup_hash(user_id, c) for c in codes])


def _recovery(row: OwnerTelegramFactor) -> list[str]:
    try:
        data = json.loads(row.recovery_json or "[]")
    except (TypeError, ValueError):
        raise HTTPException(503, "Не удалось проверить резервные коды") from None
    if not isinstance(data, list) or not all(isinstance(h, str) and re.fullmatch(r"[a-f0-9]{64}", h) for h in data):
        raise HTTPException(503, "Не удалось проверить резервные коды")
    return data


def recovery_remaining(row: OwnerTelegramFactor | None) -> int:
    return len(_recovery(row)) if row is not None else 0


def verify_second_step(db: Session, user: User, code: str | None, challenge_id: str | None, purpose: str,
                       *, owner: bool, session_hash: str | None = None) -> str:
    """Accept a Telegram code (owner only), an authenticator code or a one-time recovery code."""
    from . import two_factor
    from .user_auth import clear_login_failures, record_login_failure

    code = (code or "").strip()
    data = two_factor._read(user)
    totp = data.get("state") == "active"
    telegram = factor(db, user.id) if owner else None
    key = two_factor._check_limit(user)
    if telegram is not None and challenge_id and re.fullmatch(r"[0-9]{8}", code.replace(" ", "")):
        consume(db, user, challenge_id, code.replace(" ", ""), purpose, session_hash)
        return "telegram"
    if totp and re.fullmatch(r"[0-9]{6}", code):
        two_factor._consume(db, user, data, code)
        two_factor._save(user, data)
        return "totp"
    compact = code.replace("-", "").replace(" ", "").upper()
    if re.fullmatch(r"[A-F0-9]{20}", compact):
        digest = two_factor._backup_hash(user.id, compact)
        if totp:
            for index, saved in enumerate(data["backup"]):
                if hmac.compare_digest(digest, saved):
                    data["backup"].pop(index)
                    two_factor._save(user, data)
                    two_factor._event(db, user, "recovery_code_used")
                    clear_login_failures(key)
                    return "recovery"
        if telegram is not None:
            saved_codes = _recovery(telegram)
            for index, saved in enumerate(saved_codes):
                if hmac.compare_digest(digest, saved):
                    saved_codes.pop(index)
                    telegram.recovery_json = json.dumps(saved_codes)
                    _event(db, user.id, "recovery_code_used")
                    clear_login_failures(key)
                    return "recovery"
    record_login_failure(key)
    raise HTTPException(401, "invalid_second_factor")


def activate(db: Session, user: User, challenge: OwnerCodeChallenge) -> list[str] | None:
    """Make a confirmed recipient active. New factors get one-time recovery codes."""
    now = utcnow()
    row = factor(db, user.id)
    codes = None
    if row is None:
        codes, hashes = new_recovery_codes(user.id)
        row = OwnerTelegramFactor(user_id=user.id, recovery_json=json.dumps(hashes), activated_at=now)
        db.add(row)
        _event(db, user.id, "telegram_enabled")
    else:
        _event(db, user.id, "telegram_changed")
    row.chat_id, row.token_ciphertext = challenge.pending_chat_id, challenge.pending_token_ciphertext
    row.updated_at, row.send_blocked_until = now, None
    challenge.pending_token_ciphertext = None
    return codes


def status_view(db: Session, user: User, owner: bool) -> dict:
    from . import two_factor
    from .access_control import owner_second_factor
    row = factor(db, user.id) if owner else None
    totp = two_factor._read(user).get("state") == "active"
    return {
        "configured": row is not None,
        "recipient_kind": recipient_kind(row.chat_id) if row else None,
        "recipient_hint": ("…" + row.chat_id[-4:]) if row else None,
        "recovery_remaining": recovery_remaining(row),
        "totp_enabled": totp,
        "second_factor": owner_second_factor(db, user) if owner else totp,  # Same check as the admin gate.
        "warning": WARNING, "channel_warning": CHANNEL_WARNING,
        "requires_current_factor": totp or row is not None,
    }
