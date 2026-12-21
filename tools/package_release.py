"""Build a unique source ZIP without local data or credentials."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile
from dotenv import dotenv_values


ROOT = Path(__file__).resolve().parent.parent
DESTINATION = ROOT.parent
ROOT_FILES = {
    ".env.example", ".gitignore", "README.md", "requirements.txt", "requirements-dev.txt",
    "pyproject.toml", "AUDIT_NOTES.md", "run_windows.bat",
    "VERSION.txt", "ADSPOWER_BRIDGE_SETUP.md", "API_ANALYTICS_AUDIT.md",
    "FIRST_TEST_CHECKLIST.md", "IMPLEMENTATION_PLAN.md", "adspower_bridge.py",
    "wb_crm_internal_capture.user.js", "LIVE_F12_STATUS_20261204.md",
    "RELEASE_STATUS_20261204.md", "RELEASE_STATUS_20261209.md",
    "LOCAL_PROTOTYPE_20261205.md",
    "F12_FIELD_MATRIX_20261205.md", "ORDER_SOURCES.md",
}
FORBIDDEN_SUFFIXES = {".db", ".db-wal", ".db-shm", ".pyc", ".log", ".zip"}


def included_files() -> list[Path]:
    files = [ROOT / name for name in ROOT_FILES]
    files.extend((ROOT / "app").rglob("*.py"))
    files.extend((ROOT / "app" / "static").glob("*"))
    files.extend((ROOT / "app" / "templates").glob("*.html"))
    files.extend((ROOT / "deploy").glob("*"))
    files.extend((ROOT / "tests").glob("test_*.py"))
    files.extend((ROOT / "tests").glob("audit_*.py"))
    files.extend((ROOT / "tests").glob("test_*.cjs"))
    files.append(ROOT / "tests" / "conftest.py")
    files.append(ROOT / "tests" / "workspace_browser_fixture.py")
    files.extend((ROOT / "tests").glob("visual_smoke_*.py"))
    files.append(ROOT / "tools" / "package_release.py")
    files.append(ROOT / "tools" / "probe_seller_order_position.py")
    files.append(ROOT / "tools" / "sync_seller_feedback_fg.py")
    files.append(ROOT / "tools" / "sync_order_sales.py")
    files.append(ROOT / "tools" / "reconcile_sales_report.py")
    files.append(ROOT / "tools" / "reconcile_saved_reports.py")
    files.append(ROOT / "tools" / "sync_public_product.py")
    files.append(ROOT / "app" / "public_product_sources.json")
    files.append(ROOT / "tools" / "watch_seller_feedback_fg.py")
    files.append(ROOT / "tools" / "run_local_crm.py")
    files.append(ROOT / "tools" / "import_review_ai_suggestion.py")
    result = []
    for path in sorted(set(files)):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in FORBIDDEN_SUFFIXES:
            continue
        relative = path.relative_to(ROOT)
        if any(part.startswith(".local_secrets") for part in relative.parts):
            continue
        result.append(path)
    return result


def local_secrets() -> list[bytes]:
    env_file = ROOT / ".env"
    if not env_file.exists():
        return []
    values = []
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        if any(word in key.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "PROFILE")):
            value = value.strip().strip('"\'')
            if len(value) >= 8:
                values.append(value.encode("utf-8"))
    return values


def main() -> None:
    files = included_files()
    if not files:
        raise RuntimeError("No source files to package")
    secrets = local_secrets()
    old_server = b"45.152." + b"220.83"
    private_key = b"PRIVATE " + b"KEY-----"
    for path in files:
        data = path.read_bytes()
        if old_server in data:
            raise RuntimeError(f"Old server address in release: {path.name}")
        if private_key in data:
            raise RuntimeError(f"Private key in release: {path.name}")
        if any(secret in data for secret in secrets):
            raise RuntimeError(f"Local secret detected in release: {path.name}")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    local = dotenv_values(ROOT / ".env", interpolate=False, encoding="utf-8-sig")
    target = Path(os.environ.get("WBCRM_RELEASE_DIRECTORY") or local.get("WBCRM_RELEASE_DIRECTORY") or DESTINATION)
    if not target.is_dir():
        raise FileNotFoundError("Папка для сборок CRM недоступна")
    destination = target / f"WB_Chat_CRM_v0.5.0_local_{timestamp}.zip"
    if destination.exists():
        raise FileExistsError(destination)
    with ZipFile(destination, "x", ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(ROOT).as_posix())
    with ZipFile(destination) as archive:
        bad = archive.testzip()
        if bad:
            raise RuntimeError(f"Archive verification failed: {bad}")
        names = archive.namelist()
        if len(names) != len(files) or any(name == ".env" or name.startswith(".local_secrets/") or name.endswith((".db", ".db-wal", ".db-shm")) for name in names):
            raise RuntimeError("Archive contains forbidden local data")
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    print(f"archive={destination}")
    print(f"files={len(files)} bytes={destination.stat().st_size} sha256={digest}")


if __name__ == "__main__":
    main()
