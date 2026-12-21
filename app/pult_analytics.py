"""Read-only analytics of the colleague's CRM pult, fetched over a restricted SSH key.

The server key may only run /usr/local/libexec/crm-analytics-export, which prints
the same JSON as the pult's owner-only ``GET /аналитика/данные``. No shell,
tunnel or writes are possible with it. Results are cached for a few minutes.
"""
from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .config import get_settings
from .pult_access import pult_access_allowed, require_pult_access
from .pult_report_data import ARTICLE_GROUPS, cabinet_codes, cabinets, detail_item, public_text, trim
from .pult_workbook import public_workbook

router = APIRouter()
Period = Literal["today", "7", "30", "3months", "all"]
Group = Literal["day", "week", "month"]
Articles = Literal["main", "fix", "unknown"]
DetailKind = Literal["products", "dialogs", "operators", "returns"]
SUMMARY_PATH = "/аналитика/данные"
DETAIL_PATH = "/аналитика/детали"
EXCEL_PATH = "/аналитика/excel"
_cache: dict[tuple, tuple[float, dict]] = {}
_lock = threading.Lock()
MAX_RESPONSE_BYTES = 4_000_000


class PultUnavailable(Exception):
    pass


def configured(settings=None) -> bool:
    settings = settings or get_settings()
    return bool(settings.pult_analytics_host and settings.pult_analytics_key
                and Path(settings.pult_analytics_key).is_file()
                and settings.pult_analytics_known_hosts and Path(settings.pult_analytics_known_hosts).is_file())


def _command(settings, params: dict[str, str]) -> list[str]:
    ssh = shutil.which("ssh")
    if not ssh:
        raise PultUnavailable("На этом компьютере нет клиента ssh (OpenSSH).")
    remote = " ".join(f"{key}={value}" for key, value in sorted(params.items()))
    return [ssh, "-i", settings.pult_analytics_key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={settings.pult_analytics_known_hosts}",
            "-o", f"ConnectTimeout={max(5, min(settings.pult_analytics_timeout_seconds, 60))}",
            f"{settings.pult_analytics_user}@{settings.pult_analytics_host}", remote]


def _run(settings, params: dict[str, str]) -> dict:
    try:
        done = subprocess.run(_command(settings, params), capture_output=True,  # nosec B603 - fixed argument list, no shell, whitelisted values
                              timeout=settings.pult_analytics_timeout_seconds + 5, check=False)
    except subprocess.TimeoutExpired:
        raise PultUnavailable("Сервер пульта не ответил вовремя.") from None
    except OSError:
        raise PultUnavailable("Не удалось запустить ssh.") from None
    if len(done.stdout) > MAX_RESPONSE_BYTES:
        raise PultUnavailable("Ответ пульта слишком большой.")
    try:
        data = json.loads(done.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PultUnavailable("Сервер пульта недоступен или отказал в доступе.") from None
    if not isinstance(data, dict):
        raise PultUnavailable("Неожиданный ответ пульта.")
    if data.get("error") or done.returncode != 0:
        raise PultUnavailable("Сервер пульта недоступен или отказал в доступе.")
    return data



class RestrictedExport:
    """This key can only run the documented aggregate command, with its five filters."""
    source = "restricted_export"
    article_groups = ("main",)
    details = False
    excel = False

    def __init__(self, settings, runner=None):
        self.settings = settings
        self.runner = runner or _run
        self.configured = configured(settings)
        self.cache_namespace = (self.source, settings.pult_analytics_host, settings.pult_analytics_user,
                                settings.pult_analytics_key, settings.pult_analytics_known_hosts, self.runner)

    def read(self, path, params):
        if path != SUMMARY_PATH or params.get("articles", "main") != "main":
            raise PultUnavailable("Операция недоступна с текущим подключением.")
        allowed = {k: v for k, v in params.items() if k in {"period", "group", "date_from", "date_to", "cabinet_ids"}}
        if len(" ".join(f"{key}={value}" for key, value in allowed.items())) > 400:
            raise HTTPException(422, "Для текущего подключения список кабинетов слишком длинный.")
        return self.runner(self.settings, allowed)


def get_transport(settings):
    """Replace this factory with an approved adapter. The default never tries HTTP."""
    return RestrictedExport(settings)


def capabilities(transport):
    return {"summary": transport.configured, "details": transport.configured and transport.details,
            "excel": transport.configured and transport.excel, "articles": list(transport.article_groups)}


def filters(period: Period = "30", group: Group = "day", cabinet_ids: str = "all",
            articles: Articles = "main", date_from: date | None = None, date_to: date | None = None):
    selection = cabinets(cabinet_ids)
    if selection is None:
        raise HTTPException(422, "Некорректный список кабинетов")
    if (date_from is None) != (date_to is None) or (date_from and date_from > date_to):
        raise HTTPException(422, "Укажите обе даты периода, начало не позже конца")
    if date_to and date_to > datetime.now(ZoneInfo("Europe/Moscow")).date():
        raise HTTPException(422, "Конец периода не может быть позже сегодняшнего дня по Москве.")
    params = {"group": group, "cabinet_ids": selection, "articles": articles}
    if date_from:
        params.update(date_from=date_from.isoformat(), date_to=date_to.isoformat())
    else:
        params["period"] = period
    return params


def read(transport, path, params):
    try:
        data = transport.read(path, dict(params))
    except TimeoutError:
        raise PultUnavailable("Сервер пульта не ответил вовремя.") from None
    except OSError:
        raise PultUnavailable("Сервер пульта недоступен или отказал в доступе.") from None
    if not isinstance(data, bytes if path == EXCEL_PATH else dict):
        raise PultUnavailable("Неожиданный ответ пульта.")
    return data


def fetch(params: dict[str, str], settings=None, runner=None, now=time.monotonic, *, transport=None, refresh=False):
    settings = settings or get_settings()
    transport = transport or (RestrictedExport(settings, runner) if runner else get_transport(settings))
    params = {"articles": "main", **params}
    key = (transport.cache_namespace, tuple(sorted(params.items())))
    with _lock:
        hit = _cache.get(key)
        if not refresh and hit and now() - hit[0] < settings.pult_analytics_cache_seconds:
            return {**hit[1], "cached": True}
        if params["articles"] in transport.article_groups:
            result = trim(read(transport, SUMMARY_PATH, params), params, transport.source)
        else:
            result = trim({}, params, transport.source)
            result["warnings"] = ["С текущим подключением эта категория артикулов недоступна."]
            result["provenance"]["fetched_at"] = None
        if len(_cache) >= 64:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (now(), result)
    return {**result, "cached": False}


@router.get("/api/analytics/pult/status")
def pult_status(request: Request):
    require_pult_access(request, "analytics.view")
    transport = get_transport(get_settings())
    return {"configured": transport.configured, "source": transport.source, "capabilities": capabilities(transport),
            "article_groups": ARTICLE_GROUPS, "permissions": {"view": True, "export": pult_access_allowed(request, "analytics.export")}}


@router.get("/api/analytics/pult")
def pult_analytics(request: Request, params: dict = Depends(filters), refresh: bool = False):
    require_pult_access(request, "analytics.view")
    principal = getattr(request.state, "auth_user", None)
    if refresh and principal and callable(getattr(principal, "can", None)) and principal.can("read_only"):
        raise HTTPException(403, "Обновление данных недоступно в режиме просмотра")
    settings = get_settings()
    transport = get_transport(settings)
    status = {"configured": transport.configured, "capabilities": capabilities(transport)}
    if not transport.configured:
        return status
    try:
        return {**status, **fetch(params, settings, transport=transport, refresh=refresh)}
    except PultUnavailable as error:
        raise HTTPException(503, str(error)) from None


def for_operation(operation, params):
    transport = get_transport(get_settings())
    if not transport.configured or not getattr(transport, operation):
        raise HTTPException(501, "Эта возможность не подключена в источнике аналитики.")
    if params["articles"] not in transport.article_groups:
        raise HTTPException(409, "Выбранная категория артикулов недоступна в источнике.")
    return transport


def read_operation(transport, path, params):
    try:
        return read(transport, path, params)
    except PultUnavailable as error:
        raise HTTPException(503, str(error)) from None


def checked_scope(transport, params):
    # detail() has no filters in its response. Its handler uses the same store.filters as report().
    raw = read_operation(transport, SUMMARY_PATH, params)
    summary = trim(raw, params, transport.source)
    if summary["coverage"]["status"] == "unsupported":
        raise HTTPException(409, "Источник не подтвердил выбранные фильтры.")
    return summary, cabinet_codes(raw.get("cabinet_catalog"))


@router.get("/api/analytics/pult/details")
def pult_details(request: Request, kind: DetailKind = "products", page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=100),
                 params: dict = Depends(filters)):
    require_pult_access(request, "analytics.view")
    transport = for_operation("details", params)
    summary, codes = checked_scope(transport, params)
    data = read_operation(transport, DETAIL_PATH, {**params, "kind": kind, "page": page, "size": size})
    items, total = data.get("items"), data.get("total")
    if (data.get("page") != page or data.get("size") != size
            or type(total) is not int or total < 0 or not isinstance(items, list)
            or len(items) > size or len(items) > max(0, total - (page - 1) * size) or not all(isinstance(item, dict) for item in items)):
        raise HTTPException(502, "Источник не подтвердил страницу детализации.")
    selected = params["cabinet_ids"]
    if any(type(r.get("cabinet")) is not int or r["cabinet"] not in codes or
           (selected != "all" and codes[r["cabinet"]] not in selected.split(",")) for r in items):
        raise HTTPException(409, "Источник не подтвердил фильтры детализации.")
    meta = {k: summary[k] for k in ("coverage","complete","warnings","provenance")}
    return {**meta, "kind": kind, "page": page, "size": size, "total": total,
            "limitation": public_text(data.get("limitation")), "items": [detail_item(item,kind,codes) for item in items]}


@router.get("/api/analytics/pult/export.xlsx")
def pult_excel(request: Request, params: dict = Depends(filters)):
    require_pult_access(request, "analytics.export")
    transport = for_operation("excel", params)
    summary, codes = checked_scope(transport, params)
    blob = read_operation(transport, EXCEL_PATH, params)
    try:
        safe = public_workbook(blob, params, codes, {row["name"] for row in summary["cabinets"]},
                               has_history=summary["has_data"] is not False)
    except ValueError:
        raise HTTPException(502, "Не удалось подтвердить содержимое и фильтры файла Excel.") from None
    return Response(content=safe, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="pult-analytics.xlsx"', "Cache-Control": "no-store"})

