"""Render the production template and its includes for isolated browser tests."""

from jinja2 import Environment, FileSystemLoader, select_autoescape


def signed_in_request(scope="user-1"):
    return {"state": {"auth_user": {"id": int(scope.split("-")[-1]), "role": "manager",
                                   "visible_accounts_json": None, "display_name": "Тест"}}}


def workspace_page(root):
    env = Environment(loader=FileSystemLoader(root / "app/templates"), autoescape=select_autoescape(("html",)))
    return env.get_template("workspace.html").render(local_state_scope="user-1", request=signed_in_request())
