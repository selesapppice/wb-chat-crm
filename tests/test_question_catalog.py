import json
from datetime import date, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, ProductSnapshot, SyncState
from app.question_repository import QuestionSnapshot, question_fields
from app.workspace_modules import workspace_question_products, workspace_questions


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for account in ("zhelezoglo", "darashina", "pobeda"):
            session.add(Account(id=account, name=account, token_env="TEST"))
        session.commit()
        yield session
    engine.dispose()


def question(key, nm_id, account="zhelezoglo", **fields):
    if fields.get("is_answered") is False:
        fields.setdefault("answer_evidence", "unanswered")
    return QuestionSnapshot(question_id=key, account_id=account, nm_id=nm_id, **fields)


def test_left_and_right_share_filters_but_only_askers_have_individual_rows(db):
    photo = "https://basket-01.wbbasket.ru/vol1/part2/3/images/big/1.webp"
    db.add_all([
        question("same", "111", product_name="Лампа из вопроса", supplier_article="ЛА-10", text="Как включить?", is_answered=False),
        question("other", "111", text="Сколько ампер?", is_answered=True, answer_text="Два ампера"),
        question("same", "111", "darashina", text="Есть гарантия?", is_answered=False),
        question("no-article", None, text="Пока без привязки", is_answered=False),
        question("excluded", "111", "pobeda"),
        ProductSnapshot(account_id="zhelezoglo", nm_id="111", card_json=json.dumps({
            "nm_id": 111, "title": "Светильник из карточки", "vendor_code": "ТК-205", "photo_url": photo,
            "brand": "Пример", "subject": "Светильники", "description": "Для стола",
            "dimensions": {"length": 12, "width": None, "height": "неизвестно", "weight": 0.3},
            "characteristics": [{"name": "Цвет", "value": "Синий"}, {"name": "Материал", "value": {}}, "ошибка"],
        }, ensure_ascii=False)),
        ProductSnapshot(account_id="darashina", nm_id="111", card_json=json.dumps({
            "title": "Карандаш", "vendor_code": "К-2", "photo_url": "https://evil.example/1.jpg",
        })),
        ProductSnapshot(account_id="darashina", nm_id="222", card_json='{"title":"no questions"}'),
    ])
    db.commit()
    all_products = workspace_question_products(db)
    assert all_products["total"] == 2 and workspace_questions(db)["total"] == 4
    by_account = {item["account_id"]: item for item in all_products["items"]}
    assert by_account["zhelezoglo"] == {
        "account_id": "zhelezoglo", "nm_id": "111", "product_name": "Лампа из вопроса",
        "supplier_article": "ЛА-10", "photo_url": photo, "product_cover": None, "question_count": 2,
    }
    assert by_account["darashina"]["product_name"] == "Карандаш"
    assert by_account["darashina"]["photo_url"] is None
    for query in ({"article": "лА-10"}, {"article": "тк-205"}, {"q": "сВеТильник"}, {"q": "лАмпа"}):
        marked = workspace_question_products(db, answered=True, **query)["items"]
        assert [(item["account_id"], item["nm_id"], item["question_count"]) for item in marked] == [("zhelezoglo", "111", 1)]
        right = workspace_questions(db, account_id="zhelezoglo", nm_id="111", answered=True, **query)
        assert [item["question_id"] for item in right["items"]] == ["other"]
    assert workspace_questions(db, article="тк-20")["total"] == 0
    assert workspace_questions(db, article="111", answered=False)["total"] == 2
    assert workspace_question_products(db, q="как ВКЛЮЧИТЬ")["items"][0]["question_count"] == 1
    assert workspace_question_products(db, q="ДВА АМПЕРА")["items"][0]["question_count"] == 1
    assert workspace_questions(db, q="%_")["total"] == 0
    item = workspace_questions(db, account_id="zhelezoglo", question_id=" same ", nm_id="222", answered=True, page=8)["items"][0]
    assert (item["question_id"], item["product_name"], item["supplier_article"], item["product_photo_url"]) == (
        "same", "Лампа из вопроса", "ЛА-10", photo,
    )
    assert item["product_details"] == {"brand": "Пример", "subject": "Светильники", "description": "Для стола",
        "dimensions": {"length": 12, "weight": 0.3}, "characteristics": [{"name": "Цвет", "value": "Синий"}]}
    other = workspace_questions(db, account_id="darashina", question_id="same")["items"][0]
    assert other["product_name"] == "Карандаш" and other["product_details"]["brand"] is None
    assert not other["product_details"]["characteristics"]
    with pytest.raises(HTTPException) as ambiguous:
        workspace_questions(db, question_id="same")
    assert ambiguous.value.status_code == 422
    with pytest.raises(HTTPException) as excluded:
        workspace_question_products(db, account_id="pobeda")
    assert excluded.value.status_code == 404


def test_saved_question_counts_beyond_legacy_limit_and_only_page_is_loaded(db):
    db.add_all(question(f"q{i}", str(i), question_created_at=datetime(2026, 12, 4)) for i in range(1207))
    db.commit()
    db.expunge_all()
    loaded = []

    @event.listens_for(db, "loaded_as_persistent")
    def observe_loaded(session, row):
        if isinstance(row, QuestionSnapshot):
            loaded.append(row.question_id)

    result = workspace_questions(db, page=1207, page_size=1)
    assert result["total"] == result["pages"] == 1207 and not result["has_more"]
    assert [item["question_id"] for item in result["items"]] == ["q0"]
    catalog = workspace_question_products(db, page=1207, page_size=1)
    assert catalog["total"] == 1207 and catalog["shown"] == 1 and not catalog["has_more"]
    assert loaded == ["q0"]


def test_empty_state_malformed_cards_and_moscow_days(db):
    empty = workspace_question_products(db, account_id="zhelezoglo")
    assert not empty["has_saved_questions"] and not empty["available"]
    db.add(SyncState(account_id="zhelezoglo", source="questions", status="success", last_result_count=0))
    db.commit()
    observed = workspace_questions(db, account_id="zhelezoglo")
    assert not observed["has_saved_questions"] and observed["available"]
    day = date(2026, 12, 5)
    midnight = question_fields({"id": "test", "createdDate": "2026-12-05T00:00:00+03:00"}, False)["question_created_at"]
    assert midnight.isoformat() == "2026-12-04T21:00:00+00:00"
    db.add_all([
        question("start", "15", question_created_at=midnight),
        question("prev", "16", question_created_at=datetime(2026, 12, 4, 20, 59, 59, 999999)),
        question("end", "17", question_created_at=datetime(2026, 12, 5, 20, 59, 59, 999999)),
        question("next", "17", question_created_at=datetime(2026, 12, 5, 21)),
        question("undated", "17", last_seen_at=datetime(2026, 12, 5, 10)),
        ProductSnapshot(account_id="zhelezoglo", nm_id="15", card_json='{"nm_id":16,"title":"foreign","brand":"foreign","vendor_code":"other"}'),
        ProductSnapshot(account_id="zhelezoglo", nm_id="17", card_json="bad json"),
    ])
    db.commit()
    rows = workspace_questions(db, account_id="zhelezoglo", date_from=day, date_to=day)["items"]
    assert {row["question_id"] for row in rows} == {"start", "end"}
    assert all(row["product_name"] is None and row["product_details"]["brand"] is None for row in rows)
    missing = workspace_question_products(db, article="other")
    assert missing["available"] and missing["has_saved_questions"] and not missing["total"]
    assert workspace_questions(db, q="foreign")["total"] == 0
    assert workspace_questions(db, account_id="zhelezoglo", question_id="missing")["items"] == []
