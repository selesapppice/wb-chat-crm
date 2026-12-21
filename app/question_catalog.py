"""Local question catalogue and per-product detail from the same WB cabinet."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from math import isfinite

from fastapi import HTTPException
from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from .internal_adapters import QUESTIONS_PATH
from .models import InternalWbObservation, ProductSnapshot, SyncState
from .order_feed_adapter import safe_product_photo
from .question_repository import QuestionSnapshot
from .review_catalog import MOSCOW, _folded, product_cards, product_cover_path
from .review_f12 import review_raw


def _text(value):
    if isinstance(value, str):
        return value.strip() or None
    return None


def _matching_card(card, nm_id):
    # Older normalized cards can omit their own article. In that case the
    # account + SKU repository key is the recorded link.
    embedded = card.get("nm_id")
    if embedded is not None and str(embedded) != str(nm_id):
        return {}
    return card


def _card_value(card, field):
    source = card.get(field)
    value = str(source) if field == "vendor_code" and type(source) is int else _text(source)
    if field == "title" and value == "Товар не определён":
        return None
    return value


def _search_card(raw, nm_id, field):
    return _card_value(_matching_card(review_raw(raw), nm_id), field)


def _register_search(db: Session):
    connection = db.connection()
    if not connection.info.get("crm_question_search"):
        driver = connection.connection.driver_connection
        driver.create_function("crm_question_fold", -1, _folded, deterministic=True)
        driver.create_function("crm_question_card", 3, _search_card, deterministic=True)
        connection.info["crm_question_search"] = True


def _product_matches(accounts, value, *, exact):
    question, product = QuestionSnapshot, ProductSnapshot
    fold = func.crm_question_fold
    seller = func.crm_question_card(product.card_json, product.nm_id, "vendor_code")
    if exact:
        question_match = fold(func.trim(question.supplier_article)) == value
        card_match = fold(seller) == value
    else:
        title = func.crm_question_card(product.card_json, product.nm_id, "title")
        question_match = func.instr(fold(question.product_name, question.supplier_article), value) > 0
        card_match = func.instr(fold(title, seller), value) > 0
    from_questions = select(question.account_id, question.nm_id).where(
        question.account_id.in_(accounts), question.nm_id.is_not(None), question_match,
    )
    from_cards = select(product.account_id, product.nm_id).where(product.account_id.in_(accounts), card_match)
    return tuple_(question.account_id, question.nm_id).in_(from_questions.union_all(from_cards))


def conditions(db, accounts, answered, q, nm_id, article, date_from, date_to, answer_unknown=False):
    row = QuestionSnapshot
    predicates = [row.account_id.in_(accounts)]
    if answer_unknown:
        if answered is not None:
            raise HTTPException(422, "Выберите один статус ответа")
        from .question_answer_evidence import answer_state_sql
        predicates.append(answer_state_sql() == "unknown")
    if answered is not None:
        from .question_answer_evidence import answer_state_sql
        predicates.append(answer_state_sql() == ("answered" if answered else "unanswered"))
    if nm_id.strip():
        predicates.append(row.nm_id == nm_id.strip())
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Дата начала позже даты окончания")
    if date_from or date_to:
        predicates.append(row.question_created_at.is_not(None))
    if date_from and date_from != date.min:
        predicates.append(row.question_created_at >= datetime.combine(date_from, time.min, MOSCOW).astimezone(timezone.utc))
    if date_to:
        predicates.append(row.question_created_at <= datetime.combine(date_to, time.max, MOSCOW).astimezone(timezone.utc))
    needle = q.strip().casefold()
    article = article.strip()
    if needle or article:
        _register_search(db)
    if needle:
        content = func.crm_question_fold(row.question_id, row.nm_id, row.supplier_article, row.product_name, row.text, row.answer_text)
        predicates.append(or_(func.instr(content, needle) > 0, _product_matches(accounts, needle, exact=False)))
    if article:
        predicates.append(or_(row.nm_id == article, func.crm_question_fold(func.trim(row.supplier_article)) == article.casefold(),
                              _product_matches(accounts, article.casefold(), exact=True)))
    return predicates


def _product_summary(product_name, supplier_article, card):
    question_name, question_article = _text(product_name), _text(supplier_article)
    return {
        "product_name": question_name or _card_value(card, "title"),
        "supplier_article": question_article or _card_value(card, "vendor_code"),
        "photo_url": safe_product_photo(card.get("photo_url")),
    }


def question_product(row, card):
    card = _matching_card(card, row.nm_id)
    summary = _product_summary(row.product_name, row.supplier_article, card)
    characteristics = []
    values = card.get("characteristics")
    for pair in values if isinstance(values, list) else ():
        if not isinstance(pair, dict) or not _text(pair.get("name")):
            continue
        value = pair.get("value")
        if type(value) is int or (type(value) is float and isfinite(value)):
            value = str(value)
        if _text(value):
            characteristics.append({"name": pair["name"].strip(), "value": value.strip()})
    raw_dimensions = card.get("dimensions")
    dimensions = {}
    if isinstance(raw_dimensions, dict):
        for key in ("length", "width", "height", "weight"):
            value = raw_dimensions.get(key)
            if (type(value) is int or (type(value) is float and isfinite(value))) and value > 0:
                dimensions[key] = value
    return {
        "supplier_article": summary["supplier_article"], "product_name": summary["product_name"],
        "product_photo_url": summary["photo_url"],
        "product_cover": product_cover_path(row, card, "question"),
        "product_details": {
            "brand": _text(card.get("brand")), "subject": _text(card.get("subject")),
            "description": _text(card.get("description")), "characteristics": characteristics, "dimensions": dimensions,
        },
    }


def question_page(db, predicates, page, page_size):
    row = QuestionSnapshot
    total = db.scalar(select(func.count()).select_from(row).where(*predicates))
    offset = (page - 1) * page_size
    if offset >= total:
        return total, []
    rows = db.scalars(select(row).where(*predicates).order_by(
        row.question_created_at.desc(), row.id.desc(),
    ).limit(page_size).offset(offset)).all()
    return total, rows


def product_page(db, predicates, page, page_size):
    row = QuestionSnapshot
    groups = select(
        row.account_id, row.nm_id, func.max(row.id).label("id"),
        func.count().label("question_count"), func.max(row.question_created_at).label("latest"),
    ).where(*predicates, func.trim(row.nm_id) != "").group_by(row.account_id, row.nm_id).subquery()
    total = db.scalar(select(func.count()).select_from(groups))
    offset = (page - 1) * page_size
    if offset >= total:
        return total, []
    visible = select(groups).order_by(groups.c.latest.desc(), groups.c.account_id, groups.c.nm_id).limit(page_size).offset(offset).subquery()

    def last_known(column):
        return select(column).where(
            row.account_id == visible.c.account_id, row.nm_id == visible.c.nm_id, func.trim(column) != "",
        ).order_by(row.last_seen_at.desc(), row.id.desc()).limit(1).correlate(visible).scalar_subquery().label(column.key)

    items = db.execute(select(visible, last_known(row.product_name), last_known(row.supplier_article)).order_by(
        visible.c.latest.desc(), visible.c.account_id, visible.c.nm_id,
    )).all()
    cards = product_cards(db, ((item.account_id, item.nm_id) for item in items))
    return total, [{
        "account_id": item.account_id, "nm_id": item.nm_id, "question_count": item.question_count,
        "product_cover": product_cover_path(item, cards.get((item.account_id, item.nm_id), {}), "question"),
        **_product_summary(item.product_name, item.supplier_article,
                           _matching_card(cards.get((item.account_id, item.nm_id), {}), item.nm_id)),
    } for item in items]


def page_meta(db, accounts, total, shown, page, page_size, *, products=False, focused=False):
    has_saved = bool(total or db.scalar(select(QuestionSnapshot.id).where(QuestionSnapshot.account_id.in_(accounts)).limit(1)))
    available = has_saved or bool(db.scalar(select(SyncState.id).where(SyncState.account_id.in_(accounts), SyncState.source == "questions").limit(1)))
    if not available:
        available = bool(db.scalar(select(InternalWbObservation.id).where(
            InternalWbObservation.account_id.in_(accounts), InternalWbObservation.source_key == "questions_internal",
            InternalWbObservation.host == "seller-reviews.wildberries.ru", InternalWbObservation.path == QUESTIONS_PATH,
            InternalWbObservation.method == "GET",
        ).limit(1)))
    message = ""
    if not shown:
        if focused:
            message = "Вопрос с таким ID в выбранном кабинете не найден."
        elif not has_saved:
            message = "В выбранном кабинете пока нет сохранённых вопросов." if available else "Вопросы ещё не получены для выбранного кабинета."
        elif products:
            message = "По выбранным фильтрам нет вопросов с известным артикулом WB."
        else:
            message = "Сохранённых вопросов по выбранным фильтрам нет."
        if total:
            message = "На этой странице записей нет."
    return {
        "total": total, "shown": shown, "page": page, "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size), "has_more": page * page_size < total,
        "available": available, "has_saved_questions": has_saved, "message": message,
    }
