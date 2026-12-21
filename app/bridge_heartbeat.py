"""Local service signals from the separately authenticated AdsPower bridge."""

from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .models import Account, InfrastructureIncident, InternalWbAccountBinding, InternalWbBridgeSession, utcnow


INTERVAL_SECONDS = 30
TIMEOUT_SECONDS = 120
TIMEOUT = timedelta(seconds=TIMEOUT_SECONDS)
LABELS = {
    "disabled": "Пассивный сбор выключен",
    "unbound": "Кабинет ещё не подтверждён",
    "not_received": "Сигнал связи ещё не получен",
    "online": "Мост на связи",
    "detached": "Мост завершил подключение",
    "stale": "Сигнал связи от моста просрочен",
}


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str = Field(min_length=1, max_length=80)
    supplier_id: str = Field(min_length=1, max_length=120)
    profile_version: int | None = Field(default=None, ge=0)
    session_id: UUID
    sequence: int = Field(strict=True, ge=0, le=2**63 - 1)
    state: Literal["attached", "detached"] = "attached"


class UnconfirmedBinding(ValueError):
    pass


class ReconnectRequired(ValueError):
    pass


def heartbeat_condition(account_id: str) -> str:
    return f"heartbeat:{account_id}:adspower_f12"


def record_heartbeat(db: Session, body: Heartbeat, active_accounts: tuple[str, ...]) -> bool:
    binding = InternalWbAccountBinding
    binding_id = db.scalar(select(binding.id).join(Account, Account.id == binding.account_id).where(
        binding.account_id == body.account_id, binding.supplier_id == body.supplier_id.strip().lower(),
        Account.enabled.is_(True), Account.id.in_(active_accounts)))
    if binding_id is None:
        raise UnconfirmedBinding()

    row = InternalWbBridgeSession
    now = utcnow()
    session_id = str(body.session_id)
    if body.sequence == 0:
        if body.state == "detached":
            raise ReconnectRequired()
        statement = insert(row).values(binding_id=binding_id, session_id=session_id, sequence=0,
                                       connected_at=now, last_heartbeat_at=now).on_conflict_do_nothing(
                                           index_elements=[row.binding_id, row.session_id])
    else:
        # A delayed concurrent request cannot move the sequence or the server timestamps backwards.
        stamp = case((row.last_heartbeat_at > now, row.last_heartbeat_at), else_=now)
        values = {"detached_at": stamp} if body.state == "detached" else {"last_heartbeat_at": stamp}
        statement = update(row).where(row.binding_id == binding_id, row.session_id == session_id,
                                      row.sequence < body.sequence, row.detached_at.is_(None), row.invalidated_at.is_(None),
                                      row.last_heartbeat_at >= now - TIMEOUT).values(
                                          sequence=body.sequence, **values).execution_options(synchronize_session=False)
    accepted = bool(db.execute(statement).rowcount)
    if not accepted:
        previous = db.get(row, (binding_id, session_id), populate_existing=True)
        if previous is None or previous.invalidated_at or body.sequence > previous.sequence:
            raise ReconnectRequired()
    elif body.sequence == 0:
        # A reconnection can begin and expire between two monitor passes. Close the prior episode
        # at the first positive evidence so the next interruption has its own identity.
        db.execute(update(InfrastructureIncident).where(
            InfrastructureIncident.open_key == heartbeat_condition(body.account_id),
            InfrastructureIncident.last_seen_at <= now).values(open_key=None, resolved_at=now))
    db.commit()
    return accepted


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def heartbeat_view(db: Session, binding_id: int | None, enabled: bool, now: datetime) -> dict:
    row = InternalWbBridgeSession
    latest = latest_open = detached = None
    if binding_id is not None:
        latest, latest_open, detached = map(_utc, db.execute(select(
            func.max(row.last_heartbeat_at), func.max(case((row.detached_at.is_(None), row.last_heartbeat_at))),
            func.max(row.detached_at)).where(row.binding_id == binding_id, row.invalidated_at.is_(None))).one())
    expires = latest_open + TIMEOUT if latest_open else None
    if not enabled:
        status = "disabled"
    elif binding_id is None:
        status = "unbound"
    elif latest is None:
        status = "not_received"
    elif expires and now <= expires:
        status = "online"
    elif detached and (expires is None or detached >= expires):
        status = "detached"
    else:
        status = "stale"
    return {"heartbeat_status": status, "heartbeat_label": LABELS[status],
            "last_heartbeat_at": latest.isoformat() if latest else None,
            "heartbeat_stale_at": expires.isoformat() if status == "stale" else None,
            "heartbeat_timeout_seconds": TIMEOUT_SECONDS}
