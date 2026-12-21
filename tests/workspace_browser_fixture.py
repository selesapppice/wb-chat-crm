"""Render the production template and its includes for isolated browser tests."""

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape


def signed_in_request(scope="user-1"):
    return {"state": {"auth_user": {"id": int(scope.split("-")[-1]), "role": "manager",
                                   "visible_accounts_json": None, "display_name": "Тест"}}}


def workspace_page(root, *, owner=False, allowed=None):
    env = Environment(loader=FileSystemLoader(root / "app/templates"), autoescape=select_autoescape(("html",)))
    return env.get_template("workspace.html").render(local_state_scope="user-1", request=signed_in_request(),
                                                     owner=owner, allowed=allowed, operations_access=False, team_link=False)


def serve_workspace(page, *, owner=False):
    """Use the production workspace template with the requested ownership flag."""
    # Preserve the section-only grants from test_workspace_switch_layout.ui.
    allowed = ["chats", "orders", "reports", "reviews", "analytics", "returns", "questions"]
    html = workspace_page(Path(__file__).resolve().parents[1], owner=owner, allowed=allowed)

    def serve(route):
        if route.request.method != "GET":
            return route.fallback()
        route.fulfill(content_type="text/html; charset=utf-8", body=html)

    page.route("http://layout.test/workspace?*", serve)
