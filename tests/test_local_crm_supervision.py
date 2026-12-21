from types import SimpleNamespace

from tools.run_local_crm import supervise


def test_crash_restarts_local_crm_and_clean_shutdown_stops():
    statuses = iter([1, 1, 0])
    sleeps = []
    def run(command, **kwargs):
        assert command[command.index("--host") + 1] == "127.0.0.1"
        return SimpleNamespace(returncode=next(statuses))
    assert supervise(8810, run=run, available=lambda host, port: True, sleep=sleeps.append) == 0
    assert sleeps == [3, 6]


def test_supervisor_does_not_run_on_occupied_port():
    def unexpected(*args, **kwargs):
        raise AssertionError("Unexpected second CRM process")
    assert supervise(8810, run=unexpected, available=lambda host, port: False) == 1
