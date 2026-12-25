"""Manage EcomOS staff mappings locally with python -m tools.ecomos_bind."""

import argparse
from pathlib import Path

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.access_control import owner_user_id
from app.database import SessionLocal
from app.models import EcomosBinding, EcomosSession, User, UserSession, utcnow
from app.two_factor import lock_write
from app.user_auth import ROLES, normalize_login


def positive_id(value):
    if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
        raise argparse.ArgumentTypeError("Нужен положительный целочисленный ID")
    return int(value)


def change_binding(db, args):
    lock_write(db)
    user = db.execute(select(User.id, User.active, User.role, User.two_factor_json).where(
        User.login == args.login).with_for_update()).one_or_none()
    if not user:
        raise ValueError("Логин CRM не найден")
    binding = db.scalar(select(EcomosBinding).where(
        EcomosBinding.team_id == args.team_id,
        EcomosBinding.ecomos_user_id == args.user_id).with_for_update())
    if args.remove:
        if not binding or binding.user_id != user.id:
            raise ValueError("Для этой команды, пользователя и логина нет такой привязки")
        belongs = EcomosSession.binding_id == binding.id
        tokens = select(EcomosSession.token_hash).where(belongs)
        db.execute(update(UserSession).where(
            UserSession.token_hash.in_(tokens), UserSession.revoked_at.is_(None)).values(revoked_at=utcnow()))
        db.execute(delete(EcomosSession).where(belongs))
        db.delete(binding)
        return "Привязка удалена"
    if not user.active or user.role not in ROLES:
        raise ValueError("Нужна активная учётная запись CRM")
    if user.id == owner_user_id(db) or user.two_factor_json is not None:
        raise ValueError("Владельцу CRM и сотрудникам со вторым фактором нужен обычный вход")
    if binding and binding.user_id == user.id:
        return "Привязка уже существует"
    db.add(EcomosBinding(team_id=args.team_id, ecomos_user_id=args.user_id, user_id=user.id))
    return "Привязка создана"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Привязка сотрудников EcomOS к CRM", allow_abbrev=False)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list", action="store_true", help="Показать привязки")
    action.add_argument("--remove", action="store_true", help="Удалить указанную привязку")
    parser.add_argument("--team-id", type=positive_id)
    parser.add_argument("--user-id", type=positive_id, help="ID пользователя EcomOS")
    parser.add_argument("--login", type=normalize_login, help="Логин сотрудника в CRM")
    args = parser.parse_args(argv)
    fields = (args.team_id, args.user_id, args.login)
    if args.list and any(fields):
        parser.error("--list используется без других параметров")
    if not args.list and not all(fields):
        parser.error("Укажите --team-id, --user-id и --login")
    url = SessionLocal.kw["bind"].url
    if url.get_backend_name() == "sqlite" and not Path(url.database or "").is_file():
        parser.error("База CRM не найдена. Проверьте DATABASE_URL")
    try:
        with SessionLocal.begin() as db:
            if args.list:
                rows = select(EcomosBinding.team_id, EcomosBinding.ecomos_user_id, User.login, User.active).join(
                    User, User.id == EcomosBinding.user_id).order_by(EcomosBinding.team_id, EcomosBinding.ecomos_user_id)
                print("team_id\tuser_id\tlogin\tactive")
                for row in db.execute(rows):
                    print(*row, sep="\t")
                return
            result = change_binding(db, args)
        print(result)
    except ValueError as exc:
        parser.error(str(exc))
    except IntegrityError:
        parser.error("Конфликт привязок. Проверьте --list и явно удалите прежнюю привязку")
    except SQLAlchemyError:
        parser.error("Не удалось открыть таблицы SSO. Проверьте подключение и версию CRM")


if __name__ == "__main__":
    main()
