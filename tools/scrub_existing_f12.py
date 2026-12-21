"""Remove buyer identifiers from previously saved local F12 JSON.

Run without arguments for counts. --apply creates a unique SQLite backup first.
"""

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from app.database import SessionLocal, engine
from app.internal_bridge import sanitize
from app.models import InternalWbObservation, ReturnSnapshot, ReviewSnapshot


def scrub(raw: str) -> tuple[str, bool]:
    value = json.loads(raw or "{}")
    cleaned = json.dumps(sanitize(value), ensure_ascii=False, sort_keys=True, default=str)
    return cleaned, cleaned != json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def main() -> None:
    apply = sys.argv[1:] == ["--apply"]
    if sys.argv[1:] and not apply:
        raise SystemExit("usage: scrub_existing_f12.py [--apply]")
    candidates = (
        (InternalWbObservation, ("request_json", "response_json")),
        (ReviewSnapshot, ("raw_json",)),
        (ReturnSnapshot, ("raw_json",)),
    )
    pending = []
    with SessionLocal() as db:
        for model, fields in candidates:
            count = 0
            for row in db.scalars(select(model)).all():
                for field in fields:
                    cleaned, changed = scrub(getattr(row, field))
                    if changed:
                        count += 1
                        pending.append((row, field, cleaned))
            print(f"{model.__tablename__}: {count} JSON fields need cleaning")
        if not apply or not pending:
            return
        db_path = Path(engine.url.database or "").resolve()
        if not db_path.is_file() or db_path.suffix != ".db":
            raise RuntimeError("Expected an existing local SQLite database")
        backup = db_path.with_name(f"{db_path.stem}_before_f12_scrub_{datetime.now():%Y%m%d_%H%M%S}.db")
        if backup.exists():
            raise FileExistsError(backup)
        with sqlite3.connect(db_path) as source, sqlite3.connect(backup) as target:
            source.backup(target)
        for row, field, cleaned in pending:
            setattr(row, field, cleaned)
            if isinstance(row, InternalWbObservation) and field == "response_json":
                row.response_size = len(cleaned.encode("utf-8"))
        db.commit()
        print(f"cleaned={len(pending)} backup={backup.name}")


if __name__ == "__main__":
    main()
