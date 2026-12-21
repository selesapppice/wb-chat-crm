"""Display-only cabinet directory. Never use a display name to grant access."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Account


def cabinet_directory(db: Session, configured: dict[str, str]) -> list[tuple[str, str]]:
    """Prefer the local reference list. Otherwise show enabled CRM accounts."""
    entries = [(code.strip(), name.strip()) for code, name in configured.items()
               if code.strip() and name.strip()]
    if entries:
        return entries
    return [(code, name) for code, name in db.execute(
        select(Account.id, Account.name).where(Account.enabled.is_(True)).order_by(Account.name, Account.id)
    )]
