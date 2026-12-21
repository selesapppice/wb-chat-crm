"""Additional server-side, account-scoped gate for external WB writes."""
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import CabinetReadActivation, CabinetReadBinding, CabinetWritePermission

WriteKind = Literal["chat", "review", "question", "return"]
WRITE_KINDS = ("chat", "review", "question", "return")


def allowed(db: Session, settings, account_id: str, kind: WriteKind) -> bool:
    activation = db.get(CabinetReadActivation, account_id)
    if activation and activation.enabled:
        return False
    if not getattr(settings, "public_origin", ""):
        # Keep the existing local pilots. Onboarding a new official reader must
        # never inherit a notebook-wide switch that allows real WB writes.
        return account_id in ("zhelezoglo", "darashina") and db.get(CabinetReadBinding, account_id) is None
    return db.scalar(select(CabinetWritePermission.enabled).where(
        CabinetWritePermission.account_id == account_id,
        CabinetWritePermission.kind == kind,
    )) is True


def require_allowed(db: Session, settings, account_id: str, kind: WriteKind) -> None:
    if not allowed(db, settings, account_id, kind):
        raise HTTPException(403, "Это действие WB выключено для выбранного кабинета")
