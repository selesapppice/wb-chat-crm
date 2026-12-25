"""Build a source ZIP from explicitly allowed paths in the Git index."""

from __future__ import annotations

import hashlib
import io
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from dotenv import dotenv_values


ROOT = Path(__file__).resolve().parent.parent
DESTINATION = ROOT.parent
DEPLOY_FILES = {
    "deploy/Caddyfile", "deploy/Caddyfile.iframe.example", "deploy/initialize_test.py",
    "deploy/test.env.example", "deploy/verify_recovery.py", "deploy/wb-crm-test.service",
    "deploy/wb-crm-test.service.d/10-wb-api.conf.example",
}
FIXTURES = {
    "tests/conftest.py", "tests/read_cabinet_fixture.py",
    "tests/workspace_browser_fixture.py", "tests/workspace_layout_fixture.py",
}
FILES = DEPLOY_FILES | FIXTURES | {
    ".env.example", ".gitattributes", ".gitignore", "README.md", "requirements.txt",
    "requirements-dev.txt", "pyproject.toml", "run_windows.bat", "VERSION.txt",
    "adspower_bridge.py", "wb_crm_internal_capture.user.js",
    "app/public_product_sources.json", "app/static/dota-emotes.png", "app/static/elden-ring-bg.png",
    "app/backup_critical.py", "app/local_backup.py", "app/local_sleep.py",
    "deploy/README.md", "tools/package_release.py", "tools/probe_seller_order_position.py",
    "tools/sync_seller_feedback_fg.py", "tools/sync_order_sales.py", "tools/reconcile_sales_report.py",
    "tools/reconcile_saved_reports.py", "tools/sync_public_product.py", "tools/watch_seller_feedback_fg.py",
    "tools/run_local_crm.py", "tools/ecomos_bind.py", "tools/import_review_ai_suggestion.py",
}
SOURCE = re.compile(
    r"app/[a-z_][a-z0-9_]*\.py|app/static/[a-z0-9_-]+\.(?:js|css)|app/templates/[a-z0-9_]+\.html"
    r"|tests/(?:test_[a-z0-9_]+\.(?:py|cjs)|(?:audit|visual_smoke)_[a-z0-9_]+\.py)"
)
PRIVATE = re.compile(
    r"[/_-](?:private|secrets|credentials|bak|dump|copy)[_.-]"
    r"|^app/(?:[^/]+/)?(?:.*[_-])?(?:local|backup)[_.-]"
)
SENSITIVE_KEY = re.compile(
    r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY|PROFILE|PULT_ANALYTICS_KEY"
    r"|CABINET_CATALOG|CABINET_DIRECTORY|CABINET_ROSTER)(?:_|$)"
)
GIT_REQUIRED = "Соберите ZIP из корня репозитория CRM с установленным Git. Сборка из распакованной копии отключена."


def _git(*args: str, data: bytes = b"") -> bytes:
    try:
        return subprocess.run(
            ["git", "-C", str(ROOT), *args], input=data, capture_output=True, check=True,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(GIT_REQUIRED) from exc


def _release_index() -> dict[str, bytes]:
    if not (ROOT / ".git").exists():
        raise RuntimeError(GIT_REQUIRED)
    ignored = set(_git("ls-files", "-z", "--cached", "--ignored", "--exclude-standard").split(b"\0"))
    entries = {}
    for entry in _git("ls-files", "-z", "--stage").split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode, oid, stage = meta.split()
        if stage != b"0":
            raise RuntimeError("Устраните конфликты Git перед сборкой ZIP.")
        if mode not in (b"100644", b"100755") or name in ignored or not name.isascii():
            continue  # Exclude symbolic links, submodules and ignored files, even if force-added.
        path = name.decode("ascii")
        if path in FILES or (SOURCE.fullmatch(path) and not PRIVATE.search(path)):
            entries[path] = oid
    return entries


def included_files() -> list[Path]:
    return [ROOT / path for path in _release_index()]


def _sources(entries: dict[str, bytes]):
    # Scan and archive the same indexed bytes. Worktree changes cannot slip in between.
    batch = _git("cat-file", "--batch", data=b"".join(oid + b"\n" for oid in entries.values()))
    stream = io.BytesIO(batch)
    for name, oid in entries.items():
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"blob"]:
            raise RuntimeError(f"Git не вернул исходник {name}.")
        data = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise RuntimeError(f"Не удалось прочитать исходник {name}.")
        yield name, data


def _sensitive(key: str) -> bool:
    key = key.upper()
    return bool(SENSITIVE_KEY.search(key)) and key not in {"SERVER_SECRET_KEY_FILE", "LOCAL_SECRET_DIRECTORY"}


def _check(name: str, data: bytes, secrets: set[bytes]) -> None:
    if b"45.152." + b"220.83" in data or b"PRIVATE " + b"KEY-----" in data:
        raise RuntimeError(f"Недопустимый адрес или закрытый ключ в файле {name}.")
    if any(secret in data for secret in secrets):
        raise RuntimeError(f"Обнаружен локальный секрет в файле {name}.")
    if name == "app/cabinet_catalog.py" and re.search(rb"(?m)^DIRECTORY\s*=\s*[\[(]\s*[\[(]", data):
        raise RuntimeError("Перед сборкой вынесите приватный справочник из исходников.")
    # Python expressions (e.g. password = secrets.token_urlsafe(...)) are not env entries.
    if name == ".env.example" or (name in DEPLOY_FILES and not name.endswith(".py")):
        for line in data.decode("utf-8-sig").splitlines():
            setting = line.strip().removeprefix("Environment=").strip("\"'").removeprefix("export ")
            key, _, value = setting.partition("=")
            key, value = key.strip().upper(), value.strip().strip("\"'")
            if key == "CABINET_DIRECTORY" and value == "{}":
                continue
            if _sensitive(key) and value:
                raise RuntimeError(f"Заполнено секретное поле в файле {name}.")


def main() -> None:
    files = _release_index()
    required = FIXTURES | {"README.md", "deploy/README.md", "app/main.py", "deploy/wb-crm-test.service.d/10-wb-api.conf.example"}
    missing = required - files.keys()
    if missing:
        raise RuntimeError("В индексе Git отсутствуют файлы релиза: " + ", ".join(sorted(missing)))
    local = dotenv_values(ROOT / ".env", interpolate=False, encoding="utf-8-sig")
    secrets = {value.encode("utf-8") for key, value in local.items() if _sensitive(key) and value and len(value) >= 8}
    target = Path(os.environ.get("WBCRM_RELEASE_DIRECTORY") or local.get("WBCRM_RELEASE_DIRECTORY") or DESTINATION)
    if not target.is_dir():
        raise FileNotFoundError("Папка для сборок CRM недоступна")
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, data in _sources(files):
            _check(name, data, secrets)
            archive.writestr(name, data)
    with ZipFile(buffer) as archive:
        if archive.namelist() != list(files) or archive.testzip():
            raise RuntimeError("Проверка содержимого ZIP не пройдена.")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    destination = target / f"WB_Chat_CRM_v0.5.0_local_{timestamp}.zip"
    with destination.open("xb") as output:
        output.write(buffer.getbuffer())
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    print(f"archive={destination}")
    print(f"files={len(files)} bytes={destination.stat().st_size} sha256={digest}")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
