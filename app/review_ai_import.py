"""Import one ready agent reply from an explicitly selected offline snapshot of the older CRM."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import DateTime, ForeignKeyConstraint, Integer, String, Text, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from .ai_settings import DbSession
from .database import Base
from .models import Account, ReviewSnapshot, utcnow
from .review_details import review_details


router = APIRouter()
CABINETS = {"zhelezoglo", "darashina"}
READY = "черновик агента"
ACTIONS = (READY, "черновик агента: генерация", "черновик агента: сбой")
SOURCE_COLUMNS = {
    "cabinets": {"id", "код"},
    "inbox": {"id", "cabinet_id", "wb_id", "вид", "nm_id", "артикул_продавца", "текст", "raw", "оценка",
              "родитель_wb_id", "потомок_wb_id"},
    "audit_log": {"id", "cabinet_id", "когда", "сущность", "ключ", "действие", "ключ_идемпотентности", "запрос", "ответ", "успех"},
}


class ImportRefused(ValueError):
    """A safe message for the local operator; excludes source rows, SQL and paths."""


class ImportedReviewSuggestion(Base):
    __tablename__ = "imported_review_suggestions"
    __table_args__ = (ForeignKeyConstraint(["account_id", "feedback_id"],
                                         ["review_snapshots.account_id", "review_snapshots.feedback_id"], ondelete="CASCADE"),)

    account_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    feedback_id: Mapped[str] = mapped_column(String(180), primary_key=True)
    rec_id: Mapped[int] = mapped_column(Integer)
    log_id: Mapped[int] = mapped_column(Integer)
    source_recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    review_digest: Mapped[str] = mapped_column(String(64))
    suggestion_id: Mapped[str] = mapped_column(String(64))
    text: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(12))


def _digest(values):
    data = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _words(value):
    if value is not None and not isinstance(value, str):
        raise ImportRefused("В снимке неверный формат текстового поля.")
    return (value or "").strip()


def _object(raw):
    if raw is None:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ImportRefused("Запись в снимке не соответствует формату старой CRM.")
    return data


def _stamp(value):
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _content_digest(cabinet, wb_id, article, rating, text, pros, cons):
    return _digest([cabinet, wb_id, str(article) if article is not None else None, rating,
                    _words(text), _words(pros), _words(cons)])


def current_review_digest(db, row):
    current = review_details(db, [row])[row.id]
    return _content_digest(row.account_id, row.feedback_id, row.nm_id, current["rating"],
                           current["text"], current["pros"], current["cons"])


def local_database_file(snapshot):
    path = Path(snapshot)
    if str(snapshot).replace("\\", "/").startswith("//") or str(snapshot).lower().startswith("file:"):
        raise ImportRefused("Выберите локальный файл-копию SQLite.")
    path = path.absolute()
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            raise ImportRefused("Сетевые диски не поддерживаются.")
    elif sys.platform.startswith("linux"):
        # A mounted NFS/SMB/SSH share has an ordinary absolute Unix path. Check its
        # owning mount before touching the supplied file, including automounts.
        fs_type = None
        depth = -1
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            left, right = line.split(" - ", 1)
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), left.split()[4]))
            if (path == mount or mount in path.parents) and len(mount.parts) > depth:
                depth, fs_type = len(mount.parts), right.split()[0]
        if fs_type is None or fs_type in {"nfs", "nfs4", "cifs", "smb3", "smbfs", "9p", "ceph", "autofs", "afs"} or fs_type.startswith("fuse"):
            raise ImportRefused("Выберите снимок на локальном диске.")
    for item in [*reversed(path.parents), path]:
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            raise ImportRefused("Путь к снимку должен обходиться без ссылок.")
    if not path.is_file():
        raise ImportRefused("Указанный файл базы не найден.")
    return path


def _snapshot_file(snapshot):
    path = local_database_file(snapshot)
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ImportRefused("Нужна завершённая отдельная SQLite-копия без открытого журнала.")
    return path


def _read_row(snapshot, cabinet, wb_id, rec_id):
    path = _snapshot_file(snapshot)
    before = path.stat()
    with path.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\0":
            raise ImportRefused("Выберите файл SQLite.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * 1024 * 1024)
        deadline = time.monotonic() + 5
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 5000)
        tables = {r["name"] for r in db.execute("PRAGMA main.table_list") if r["type"] == "table"}
        for table, expected in SOURCE_COLUMNS.items():
            columns = {r["name"]: r for r in db.execute(f"PRAGMA main.table_xinfo({table})") if not r["hidden"]} if table in tables else {}
            if not expected <= columns.keys() or columns["id"]["pk"] != 1 or columns["id"]["type"].upper() != "INTEGER":
                raise ImportRefused("В снимке не найдена штатная схема отзывов и журнала старой CRM.")
        if len(db.execute("SELECT id FROM main.cabinets WHERE код COLLATE BINARY=? LIMIT 2", (cabinet,)).fetchall()) != 1:
            raise ImportRefused("Код кабинета отсутствует в снимке или не является уникальным.")
        # Match all identities, including the old local record ID. A reused WB ID in another
        # cabinet and an identically numbered question cannot contribute a ready reply.
        matches = db.execute("""SELECT i.id, i.cabinet_id, i.nm_id, i.артикул_продавца, i.текст, i.raw, i.оценка,
                      i.родитель_wb_id, i.потомок_wb_id
               FROM main.inbox i JOIN main.cabinets c ON c.id=i.cabinet_id
               WHERE c.код COLLATE BINARY=? AND i.wb_id COLLATE BINARY=? AND i.вид COLLATE BINARY='feedback'
               LIMIT 2""", (cabinet, wb_id)).fetchall()
        if len(matches) != 1 or matches[0]["id"] != rec_id:
            raise ImportRefused("Кабинет, WB ID и номер записи отзыва не совпали в снимке.")
        review = matches[0]
        log = db.execute("""SELECT id, когда, действие, запрос, ответ, успех, ключ_идемпотентности
               FROM main.audit_log WHERE cabinet_id=? AND ключ COLLATE BINARY=? AND сущность COLLATE BINARY='inbox'
               AND действие COLLATE BINARY IN (?,?,?) ORDER BY когда DESC, id DESC LIMIT 1""",
                         (review["cabinet_id"], wb_id, *ACTIONS)).fetchone()
        if log is not None and len(db.execute("""SELECT id FROM main.audit_log
                WHERE ключ_идемпотентности COLLATE BINARY=? LIMIT 2""", (log["ключ_идемпотентности"],)).fetchall()) != 1:
            raise ImportRefused("Ключ запроса AI-черновика отсутствует или не является уникальным.")
    after = _snapshot_file(path).stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ImportRefused("Снимок изменился во время чтения.")
    if log is None or not _words(log["ключ_идемпотентности"]):
        raise ImportRefused("Для этого отзыва в снимке нет записи запроса AI-черновика.")
    return review, log


def _candidate(snapshot, cabinet, wb_id, rec_id):
    review, log = _read_row(snapshot, cabinet, wb_id, rec_id)
    raw = _object(review["raw"])
    text, pros, cons = (_words(value) for value in (review["текст"], raw.get("pros"), raw.get("cons")))
    extras = " · ".join(f"{key}: {value}" for key, value in (("Достоинства", pros), ("Недостатки", cons)) if value)
    full = "\n".join(part for part in (text, extras) if part)
    # Keep both digests compatible with crm/актуальные_ответы.source and crm/телеграм_жалобы.digest.
    version = _digest(["public-answer-source-v1", review["cabinet_id"], cabinet, wb_id, "feedback", review["nm_id"],
                       review["артикул_продавца"], full, review["оценка"], review["родитель_wb_id"], review["потомок_wb_id"]])
    state, answer = "unavailable", None
    if log["действие"] == READY and log["успех"] == 1 and _object(log["запрос"]).get("review_version") == version:
        answer = _words(_object(log["ответ"]).get("текст"))
        if not 1 <= len(answer) <= 5000 or any(ord(c) < 32 and c not in "\r\n\t" for c in answer):
            raise ImportRefused("У сохранённого ответа некорректный текст.")
        state = "ready"
    elif log["действие"] == ACTIONS[1]:
        state = "pending"
    digest = _content_digest(cabinet, wb_id, review["nm_id"], review["оценка"], text, pros, cons)
    recorded = _stamp(log["когда"])
    return dict(account_id=cabinet, feedback_id=wb_id, rec_id=rec_id, log_id=log["id"],
                source_recorded_at=recorded, imported_at=utcnow(), review_digest=digest,
                suggestion_id=_digest([cabinet, wb_id, rec_id, log["id"], log["ключ_идемпотентности"],
                                       recorded.isoformat(), version, answer, state]), text=answer, state=state)


def _target(db, cabinet, wb_id):
    return db.scalar(select(ReviewSnapshot).join(Account, Account.id == ReviewSnapshot.account_id).where(
        Account.id == cabinet, Account.enabled.is_(True), ReviewSnapshot.feedback_id == wb_id))


def import_review_suggestion(db: Session, snapshot: Path, account_id: str, feedback_id: str, rec_id: int) -> dict:
    if account_id not in CABINETS or not 1 <= len(feedback_id) <= 180 or type(rec_id) is not int or rec_id < 1:
        raise ImportRefused("Укажите кабинет, WB ID отзыва и положительный номер записи старой CRM.")
    try:
        candidate = _candidate(snapshot, account_id, feedback_id, rec_id)
    except ImportRefused:
        raise
    except (OSError, sqlite3.Error, TypeError, ValueError, UnicodeError, RecursionError, AttributeError) as exc:
        raise ImportRefused("Не удалось прочитать совместимую автономную SQLite-копию.") from exc
    target = _target(db, account_id, feedback_id)
    if target is None or current_review_digest(db, target) != candidate["review_digest"]:
        raise ImportRefused("Отзыв этого кабинета отсутствует в CRM или его содержание изменилось.")
    previous = db.get(ImportedReviewSuggestion, (account_id, feedback_id), populate_existing=True)
    if previous and previous.suggestion_id == candidate["suggestion_id"]:
        return {"state": previous.state, "suggestion_id": previous.suggestion_id}
    table = ImportedReviewSuggestion.__table__
    statement = insert(table).values(**candidate)
    e, c = statement.excluded, table.c
    newer = (e.source_recorded_at > c.source_recorded_at) | (
        (e.source_recorded_at == c.source_recorded_at) & (e.log_id > c.log_id))
    finishes = (e.log_id == c.log_id) & (e.source_recorded_at == c.source_recorded_at) & (
        c.state == "pending") & (e.state != "pending")
    db.execute(statement.on_conflict_do_update(index_elements=[c.account_id, c.feedback_id],
               set_={column: getattr(e, column) for column in candidate if column not in ("account_id", "feedback_id")},
               where=(c.rec_id == e.rec_id) & (newer | finishes)))
    saved = db.get(ImportedReviewSuggestion, (account_id, feedback_id), populate_existing=True)
    if saved.suggestion_id != candidate["suggestion_id"]:
        db.rollback()
        raise ImportRefused("В CRM уже есть более свежая или отличающаяся запись для этого отзыва.")
    db.commit()
    return {"state": candidate["state"], "suggestion_id": candidate["suggestion_id"]}


@router.get("/api/workspace/reviews/{account_id}/{feedback_id}/ai-suggestion")
def review_ai_suggestion(account_id: str, feedback_id: str, request: Request, db: DbSession):
    principal = getattr(request.state, "auth_user", None)
    if principal is None or not principal.can("reviews"):
        raise HTTPException(403, "Нет доступа к разделу «Отзывы».")
    row = _target(db, account_id, feedback_id) if account_id in CABINETS else None
    if row is None:
        raise HTTPException(404, "Отзыв этого кабинета не найден.")
    saved = db.get(ImportedReviewSuggestion, (account_id, feedback_id))
    if saved is None or saved.state != "ready" or not saved.text or saved.review_digest != current_review_digest(db, row):
        return {"suggestion": None}
    return {"suggestion": {"source": "external_crm_snapshot", "suggestion_id": saved.suggestion_id,
                           "rec_id": saved.rec_id, "text": saved.text, "generated_at": None,
                           "source_recorded_at": _stamp(saved.source_recorded_at), "imported_at": _stamp(saved.imported_at)}}
