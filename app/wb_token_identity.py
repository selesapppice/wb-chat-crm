"""Local preflight for a WB API token's declared seller identity.

JWT payloads are not trusted as proof of authenticity. Wildberries validates
the signature and permissions on actual API calls. This check prevents an
accidental cross-cabinet token from being saved to an already paired account.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from uuid import UUID


class TokenIdentityError(ValueError):
    pass


def seller_and_expiry(token: str) -> tuple[str, int]:
    """Read ownership for duplicate checks, including expired historical credentials."""
    parts = token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        raise TokenIdentityError("wb_token_format_invalid")
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        if len(raw) > 16_384:
            raise ValueError("payload_too_large")
        payload = json.loads(raw)
        seller_id = str(UUID(str(payload["sid"]))).lower()
        expiry = int(payload["exp"])
    except (ValueError, OverflowError, KeyError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise TokenIdentityError("wb_token_identity_unavailable") from exc
    return seller_id, expiry


def declared_seller_id(token: str) -> str:
    seller_id, expiry = seller_and_expiry(token)
    if expiry <= time.time():
        raise TokenIdentityError("wb_token_expired")
    return seller_id


def check_account_binding(token: str, supplier_id: str | None) -> bool:
    seller_id = declared_seller_id(token)
    if supplier_id is None:
        return False
    if seller_id != supplier_id.strip().lower():
        raise TokenIdentityError("wb_token_other_cabinet")
    return True


def require_feedback_write_access(token: str, supplier_id: str | None) -> None:
    _require_write_access(token, supplier_id, 7, "wb_token_feedback_category_required")


def require_return_write_access(token: str, supplier_id: str | None) -> None:
    _require_write_access(token, supplier_id, 11, "wb_token_returns_category_required")


def _require_write_access(token: str, supplier_id: str | None, category_bit: int, category_error: str) -> None:
    """Preflight documented JWT bits; WB remains the final signature/permission authority."""
    if not check_account_binding(token, supplier_id):
        raise TokenIdentityError("wb_token_cabinet_binding_missing")
    try:
        encoded = token.strip().split(".")[1]
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        payload = json.loads(raw)
        mask = payload["s"]
        if isinstance(mask, bool) or not isinstance(mask, int) or mask < 0:
            raise ValueError("bad_access_mask")
    except (IndexError, ValueError, KeyError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise TokenIdentityError("wb_token_permissions_unavailable") from exc
    if payload.get("t") is True or payload.get("acc") == 2:
        raise TokenIdentityError("wb_test_token_not_for_production")
    if not mask & (1 << category_bit):
        raise TokenIdentityError(category_error)
    if mask & (1 << 30):
        raise TokenIdentityError("wb_token_read_only")
