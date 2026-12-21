"""Read-only Seller claim evidence, separate from the official action payload."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit


SELLER_KEY = "_crm_seller"
SELLER_PROJECTION_MIGRATION = "return_seller_projection_v2"
SOURCE = "seller_internal_fetch"
IDENTITY = {
    "ID": ("id", "claimId", "claimID", "claim_id", "requestNumber"),
    "srID": ("srid", "rid", "rId"),
    "nmID": ("nmId", "nm_id"),
    "marketplaceOrderID": ("marketplaceOrderId", "marketplace_order_id"),
}
DISPLAY = {
    **IDENTITY,
    "imtName": ("imt_name", "productName", "product_name", "title"), "supplierArticle": ("vendorCode", "supplier_article"),
    "sizeName": ("size_name",), "userReason": ("userReasonName", "reasonText", "reason", "user_reason"),
    "userReasonID": ("user_reason_id",), "userComment": ("user_comment", "description", "claimText", "problemDescription"),
    "actionReason": ("action_reason",), "wbComment": ("wb_comment",), "claimType": ("claim_type",),
    "dt": ("createdAt", "createdDate", "createDate", "created_at"),
    "dtUpdate": ("dt_update", "updatedAt", "updatedDate", "updated_at"),
    "orderDt": ("order_dt", "orderDate", "orderedAt"), "buyoutDate": ("buyDate", "buyout_dt"),
    "delivery_dt": (), "deliveryState": ("delivery_state",), "dbsState": ("dbs_state",),
    "price": (), "currencyCode": ("currency_code",),
    "photos": ("photo", "images", "attachments"), "videoPaths": ("video_paths", "videos"),
}
# Valid display fields on a Seller-only row. They cannot supplement an official claim.
SELLER_ONLY = {"status": ("state", "claimStatus"), "statusEx": ("status_ex",), "statusName": ("statusText", "statusLabel"),
               "decisionName": ("decisionText", "decision_label"), "autoApproveAt": ("autoApprovalDate",)}
CAPTURE = {**DISPLAY, **SELLER_ONLY}
OPEN_CLAIM_STATES = frozenset({"0", "pending", "waiting", "ожидает решения", "на рассмотрении", "заявка на рассмотрении"})
PHOTO_URL = ("fullSizeUrl", "fullSize", "photoUrl", "url", "src", "path", "thumbUrl")
VIDEO_URL = ("link", "videoUrl", "url", "src", "path")
# Archived Seller claims also contain these opaque public attachment addresses.
ARCHIVED_MEDIA = re.compile(
    r"https://st\.aestatic\.net/chat-public/[0-9a-f]{2}/[0-9a-f]{2}/"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
)


def _raw(value):
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _iso(time):
    return (time.replace(tzinfo=timezone.utc) if time.tzinfo is None else time.astimezone(timezone.utc)).isoformat()


def safe_return_media(value):
    if not isinstance(value, str) or not value or len(value) > 4000 or "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value):
        return None
    url = "https:" + value if value.startswith("//") else value
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
                or parsed.port not in (443, None) or not parsed.path.strip("/")):
            return None
    except ValueError:
        return None
    if host == "st.aestatic.net":
        return url if ARCHIVED_MEDIA.fullmatch(value) else None
    domains = ("wbbasket.ru", "wbstatic.net", "wb.ru", "wbvideo.ru", "wildberries.ru", "wbcontent.net")
    return url if any(host == d or host.endswith("." + d) for d in domains) else None


def _values(raw, key, aliases):
    containers = [raw, *(raw.get(name) for name in ("claim", "request", "details"))]
    if key in {"nmID", "imtName", "supplierArticle", "sizeName"}:
        containers.append(raw.get("productDetails"))
    return [container[name] for container in containers if isinstance(container, dict)
            for name in (key, *aliases) if container.get(name) is not None]


def _clean(key, value):
    if key in {"photos", "videoPaths"}:
        media = value if isinstance(value, list) else [value]
        result = []
        for item in media:
            urls = (item.get(k) for k in (PHOTO_URL if key == "photos" else VIDEO_URL)) if isinstance(item, dict) else [item]
            for url in urls:
                valid = safe_return_media(url)
                if valid and not re.search(r"[?&#](?:token|access_token|key|auth|signature|x-amz-[^=]+)=", valid, re.I):
                    if url not in result:
                        result.append(url)
                    break
        return result if result or value == [] else None
    if type(value) not in (str, int, float):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value or value in {"[redacted]", "[personal-data-redacted]"} or re.match(r"^Bearer\s", value, re.I):
            return None
        if key in IDENTITY and len(value) > 180:
            return None
    return value


def _identity_ok(documents, number=None, rid=None):
    for key, aliases in IDENTITY.items():
        ids = {str(v).strip() for doc in documents for v in _values(doc, key, aliases)
               if type(v) in (str, int) and str(v).strip()}
        expected = number if key == "ID" else rid if key == "srID" else None
        if expected is not None and str(expected).strip():
            ids.add(str(expected).strip())
        if len(ids) > 1:
            return False
    return True


def _project(raw):
    projected = {}
    for key, aliases in CAPTURE.items():
        for value in _values(raw, key, aliases):
            clean = _clean(key, value)
            if clean is not None:
                projected[key] = clean
                break
    return projected


def _open_for_deadline(raw):
    # Check every spelling before Seller projection discards duplicate fields.
    # A previous capture, product, or action cannot establish the current state.
    states = [value for key in ("status", "statusName") for value in _values(raw, key, SELLER_ONLY[key])
              if value != ""]
    if not states or any(type(v) not in (str, int) or str(v).strip().casefold() not in OPEN_CLAIM_STATES
                         for v in states):
        return False
    if any(type(v) not in (str, int) or str(v).strip() != "0"
           for v in _values(raw, "statusEx", SELLER_ONLY["statusEx"]) if v != ""):
        return False
    return not any(v != "" for v in _values(raw, "decisionName", SELLER_ONLY["decisionName"]))


def explicit_auto_approve_at(raw, number, rid=None):
    """Only an unambiguous absolute time on the identified claim; never a product or action field."""
    if not _identity_ok((raw,), number, rid):
        return None
    stamps = {}
    for value in _values(raw, "autoApproveAt", ("autoApprovalDate",)):
        if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})", value
        ):
            return None
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.year <= 1:
                return None
            stamps[dt.astimezone(timezone.utc)] = value.replace(" ", "T")
        except (ValueError, OverflowError):
            return None
    return next(iter(stamps.values())) if len(stamps) == 1 and _open_for_deadline(raw) else None


def _prior(snapshot):
    raw = _raw(snapshot.raw_json)
    projection = raw.get(SELLER_KEY)
    if isinstance(projection, dict) and projection.get("source") == SOURCE and isinstance(projection.get("fields"), dict):
        return projection
    if snapshot.source in {"internal", "internal_archive"} and raw and snapshot.refreshed_at:
        stamp = _iso(snapshot.refreshed_at)
        fields = _project(raw)
        if not explicit_auto_approve_at(raw, snapshot.request_number, snapshot.rid):
            fields.pop("autoApproveAt", None)
        previous = {"source": SOURCE, "observed_at": stamp, "archive": snapshot.source == "internal_archive",
                    "fields": fields, "field_observed_at": dict.fromkeys(fields, stamp)}
        revision = _revision(fields)
        if revision:
            previous.update(wb_updated_at=revision, field_updated_at=dict.fromkeys(fields, revision))
        if not _identity_ok((raw,), snapshot.request_number, snapshot.rid):
            previous["identity_conflict"] = True
        return previous
    return {}


def _revision(fields):
    value = fields.get("dtUpdate")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.year > 1:
                return _iso(parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone(timedelta(hours=3))))
        except (ValueError, OverflowError):
            pass
    return None


def _newer(stamp, revision, previous_stamp, previous_revision):
    if revision and previous_revision and revision != previous_revision:
        return revision > previous_revision
    return stamp > previous_stamp


def _merge(previous, claim, observed_at, archive, number):
    fields = dict(previous.get("fields", {}))
    dates = dict(previous.get("field_observed_at", {}))
    revisions = dict(previous.get("field_updated_at", {}))
    stamp = _iso(observed_at)
    old_stamp = previous.get("observed_at", "")
    conflict = previous.get("identity_conflict") or not _identity_ok((fields, claim), number)
    projected = _project(claim)
    projected.pop("autoApproveAt", None)
    revision = _revision(projected)
    prior_revision = previous.get("wb_updated_at") or _revision(fields)
    # An out-of-order partial capture can fill a field nobody has observed since.
    # Equal timestamps occur for repeated rows in the same response. Fill gaps only.
    for key, value in projected.items():
        observed = dates.get(key, old_stamp)
        fills_empty = stamp == observed and fields.get(key) == [] and value and revision == revisions.get(key)
        if not conflict and (key not in fields or fills_empty or _newer(stamp, revision, observed, revisions.get(key))):
            fields[key], dates[key] = value, stamp
            if revision:
                revisions[key] = revision
    newest = _newer(stamp, revision, old_stamp, prior_revision)
    # A deadline describes the current claim. A newer capture without this field
    # withdraws the clock; an older partial capture cannot put it back.
    same_version = stamp == old_stamp and revision == prior_revision
    if not conflict and (newest or same_version):
        deadline = explicit_auto_approve_at(claim, number)
        # Two rows from the same observation must agree. A duplicate cannot
        # restore a clock withdrawn by a conflicting row in that observation.
        if deadline and not archive and (newest or deadline == fields.get("autoApproveAt")):
            fields["autoApproveAt"], dates["autoApproveAt"] = deadline, stamp
            if revision:
                revisions["autoApproveAt"] = revision
        else:
            fields.pop("autoApproveAt", None)
            dates.pop("autoApproveAt", None)
            revisions.pop("autoApproveAt", None)
    result = {"source": SOURCE, "observed_at": max(old_stamp, stamp),
              "archive": archive if newest else bool(previous.get("archive") or (stamp == old_stamp and revision == prior_revision and archive)),
              "fields": fields, "field_observed_at": dates}
    if not conflict and (newest or same_version):
        result["deadline_current"] = "autoApproveAt" in fields
    elif "deadline_current" in previous:
        result["deadline_current"] = previous["deadline_current"]
    if revisions:
        result["field_updated_at"] = revisions
    if revision or prior_revision:
        result["wb_updated_at"] = max(revision or "", prior_revision or "")
    if conflict:
        result["identity_conflict"] = True
    return result


def _dump(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


def seller_return_fields(raw, *, request_number=None, rid=None):
    """Verified Seller-only enrichment; never supplies status, permissions or actions."""
    doc = _raw(raw)
    seller = doc.get(SELLER_KEY)
    if not isinstance(seller, dict) or seller.get("source") != SOURCE or seller.get("identity_conflict"):
        return {}
    fields = seller.get("fields")
    if not isinstance(fields, dict) or not _identity_ok((doc, fields), request_number, rid):
        return {}
    return {key: value for key in DISPLAY if key in fields and (value := _clean(key, fields[key])) is not None}


def return_display_raw(raw, *, request_number=None, rid=None):
    doc = _raw(raw)
    merged = dict(doc)
    for key, value in seller_return_fields(doc, request_number=request_number, rid=rid).items():
        if key in {"price", "currencyCode"}:
            # Seller Fetch does not establish the units of the official Claims API price.
            continue
        # An official field under a different name has equal precedence to its canonical name.
        if not any(v not in (None, "", [], {}) for v in _values(doc, key, DISPLAY[key])):
            merged[key] = value
    return merged


def official_return_json(snapshot, incoming):
    """Keep the original official payload as the only authority for actions."""
    saved = _prior(snapshot)
    official = {key: value for key, value in incoming.items() if key != SELLER_KEY}
    if saved:
        official[SELLER_KEY] = saved
    return _dump(official)


def save_seller_return(snapshot, claim, observed_at, *, archive):
    original = _raw(snapshot.raw_json)
    previous = _prior(snapshot)
    new = _merge(previous, claim, observed_at, archive, snapshot.request_number)
    official = snapshot.source == "official"
    if official:
        merged = {**original, SELLER_KEY: new}
    else:
        readable = {} if new.get("identity_conflict") else new["fields"]
        merged = {**readable, SELLER_KEY: new}
        snapshot.rid = str(readable["srID"]) if readable.get("srID") is not None else None
        snapshot.source = "internal_archive" if new["archive"] else "internal"
        snapshot.read_only = True
        snapshot.refreshed_at = datetime.fromisoformat(new["observed_at"])
        status, extended = readable.get("status"), readable.get("statusEx")
        snapshot.status = ("Статус не передан WB" if status is None and extended is None else
                           f"Код WB: {status if status is not None else '—'}; расширенный: {extended if extended is not None else '—'}")
    if merged != original:
        snapshot.raw_json = _dump(merged)
    return any(previous.get(k) != new.get(k) for k in ("fields", "archive", "identity_conflict"))


def backfill_return_seller(session, *, account_id=None, dry_run=True):
    """Replay retained, paired, passive claim reads. Never create claims or change official fields."""
    from sqlalchemy import select
    from .internal_adapters import CLAIMS_PATH
    from .models import InternalWbAccountBinding as Binding, InternalWbObservation as Obs, ReturnSnapshot as Claim

    query = select(Obs).join(Binding, (Binding.account_id == Obs.account_id) & (Binding.supplier_id == Obs.supplier_id)).where(
        Obs.host == "seller.wildberries.ru", Obs.path == CLAIMS_PATH, Obs.method == "POST",
        Obs.source_key.in_(("return_internal", "return_archive_internal")),
    ).order_by(Obs.account_id, Obs.observed_at, Obs.id)
    if account_id is not None:
        query = query.where(Obs.account_id == account_id)
    scanned = 0
    working = {}
    for event in session.scalars(query.execution_options(yield_per=25)):
        if _raw(event.request_json).get("passive_observation") is not True:
            continue
        scanned += 1
        result = _raw(_raw(event.response_json).get("result"))
        raw_claims = result.get("claims")
        if not isinstance(raw_claims, list):
            continue
        claims = [(str(c["ID"]).strip(), c) for c in raw_claims if isinstance(c, dict)
                  and type(c.get("ID")) in (str, int) and 0 < len(str(c["ID"]).strip()) <= 180]
        missing = {n for n, _ in claims if (event.account_id, n) not in working}
        if missing:
            for row in session.scalars(select(Claim).where(Claim.account_id == event.account_id, Claim.request_number.in_(missing))):
                working[row.account_id, row.request_number] = row, _prior(row)
        for number, claim in claims:
            key = event.account_id, number
            if key in working:
                row, prior = working[key]
                working[key] = row, _merge(prior, claim, event.observed_at, event.source_key == "return_archive_internal", number)
    changed = official = 0
    for row, projection in working.values():
        raw = _raw(row.raw_json)
        if raw.get(SELLER_KEY) != projection:
            changed += 1
            official += int(row.source == "official")
            if not dry_run:
                row.raw_json = _dump({**raw, SELLER_KEY: projection})
    return {"observations_scanned": scanned, "claims_matched": len(working),
            "claims_restorable": changed, "official_restorable": official}


def migrate_return_seller(session):
    from sqlalchemy.dialects.sqlite import insert
    from .models import LocalDataMigration

    # The marker and restored fields commit together. Concurrent app startups
    # serialize at this insert, and a failed recovery remains retryable.
    # v2 recovers archived attachments that the first projection omitted.
    claimed = session.execute(insert(LocalDataMigration).values(name=SELLER_PROJECTION_MIGRATION).on_conflict_do_nothing())
    if claimed.rowcount:
        backfill_return_seller(session, dry_run=False)
