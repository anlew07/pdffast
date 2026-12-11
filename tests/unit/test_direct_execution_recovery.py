from uuid import uuid4

import pytest

from pdffast import direct_execution as direct


@pytest.fixture
def installation(tmp_path, monkeypatch):
    identity = {"host": "host-a", "boot": "boot-a"}
    monkeypatch.setattr(direct, "host_identity", lambda: identity["host"], raising=False)
    monkeypatch.setattr(direct, "boot_identity", lambda: identity["boot"])
    root = tmp_path / "direct"
    return identity, direct.Journal(root, create=True)


def never_observe(_):
    pytest.fail("a process from another boot was observed by numeric PID")


def test_reboot_cleanly_retires_only_prior_running_claim(installation, monkeypatch):
    identity, first = installation
    run_id = f"judgeai_{uuid4().hex}"
    completed_id = f"judgeai_{uuid4().hex}"
    running = first.record(run_id, "RUNNING", "CORE_START_AUTHORIZED")
    running["scope"] = {"kind": "process_group", "group": 4242, "guard_pid": 4243}
    completed = {**first.record(completed_id, "COMPLETED", "CORE_EXITED", clean=True), "core_exit_code": 4}
    first.write(running)
    first.write(completed)

    identity["boot"] = "boot-b"
    monkeypatch.setattr(direct, "_same_supervisor", never_observe)
    after = direct.Journal(first.root, create=False)

    assert after.host_id == first.host_id
    result = direct._control(after, run_id, cancel=False)
    assert result["state"] == "INTERRUPTED"
    assert result["reason"] == "SUPERVISOR_GONE"
    assert result["cleanup_complete"] is True
    assert result["cleanup_evidence"] == "HOST_REBOOT"
    assert direct._control(after, run_id, cancel=True) == result
    assert direct._control(after, completed_id, cancel=False)["core_exit_code"] == 4


def test_other_machine_does_not_reconcile_existing_claim(installation):
    identity, first = installation
    run_id = f"judgeai_{uuid4().hex}"
    first.write(first.record(run_id, "RUNNING", "CORE_START_AUTHORIZED"))
    identity["host"] = "host-b"
    identity["boot"] = "boot-b"
    different = direct.Journal(first.root, create=False)

    assert different.host_id != first.host_id
    with pytest.raises(ValueError, match="different host"):
        direct._control(different, run_id, cancel=True)
    assert first.read(run_id)["cleanup_complete"] is False


def test_non_darwin_direct_rejected_before_state_is_created(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(direct.sys, "platform", "unsupported")
    root = tmp_path / "must-not-exist"
    assert direct.main(["capabilities", "--state-root", str(root)]) == 1
    assert not root.exists()
    captured = capsys.readouterr()
    assert not captured.out
    assert "macOS" in captured.err
