"""Returned share of distinct purchases sold in a period, using today's evidence."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select

from .analytics_calendar import MOSCOW, business_day
from .models import OfficialOrderFeedSnapshot, ReturnHistorySnapshot, SalesReportOperation
from .return_events import return_events
from .sales_report import active_sales_rows

CACHE_SECONDS = 6 * 3600


SCOPE = ("Доля возвратов = возвращённые позиции / подтверждённые выкупы выбранного периода. "
         "Период определяется датой продажи WB, возвраты учитываются по последним загруженным данным на сегодня. "
         "Одна позиция учитывается один раз по кабинету, заказу и артикулу. Заявка или выплата сотрудником "
         "не подтверждает возврат товара. Расчёт использует сохранённые выкупы; пройденные периоды показаны в источниках данных. "
         "Позиции без даты продажи или с противоречивыми датами и артикулами исключены.")


@dataclass(frozen=True)
class Buyout:
    account: str
    rid: str
    article: str
    day: date
    evidence: str | None
    reports: tuple[str, ...]
    name: str | None
    category: str | None


def inputs_revision(db, account):
    """Только то, что читает _buyout_cohort: новые сообщения и отзывы не сбрасывают дорогой расчёт."""
    from .response_cache import write_generation
    line, history, feed = SalesReportOperation, ReturnHistorySnapshot, OfficialOrderFeedSnapshot
    parts = (
        db.execute(select(func.count(), func.max(line.observed_at)).where(line.account_id == account)).one(),
        db.execute(select(func.count(), func.max(history.refreshed_at)).where(history.account_id == account)).one(),
        db.execute(select(func.count(), func.max(feed.observed_at)).where(feed.account_id == account)).one(),
    )
    writes = tuple(write_generation(model.__tablename__, account) for model in (line, history, feed))
    return repr([tuple(part) for part in parts] + [writes])


def buyout_cohort(db, accounts, *, today=None):
    """Каждый кабинет считается и кэшируется отдельно: при новых данных пересчитывается только он."""
    from .response_cache import get_or_compute
    today = today or datetime.now(MOSCOW).date()
    for account in accounts:
        yield from get_or_compute(db, ("buyout_cohort", account, today), [account],
                                  lambda account=account: list(_buyout_cohort([account], db, today)),
                                  ttl=CACHE_SECONDS, current=inputs_revision(db, account))


def _buyout_cohort(accounts, db, today):
    sales, returns, articles = {}, defaultdict(list), {}
    # Financial history can contain hundreds of thousands of operations.
    # Project only cohort evidence, without retaining full ORM entities.
    line = SalesReportOperation
    lines = db.execute(select(line.account_id, line.rid, line.nm_id, line.operation,
                              line.event_date, line.report_id, line.title, line.subject).where(
        line.account_id.in_(accounts), active_sales_rows()).execution_options(yield_per=1000))
    for row in lines:
        if not row.rid or not row.nm_id:
            continue
        key = row.account_id, row.rid, row.nm_id
        if row.operation == "sale":
            prior = sales.get(key)
            if prior is None:
                sales[key] = row
            elif isinstance(prior, list):
                prior.append(row)
            else:
                sales[key] = [prior, row]
            order_key = row.account_id, row.rid
            article = articles.setdefault(order_key, row.nm_id)
            if article != row.nm_id:
                articles[order_key] = None
        elif row.operation == "return":
            returns[key].append((row.event_date, "Возврат в отчёте реализации WB"))
    for event in return_events(db, accounts):
        if event.rid and event.nm_id:
            returns[event.account_id, event.rid, event.nm_id].append((event.day, "История возвратов WB"))
    for row in db.scalars(select(OfficialOrderFeedSnapshot).where(
            OfficialOrderFeedSnapshot.account_id.in_(accounts),
            OfficialOrderFeedSnapshot.status.in_(("return", "returnDefective")))):
        returns[row.account_id, row.srid, row.nm_id].append(
            (business_day(row.updated_at_wb), "Статус возврата в ленте WB"))
    for (account, rid, article), rows in sales.items():
        if articles[account, rid] != article:
            continue
        if not isinstance(rows, list):
            row = rows
            day = row.event_date
            reports = (row.report_id,) if row.report_id else ()
            name, category = row.title or None, row.subject or None
        else:
            days = {row.event_date for row in rows if row.event_date is not None}
            if len(days) != 1:
                continue
            day = next(iter(days))
            reports = tuple(sorted({row.report_id for row in rows if row.report_id}))

            def agreed(field, rows=rows):
                values = {getattr(row, field) for row in rows if getattr(row, field)}
                return next(iter(values)) if len(values) == 1 else None

            name, category = agreed("title"), agreed("subject")
        if day is None or day > today:
            continue
        evidence = sorted({label for stamp, label in returns.get((account, rid, article), ())
                           if stamp is None or day <= stamp <= today})
        yield Buyout(account, rid, article, day, "; ".join(evidence) or None,
                     reports, name, category)
