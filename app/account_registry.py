"""Scope legacy cabinet selections and local manager registrations in the same query."""
from __future__ import annotations

import json
import re
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .models import Account, CabinetReadActivation, CabinetReadBinding, CabinetRegistration, CabinetWritePermission, InternalWbAccountBinding
from .wb_token_identity import TokenIdentityError


ACCOUNT_SPECS = (
    ("zhelezoglo", "Кабинет 1", "WB_TOKEN_ZHELEZOGLO"),
    ("darashina", "Кабинет 2", "WB_TOKEN_DARASHINA"),
    ("pobeda", "Кабинет 3", "WB_TOKEN_POBEDA"),
)
LEGACY_ACCOUNT_IDS = tuple(key for key, _, _ in ACCOUNT_SPECS)
LEGACY_DISPLAY_NAMES = {key: label for key, label, _ in ACCOUNT_SPECS}


def registered_account_id(supplier_id: UUID) -> str:
    return "wb_" + supplier_id.hex


def current_browser_profile(reg: CabinetRegistration, paired_sid: str | None) -> bool:
    return bool(reg.adspower_profile_id and reg.supplier_id == paired_sid
                and reg.confirmed_profile_version == reg.adspower_profile_version)


def expected_supplier_id(db: Session, account_id: str) -> str | None:
    registered = db.scalar(select(CabinetRegistration.supplier_id).where(CabinetRegistration.account_id == account_id))
    paired = db.scalar(select(InternalWbAccountBinding.supplier_id).where(InternalWbAccountBinding.account_id == account_id))
    if registered and paired and registered != paired:
        raise TokenIdentityError("wb_token_other_cabinet")
    return registered or paired


def official_supplier_id(db: Session, account_id: str) -> str | None:
    expected = expected_supplier_id(db, account_id)
    record = db.get(CabinetReadBinding, account_id)
    if record and expected and record.supplier_id != expected:
        raise TokenIdentityError("wb_token_other_cabinet")
    return record.supplier_id if record else expected


def other_supplier_owner(db: Session, account_id: str, supplier_id: str) -> bool:
    for model in (CabinetRegistration, CabinetReadBinding, InternalWbAccountBinding):
        if db.scalar(select(model.account_id).where(model.supplier_id == supplier_id, model.account_id != account_id)):
            return True
    return False


def reserve_registry_write(db: Session) -> None:
    # Registrations and browser bindings have independent provenance, but a SID
    # can belong to only one CRM account across both tables and the token store.
    conn = db.connection()
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")


def valid_token_account_id(account_id: str) -> bool:
    return account_id in LEGACY_ACCOUNT_IDS or bool(re.fullmatch(r"wb_[0-9a-f]{32}", account_id))


@dataclass(frozen=True)
class ViewerAccounts:
    ids: tuple[str, ...]
    read_only: bool


viewer_accounts: ContextVar[ViewerAccounts | None] = ContextVar("viewer_accounts", default=None)


def set_viewer_accounts(raw: str | None, *, read_only: bool = False):
    """For editable profiles this is a preference. A restricted viewer may not widen analytics."""
    try:
        saved = json.loads(raw) if raw is not None else None
    except ValueError:
        saved = []
    ids = tuple(key for key in saved if isinstance(key, str)) if isinstance(saved, list) else ()
    if saved is None or (not ids and not read_only):
        return viewer_accounts.set(None)
    return viewer_accounts.set(ViewerAccounts(ids, read_only))


def narrow_all(ids):
    """«Все» учитывает личный набор. Скрытые ИП не подставляются при пустой выборке наблюдателя."""
    chosen = viewer_accounts.get()
    available = list(ids)
    if chosen is None:
        return available
    kept = [key for key in available if key in chosen.ids]
    return kept if chosen.read_only else (kept or available)


def analytics_account_ids(db: Session, account_id: str, seed_ids=None) -> list[str]:
    """Only analytics accepts CSV. Validate the complete selection before any cache lookup."""
    if seed_ids is None:
        from .config import get_settings
        seed_ids = get_settings().active_account_ids
    if not isinstance(account_id, str) or not 1 <= len(account_id) <= 50 * 41 - 1:
        raise HTTPException(422, "Некорректный список кабинетов")
    if account_id == "all":
        return narrow_all(enabled_account_ids(db, seed_ids))
    selected = account_id.split(",")
    if (len(selected) > 50 or len(set(selected)) != len(selected)
            or any(key == "all" or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", key) for key in selected)):
        raise HTTPException(422, "Некорректный список кабинетов")
    enabled = enabled_account_ids(db, seed_ids)
    chosen = viewer_accounts.get()
    allowed = chosen.ids if chosen and chosen.read_only else enabled
    if any(key not in enabled or key not in allowed for key in selected):
        raise HTTPException(404, "Кабинет не найден или отключён")
    return selected


def analytics_scope_label(account_id: str, names: dict[str, str], all_label: str) -> str:
    if account_id == "all":
        return ", ".join(names.values()) if viewer_accounts.get() and names else all_label
    return ", ".join(names[key] for key in account_id.split(","))


def enabled_account_filter(seed_ids):
    return and_(Account.enabled.is_(True), or_(
        Account.id.in_(tuple(seed_ids)),
        Account.id.in_(select(CabinetRegistration.account_id)),
        Account.id.in_(select(CabinetReadActivation.account_id).where(CabinetReadActivation.enabled.is_(True))),
    ))


def enabled_account_ids(db: Session, seed_ids) -> tuple[str, ...]:
    return tuple(db.scalars(select(Account.id).where(enabled_account_filter(seed_ids)).order_by(Account.id)))


def pilot_reader_scope(db: Session, seed_ids) -> bool:
    """Keep the original single pilot, ignoring only unrelated read-only additions."""
    pilot = "zhelezoglo"
    if tuple(seed_ids) != (pilot,):
        return False
    enabled = set(enabled_account_ids(db, seed_ids))
    if pilot not in enabled:
        return False
    extras = enabled - {pilot}
    if not extras:
        return True
    if db.scalar(select(CabinetWritePermission.account_id).where(
            CabinetWritePermission.account_id.in_(extras), CabinetWritePermission.enabled.is_(True))):
        return False
    for key in extras:
        if key in LEGACY_ACCOUNT_IDS:
            activation = db.get(CabinetReadActivation, key)
            if not activation or not activation.enabled or not db.get(CabinetReadBinding, key):
                return False
        else:
            reg = db.get(CabinetRegistration, key)
            paired = db.scalar(select(InternalWbAccountBinding.id).where(InternalWbAccountBinding.account_id == key))
            if not reg or reg.adspower_profile_id or paired is not None:
                return False
    return True


def is_enabled_account(db: Session, account_id: str, seed_ids) -> bool:
    return db.scalar(select(Account.id).where(Account.id == account_id, enabled_account_filter(seed_ids))) is not None


def paired_supplier_id(db: Session, account_id: str) -> str | None:
    """External writes require an independent session binding, including after registration."""
    pair = db.execute(select(InternalWbAccountBinding.supplier_id, CabinetRegistration)
                      .select_from(InternalWbAccountBinding)
                      .outerjoin(CabinetRegistration, CabinetRegistration.account_id == InternalWbAccountBinding.account_id)
                      .where(InternalWbAccountBinding.account_id == account_id)).one_or_none()
    if pair is None:
        return None
    paired, registered = pair
    if registered and registered.supplier_id != paired:
        raise TokenIdentityError("wb_token_other_cabinet")
    if registered and not current_browser_profile(registered, paired):
        return None
    if not registered and account_id not in LEGACY_ACCOUNT_IDS:
        return None
    return paired
