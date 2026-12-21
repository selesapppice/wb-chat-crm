"""Import one review proposal from a local SQLite snapshot of the older AI panel."""
import argparse
from pathlib import Path

from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError

from app.database import SessionLocal, engine
from app.review_ai_import import (CABINETS, ImportedReviewSuggestion, ImportRefused, import_review_suggestion,
                                  local_database_file)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Импортировать одно предложение AI из отдельной копии старой CRM.")
    parser.add_argument("--snapshot", type=Path, required=True, help="Закрытая локальная SQLite-копия старой CRM")
    parser.add_argument("--account-id", choices=sorted(CABINETS), required=True)
    parser.add_argument("--feedback-id", required=True, help="Точный WB ID отзыва")
    parser.add_argument("--rec-id", type=int, required=True, help="Номер записи отзыва в старой CRM")
    args = parser.parse_args(argv)
    try:
        target = engine.url.database
        if engine.dialect.name != "sqlite" or not target or target == ":memory:":
            raise ImportRefused("Для импорта нужна существующая локальная SQLite-база CRM.")
        if local_database_file(target).samefile(local_database_file(args.snapshot)):
            raise ImportRefused("Укажите отдельную копию старой CRM.")
        tables = set(inspect(engine).get_table_names())
        if not {"accounts", "review_snapshots"} <= tables:
            raise ImportRefused("В целевой базе отсутствуют таблицы действующей CRM.")
        if ImportedReviewSuggestion.__tablename__ not in tables:
            raise ImportRefused("Откройте обновлённую CRM локально, чтобы применить штатное обновление базы.")
        with SessionLocal() as db:
            result = import_review_suggestion(db, args.snapshot, args.account_id, args.feedback_id, args.rec_id)
    except ImportRefused as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, SQLAlchemyError):
        parser.exit(1, "Не удалось открыть локальную базу или завершить импорт.\n")
    print("Предложение доступно в карточке отзыва." if result["state"] == "ready"
          else "В снимке нет готового подтверждённого предложения для этого отзыва.")


if __name__ == "__main__":
    main()
