"""Assigning the CRM owner on an existing installation.

The owner is never chosen by login name or by being the only manager. On an
installation without an owner, an operator explicitly creates a one-time code
in a private server terminal. Only its hash is stored next to the database.
A signed-in user who knows that code and re-enters their password becomes the owner.
Handing ownership over, or recovering it after losing both the second step and
the recovery codes, uses a short-lived transfer file created on the server:

    python -m app.owner_access transfer

No password is reset and no other account changes its permissions.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re
import secrets
import sys

HEADER = "Назначение владельца CRM"
TRANSFER_TTL = timedelta(minutes=30)


def claim_path(database: Path | None) -> Path:
    if database is None:
        raise RuntimeError("Для назначения владельца нужна локальная база CRM")
    return database.with_name(database.stem + ".owner-claim.txt")


def _write(path: Path, mode: str, expires: datetime | None, *, replace: bool) -> str:
    code = secrets.token_urlsafe(24)
    digest = hashlib.sha256(code.encode("ascii")).hexdigest()
    lines = [HEADER, "Хеш: " + digest, "Режим: " + mode,
             "Действует до: " + (expires.isoformat(timespec="seconds") if expires else "до назначения")]
    if replace:
        path.unlink(missing_ok=True)
    with path.open("x", encoding="utf-8-sig") as handle:
        handle.write("\n".join(lines) + "\n")
    return code


def issue_initial(database: Path | None, now: datetime | None = None) -> tuple[Path, datetime, str]:
    expires = (now or datetime.now(timezone.utc)) + TRANSFER_TTL
    path = claim_path(database)
    return path, expires, _write(path, "первичное", expires, replace=True)


def issue_transfer(database: Path | None, now: datetime | None = None) -> tuple[Path, datetime, str]:
    expires = (now or datetime.now(timezone.utc)) + TRANSFER_TTL
    path = claim_path(database)
    return path, expires, _write(path, "передача", expires, replace=True)


def read_claim(database: Path | None, code: str, now: datetime | None = None) -> str | None:
    """'initial' or 'transfer' for a matching unexpired file; otherwise None."""
    try:
        rows = claim_path(database).read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError, RuntimeError):
        return None
    if len(rows) != 4 or rows[0] != HEADER or not rows[1].startswith("Хеш: "):
        return None
    expected = rows[1].removeprefix("Хеш: ")
    candidate = hashlib.sha256(code.strip().encode("utf-8")).hexdigest()
    if not re.fullmatch(r"[a-f0-9]{64}", expected) or not secrets.compare_digest(candidate, expected):
        return None
    mode = {"Режим: первичное": "initial", "Режим: передача": "transfer"}.get(rows[2])
    if mode in ("initial", "transfer"):
        try:
            expires = datetime.fromisoformat(rows[3].removeprefix("Действует до: "))
        except ValueError:
            return None
        return mode if expires.tzinfo and expires > (now or datetime.now(timezone.utc)) else None
    return None


def discard_claim(database: Path | None) -> None:
    try:
        claim_path(database).unlink(missing_ok=True)
    except (OSError, RuntimeError):
        pass


def main(argv: list[str]) -> int:
    if argv not in (["initial"], ["transfer"]):
        print("Использование: python -m app.owner_access initial|transfer")
        return 2
    from .config import get_settings
    from .local_backup import sqlite_database_path
    database = sqlite_database_path(get_settings().database_url)
    if database is None or not database.is_file():
        print("Рабочая база CRM не найдена")
        return 1
    path, expires, code = (issue_initial(database) if argv == ["initial"] else issue_transfer(database))
    print(f"Одноразовый код: {code}")
    print(f"Действует до {expires:%Y-%m-%d %H:%M} UTC. В {path} сохранён только хеш.")
    print("Войдите в CRM нужной учётной записью и введите код на странице «Учётные записи» (/users).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
