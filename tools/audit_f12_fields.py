"""Print aggregate field availability from the local F12 cache, without row data."""

import json
from collections import Counter
from urllib.parse import urlsplit

from sqlalchemy import select

from app.database import SessionLocal
from app.models import InternalWbObservation, ReturnSnapshot, ReviewSnapshot


def main() -> None:
    with SessionLocal() as db:
        observations = db.scalars(select(InternalWbObservation).where(
            InternalWbObservation.path.like("%/complaints")
        )).all()
        structures = Counter()
        for row in observations:
            response = json.loads(row.response_json or "{}")
            data = response.get("data")
            structures[tuple(sorted(data)) if isinstance(data, dict) else type(data).__name__] += 1
        complaints = Counter()
        review_fields = Counter()
        for row in db.scalars(select(ReviewSnapshot)).all():
            raw = json.loads(row.raw_json or "{}")
            complaint = ((raw.get("supplierComplaints") or {}).get("feedbackComplaint") or {})
            complaints[str(complaint.get("status"))] += 1
            media = json.loads(row.media_json or "{}")
            review_fields[(row.account_id, "photos")] += bool(media.get("photos"))
            review_fields[(row.account_id, "video")] += bool(media.get("video"))
            review_fields[(row.account_id, "seller_answer")] += bool(row.seller_answer_text)
            review_fields[(row.account_id, "explicit_status")] += bool(row.status_explicit)
        reason_present = 0
        reason_text_present = Counter()
        return_fields = Counter()
        media_formats = Counter()
        claim_count = 0
        for row in db.scalars(select(ReturnSnapshot)).all():
            claim_count += 1
            raw = json.loads(row.raw_json or "{}")
            for key in ("actionReason", "userComment", "wbComment", "photos", "videoPaths"):
                return_fields[(row.account_id, key)] += bool(raw.get(key))
            for key in ("photos", "videoPaths"):
                values = raw.get(key)
                for value in (values if isinstance(values, list) else [values] if values else []):
                    if isinstance(value, str):
                        parsed = urlsplit(value)
                        fmt = "https" if parsed.scheme == "https" else "protocol_relative" if value.startswith("//") else "other"
                    elif isinstance(value, dict):
                        fmt = "object:" + ",".join(sorted(value)[:6])
                    else:
                        fmt = type(value).__name__
                    media_formats[(key, fmt)] += 1
            if raw.get("userReasonID") is not None:
                reason_present += 1
            for key in ("actionReason", "reason", "userReason"):
                if isinstance(raw.get(key), str) and raw[key].strip():
                    reason_text_present[key] += 1
        print("complaint_response_structures", dict(structures))
        print("complaint_statuses_in_reviews", dict(complaints))
        print("review_field_counts", {f"{account}:{field}": count for (account, field), count in review_fields.items()})
        print("return_reason_code_present", reason_present, "of", claim_count)
        print("return_reason_text_field_present", dict(reason_text_present))
        print("return_field_counts", {f"{account}:{field}": count for (account, field), count in return_fields.items()})
        print("return_media_formats", {f"{field}:{fmt}": count for (field, fmt), count in media_formats.items()})


if __name__ == "__main__":
    main()
