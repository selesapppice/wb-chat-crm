"""Work permissions granted by the CRM owner.

Administration (employees, access, owner security and shared settings) is not
a permission: it belongs only to the owner and cannot be granted to anyone.
A user without an explicit profile keeps the preset of the legacy role, so an
upgrade neither promotes nor demotes existing accounts.
"""
from __future__ import annotations

import json
from typing import Iterable

from sqlalchemy.orm import Session

from .models import CrmOwner, OwnerTelegramFactor, User, UserAccessProfile

SECTIONS: dict[str, tuple[str, str]] = {
    "chats": ("Чаты покупателей", "Переписка, заметки и карточка обращения."),
    "questions": ("Вопросы", "Вопросы покупателей и черновики ответов."),
    "reviews": ("Отзывы", "Отзывы, их разбор и черновики ответов."),
    "returns": ("Возвраты", "Заявки на возврат и сроки."),
    "orders": ("Заказы", "Лента заказов."),
    "reports": ("Отчёты", "Свои отчёты по обращениям и сводка за период."),
    "analytics": ("Аналитика", "Показатели кабинетов, товаров и сотрудников."),
    "operations": ("Технический пульт", "Состояние системы и журнал работы."),
}
# Each operation requires at least one of the listed sections.
OPERATIONS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "chats.send": ("Отправка сообщений в чаты", "Только если отправка разрешена ограничителями WB.", ("chats",)),
    "answers.send": ("Публикация ответов на вопросы и отзывы", "Только если публикация разрешена ограничителями WB.",
                     ("questions", "reviews")),
    "returns.decide": ("Решения по заявкам на возврат", "Только если решения разрешены ограничителями WB.",
                       ("returns", "chats")),
    "reports.all": ("Отчёты всех сотрудников", "Просмотр и правка чужих отчётов.", ("reports",)),
    "exports": ("Выгрузки в Excel", "Отчёты, финансы, обзор и негатив.", ("reports", "analytics")),
    "templates.shared": ("Общие шаблоны ответов", "Создание и удаление шаблонов для всех.", ("chats", "questions", "reviews")),
    "sources.retry": ("Ручной повтор загрузки из WB", "Кнопка повтора в «Источниках данных».", ("chats",)),
}
ALL_PERMISSIONS = frozenset(SECTIONS) | frozenset(OPERATIONS)
READ_ONLY = "read_only"
GRANTABLE_PERMISSIONS = ALL_PERMISSIONS | {READ_ONLY}
DATA_SECTIONS = frozenset(SECTIONS) - {"operations"}
WORKSPACE_SECTIONS = ("questions", "reviews", "returns", "orders", "reports", "analytics")

SOURCE_SECTIONS = {
    "chat_snapshot": ("chats",),
    "feedbacks": ("reviews",), "feedback_links": ("reviews",), "feedback_archive": ("reviews",),
    "feedback_internal": ("reviews",), "feedback_capability": ("reviews",),
    "questions": ("questions",), "questions_internal": ("questions",),
    "returns": ("returns",), "return_history": ("returns",), "seller_return_archive": ("returns",),
    "return_internal": ("returns",), "return_archive_internal": ("returns",),
    "orders": ("orders",), "order_feed_internal": ("orders",), "order_feed_api": ("orders", "analytics"),
    "products": ("analytics", "reviews", "questions"), "catalog": ("analytics", "reviews", "questions"),
    "item_rating_api": ("analytics",), "finance_sales_auto": ("analytics",),
    "adspower_f12": ("operations",),
}


def source_visible(principal, source: str) -> bool:
    if principal is None or principal.is_owner:
        return True
    return any(principal.can(section) for section in SOURCE_SECTIONS.get(source, ("operations",)))


def visible_read_counts(principal, counts: dict) -> dict:
    if principal is None or principal.is_owner:
        return counts
    return {kind: value for kind, value in counts.items() if principal.can(kind)}


PRESETS: dict[str, frozenset[str]] = {
    "employee": frozenset({"chats", "questions", "reviews", "returns", "orders", "reports", "analytics",
                           "chats.send", "answers.send", "returns.decide"}),
    "manager": ALL_PERMISSIONS,
    "developer": frozenset({"operations"}),
    "viewer": frozenset({"chats", "reports", "analytics", "reports.all", READ_ONLY}),
}
PRESET_LABELS = {"employee": "Сотрудник", "manager": "Руководитель", "developer": "Технический специалист",
                 "viewer": "Просмотр руководителя"}


def catalog() -> dict:
    return {
        "sections": [{"key": key, "label": label, "hint": hint} for key, (label, hint) in SECTIONS.items()],
        "operations": [{"key": key, "label": label, "hint": hint, "requires_any": list(requires)}
                       for key, (label, hint, requires) in OPERATIONS.items()] + [{
                           "key": READ_ONLY, "label": "Только просмотр",
                           "hint": "Запрещает любые изменения и показывает только сохранённые вложения.",
                           "requires_any": list(SECTIONS),
                       }],
        "presets": [{"key": key, "label": PRESET_LABELS[key], "permissions": sorted(value)}
                    for key, value in PRESETS.items()],
        "owner_only": ["Сотрудники, права и вход владельца", "API-токены и кабинеты WB", "Ограничители отправки в WB",
                       "Автоматизация (AI)", "Порог сроков возврата", "Порог и причины негатива",
                       "Расписание ежедневной сводки", "Экспериментальные темы"],
    }


def validate_grant(values: Iterable[str]) -> frozenset[str]:
    items = list(values)
    granted = frozenset(items)
    if len(granted) != len(items):
        raise ValueError("Права указаны с повторами")
    unknown = granted - GRANTABLE_PERMISSIONS
    if unknown:
        raise ValueError("Неизвестное право")
    for key in sorted(granted & frozenset(OPERATIONS)):
        label, _hint, requires = OPERATIONS[key]
        if not granted & frozenset(requires):
            names = " или ".join(SECTIONS[section][0] for section in requires)
            raise ValueError(f"Право «{label}» требует раздел {names}")
    return granted


def parse_profile(raw: str | None) -> frozenset[str]:
    """A damaged profile grants nothing rather than falling back to the role preset."""
    try:
        data = json.loads(raw or "")
        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            return frozenset()
        return frozenset(data) & GRANTABLE_PERMISSIONS
    except (TypeError, ValueError):
        return frozenset()


def dump_profile(values: frozenset[str]) -> str:
    return json.dumps(sorted(values), separators=(",", ":"))


def owner_user_id(db: Session) -> int | None:
    row = db.get(CrmOwner, 1)
    return row.user_id if row is not None else None


def totp_active(user: User) -> bool:
    try:
        data = json.loads(user.two_factor_json or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and data.get("state") == "active"


# Temporary: owner may work without a second step (restore to False to require it again).
OWNER_SECOND_FACTOR_OPTIONAL = True


def owner_second_factor(db: Session, user: User) -> bool:
    if OWNER_SECOND_FACTOR_OPTIONAL:
        return True
    return totp_active(user) or db.get(OwnerTelegramFactor, user.id) is not None


def resolve(db: Session, user: User) -> tuple[bool, frozenset[str], str, bool]:
    """(is_owner, permissions, source, owner_has_second_factor) for an active user."""
    if owner_user_id(db) == user.id:
        return True, ALL_PERMISSIONS, "owner", owner_second_factor(db, user)
    profile = db.get(UserAccessProfile, user.id)
    if profile is not None:
        return False, parse_profile(profile.permissions_json), "custom", False
    return False, PRESETS.get(user.role, frozenset()), "preset", False


def landing(permissions: frozenset[str], is_owner: bool = False) -> str | None:
    if "chats" in permissions:
        return "/"
    for section in WORKSPACE_SECTIONS:
        if section in permissions:
            return "/workspace?section=" + section
    if "operations" in permissions:
        return "/operations"
    return "/users" if is_owner else None
