"""One-time credential for the first local administrator. Never served as a file."""

from pathlib import Path
import secrets


def credential_path(database: Path | None) -> Path:
    if database is None:
        raise RuntimeError("Для первого входа нужна локальная база CRM")
    return database.with_name(database.stem + ".first-login.txt")


def prepare_first_access(database: Path | None) -> None:
    path = credential_path(database)
    try:
        with path.open("x", encoding="utf-8-sig") as handle:
            handle.write("Логин: admin\nОдноразовый пароль: " + secrets.token_urlsafe(21) + "\n")
    except FileExistsError:
        pass  # A restart must not invalidate the owner's first password.


def check_first_access(database: Path | None, login: str, password: str) -> bool:
    if login.strip().casefold() != "admin":
        return False
    try:
        rows = credential_path(database).read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError, RuntimeError):
        return False
    if len(rows) != 2 or rows[0] != "Логин: admin" or not rows[1].startswith("Одноразовый пароль: "):
        return False
    expected = rows[1].removeprefix("Одноразовый пароль: ")
    return len(expected) == 28 and secrets.compare_digest(password.encode(), expected.encode())
