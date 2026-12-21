import json

from app import account_registry as registry


def test_all_is_narrowed_to_personal_set_and_falls_back():
    ids = ["a", "b", "c", "d"]
    assert registry.narrow_all(ids) == ids
    token = registry.set_viewer_accounts(json.dumps(["b", "d", "gone"]))
    try:
        assert registry.narrow_all(ids) == ["b", "d"]
    finally:
        registry.viewer_accounts.reset(token)
    token = registry.set_viewer_accounts(json.dumps(["gone"]))
    try:
        assert registry.narrow_all(ids) == ids
    finally:
        registry.viewer_accounts.reset(token)
    token = registry.set_viewer_accounts("not json")
    try:
        assert registry.narrow_all(ids) == ids
    finally:
        registry.viewer_accounts.reset(token)
