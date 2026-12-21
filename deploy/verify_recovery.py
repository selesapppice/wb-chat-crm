"""Exercise the existing online snapshot and isolated restore drill on Linux."""
import json
from pathlib import Path

from app.config import get_settings
from app.local_backup import create_backup, recovery_drill, sqlite_database_path


def main():
    settings = get_settings()
    database = sqlite_database_path(settings.database_url)
    if database != Path("/var/lib/wb-crm-test/crm.db"):
        raise RuntimeError("This acceptance drill is limited to the server test database")
    snapshot = create_backup(database, directory=settings.backup_directory)
    result = recovery_drill(snapshot, scratch_parent=database.parent / "tmp")
    print(json.dumps({"snapshot": str(snapshot), "recovery": result}))


if __name__ == "__main__":
    main()
