from app.developer_auth import create_developer_token, verify_developer_token


def test_developer_token_is_signed_and_expires():
    token = create_developer_token("strong-password", hours=2, now=1_000)
    assert verify_developer_token(token, "strong-password", now=1_001)
    assert not verify_developer_token(token, "wrong-password", now=1_001)
    assert not verify_developer_token(token, "strong-password", now=8_201)


def test_tampered_developer_token_is_rejected():
    token = create_developer_token("strong-password", now=1_000)
    assert not verify_developer_token(token + "broken", "strong-password", now=1_001)

