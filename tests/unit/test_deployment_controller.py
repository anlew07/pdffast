"""Controller ownership and sweep checks without interacting with launchd."""

import os
import subprocess
from types import SimpleNamespace

import pytest

from pdffast import deployment_recovery as recovery


@pytest.fixture
def controller(tmp_path, monkeypatch):
    root = tmp_path / "spool"
    root.mkdir(mode=0o700)
    domain = f"gui/{os.getuid()}"
    path = tmp_path / "controller.plist"
    monkeypatch.setattr(recovery, "_root", lambda directory: directory)
    monkeypatch.setattr(recovery, "_controller_plist_path", lambda: path)
    monkeypatch.setattr(recovery, "code_identity", lambda: {})
    monkeypatch.setattr(recovery, "_sweep_identity", lambda *_: {"boot_id": "test"})
    recovery._write(path, recovery._controller_plist(root), plist=True)
    status = SimpleNamespace(stdout=f"\tpath = {path}\n", stderr="", returncode=0)
    calls = []

    def launch(action, *args, **kwargs):
        calls.append(action)
        if action == "print":
            return status
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(recovery, "_launch", launch)
    return root, domain, path, status, calls


@pytest.mark.parametrize("operation", [
    recovery.install_controller, recovery.uninstall_controller, recovery._check_controller_agent,
])
def test_controller_refuses_foreign_loaded_plist(controller, operation, monkeypatch):
    root, domain, path, status, calls = controller
    # The expected path may appear elsewhere in the dump or be a prefix.
    status.stdout = f"\tpath = {path}.other\n\tlog = {path}\n"
    monkeypatch.setattr(recovery.time, "sleep", lambda _: pytest.fail("waiting on a foreign agent"))
    with pytest.raises(recovery.ControlError) as error:
        operation(root, domain)
    assert error.value.code == "SWEEP_IDENTITY_MISMATCH"
    assert calls == ["print"]
    assert path.is_file()


@pytest.mark.parametrize("operation", [recovery.install_controller, recovery.uninstall_controller])
def test_controller_outage_does_not_change_registration(controller, operation, monkeypatch):
    root, domain, path, status, calls = controller
    status.returncode, status.stderr = 5, "Could not find domain"
    monkeypatch.setattr(recovery.time, "sleep", lambda _: pytest.fail("manager unavailable"))
    with pytest.raises(recovery.ControlError) as error:
        operation(root, domain)
    assert error.value.code == "LAUNCHD_UNAVAILABLE"
    assert calls == ["print"]
    assert path.is_file()


@pytest.mark.parametrize("finished", [10.0, 100.0])
def test_install_waits_for_fresh_heartbeat(controller, monkeypatch, finished):
    root, domain, _, _, calls = controller
    heartbeat = root / "reconcile-heartbeat.json"
    # An earlier invocation can finish just as a new installation is requested.
    last = {
        "identity": {"boot_id": "test"}, "status": "PASS",
        "started_monotonic_seconds": 9.0, "monotonic_seconds": finished,
    }
    recovery._write(heartbeat, last)
    monkeypatch.setattr(recovery.time, "monotonic", lambda: 100.0)
    waits = []

    def publish_new_sweep(_):
        assert not waits
        waits.append(True)
        recovery._write(heartbeat, {
            **last, "started_monotonic_seconds": 100.0, "monotonic_seconds": 100.0,
        }, replace=True)

    monkeypatch.setattr(recovery.time, "sleep", publish_new_sweep)
    assert recovery.install_controller(root, domain)["state"] == "INSTALLED"
    assert waits and calls == ["print", "kickstart"]


def test_install_uses_first_run_at_load_sweep_without_restarting_it(controller, monkeypatch):
    root, domain, path, status, calls = controller
    path.unlink()
    status.returncode, status.stderr = 113, "Could not find service"
    fake_launch = recovery._launch

    def launch(action, *args, **kwargs):
        if action == "bootstrap":
            status.returncode, status.stderr = 0, ""
            assert recovery.reconcile_all(root) == []
        return fake_launch(action, *args, **kwargs)

    monkeypatch.setattr(recovery, "_launch", launch)
    monkeypatch.setattr(recovery.time, "sleep", lambda _: pytest.fail("initial sweep already finished"))
    assert recovery.install_controller(root, domain)["state"] == "INSTALLED"
    assert calls == ["print", "bootstrap", "print"]
    heartbeat = recovery._read(root / "reconcile-heartbeat.json")
    assert heartbeat["started_monotonic_seconds"] <= heartbeat["monotonic_seconds"]


def test_confirmed_unloaded_agent_can_be_uninstalled(controller):
    root, domain, path, status, calls = controller
    status.returncode, status.stderr = 113, "Could not find service"
    assert recovery.uninstall_controller(root, domain)["state"] == "UNINSTALLED"
    assert calls == ["print"] and not path.exists()
