"""Owner-facing checklist from the permitted 16 December export. Codes are NOT seller IDs."""
import re

from sqlalchemy import select

from .models import Account, CabinetRegistration

DIRECTORY = (('ekom', 'ООО "ЕКОМ ГРУПП"'),
             ('bogatyrev', 'ИП Богатырев А. В.'),
             ('kichigin_nv', 'ИП Кичигин Н. В.'),
             ('alekseev', 'ИП Алексеев П. В.'),
             ('vilgelm', 'ИП Котова (Вильгельм М. А.)'),
             ('darashina', 'ИП Дарашина Е. В.'),
             ('kichigin_dn', 'ИП Кичигин Д. Н.'),
             ('lyakhu', 'ИП Ляху Т. С.'),
             ('mikhaylova', 'ИП Михайлова П. С.'),
             ('sergeenkov', 'ИП Сергеенков Д. В.'),
             ('smirnova', 'ИП Смирнова Р. Ш.'),
             ('verkeev', 'ИП Веркеев И. В.'))


def roster(db):
    """Match names for display only. Do not enrol, authenticate or grant access by name."""
    def key(name):
        return re.sub(r"[^а-яёa-z0-9]", "", name.casefold())
    registered = {}
    for name in db.scalars(select(Account.name).join(
            CabinetRegistration, CabinetRegistration.account_id == Account.id)):
        registered.setdefault(key(name), []).append(name)
    return [{"name": name, "code": code, "similar": bool(registered.get(key(name)))}
            for code, name in DIRECTORY if code != "darashina"]
