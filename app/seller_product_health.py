"""Database-only coverage of saved Seller product observations."""
from datetime import timedelta, timezone
from sqlalchemy import func, select
from .models import Chat, SyncState, SellerProductDetail, SellerProductFeedbackReport

SELLER_PRODUCT_SOURCES = {
    "seller_product_catalog": "Карточки товаров Seller",
    "seller_product_prices": "Цены и скидки Seller",
    "seller_product_feedback": "Отзывы о товарах Seller",
    "seller_product_full": "Полные карточки Seller",
    "seller_product_metrics": "Воронка и история товаров Seller",
    "public_product_card": "Публичные карточки WB",
}


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def product_source_health(db, account_id, now, *, scheduled=False):
    now = _utc(now)
    wanted = select(Chat.article.label("article"), func.count(Chat.id).label("chats")).where(
        Chat.account_id == account_id, Chat.is_demo.is_(False), Chat.article.is_not(None),
        Chat.article != "").group_by(Chat.article).subquery()
    total_products, total_chats = db.execute(select(func.count(), func.coalesce(func.sum(wanted.c.chats), 0))
                                            .select_from(wanted)).one()
    result = []
    for source, label in SELLER_PRODUCT_SOURCES.items():
        model = SellerProductFeedbackReport if source.endswith("feedback") else SellerProductDetail
        query = select(func.count(model.nm_id), func.coalesce(func.sum(wanted.c.chats), 0),
                       func.min(model.observed_at), func.max(model.observed_at)).select_from(
                       wanted).join(model, (model.account_id == account_id) & (model.nm_id == wanted.c.article))
        if model is SellerProductDetail:
            query = query.where(model.kind == ("public" if source == "public_product_card" else "prices" if source.endswith("prices") else "detail" if source.endswith("full") else "metrics" if source.endswith("metrics") else "catalog"))
        count, chats, oldest, newest = db.execute(query).one()
        oldest, newest = _utc(oldest), _utc(newest)
        age = max(0, int((now - oldest).total_seconds())) if oldest else None
        stale = oldest is not None and now - oldest >= timedelta(hours=24)
        status = "pending" if not count else "stale" if stale else "partial" if count < total_products else "saved"
        statuses = {"pending": "Ещё не загружено", "stale": "Нужно обновить",
                    "partial": "Есть пропуски", "saved": "Сохранено"}
        state = db.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == source))
        result.append(dict(
            id=source, label=label, status=status, status_label=statuses[status],
            last_attempt_at=None, last_success_at=None, last_data_at=newest.isoformat() if newest else None,
            oldest_data_at=oldest.isoformat() if oldest else None, age_seconds=age, last_result_count=count,
            result_label=f"Товары {count} из {total_products} · чаты {chats} из {total_chats}",
            coverage=dict(products=count, total_products=total_products, chats=chats, total_chats=total_chats),
            last_error=None, can_retry=False, retry_at=None, manual_import=True,
            retry_reason="Обновление вручную через открытый кабинет AdsPower. Здесь показаны сохранённые данные."))
        if source == "public_product_card":
            result[-1]["retry_reason"] = "Обновление вручную по адресу, найденному в публичной карточке WB. Автоматическое обновление пока не подключено."
        if scheduled:
            row=result[-1]
            row["retry_reason"]="Обновляется раз в сутки при работающей CRM и открытом профиле AdsPower. После сбоя повтор через час, при ограничении WB — через три часа."
            if source == "public_product_card":
                row["retry_reason"]="Обновляется раз в сутки при работающей CRM по сохранённым публичным адресам WB. Открытый AdsPower для обновления этих адресов не требуется."
            row["scheduled"]=True
            if state:
                row["collection_attempt_at"]=_utc(state.last_sync_at).isoformat() if state.last_sync_at else None
                row["collection_success_at"]=_utc(state.last_success_at).isoformat() if state.last_success_at else None
                if state.status in ("running","error"):
                    row["status"]=state.status
                    row["status_label"]="Обновляется" if state.status=="running" else "Ошибка обновления"
                    row["last_error"]=state.last_error if state.last_error in (
                        "Обновление прервано при остановке CRM.", "WB ограничил частоту запросов (429).",
                        "WB отклонил доступ к данным.",
                        "Обновление не завершено. Проверьте открытый профиль Железогло и вход в Seller.") else None
    return result
