"""Server-side map from every CRM page and API route to the access it needs.

Each rule is (methods, path pattern, requirement). A requirement is PUBLIC,
ANY (any signed-in user), OWNER (owner, e.g. to set up the second step),
ADMIN (owner with an active second step) or a tuple of groups: every group
must be satisfied by holding at least one permission from it.
Unknown routes are owner-administration only, so a new route cannot become
visible to employees until it is classified here.
"""
from __future__ import annotations

import re

from .access_control import DATA_SECTIONS, WORKSPACE_SECTIONS

PUBLIC, ANY, OWNER, ADMIN = "public", "any", "owner", "admin"
G, P, U, A, D = frozenset({"GET"}), frozenset({"POST"}), frozenset({"PUT"}), frozenset({"PATCH"}), frozenset({"DELETE"})
SEG = r"[^/]+"
DATA = tuple(sorted(DATA_SECTIONS))
REPLIES = ("chats", "questions", "returns")


def need(*groups) -> tuple[tuple[str, ...], ...]:
    return tuple((group,) if isinstance(group, str) else tuple(group) for group in groups)


_RULES: list[tuple[frozenset[str], str, object]] = [
    # Pages
    (G, r"/", need("chats")),
    (G, r"/workspace", need(WORKSPACE_SECTIONS)),
    (G, r"/operations", need("operations")),
    (G, r"/users", ANY),
    (G, r"/(docs|docs/oauth2-redirect|redoc|openapi\.json)", ADMIN),
    # Sign-in and personal settings
    (G, r"/login", PUBLIC), (G, r"/favicon\.ico", PUBLIC), (G, r"/api/health", PUBLIC),
    (G, r"/api/auth/status", PUBLIC), (P, r"/api/auth/(setup|login|logout)", PUBLIC),
    (G, r"/api/auth/me", ANY), (G, r"/api/auth/2fa", ANY), (P, r"/api/auth/2fa/(start|confirm|disable)", ANY),
    (G | U, r"/api/auth/cabinets", need(DATA)),
    # Owner: claim, own second step, administration
    (G, r"/api/owner/status", ANY), (P, r"/api/owner/claim", ANY),
    (G, r"/api/owner/telegram", OWNER), (P, r"/api/owner/telegram/(reauth|bind|confirm|disable|recovery)", OWNER),
    (G | P, r"/api/auth/users", ADMIN), (A, r"/api/auth/users/\d+", ADMIN),
    (G | U, r"/api/auth/users/\d+/pult-permissions", ADMIN),
    (G, r"/api/local-settings/api-tokens", need("chats")),
    (P, r"/api/local-settings/api-tokens", ADMIN), (D, r"/api/local-settings/api-tokens/" + SEG, ADMIN),
    (U, r"/api/local-settings/cabinets/" + SEG + "/reading", ADMIN),
    (P, r"/api/local-settings/cabinets", ADMIN), (U, r"/api/local-settings/cabinets/" + SEG + "/adspower", ADMIN),
    (G, r"/api/local-settings/cabinets/" + SEG + "/write-permissions", ADMIN),
    (U, r"/api/local-settings/cabinets/" + SEG + "/write-permissions/" + SEG, ADMIN),
    (A, r"/api/ai-settings(/unavailable)?", ADMIN),
    (U, r"/api/workspace/return-deadline-settings", ADMIN),
    (A, r"/api/negative-feedback/threshold", ADMIN), (P, r"/api/negative-feedback/reasons", ADMIN),
    (U, r"/api/report-period/schedule", ADMIN),
    # Chats
    (G, r"/api/accounts", need("chats")), (P, r"/api/accounts/" + SEG + "/sync", need("chats")),
    (P, r"/api/chats/read-all", need("chats")),
    (G, r"/api/chat-list-changes", need("chats")), (G, r"/api/chats", need("chats")),
    (G, r"/api/chats/\d+(/case-card|/messages|/note|/product|/send-intent)?", need("chats")),
    (U, r"/api/chats/\d+/note", need("chats")), (P, r"/api/chats/\d+/read", need("chats")),
    (P, r"/api/chats/\d+/messages", need("chats", "chats.send")),
    (P, r"/api/chats/\d+/return-decision", need("chats", "returns.decide")),
    (G | P, r"/api/chats/\d+/reports", need("chats", "reports")),
    (G, r"/api/media/" + SEG + r"/chat/\d+/" + SEG, need("chats")),
    (G, r"/api/media/" + SEG + r"/review/\d+/" + SEG, need(("reviews", "chats"))),
    (G, r"/api/media/" + SEG + r"/question/\d+/" + SEG, need("questions")),
    (G, r"/api/media/" + SEG + r"/return/\d+/" + SEG, need(("returns", "chats"))),
    (G | P, r"/api/reply-templates/" + SEG, need(REPLIES)), (D, r"/api/reply-templates/" + SEG + "/" + SEG, need(REPLIES)),
    (G, r"/api/source-status", need(DATA)), (P, r"/api/source-status/" + SEG + "/" + SEG + "/retry", need("sources.retry")),
    (G, r"/api/ai-settings", need(DATA)),
    (G, r"/api/ai-work", need(("questions", "reviews"))),
    (P, r"/api/ai-work/(draft|\d+/resolve)", need(("questions", "reviews"))),
    # Workspace sections
    (G, r"/api/workspace/meta", need(DATA)),
    (G, r"/api/workspace/(questions|question-products)", need("questions")),
    (G, r"/api/workspace/(reviews|review-products)", need("reviews")),
    (G, r"/api/workspace/reviews/" + SEG + "/" + SEG + "/ai-suggestion", need("reviews")),
    (G, r"/api/workspace/returns", need("returns")),
    (G, r"/api/workspace/returns/" + SEG + "/" + SEG + "/decision", need("returns")),
    (P, r"/api/workspace/returns/" + SEG + "/" + SEG + "/decision", need("returns", "returns.decide")),
    (G, r"/api/workspace/return-deadline-settings", need(("returns", "chats"))),
    (G, r"/api/workspace/orders", need("orders")),
    (G | U | D, r"/api/workspace/drafts/question/" + SEG + "/" + SEG, need("questions")),
    (G | U | D, r"/api/workspace/drafts/review/" + SEG + "/" + SEG, need("reviews")),
    (P, r"/api/workspace/answers/question/" + SEG + "/" + SEG, need("questions", "answers.send")),
    (P, r"/api/workspace/answers/review/" + SEG + "/" + SEG, need("reviews", "answers.send")),
    (G, r"/api/negative-feedback/(reasons|threshold)", need(("reviews", "analytics", "reports"))),
    (G, r"/api/negative-feedback/reviews/" + SEG + "/" + SEG, need(("reviews", "analytics", "reports"))),
    (U, r"/api/negative-feedback/reviews/" + SEG + "/" + SEG, need(("reviews", "analytics"))),
    # Analytics
    (G, r"/api/workspace/analytics(/overview|/overview/records|/products/feedbacks|/ratings|/staff)?", need("analytics")),
    (G, r"/api/workspace/seller-feedback-trend", need(("analytics", "reviews"))),
    (G, r"/api/analytics/(products|products/fg|finance)", need("analytics")),
    (G, r"/api/analytics/pult(/status|/details|/export\.xlsx)?", ANY),  # pult_access grants decide
    (G, r"/api/pult/ai/(context|jobs/" + SEG + ")", ANY), (P, r"/api/pult/ai/prepare", ANY),
    (G, r"/api/analytics/finance\.xlsx", need("analytics", "exports")),
    (G, r"/api/workspace/analytics/(overview|negative)\.xlsx", need("analytics", "exports")),
    # Reports
    # History across chats and its workbook belong to the single CRM owner.
    # Per-chat report details and the period summary keep their own checks.
    (G, r"/api/reports", OWNER),
    (G, r"/api/reports/\d+(/history|/operations)?", need("reports")),
    (A, r"/api/reports/\d+", need("reports")),
    (P, r"/api/reports/\d+/(follow-up/complete|operations|operations/\d+/void)", need("reports")),
    (U, r"/api/reports/\d+/statistics-exclusion", need("reports")),
    (A, r"/api/reports/\d+/operations/\d+", need("reports")),
    (G, r"/api/report-summary", need(("reports.all", "analytics"))),
    (G, r"/api/report-period", need("reports")),
    (G, r"/api/report-period\.xlsx", need("reports", "exports")), (U, r"/api/report-period/note", need("reports")),
    (G, r"/api/report-export\.xlsx", OWNER),
    # Technical desk
    (G, r"/api/infrastructure/(status|notice)", need("operations")),
    (G, r"/api/operations/activity", need("operations")),
]
RULES = [(methods, re.compile(pattern), requirement) for methods, pattern, requirement in _RULES]

_VIEWER_GETS = tuple(re.compile(pattern) for pattern in (
    r"/", r"/workspace", r"/api/auth/(me|cabinets)", r"/api/accounts", r"/api/chat-list-changes",
    r"/api/chats", r"/api/chats/\d+(/messages|/case-card|/note|/product|/reports)?",
    r"/api/media/" + SEG + r"/(chat|return|review|question)/\d+/" + SEG,
    r"/api/workspace/(questions|question-products|reviews|review-products|returns|orders|return-deadline-settings)",
    r"/api/workspace/seller-feedback-trend",
    r"/api/negative-feedback/reviews/" + SEG + "/" + SEG,
    r"/api/workspace/meta", r"/api/reports/\d+(/history|/operations)?",
    r"/api/report-summary", r"/api/report-period(\.xlsx)?",
    r"/api/analytics/(products|products/fg|finance|finance\.xlsx|pult|pult/status|pult/details)",
    r"/api/workspace/analytics(/overview|/overview/records|/products/feedbacks|/ratings|/staff|/overview\.xlsx|/negative\.xlsx)?",
    r"/api/negative-feedback/(reasons|threshold)", r"/api/source-status", r"/api/ai-settings",
    r"/api/reply-templates/" + SEG,
))


def viewer_allowed(method: str, path: str) -> bool:
    return method in {"GET", "HEAD"} and any(pattern.fullmatch(path) for pattern in _VIEWER_GETS)


def requirement(method: str, path: str):
    method = "GET" if method in {"HEAD", "OPTIONS"} else method
    if path.startswith("/static/") or path.startswith("/api/internal-wb/") or path == "/api/internal-wb":
        return PUBLIC  # Static files; the F12 bridge has its own local-only pairing secret.
    for methods, pattern, value in RULES:
        if method in methods and pattern.fullmatch(path):
            return value
    return None


def allowed(principal, value) -> bool:
    if value == PUBLIC:
        return True
    if principal is None:
        return False
    if value == ANY:
        return True
    if value == OWNER:
        return principal.is_owner
    if value in (ADMIN, None):
        return principal.is_owner and principal.owner_factor
    return all(any(item in principal.permissions for item in group) for group in value)
