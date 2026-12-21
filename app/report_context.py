"""Read-only related facts for a report, resolved through the existing order matcher."""
def report_context(db, chat):
    from .case_services import case_card_payload
    payload=case_card_payload(db,chat)
    card=payload.get("card") or {}
    order=payload.get("chat_context") or {}
    review=payload.get("review") or {}
    case=payload.get("case_context") or {}
    versions=review.get("version_details") or {}
    def version(key):
        raw=versions.get(key) or {}
        return {k:raw.get(k) for k in ("kind","text","pros","cons","rating","created_at","observed_at","source_feedback_id")}
    return dict(account_id=chat.account_id,chat_id=chat.id,
        product={k:card.get(k) for k in ("nm_id","title","vendor_code","brand","subject")},
        order={k:order.get(k) for k in ("rid","order_date","order_price","currency","delivery_status")},
        review=dict(feedback_id=review.get("feedback_id"),published_at=review.get("published_at"),
                    status_label=review.get("status_label"),rating=case.get("review_rating"),
                    first_text=review.get("first_saved_version"),current_text=review.get("current_version"),
                    first=version("first_version"),current=version("current_version")),
        returns={**{k:case.get(k) for k in ("return_request_number","return_status","return_description")},
                 "linked_numbers": (payload.get("return") or {}).get("linked_numbers") or []},
        freshness=payload.get("freshness") or {})
