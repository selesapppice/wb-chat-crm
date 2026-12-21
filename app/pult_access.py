"""Use the CRM session on every pult request, including reads of cached data."""
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from .database import Base
from .user_auth import Principal

PultCapability = Literal["analytics.view", "analytics.export", "ai.prepare"]
CAPABILITIES = ("analytics.view", "analytics.export", "ai.prepare")


class UserPultGrant(Base):
    __tablename__ = "user_pult_grants"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    capability: Mapped[str] = mapped_column(String(32), primary_key=True)


class GrantUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected: set[PultCapability] = Field(max_length=3)
    granted: set[PultCapability] = Field(max_length=3)


def grants_for(db: Session, user_id: int) -> set[str]:
    return set(db.scalars(select(UserPultGrant.capability).where(UserPultGrant.user_id == user_id)))


def pult_access_allowed(request: Request, capability: PultCapability) -> bool:
    principal = getattr(request.state, "auth_user", None)
    if (capability == "analytics.view" and principal is not None and callable(getattr(principal, "can", None))
            and principal.can("read_only") and principal.can("analytics")):
        return True
    if principal is None or principal.role not in {"manager", "employee"} or capability not in CAPABILITIES:
        return False
    if principal.is_owner:
        return True
    if capability.startswith("analytics.") and not principal.can("analytics"):
        return False
    if capability == "analytics.export" and not principal.can("exports"):
        return False
    if capability == "ai.prepare" and (principal.can("read_only") or not any(
            principal.can(section) for section in ("chats", "questions", "reviews"))):
        return False
    return capability in getattr(request.state, "pult_grants", ())


def require_pult_access(request: Request, capability: PultCapability) -> Principal:
    if getattr(request.state, "auth_user", None) is None:
        raise HTTPException(401, "Войдите в CRM.")
    if not pult_access_allowed(request, capability):
        raise HTTPException(403, "Недостаточно прав для этого действия в пульте.")
    return request.state.auth_user
