"""Keep authentication checks in tests isolated from the user's CRM database."""

import pytest
import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_module
from app.models import CrmOwner, OwnerCodeChallenge, OwnerTelegramFactor, User, UserAccessProfile, UserSession
from app.user_auth import AUTH_COOKIE, issue_session


@pytest.fixture(autouse=True)
def configured_test_browser(monkeypatch):
    """Use the explicitly configured local Chromium in every browser test."""
    executable = os.environ.get("CRM_TEST_CHROMIUM_PATH")
    if not executable:
        return
    try:
        from playwright.sync_api import BrowserType
    except ImportError:
        return
    original = BrowserType.launch

    def launch(browser_type, *args, **kwargs):
        if browser_type.name == "chromium" and not kwargs.get("executable_path"):
            kwargs["executable_path"] = executable
        return original(browser_type, *args, **kwargs)

    monkeypatch.setattr(BrowserType, "launch", launch)


@pytest.fixture(autouse=True)
def fresh_process_caches(monkeypatch):
    """In-memory caches and watched-cabinet state must not leak between synthetic databases."""
    from app import response_cache, watch_state
    # Synthetic tests change data between requests and expect the new numbers at once.
    monkeypatch.setattr(response_cache, "STALE_SECONDS", 0)
    response_cache.clear()
    watch_state.reset()
    yield
    response_cache.clear()
    watch_state.reset()


@pytest.fixture(autouse=True)
def simulated_sleep_history(monkeypatch):
    # Health panels in synthetic tests must not read the operator's System log.
    from app import chat_sync_metrics
    monkeypatch.setattr(chat_sync_metrics, "local_sleep_periods", lambda: ())


@pytest.fixture
def two_synthetic_accounts(monkeypatch):
    """The in-memory rows in these tests must not depend on the laptop's active pilot."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "active_accounts", "zhelezoglo,darashina")


@pytest.fixture
def sign_in_pilot():
    """Issue credentials in the same temporary database as the synthetic records.

    role="owner" signs in the CRM owner (a manager account with a configured second step).
    """
    def sign_in(client, sessions, role="employee"):
        owner = role == "owner"
        stored_role = "manager" if owner else role
        with sessions.begin() as db:
            user = User(login="pilot-" + role, display_name="Тест", role=stored_role, active=True,
                        password_salt="-", password_hash="-",
                        two_factor_json='{"state":"active"}' if owner else None)
            db.add(user)
            db.flush()
            uid = user.id
            if owner:
                db.add(CrmOwner(singleton=1, user_id=uid, claimed_via="first_setup"))
            token = issue_session(db, user)
        client.cookies.set(AUTH_COOKIE, token)
        response = client.get("/api/auth/me", headers={"X-CRM-User": str(uid)})
        assert response.status_code == 200
        principal = response.json()["user"]
        assert principal["id"] == uid and principal["role"] == stored_role
        assert principal["is_owner"] is owner and principal["owner_factor"] is owner
        return {"name": AUTH_COOKIE, "value": token, "url": str(client.base_url),
                "httpOnly": True, "sameSite": "Strict"}

    return sign_in


@pytest.fixture(autouse=True)
def no_real_telegram(monkeypatch):
    """No test may reach api.telegram.org: an unexpected send fails like a refused delivery."""
    from app import owner_telegram

    class Refusing:
        def send(self, token, chat_id, text):
            return owner_telegram.Delivery("failed", "network")

    monkeypatch.setattr(owner_telegram, "transport", Refusing())


@pytest.fixture
def owner_step_ready(monkeypatch):
    """For modules that test other features: treat the owner's second step as already configured.

    The gate itself (owner without a second step cannot administer) is covered in
    test_owner_admin.py and test_two_factor.py, which do not use this fixture.
    """
    from app import access_control
    monkeypatch.setattr(access_control, "owner_second_factor", lambda db, user: True)


@pytest.fixture(autouse=True)
def isolated_auth_sessions(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (User, UserSession, CrmOwner, UserAccessProfile, OwnerTelegramFactor, OwnerCodeChallenge):
        model.__table__.create(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(main_module, "auth_session_factory", sessions)
    yield
    engine.dispose()


@pytest.fixture(autouse=True)
def isolated_quota_state(monkeypatch):
    from app import wb_rate_limits
    monkeypatch.setattr(wb_rate_limits, "_memory", {})
    monkeypatch.setattr(wb_rate_limits, "_quota_path", None)
