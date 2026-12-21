"""Create synthetic login accounts only. Never imports a live CRM database."""
import json
import os
from pathlib import Path
import secrets

from app.config import get_settings
from app.database import create_schema, SessionLocal
from app.models import User
from app.services import ensure_accounts
from app.user_auth import hash_password


def main():
    settings = get_settings()
    root = Path("/var/lib/wb-crm-test")
    if settings.database_url != "sqlite:////var/lib/wb-crm-test/crm.db":
        raise RuntimeError("Refusing to initialize outside the isolated test database")
    if (root / "crm.db").exists():
        raise RuntimeError("Test database already exists; refusing to overwrite")
    os.umask(0o077)
    create_schema()
    credentials = {"url": settings.public_origin}
    with SessionLocal() as db:
        ensure_accounts(db, settings)
        for role in ("manager", "employee"):
            password = secrets.token_urlsafe(24)
            salt, digest = hash_password(password)
            login = "test_" + role
            db.add(User(login=login, display_name="Server test " + role,
                        role=role, active=True, password_salt=salt, password_hash=digest))
            credentials[role] = {"login": login, "password": password}
        db.commit()
    with (root / "test-access.json").open("x", encoding="utf-8") as stream:
        json.dump(credentials, stream)
    print("Created isolated test database and two synthetic users; no WB credentials.")


if __name__ == "__main__":
    main()
