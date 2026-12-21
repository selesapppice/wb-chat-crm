"""Synthetic, independently bound seller identity for offline read tests."""
import base64
import json
from uuid import NAMESPACE_DNS, UUID, uuid5

from app.models import CabinetReadBinding


def test_sid_for(account):
    return str(uuid5(NAMESPACE_DNS, account + ".example.invalid"))


def fixture_token_for(account):
    data = json.dumps({"sid": test_sid_for(account), "exp": 4102444800, "acc": 3, "for": "self", "t": False}).encode()
    return "test." + base64.urlsafe_b64encode(data).decode().rstrip("=") + ".unsigned"


def bind_fixture(db, account):
    db.add(CabinetReadBinding(account_id=account, supplier_id=test_sid_for(account)))


def synthetic_token(tier, seller=1):
    claims = {"sid": str(UUID(int=seller)), "t": tier == "test",
              "acc": {"basic": 1, "test": 2, "personal": 3, "service": 4, "unknown": 0}[tier]}
    if tier in ("personal", "service"):
        claims["for"] = "self" if tier == "personal" else "asid:synthetic"
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"test.{payload}.fixture"
