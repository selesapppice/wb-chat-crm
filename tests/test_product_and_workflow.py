from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_module
from app.config import Settings
from app.database import Base
from app.models import Account, Chat
from app.services import _apply_product_fields
from app.wb_product_client import normalise_card, normalise_price


def test_product_card_is_normalised_from_official_shape():
    payload = {
        "cards": [{
            "nmID": 861519993,
            "title": "Цепная пила",
            "vendorCode": "CHAIN-18",
            "brand": "Example",
            "subjectName": "Пилы",
            "description": "Описание товара",
            "photos": [{"big": "https://example.test/product.jpg"}],
            "dimensions": {"length": 40, "width": 20, "height": 15, "weightBrutto": 2.5},
            "characteristics": [{"name": "Цвет", "value": ["Красный", "Чёрный"]}],
        }]
    }

    card = normalise_card(payload, 861519993)

    assert card is not None
    assert card["title"] == "Цепная пила"
    assert card["photo_url"] == "https://example.test/product.jpg"
    assert card["dimensions"]["weight"] == 2.5
    assert card["characteristics"] == [{"name": "Цвет", "value": "Красный, Чёрный"}]


def test_price_is_normalised_from_official_shape():
    payload = {
        "data": {
            "listGoods": [{
                "nmID": 861519993,
                "currencyIsoCode4217": "RUB",
                "discount": 20,
                "sizes": [
                    {"techSizeName": "S", "price": 3000, "discountedPrice": 2400, "clubDiscountedPrice": 2300},
                    {"techSizeName": "M", "price": 3200, "discountedPrice": 2500, "clubDiscountedPrice": 2400},
                ],
            }]
        }
    }

    price = normalise_price(payload, 861519993)

    assert price is not None
    assert price["price"] == 3000
    assert price["discounted_price"] == 2400
    assert price["club_price"] == 2300
    assert len(price["sizes"]) == 2


def test_good_card_supplies_article_missing_from_chat_root():
    chat = Chat(account_id="pobeda", wb_chat_id="chat-1", buyer_name="Никита")

    _apply_product_fields(chat, {
        "goodCard": {
            "nmID": 123456789,
            "vendorCode": "SELLER-1",
            "title": "Товар из goodCard",
        }
    })

    assert chat.article == "123456789"
    assert chat.seller_article == "SELLER-1"
    assert chat.product == "Товар из goodCard"


def make_test_database():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, expire_on_commit=False)
    with test_session() as session:
        account = Account(id="pobeda", name="ИП Учебный В. В.", token_env="WB_TOKEN_POBEDA")
        session.add(account)
        session.flush()
        chat = Chat(
            account_id=account.id,
            wb_chat_id="chat-workflow",
            buyer_name="Никита",
            article="123456789",
            product="Тестовый товар",
            workflow_status="Новый",
            is_demo=True,
        )
        session.add(chat)
        session.commit()
        return test_session, chat.id


def test_legacy_chat_status_cannot_be_changed():
    test_session, chat_id = make_test_database()

    def override_db():
        with test_session() as session:
            yield session

    main_module.app.dependency_overrides[main_module.get_db] = override_db
    try:
        response = TestClient(main_module.app).patch(
            f"/api/chats/{chat_id}/workflow-status",
            json={"status": "В работе"},
        )
    finally:
        main_module.app.dependency_overrides.clear()

    assert response.status_code == 404
    with test_session() as session:
        assert session.scalar(select(Chat).where(Chat.id == chat_id)).workflow_status == "Новый"


def test_sending_demo_message_does_not_change_legacy_chat_status(monkeypatch):
    test_session, chat_id = make_test_database()
    with test_session() as session:
        chat = session.get(Chat, chat_id)
        chat.workflow_status = "В работе"
        session.commit()

    def override_db():
        with test_session() as session:
            yield session

    main_module.app.dependency_overrides[main_module.get_db] = override_db
    monkeypatch.setattr(main_module, "settings", Settings(_env_file=None, app_mode="demo"))
    try:
        response = TestClient(main_module.app).post(
            f"/api/chats/{chat_id}/messages", json={"text": "Проверяем товар"},
        )
    finally:
        main_module.app.dependency_overrides.clear()

    assert response.status_code == 200
    with test_session() as session:
        assert session.get(Chat, chat_id).workflow_status == "В работе"


def test_product_endpoint_returns_demo_card_without_network(monkeypatch):
    test_session, chat_id = make_test_database()

    def override_db():
        with test_session() as session:
            yield session

    main_module.app.dependency_overrides[main_module.get_db] = override_db
    monkeypatch.setattr(main_module, "settings", Settings(_env_file=None, app_mode="demo"))
    try:
        response = TestClient(main_module.app).get(f"/api/chats/{chat_id}/product")
    finally:
        main_module.app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "demo"
    assert payload["card"]["nm_id"] == 123456789
    assert payload["price"]["discounted_price"] == 2966
    assert payload["diagnostics"]["app_version"] == "0.5.0"


def test_chat_list_filters_by_unread_without_exposing_legacy_status():
    test_session, chat_id = make_test_database()
    with test_session() as session:
        session.add_all([
            Chat(
                account_id="pobeda",
                wb_chat_id="chat-work",
                buyer_name="Марина",
                workflow_status="В работе",
                unread=2,
            ),
            Chat(
                account_id="pobeda",
                wb_chat_id="chat-wait",
                buyer_name="Оксана",
                workflow_status="Ждём покупателя",
            ),
        ])
        session.commit()

    def override_db():
        with test_session() as session:
            yield session

    main_module.app.dependency_overrides[main_module.get_db] = override_db
    try:
        response = TestClient(main_module.app).get(
            "/api/chats?account_id=pobeda&read_filter=unread&limit=50"
        )
    finally:
        main_module.app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["counts"] == {"all": 3, "unread": 1}
    assert payload["shown_total"] == 1
    assert len(payload["chats"]) == 1
    assert payload["chats"][0]["buyer_name"] == "Марина"
    assert "workflow_status" not in payload["chats"][0]


def test_home_exposes_build_version_and_disables_cache(monkeypatch, sign_in_pilot):
    sessions, _ = make_test_database()
    monkeypatch.setattr(main_module, "auth_session_factory", sessions)

    def home_db():
        with sessions() as db:
            yield db

    monkeypatch.setitem(main_module.app.dependency_overrides, main_module.get_db, home_db)
    client = TestClient(main_module.app)
    assert 'class="version-pill"' not in client.get("/").text
    sign_in_pilot(client, sessions, "owner")
    response = client.get("/")

    assert response.status_code == 200
    assert "v0.5.0" in response.text
    assert f"app.js?v={main_module.STATIC_REVISION}" in response.text
    assert response.headers["cache-control"] == "no-store, max-age=0"
    assert response.headers["x-crm-version"] == "0.5.0"
    assert 'id="workflowStatus"' not in response.text
    assert 'data-filter="work"' not in response.text


def test_order_drawer_has_real_clickable_tabs():
    response = TestClient(main_module.app).get("/")

    assert response.status_code == 200
    for tab in ("order", "return", "review", "photo"):
        assert f'data-order-tab="{tab}"' in response.text
        assert f'data-order-panel="{tab}"' in response.text

    assert 'id="drawerOrderStatus"' in response.text
    assert 'id="drawerReviewRating"' in response.text


def test_internal_note_keeps_unsaved_draft_per_account_and_chat():
    source = (Path(__file__).parents[1] / "app" / "static" / "app.js").read_text(encoding="utf-8")

    assert "noteDrafts: new Map()" in source
    assert "`${state.activeChat.account_id}:${state.activeChat.id}`" in source
    assert "Есть несохранённый локальный черновик" in source
    assert "state.noteDrafts.delete(draftKey)" in source


def test_ui_diagnostics_use_defined_date_formatter():
    source = (Path(__file__).parents[1] / "app" / "static" / "app.js").read_text(encoding="utf-8")

    assert "formatDate(" not in source
    assert "formatTime(bridge.last_observation_at, true)" in source


def test_mobile_layout_keeps_settings_navigation_available():
    source = (Path(__file__).parents[1] / "app" / "static" / "app.css").read_text(encoding="utf-8")

    mobile = source.split("@media (max-width: 760px)", 1)[1]
    assert ".rail { display: none; }" not in mobile
    assert ".rail { width: 54px; flex-basis: 54px;" in mobile
