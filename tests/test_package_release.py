"""Exercise the release builder with synthetic files in an isolated Git repository."""
import shutil
import subprocess
from zipfile import ZipFile

import pytest

from tools import package_release as release


SAFE = {
    ".gitignore": "app/static/ignored.js\n.env\n",
    "README.md": "# Test CRM",
    ".env.example": "DEVELOPER_PASSWORD=\nCABINET_DIRECTORY={}\n",
    "app/main.py": "# main",
    "app/static/app.js": "// script",
    "app/templates/index.html": "<html></html>",
    "app/public_product_sources.json": "{}",
    "deploy/initialize_test.py": "import secrets\npassword = secrets.token_urlsafe(24)\n",
    "deploy/test.env.example": "SERVER_SECRET_KEY_FILE=/outside/secrets/server.key\n",
    "deploy/wb-crm-test.service.d/10-wb-api.conf.example": "[Service]\nIPAddressAllow=localhost\n",
    "tests/conftest.py": "# setup",
    "tests/read_cabinet_fixture.py": "# synthetic account",
    "tests/workspace_layout_fixture.py": "# layout",
    "tests/workspace_browser_fixture.py": "# browser",
    "tests/test_example.py": "# test",
    "tests/test_example.cjs": "// test",
    "deploy/README.md": "# Deployment",
    "tools/package_release.py": "# release",
    "tools/sync_public_product.py": "# refresh",
}


def write(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")


@pytest.fixture
def repository(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("This test needs a local Git executable")
    root = tmp_path / "source"
    root.mkdir()
    monkeypatch.setattr(release, "ROOT", root)
    monkeypatch.setenv("WBCRM_RELEASE_DIRECTORY", str(tmp_path))
    for key in ("GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_DIR", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    for name, data in SAFE.items():
        write(root, name, data)
    # Force-add mistakes too. The builder should still exclude ignored and non-release files.
    for name in (
        "deploy/test.env", "deploy/.env", "deploy/server.pem", "deploy/Caddyfile.bak",
        "deploy/wb-crm-test.service.d/10-wb-api.conf", "deploy/extra.example", "deploy/extra.py",
        ".local_secrets/token", "app/cabinet_catalog.private.json", "app/cabinet_private.py",
        "app/static/ignored.js", "app/static/settings.local.js", "app/static/backup.js",
        "app/static/file.db", "app/static/data.json", "app/backup/main.py", "app/old.py.bak",
        "tests/unrelated_fixture.py", "crm_backups/old.zip", "backup/test.py", "extra.py",
    ):
        write(root, name, "synthetic-private-data")
    write(root, ".env", "DEVELOPER_PASSWORD='synthetic-private-data'\n")
    subprocess.run(["git", "-C", str(root), "add", "-f", "--", "."], check=True)
    write(root, "README.md", "synthetic-private-data")
    write(root, "app/extra.py", "synthetic-private-data")
    write(root, "tests/test_untracked.py", "synthetic-private-data")
    return root


def test_archive_uses_only_allowed_tracked_sources(repository, tmp_path):
    assert {path.relative_to(repository).as_posix() for path in release.included_files()} == SAFE.keys()
    release.main()
    release.main()
    archives = list(tmp_path.glob("*.zip"))
    assert len(archives) == 2
    for path in archives:
        with ZipFile(path) as archive:
            assert archive.testzip() is None
            assert set(archive.namelist()) == SAFE.keys()
            for name, expected in SAFE.items():
                assert archive.read(name).decode().replace("\r\n", "\n") == expected


@pytest.mark.parametrize(("name", "content"), [
    ("README.md", "copied synthetic-private-data"),
    ("deploy/test.env.example", "ADSPOWER_API_KEY=leaked-credential"),
    (".env.example", 'CABINET_DIRECTORY={"demo":"Private company"}'),
    ("deploy/wb-crm-test.service.d/10-wb-api.conf.example", 'Environment="WB_TOKEN_TEST=leaked-credential"'),
    ("app/cabinet_catalog.py", "DIRECTORY = (('abc', 'Private company'),)"),
    ("app/main.py", "-----BEGIN PRIVATE " + "KEY-----"),
])
def test_rejects_sensitive_staged_content_before_creating_zip(repository, tmp_path, name, content):
    write(repository, name, content)
    subprocess.run(["git", "-C", str(repository), "add", "--", name], check=True)
    with pytest.raises(RuntimeError) as error:
        release.main()
    assert content not in str(error.value)
    assert not list(tmp_path.glob("*.zip"))


def test_missing_git_never_falls_back_to_walking_the_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setenv("WBCRM_RELEASE_DIRECTORY", str(tmp_path))
    write(tmp_path, "app/main.py", "synthetic-private-data")
    with pytest.raises(RuntimeError, match="Git"):
        release.main()
    assert not list(tmp_path.glob("*.zip"))
