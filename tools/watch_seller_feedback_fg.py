"""Laptop-only, single-instance schedule for Seller F/G refresh.

This process never sends requests itself. It starts the local AdsPower collector
only when an article has no complete result or its result is at least 24 hours
old. No session material, response bodies, or buyer data are logged.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import msvcrt
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Iterator

from sqlalchemy import select

from app.database import SessionLocal
from app.models import SellerFeedbackSnapshot
from app.seller_feedback_scope import eligible_fg_articles


PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = PROJECT_ROOT / ".local_runtime"
LOCK_PATH = RUNTIME_DIR / "seller_fg_watch.lock"
STATUS_PATH = RUNTIME_DIR / "seller_fg_watch_status.json"
REFRESH_AFTER = timedelta(hours=24)
NORMAL_CHECK_SECONDS = 3600
ERROR_RETRY_SECONDS = 900
CHILD_TIMEOUT_SECONDS = 3600


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def single_instance(path: Path = LOCK_PATH) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise AlreadyRunning("seller_fg_watcher_already_running") from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def due_articles(now: datetime | None = None) -> list[str]:
    """Use local CRM facts only; never open a browser for a fresh result."""
    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        eligible = set(eligible_fg_articles(db, "zhelezoglo"))
        rows = db.scalars(select(SellerFeedbackSnapshot).where(
            SellerFeedbackSnapshot.account_id == "zhelezoglo",
            SellerFeedbackSnapshot.nm_id.in_(eligible),
        )).all() if eligible else []
        fresh = {row.nm_id for row in rows if row.complete and row.observed_at and
                 now - row.observed_at.replace(tzinfo=timezone.utc) < REFRESH_AFTER}
    return sorted(eligible - fresh)


def classify_output(returncode: int, output: str) -> tuple[bool, int]:
    """Accept only known summary lines; raw exception text is discarded."""
    requested = None
    saved = 0
    for line in output.splitlines():
        if line.startswith("articles "):
            try:
                requested = int(line.split()[1])
            except (IndexError, ValueError):
                return False, saved
        elif line.startswith("fg_saved "):
            saved += 1
    return returncode == 0 and requested is not None and requested == saved, saved


def write_status(*, state: str, due: int, saved: int, at: datetime | None = None) -> None:
    if state not in {"fresh", "success", "error"}:
        raise ValueError("invalid_fg_schedule_state")
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"at": (at or datetime.now(timezone.utc)).isoformat(), "state": state,
               "due_articles": due, "saved_articles": saved}
    temporary = STATUS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, STATUS_PATH)


def run_once() -> bool:
    try:
        due = due_articles()
    except Exception:
        write_status(state="error", due=0, saved=0)
        print("fg_local_scope_unavailable")
        return False
    if not due:
        write_status(state="fresh", due=0, saved=0)
        print("fg_fresh")
        return True
    command = [sys.executable, "-m", "tools.sync_seller_feedback_fg", "--all-saved"]
    try:
        result = subprocess.run(command, cwd=PROJECT_ROOT, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, timeout=CHILD_TIMEOUT_SECONDS,
                                check=False, shell=False,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.TimeoutExpired):
        write_status(state="error", due=len(due), saved=0)
        print("fg_refresh_failed")
        return False
    ok, saved = classify_output(result.returncode, result.stdout)
    # A browser failure may have happened after some saves; verify DB reality.
    try:
        remaining = due_articles()
    except Exception:
        write_status(state="error", due=len(due), saved=saved)
        print("fg_local_scope_unavailable")
        return False
    ok = ok and not remaining
    write_status(state="success" if ok else "error", due=len(due), saved=saved)
    print("fg_refresh_ok" if ok else "fg_refresh_incomplete", saved)
    return ok


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--watch", action="store_true", help="Continue checking while the laptop is on")
    args = parser.parse_args()
    try:
        with single_instance():
            while True:
                ok = run_once()
                if not args.watch:
                    return
                time.sleep(NORMAL_CHECK_SECONDS if ok else ERROR_RETRY_SECONDS)
    except AlreadyRunning:
        print("fg_watcher_already_running")


if __name__ == "__main__":
    main()
