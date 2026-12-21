"""Keep the local CRM running after an unexpected application exit."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

from app.config import get_settings


ROOT = Path(__file__).resolve().parent.parent


def port_available(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        elif os.name == "posix":
            # A stopped server can leave connections in TIME_WAIT on Unix.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def supervise(port, *, run=subprocess.run, available=port_available,
              sleep=time.sleep, clock=time.monotonic):
    host = "127.0.0.1"
    command = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", host, "--port", str(port)]
    delay = 3
    started_at = datetime.now(timezone.utc).isoformat()
    restarts, last_failure = 0, ""
    while True:
        if not available(host, port):
            print(f"CRM port {port} is already in use.", file=sys.stderr, flush=True)
            return 1
        started = clock()
        try:
            child_env = {**os.environ, "WBCRM_SUPERVISOR_STARTED": started_at,
                         "WBCRM_SUPERVISOR_CHILD_STARTED": datetime.now(timezone.utc).isoformat(),
                         "WBCRM_SUPERVISOR_RESTARTS": str(restarts), "WBCRM_SUPERVISOR_FAILURE": last_failure}
            temp = get_settings().runtime_temp_directory
            if temp and Path(temp).is_dir():
                child_env.update(TEMP=temp, TMP=temp, TMPDIR=temp, SQLITE_TMPDIR=temp)
            status = run(command, cwd=ROOT, check=False, env=child_env).returncode
            if status in {0, 130, -1073741510, 3221225786}:
                return 0
            if clock() - started >= 300:
                delay = 3
            print(f"CRM exited with code {status}. Restart in {delay}s.", file=sys.stderr, flush=True)
            last_failure = datetime.now(timezone.utc).isoformat()
            restarts += 1
            sleep(delay)
            delay = min(delay * 2, 60)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    sys.exit(supervise(get_settings().port))
