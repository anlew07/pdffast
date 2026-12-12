from pdffast.providers.workers import _ProcessIdentity

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest


def test_process_identity_ignores_mutable_command_name() -> None:
    original = _ProcessIdentity(101, "1764000000.123456", "python3.12")
    renamed = _ProcessIdentity(101, "1764000000.123456", "Python")
    different_start = _ProcessIdentity(101, "1764000001.123456", "Python")
    different_pid = _ProcessIdentity(102, "1764000000.123456", "python3.12")

    assert original == renamed
    assert original != different_start
    assert original != different_pid


@pytest.mark.parametrize("stop", ["TIMEOUT", "CANCELLED", "OWNER_GONE"])
def test_exit_does_not_override_stop_while_waiting(monkeypatch, stop):
    from pdffast import process_supervisor as supervisor

    now = 0.0
    core = SimpleNamespace(pid=101, wait=lambda timeout: 0)
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: now)
    monkeypatch.setattr(supervisor, "_members", lambda _: [])
    monkeypatch.setattr(supervisor, "_send", lambda *_: pytest.fail("exit event already observed"))
    monkeypatch.setattr(supervisor, "wait_readable", lambda *_: now > 0 and stop == "OWNER_GONE")

    def event(*_):
        nonlocal now
        assert now == 0.0  # kqueue only provides one exit event.
        now = 1.01 if stop == "TIMEOUT" else 0.01
        return [object()]

    report = supervisor._monitor(
        core, SimpleNamespace(control=event), 1, 0, 42, lambda: now > 0 and stop == "CANCELLED",
    )
    assert report["reason"] == stop
    assert report["cleanup_complete"] is True
    assert report["accepted_exit"] is False


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process supervisor")
def test_supervisor_preserves_core_status_and_exclusive_log(tmp_path):
    log = tmp_path / "core.log"
    command = [
        sys.executable, "-B", "-m", "pdffast.process_supervisor",
        "--timeout", "5", "--log", str(log), "--",
        sys.executable, "-B", "-c", "print('core output'); raise SystemExit(7)",
    ]
    run = subprocess.run(command, capture_output=True, text=True, timeout=7, check=False)
    assert run.returncode != 0
    report = json.loads(run.stdout)
    assert report["core_returncode"] == 7
    assert report["cleanup_complete"] is True
    assert report["accepted_exit"] is False
    assert log.read_text() == "core output\n"
    again = subprocess.run(command, capture_output=True, text=True, timeout=7, check=False)
    assert again.returncode != 0
    assert log.read_text() == "core output\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process supervisor")
@pytest.mark.parametrize("name", ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J_OWNER", "J"])
def test_process_supervision_faults(tmp_path, name):
    from scripts.verify_process_supervision import scenario

    report = scenario(tmp_path, name)
    if name == "J":
        assert report["status"] == "NOT_PROTECTED"
    else:
        assert report["cleanup_complete"] is True
        assert report["cleanup_seconds"] < 5
