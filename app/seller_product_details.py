"""Local, cabinet-scoped projections of Seller catalogue and price responses."""
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlsplit

from sqlalchemy import select

from .account_registry import expected_supplier_id
from .models import Account, Chat, SellerProductDetail


def _fields(names, kind):
    return dict.fromkeys(names.split(), kind)


_LONG_TEXT = object()
_NUMBER = (int, float)
_COMMON = dict(nmID=int, vendorCode=str, title=str, brand=str, subject=str, colors=[str])
_SCHEMAS = {
    "public": dict(nmID=int, title=str, vendorCode=str, subject=str, parent=str,
                   description=_LONG_TEXT, updateAt=str, createAt=str,
                   characteristics=[dict(name=str,value=str)]),
    "catalog": dict(
        **_COMMON, imtID=int, updateAt=str, stocks=int, discount=int, inBasket=bool,
        sizes=[dict(sizeID=int, techSize=str, skus=[str], wbSize=str, currency=str, currentPrice=int)],
        meta=dict(**_fields("dimensionsWarning hasDimensionDeviation tnvedWarning needKiz needUIN "
                            "noWeightBruttoWarning hasWeightBruttoDeviation richModerationFail "
                            "hasCutoutPhoto withABTest", bool),
                  ratingData=dict(rating=_NUMBER, isCardRated=bool, errors=[dict(field=str, details=[str],
                      image_details=[dict(messages=[str])])])),
        externalBan=dict(isBan=bool, isProcessing=bool, reasonRu=str, updateAt=str),
        documents=dict(overallVerdict=dict(createdAt=str, isFullyChecked=bool, reason=str, status=int),
                       items=[dict(createdAt=str, isVirtual=bool, type=int,
                                   verdict=dict(createdAt=str, reason=str, status=int, verified=bool))]),
        certificate=dict(status=str, isProcessing=bool),
        feedbackRating=_NUMBER, feedbacks=dict(rating=_NUMBER, count=int),
        hasPaidOptions=_fields("hasPhotoTags hasRichContent hasAutoplayVideo hasClientTryOn", bool),
    ),
    "metrics": dict(nmID=int,
        funnel=dict(start=str, end=str, openCardCount=int, addToCartCount=int, orderCount=int, buyoutCount=int,
                    addToCartPercent=_NUMBER, orderPercent=_NUMBER, buyoutPercent=_NUMBER),
        orderHistory=dict(start=str, end=str, orders=[dict(dt=str, count=int)]),
        priceHistory=dict(available=bool, currency=str, firstDt=str, lastDt=str,
                          minPrice=_NUMBER, maxPrice=_NUMBER, currentPrice=_NUMBER,
                          prices=[dict(dt=str, price=_NUMBER)])),
    "detail": dict(
        **_COMMON, imtID=int, parent=str, description=_LONG_TEXT, tnved=str,
        brandInfo=dict(id=int, originalMark=dict(isActive=bool, expiredAt=str)),
        isRegionalSizes=bool, isSwatchTryOn=bool, hasPhotoTags=bool,
        isAutoplayingVideo=bool, isAutoplayingCatalogVideo=bool, isBlockedAdultAttribute=bool,
        autoplay=_fields("enableJamAutoplayingVideo enableTariffProductCardAutoplayingVideo "
                         "enableTariffCatalogAutoplayingVideo", bool),
        documents=dict(overallVerdict=dict(createdAt=str, isFullyChecked=bool, reason=str, status=int),
                       items=[dict(type=int, number=str, startDate=str, endDate=str, createdAt=str,
                                   verdict=dict(createdAt=str, reason=str, status=int, verified=bool))]),
        dimensions=dict(length=_NUMBER, width=_NUMBER, height=_NUMBER, weightBrutto=_NUMBER),
        characteristics=[dict(name=str, value=str)],
        needKiz=bool, kizMarked=bool, isKizUserMarked=bool, isAdult=bool,
        isSellerPaysForDelivery=bool, isDimensionsApprovedByUser=bool,
        sizes=[dict(chrtID=int, techSize=str, wbSize=str, skus=[str], price=_NUMBER, currency=str)],
        legals=[dict(type=int, number=str, startDate=str, endDate=str, isEndless=bool,
                     verdict=dict(status=str))],
    ),
    "prices": dict(
        **_COMMON, subjectParent=str, isoCode4217=str,
        prices=[_NUMBER], discountedPrices=[_NUMBER], clubDiscountedPrices=[_NUMBER],
        discount=_NUMBER, addClubDiscount=_NUMBER, competitivePrice=_NUMBER,
        editableSizePrice=bool, isCompetitivePrice=bool, isClientPersonalDiscountDisabled=bool,
        quarantine=dict(applied=bool, hardLimit=_NUMBER, softLimit=_NUMBER, hardPercent=_NUMBER, softPercent=_NUMBER),
        autoDiscountLock=dict(locked=bool),
        promotions=[dict(id=int, name=str, type=str, advantages=[str], boosting=_NUMBER,
                         entryPrice=_NUMBER, planPrice=_NUMBER, notInActionCount=int, endDate=str)],
    ),
}

_UNSAFE = re.compile(
    r"[<>]|://|//|www\.|(?:javascript|data|mailto):|(?:authorization|cookie|token|secret|password|supplierid|sid)"
    r"\s*[:=]|\bbearer\s|\beyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I,
)


def _clean(value, schema):
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            return None
        result = {}
        for key, rule in schema.items():
            clean = _clean(value.get(key), rule)
            if clean is not None:
                result[key] = clean
        return result or None
    if isinstance(schema, list):
        if not isinstance(value, list) or len(value) > 10000:
            return None
        # Do not shift positions in pricing arrays when one value is invalid.
        clean = [_clean(item, schema[0]) for item in value]
        return clean if None not in clean else None
    if schema is _LONG_TEXT:
        if isinstance(value, str):
            value = value.replace(chr(0x200b), "").replace(chr(0xfeff), "")
        if (isinstance(value, str) and len(value) <= 20000 and not _UNSAFE.search(value)
                and all(c.isprintable() or c in (chr(10), chr(13), chr(9)) for c in value)):
            return value.strip()
    elif schema is str:
        if isinstance(value, str) and len(value) <= 1000 and value.isprintable() and not _UNSAFE.search(value):
            return value.strip()
    elif schema is bool:
        return value if type(value) is bool else None
    elif (type(value) is int or (schema is _NUMBER and type(value) is float)) and 0 <= value < 2**53:
        return value
    return None


def _article(value):
    if type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,15}", str(value)) and int(value) < 2**53:
        return str(value)
    return None


def _utc(value):
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _product_images(row, nm):
    """Only public product images for this exact article; never signed document/media URLs."""
    media = row.get("mediaFiles")
    candidates = ([item.get("value") for item in media.values()
                   if isinstance(item, dict) and str(item.get("mimeType", "")).startswith("image/")]
                  if isinstance(media, dict) else row.get("productImages", []))
    if not isinstance(candidates, list):
        return []
    result = []
    for value in candidates[:100]:
        if not isinstance(value, str) or len(value) > 500 or re.search(r"[\s\\?#%]", value) or ".." in value:
            continue
        value = "https:" + value if value.startswith("//") else value
        try:
            url = urlsplit(value)
            if (url.scheme != "https" or not re.fullmatch(r"basket-\d+\.wbbasket\.ru", url.netloc)
                    or not re.fullmatch(r"/vol\d+/part\d+/" + re.escape(nm)
                                        + r"/images/[\w-]+/\d+\.(?:webp|jpe?g|png)", url.path, re.I)):
                continue
        except ValueError:
            continue
        if value not in result:
            result.append(value)
        if len(result) == 40:
            break
    return result


def _project(kind, row, nm):
    facts = _clean(row, _SCHEMAS[kind])
    if not facts or len(facts) < 2 or str(facts.get("nmID")) != nm:
        return None
    if any(str(row[key]) != nm for key in ("nmId", "nm_id") if key in row):
        return None
    if kind == "catalog":
        images = _product_images(row, nm)
        if images:
            facts["productImages"] = images
    return facts


def save_product_details(db, account_id, supplier_id, nm_ids, kind, rows, observed_at):
    """Save only requested products with a real chat. The caller owns the transaction."""
    account = db.get(Account, account_id)
    if not account or not account.enabled or not supplier_id or expected_supplier_id(db, account_id) != supplier_id:
        raise ValueError("seller_product_account_mismatch")
    if kind not in _SCHEMAS:
        raise ValueError("seller_product_kind")
    if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
        raise ValueError("seller_product_timestamp")
    if isinstance(nm_ids, (str, bytes)) or not nm_ids or not isinstance(rows, (list, tuple)):
        return 0
    stamp = _utc(observed_at)
    wanted = {_article(nm) for nm in nm_ids} - {None}
    candidates, conflicts = {}, set()
    for row in rows:
        nm = _article(row.get("nmID")) if isinstance(row, dict) else None
        if nm not in wanted:
            continue
        facts = _project(kind, row, nm)
        if not facts or (nm in candidates and candidates[nm] != facts):
            conflicts.add(nm)
            continue
        candidates[nm] = facts
    keys = sorted(candidates.keys() - conflicts)
    saved = 0
    for start in range(0, len(keys), 500):
        eligible = select(Chat.article).where(Chat.account_id == account_id, Chat.is_demo.is_(False),
                                              Chat.article.in_(keys[start:start + 500])).distinct()
        for nm in db.scalars(eligible):
            report = db.get(SellerProductDetail, (account_id, nm, kind))
            if report is None:
                report = SellerProductDetail(account_id=account_id, nm_id=nm, kind=kind)
                db.add(report)
            elif _utc(report.observed_at) >= stamp:
                continue
            report.observed_at = stamp
            report.facts_json = json.dumps(candidates[nm], ensure_ascii=False, allow_nan=False)
            saved += 1
    if saved:
        db.flush()
    return saved


def seller_product_for(db, account_id, nm_id):
    nm = _article(nm_id)
    if not nm:
        return None
    result = dict(nm_id=nm, catalog=None, prices=None)
    for kind in _SCHEMAS:
        report = db.get(SellerProductDetail, (account_id, nm, kind))
        if not report:
            continue
        try:
            facts = _project(kind, json.loads(report.facts_json), nm)
        except (TypeError, ValueError, RecursionError):
            continue
        if facts:
            result[kind] = dict(observed_at=_utc(report.observed_at).isoformat(), **facts)
    return result if result["catalog"] or result["prices"] or result.get("detail") or result.get("metrics") or result.get("public") else None
