"""Exercise the local supervisor with real workers and a disposable CRM database."""
import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

from tools.run_local_crm import supervise


def test_restart_keeps_manager_session_and_reports_crash(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port=sock.getsockname()[1]
    client=build_opener(ProxyHandler({}),HTTPCookieProcessor(http.cookiejar.CookieJar()))
    base=f"http://127.0.0.1:{port}"
    def request(path, data=None):
        body=json.dumps(data).encode() if data is not None else None
        req=Request(base+path,data=body,headers={"Content-Type":"application/json"})
        with client.open(req,timeout=2) as response:
            return json.load(response)

    workers=[]
    def run(command, *, cwd, env, check):
        # On Windows the venv redirector can leave its worker alive when killed.
        # Start the interpreter itself and retain its process handle throughout.
        env=dict(env, APP_MODE="demo", DATABASE_URL=f"sqlite:///{(tmp_path / 'crm.db').as_posix()}",
                 BACKUP_ENABLED="false", ENABLE_INTERNAL_WB_CAPTURE="false", WB_TOKEN_ZHELEZOGLO="fixture",
                 WB_TOKEN_DARASHINA="fixture", PYTHONPATH=os.pathsep.join(str(Path(p).resolve()) for p in sys.path if p))
        child=subprocess.Popen([sys._base_executable, *command[1:]], cwd=cwd, env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        workers.append(child.pid)
        try:
            until=time.monotonic()+15
            while time.monotonic()<until:
                try:
                    if request("/api/health")["mode"]=="demo":
                        break
                except (URLError,TimeoutError,ConnectionError):
                    pass
                assert child.poll() is None
                time.sleep(.1)
            else:
                raise AssertionError("Временная CRM не запустилась")
            if len(workers)==1:
                request("/api/auth/setup",{"login":"lead","display_name":"Руководитель","password":"restart-fixture-password"})
            else:
                assert request("/api/auth/me")["user"]["role"]=="manager"
            status=request("/api/infrastructure/status")
            assert status["supervisor"]["restart_count"]==len(workers)-1
            if len(workers)==2:
                assert status["supervisor"]["last_failure_at"]
                assert any(n["component"]=="supervisor" and n["status"]=="resolved" for n in status["notifications"])
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=8)
        # End the test supervisor after it demonstrated recovery once.
        return SimpleNamespace(returncode=child.returncode if len(workers)==1 else 0)
    assert supervise(port,run=run,sleep=lambda _:None)==0
    assert len(set(workers))==2
