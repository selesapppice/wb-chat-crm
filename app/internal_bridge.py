from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .account_registry import other_supplier_owner, reserve_registry_write
from .models import CabinetReadBinding
from .internal_adapters import CATALOG_CAPTURES, QUESTIONS_PATH, SELLER_REVIEWS_HOST, apply_internal_observation
from .order_feed_adapter import project_order_feed
from .models import (
    Account, CabinetRegistration,
    InternalWbAccountBinding,
    InternalWbEndpointSchema,
    InternalWbObservation,
    utcnow,
)

SECRET_KEYS = re.compile(
    r"(token|cookie|authorize|authorization|wb-seller-lk|seller-lk|root-version|password|secret)",
    re.I,
)
PERSONAL_KEYS = re.compile(r"(phone|email|address|fio|full.?name|user.?name|buyer.?name|buyer.?id|user.?id|client.?id)", re.I)
ORDER_FEED_HOST = "seller-content.wildberries.ru"
ORDER_FEED_PATH = "/ns/orders-api/content-analytics/api/v1/order-feed/orders"
CONFIRMED_PASSIVE_POST_ENDPOINTS = {
    ("seller.wildberries.ru", "/ns/api/suppliers-product-checking/api/v3/claims/getClaimIDs"),
    ("seller.wildberries.ru", "/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects"),
    (ORDER_FEED_HOST, ORDER_FEED_PATH),
}


class BridgeError(ValueError):
    pass


def purge_observations(session: Session, *, retention_days: int, account_id: str | None = None, commit: bool = True) -> int:
    """Удаляет только очищенные discovery-response, не затрагивая бизнес-кеш CRM."""
    days = max(1, min(int(retention_days), 3650))
    cutoff = utcnow() - timedelta(days=days)
    statement = delete(InternalWbObservation).where(InternalWbObservation.observed_at < cutoff)
    if account_id:
        statement = statement.where(InternalWbObservation.account_id == account_id)
    result = session.execute(statement)
    if commit:
        session.commit()
    return int(result.rowcount or 0)


def clear_observations(session: Session, *, account_id: str | None = None) -> int:
    """Ручная очистка диагностического сырья; привязки SID и бизнес-данные остаются."""
    statement = delete(InternalWbObservation)
    if account_id:
        statement = statement.where(InternalWbObservation.account_id == account_id)
    result = session.execute(statement)
    session.commit()
    return int(result.rowcount or 0)


def sanitize(value: Any, *, depth: int = 0) -> Any:
    if depth > 12:
        return "[max-depth]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)[:200]
            if SECRET_KEYS.search(name):
                result[name] = "[redacted]"
            elif PERSONAL_KEYS.search(name):
                result[name] = "[personal-data-redacted]"
            else:
                result[name] = sanitize(item, depth=depth + 1)
        return result
    if isinstance(value, list):
        return [sanitize(item, depth=depth + 1) for item in value[:1000]]
    if isinstance(value, str):
        if len(value) > 20_000:
            return value[:20_000] + "[truncated]"
        if re.match(r"^Bearer\s+", value, re.I) or value.count(".") == 2 and len(value) > 80:
            return "[redacted]"
        return value
    return value if value is None or isinstance(value, (bool, int, float)) else str(value)


def _feed_period(body: Any) -> dict[str, str]:
    period = body.get("currentPeriod") if isinstance(body, dict) else None
    if not isinstance(period, dict):
        return {}
    result = {}
    for source, target in (("start", "period_start"), ("end", "period_end")):
        value = period.get(source)
        if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|T)", value):
            continue
        try:
            result[target] = date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            pass
    return result


def top_keys(value: Any) -> list[str]:
    if isinstance(value, dict):
        return sorted(str(key)[:200] for key in value)[:300]
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return sorted(str(key)[:200] for key in value[0])[:300]
    return []


def pair(session: Session, account_id: str, supplier_id: str) -> InternalWbAccountBinding:
    reserve_registry_write(session)
    account = session.get(Account, account_id)
    if account is None or not account.enabled:
        raise BridgeError("unknown_account")
    supplier_id = supplier_id.strip().lower()
    if not supplier_id or len(supplier_id) > 120:
        raise BridgeError("invalid_supplier_id")
    registration = session.get(CabinetRegistration, account_id)
    if registration and registration.supplier_id != supplier_id:
        raise BridgeError("registered_supplier_mismatch")
    read_identity = session.get(CabinetReadBinding, account_id)
    if read_identity and read_identity.supplier_id != supplier_id:
        raise BridgeError("registered_supplier_mismatch")
    if other_supplier_owner(session, account_id, supplier_id):
        raise BridgeError("supplier_already_paired")
    binding = session.scalar(
        select(InternalWbAccountBinding).where(InternalWbAccountBinding.account_id == account_id)
    )
    if binding and binding.supplier_id != supplier_id:
        raise BridgeError("account_pairing_immutable")
    if binding is None:
        binding = InternalWbAccountBinding(account_id=account_id, supplier_id=supplier_id)
        session.add(binding)
    session.commit()
    return binding


def ingest(session: Session, payload: dict[str, Any], *, allowed_hosts: set[str], max_bytes: int) -> tuple[bool, int]:
    account_id = str(payload.get("account_id") or "")
    supplier_id = str(payload.get("supplier_id") or "").strip().lower()
    request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
    host = str(request.get("host") or "").lower()
    path = str(request.get("path") or "")
    method = str(request.get("method") or "GET").upper()
    passive = payload.get("passive_observation") is True
    if method != "GET" and not (method == "POST" and passive and (host, path) in CONFIRMED_PASSIVE_POST_ENDPOINTS):
        raise BridgeError("read_only_observation_required")
    if host not in allowed_hosts or not path.startswith("/") or len(path) > 500:
        raise BridgeError("request_not_allowlisted")
    binding = session.scalar(
        select(InternalWbAccountBinding).where(
            InternalWbAccountBinding.account_id == account_id,
            InternalWbAccountBinding.supplier_id == supplier_id,
        )
    )
    if binding is None:
        raise BridgeError("unpaired_supplier")
    account = session.get(Account, account_id)
    registration = session.get(CabinetRegistration, account_id)
    if not account or not account.enabled or (registration and registration.supplier_id != supplier_id):
        raise BridgeError("unpaired_supplier")
    is_order_feed = (host, path) == (ORDER_FEED_HOST, ORDER_FEED_PATH)
    if is_order_feed:
        # Persist only the verified projection; the raw feed can contain
        # destination/location details and an opaque account cursor.
        cleaned = {"order_feed_projection": project_order_feed(payload.get("response"))}
        cleaned_request = {"passive_observation": passive, **_feed_period(request.get("safe_body"))}
    else:
        cleaned = sanitize(payload.get("response"))
        if host == SELLER_REVIEWS_HOST and path == QUESTIONS_PATH and isinstance(cleaned, dict):
            # A field of the same name in WB JSON is not evidence from a visible row.
            cleaned.pop("_crm_question_rows", None)
            if method == "GET" and payload.get("source_key") == "questions_internal" and payload.get("question_indicators"):
                cleaned["_crm_question_rows"] = sanitize(payload["question_indicators"])
        cleaned_request = sanitize({
            "safe_query": request.get("safe_query") if isinstance(request.get("safe_query"), dict) else {},
            "safe_body": request.get("safe_body") if isinstance(request.get("safe_body"), (dict, list)) else None,
            "passive_observation": passive,
        })
    request_encoded = json.dumps(cleaned_request, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    encoded = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    if len(encoded) + len(request_encoded) > max_bytes:
        raise BridgeError("response_too_large")
    digest = hashlib.sha256(
        account_id.encode() + b"\0" + supplier_id.encode() + b"\0" + str(payload.get("source_key") or "discovery").encode()
        + b"\0" + host.encode() + b"\0" + path.encode() + b"\0" + method.encode() + b"\0" + request_encoded + b"\0" + encoded
    ).hexdigest()
    received_at = utcnow()
    observed_at = received_at
    capture_at = None
    source_key = str(payload.get("source_key") or "discovery")
    is_catalog = host == SELLER_REVIEWS_HOST and method == "GET" and (source_key, path) in CATALOG_CAPTURES
    from .review_capability import HOST as capability_host, PATH as capability_path, SOURCE as capability_source
    timed_capture = is_catalog or (host == capability_host and method == "GET"
        and source_key == capability_source and path.startswith(capability_path))
    raw_time = payload.get("observed_at")
    if isinstance(raw_time, str):
        try:
            stamp = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            if not timed_capture:
                observed_at = stamp.astimezone(timezone.utc)
            elif stamp.tzinfo is not None and stamp <= received_at:
                capture_at = observed_at = stamp.astimezone(timezone.utc)
        except (ValueError, OverflowError, OSError):
            pass
    existing = select(InternalWbObservation.id, InternalWbObservation.observed_at).where(
        InternalWbObservation.account_id == account_id, InternalWbObservation.event_hash == digest,
    )
    duplicate = session.execute(existing).one_or_none()
    if duplicate is None:
        row = InternalWbObservation(
            event_id=str(payload.get("event_id") or digest[:32])[:80], event_hash=digest,
            account_id=account_id, supplier_id=supplier_id, source_key=source_key,
            host=host, path=path, method=method, request_json=request_encoded.decode("utf-8"),
            response_json=encoded.decode("utf-8"), response_size=len(encoded), observed_at=observed_at,
            last_observed_at=capture_at, schema_version=1,
        )
        session.add(row)
        try:
            session.flush()
        except IntegrityError:
            # A concurrent reader may have just saved this digest.
            session.rollback()
            duplicate = session.execute(existing).one_or_none()
            if duplicate is None:
                raise
    if duplicate is not None:
        if capture_at is not None:
            session.execute(update(InternalWbObservation).where(
                InternalWbObservation.id == duplicate.id, InternalWbObservation.observed_at < capture_at,
                or_(InternalWbObservation.last_observed_at.is_(None), InternalWbObservation.last_observed_at < capture_at),
            ).values(last_observed_at=capture_at).execution_options(synchronize_session=False))
        replayable = (
            is_order_feed and method == "POST" and passive and source_key == "order_feed_internal"
        ) or (
            is_catalog and path == QUESTIONS_PATH
        ) or (
            host == "seller.wildberries.ru" and (host, path) in CONFIRMED_PASSIVE_POST_ENDPOINTS
            and path == "/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects"
            and method == "POST" and passive and source_key in {"return_internal", "return_archive_internal"}
        )
        if replayable:
            try:
                with session.begin_nested():
                    apply_internal_observation(
                        session, account_id=account_id, source_key=source_key,
                        host=host, path=path, response=cleaned,
                        observed_at=(capture_at or duplicate.observed_at) if is_catalog else observed_at, method=method,
                    )
            except Exception:
                pass
        binding.last_seen_at = utcnow()
        session.commit()
        return False, duplicate.id
    schema = session.scalar(
        select(InternalWbEndpointSchema).where(
            InternalWbEndpointSchema.host == host,
            InternalWbEndpointSchema.path == path,
            InternalWbEndpointSchema.method == method,
        )
    )
    if schema is None:
        schema = InternalWbEndpointSchema(host=host, path=path, method=method)
        session.add(schema)
    schema.observed_keys_json = json.dumps(top_keys(cleaned), ensure_ascii=False)
    schema.sample_count = (schema.sample_count or 0) + 1
    schema.last_seen_at = utcnow()
    binding.last_seen_at = utcnow()
    try:
        with session.begin_nested():
            apply_internal_observation(
                session,
                account_id=account_id,
                source_key=row.source_key,
                host=host,
                path=path,
                response=cleaned,
                observed_at=observed_at,
                method=method,
            )
    except Exception:
        # Неизвестная/изменившаяся внутренняя схема не должна ломать ingest.
        pass
    session.commit()
    return True, row.id
