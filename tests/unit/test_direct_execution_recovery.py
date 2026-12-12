import os
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pdffast import direct_execution as direct
from pdffast.providers.runtime.workers import JsonLineWorker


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


def test_cancel_remembers_escape_first_seen_during_cleanup(installation, monkeypatch):
    _, journal = installation
    run_id = f"judgeai_{uuid4().hex}"
    record = journal.record(run_id, "RUNNING", "CORE_START_AUTHORIZED")
    record["scope"] = {"kind": "process_group", "group": 101, "guard_pid": 102}
    journal.write(record)

    # Core responds to TERM, but a provider in its group has spawned a child
    # in a different group. Only the final process snapshot shows the child.
    core = SimpleNamespace(pid=101, returncode=-15, poll=lambda: -15)
    guard = (102, 1, 101, None)
    provider = (103, 1, 101, None)
    snapshots = iter([
        [(101, 1, 101, None), guard, provider],
        [guard, provider, (104, 103, 104, None)],
    ])
    monkeypatch.setattr(JsonLineWorker, "_darwin_process_rows", lambda: next(snapshots))
    monkeypatch.setattr(direct, "group_empty", lambda group: True)
    reader, writer = os.pipe()
    try:
        result = direct._observe(
            journal, record, core, writer, None, time.monotonic() + 5, lambda: True, None,
            wait_for_exit=lambda timeout: True,
        )
    finally:
        os.close(writer)
        os.close(reader)

    assert result["state"] == "PENDING"
    assert result["reason"] == "SCOPE_ESCAPE"
    assert result["cleanup_complete"] is False
    assert journal.read(run_id)["scope_escape"] is True
    assert direct._control(journal, run_id, cancel=False) == result


def test_guard_loss_stops_its_still_running_core(installation, monkeypatch):
    _, journal = installation
    run_id = f"judgeai_{uuid4().hex}"
    record = journal.record(run_id, "RUNNING", "CORE_START_AUTHORIZED")
    # Dedicated test session with no reader left on the guard pipe.
    with subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True,
    ) as core, direct._Pipes() as pipes:
        reader, writer = pipes.open_pipe()
        pipes.close_fd(reader)
        record["scope"] = {"kind": "process_group", "group": core.pid, "guard_pid": 999999}
        journal.write(record)
        monkeypatch.setattr(JsonLineWorker, "_darwin_process_rows", lambda: [(core.pid, 1, core.pid, None)])
        monkeypatch.setattr(direct, "CORE_TERM_GRACE", 0.1)
        monkeypatch.setattr(direct, "GROUP_KILL_GRACE", 0.5)
        try:
            result = direct._observe(
                journal, record, core, writer, None, time.monotonic() + 1, lambda: False, None,
                wait_for_exit=lambda timeout: False,
            )
            assert result["reason"] == "GUARD_EXITED"
            assert result["state"] == "INTERRUPTED"
            assert result["cleanup_complete"] is True
            assert core.returncode < 0
        finally:
            if core.poll() is None:
                core.kill()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS direct supervisor")
def test_dead_guard_cannot_authorize_core_start(installation, monkeypatch):
    from pdffast.process_supervisor import BOOTSTRAP

    _, journal = installation
    run_id = f"judgeai_{uuid4().hex}"
    # The bootstrap establishes the session, but the guard pipe loses its
    # reader before the supervisor can authorize the command.
    monkeypatch.setattr(direct, "GUARDED_BOOTSTRAP", """
import os, sys
guard_fd, ready_fd = map(int, sys.argv[1:3])
del sys.argv[1:3]
os.close(guard_fd)
os.write(ready_fd, str(os.getpid()).encode())
os.close(ready_fd)
""" + BOOTSTRAP)
    published = []
    write = journal.write

    def publish(record):
        write(record)
        published.append(record["reason"])

    monkeypatch.setattr(journal, "write", publish)
    with direct._Pipes() as pipes:
        owner, _ = pipes.open_pipe()
        result = direct._run(
            journal, run_id, journal.root / "test.log", 5, owner,
            [sys.executable, "-c", "pass"], lambda: False, None,
        )
    assert "CORE_START_AUTHORIZED" not in published
    assert result["reason"] == "GUARD_EXITED"
    assert result["cleanup_complete"] is True


def test_guard_loss_after_core_reaped_never_signals_numeric_group(installation, monkeypatch):
    _, journal = installation
    run_id = f"judgeai_{uuid4().hex}"
    record = journal.record(run_id, "RUNNING", "CORE_START_AUTHORIZED")
    record["scope"] = {"kind": "process_group", "group": 101, "guard_pid": 102}
    journal.write(record)
    core = SimpleNamespace(pid=101, returncode=0, poll=lambda: 0)
    monkeypatch.setattr(direct, "group_rows", lambda: [])
    monkeypatch.setattr(direct, "group_empty", lambda group: True)
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("Core PID was already reaped"))
    with direct._Pipes() as pipes:
        reader, writer = pipes.open_pipe()
        pipes.close_fd(reader)
        result = direct._observe(
            journal, record, core, writer, None, time.monotonic() + 5, lambda: False, "CORE_EXITED",
            wait_for_exit=lambda timeout: True,
        )
    assert result["state"] == "INTERRUPTED"
    assert result["reason"] == "GUARD_EXITED"


def test_guard_loss_during_term_keeps_core_pid_until_final_group_cleanup(installation, monkeypatch):
    _, journal = installation
    run_id = f"judgeai_{uuid4().hex}"
    record = journal.record(run_id, "RUNNING", "CORE_START_AUTHORIZED")
    record["scope"] = {"kind": "process_group", "group": 101, "guard_pid": 102}
    journal.write(record)
    core = SimpleNamespace(pid=101, returncode=None)

    def reap(*args, **kwargs):
        core.returncode = -15
        return core.returncode

    core.poll = reap
    remaining = {103}

    def stop_group(group, sig):
        assert group == 101 and core.returncode is None
        remaining.clear()

    monkeypatch.setattr(os, "killpg", stop_group)
    monkeypatch.setattr(direct, "group_empty", lambda group: not remaining)
    monkeypatch.setattr(direct, "GROUP_KILL_GRACE", 0.1)
    with direct._Pipes() as pipes:
        reader, writer = pipes.open_pipe()
        os.set_blocking(reader, False)

        def after_term():
            # The guard handled TERM and disappeared before the final command.
            assert os.read(reader, 1) == b"T"
            pipes.close_fd(reader)
            return [(103, 1, 101, None)]

        monkeypatch.setattr(direct, "group_rows", after_term)
        result = direct._observe(
            journal, record, core, writer, None, time.monotonic() + 5, lambda: False, "CANCELLED",
            wait_for_exit=lambda timeout: True,
        )
    assert result["state"] == "CANCELLED"
    assert result["cleanup_complete"] is True
    assert result["core_exit_code"] == -15


def test_core_exit_observed_after_deadline_is_interrupted(installation, monkeypatch):
    _, journal = installation
    run_id = f"judgeai_{uuid4().hex}"
    record = journal.record(run_id, "RUNNING", "CORE_START_AUTHORIZED")
    record["scope"] = {"kind": "process_group", "group": 101, "guard_pid": 102}
    journal.write(record)
    core = SimpleNamespace(pid=101, returncode=0, poll=lambda: 0)
    deadline = 1.01
    now = 1.0
    waits = []

    def wait_for_exit(seconds):
        nonlocal now
        waits.append(seconds)
        now = 1.02
        return True

    monkeypatch.setattr(direct.time, "monotonic", lambda: now)
    monkeypatch.setattr(direct, "_guard_exited", lambda fd: False)
    monkeypatch.setattr(direct, "group_has_escape", lambda *_: False)
    monkeypatch.setattr(direct, "group_rows", lambda: [])
    monkeypatch.setattr(direct, "group_empty", lambda group: True)
    monkeypatch.setattr(direct, "_send_guard", lambda *_: True)

    result = direct._observe(
        journal, record, core, -1, None, deadline, lambda: False, None,
        wait_for_exit=wait_for_exit,
    )

    assert result["state"] == "INTERRUPTED"
    assert result["reason"] == "TIMEOUT"
    assert result["cleanup_complete"] is True
    assert waits == [pytest.approx(0.01)]


def test_missing_core_from_snapshot_does_not_disarm_guard(installation, monkeypatch):
    _, journal = installation
    run_id = f"judgeai_{uuid4().hex}"
    record = journal.record(run_id, "RUNNING", "CORE_START_AUTHORIZED")
    record["scope"] = {"kind": "process_group", "group": 101, "guard_pid": 102}
    journal.write(record)
    core = SimpleNamespace(pid=101, returncode=None, poll=lambda: core.returncode)
    commands = []

    def send_guard(fd, command, process):
        commands.append(command)
        if command == b"K":
            process.returncode = -9
        return True

    monkeypatch.setattr(direct, "group_rows", lambda: [(102, 1, 101, None)])
    monkeypatch.setattr(direct, "group_empty", lambda group: core.returncode is not None)
    monkeypatch.setattr(direct, "_send_guard", send_guard)
    monkeypatch.setattr(direct, "GROUP_KILL_GRACE", 0)

    result = direct._observe(
        journal, record, core, -1, None, 0, lambda: True, "CANCELLED",
        wait_for_exit=lambda seconds: False,
    )

    assert commands == [b"T", b"K"]
    assert result["state"] == "CANCELLED"
    assert result["cleanup_complete"] is True


@pytest.mark.skipif(sys.platform != "darwin", reason="real macOS process scopes")
def test_start_gate_stays_closed_if_deadline_expires_during_authorization(installation, monkeypatch):
    _, journal = installation
    run_id = f"judgeai_{uuid4().hex}"
    clock = time.monotonic
    write_record = journal.write
    write_descriptor = os.write
    offset = 0
    gate_messages = []

    def write(record):
        nonlocal offset
        write_record(record)
        if record["reason"] == "CORE_START_AUTHORIZED":
            offset = 10

    def capture_gate(descriptor, data):
        if data in (b"0", b"1"):
            gate_messages.append(data)
        return write_descriptor(descriptor, data)

    monkeypatch.setattr(direct.time, "monotonic", lambda: clock() + offset)
    monkeypatch.setattr(journal, "write", write)
    monkeypatch.setattr(direct.os, "write", capture_gate)

    with direct._Pipes() as pipes:
        owner, _ = pipes.open_pipe()
        result = direct._run(
            journal, run_id, journal.root / "core.log", 5, owner,
            [sys.executable, "-c", "raise SystemExit(0)"], lambda: False, None,
        )

    assert gate_messages == [b"0"]
    assert result["reason"] == "TIMEOUT"
    assert result["cleanup_complete"] is True


def test_non_darwin_direct_rejected_before_state_is_created(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(direct.sys, "platform", "unsupported")
    root = tmp_path / "must-not-exist"
    assert direct.main(["capabilities", "--state-root", str(root)]) == 1
    assert not root.exists()
    captured = capsys.readouterr()
    assert not captured.out
    assert "macOS" in captured.err
