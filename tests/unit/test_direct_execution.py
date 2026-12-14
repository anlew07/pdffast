import contextlib
import errno
import json
import os
import socket
import subprocess
import sys
import time
from uuid import uuid4

import pytest


pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="real macOS process scopes")


def command(state, action, run_id=None):
    args = [sys.executable, "-B", "-m", "pdffast.direct_execution", action, "--state-root", str(state)]
    return args if run_id is None else [*args, "--run-id", run_id]


def control(state, action, run_id=None):
    proc = subprocess.run(command(state, action, run_id), capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.fixture
def run(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    control(state, "capabilities")
    return state, f"judgeai_{uuid4().hex}"


@contextlib.contextmanager
def supervise(run, code, *, timeout=5, start_socket=None, ignore_sigchld=False):
    state, run_id = run
    reader, writer = os.pipe()
    gate_options = [] if start_socket is None else ["--start-fd", str(start_socket.fileno())]
    gate_fds = () if start_socket is None else (start_socket.fileno(),)
    launcher = []
    if ignore_sigchld:
        launcher = [
            sys.executable, "-c",
            "import os, signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN); "
            "os.execv(sys.argv[1], sys.argv[1:])",
        ]
    try:
        with subprocess.Popen(
            [
                *launcher, *command(state, "run", run_id),
                "--timeout", str(timeout), "--log-path", str(state / f"{run_id}.log"),
                "--owner-fd", str(reader), *gate_options, "--", sys.executable, "-B", "-c", code,
            ],
            pass_fds=(reader, *gate_fds), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        ) as process:
            os.close(reader)
            reader = None

            def close_owner():
                nonlocal writer
                if writer is not None:
                    os.close(writer)
                    writer = None

            try:
                yield process, close_owner
            finally:
                close_owner()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
    finally:
        for fd in (reader, writer):
            if fd is not None:
                os.close(fd)


def received(process):
    stdout, stderr = process.communicate(timeout=10)
    assert process.returncode == 0, stderr
    return json.loads(stdout)


def until(observe, predicate):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        observed = observe()
        if predicate(observed):
            return observed
        time.sleep(0.03)
    pytest.fail(f"Condition unmet; last observation was {observed!r}")


@pytest.mark.parametrize("ignore_sigchld", [False, True])
def test_direct_run_preserves_partial_exit_and_verifiable_status(run, ignore_sigchld):
    state, run_id = run
    capability = control(state, "capabilities")
    assert capability["state"] == "PASS"
    code = (
        f"import os, signal; assert os.environ['PDFFAST_DIRECT_RUN_ID'] == {run_id!r}; "
        "assert signal.getsignal(signal.SIGCHLD) != signal.SIG_IGN; "
        "print('result'); raise SystemExit(4)"
    )
    with supervise(run, code, ignore_sigchld=ignore_sigchld) as (process, _):
        report = received(process)
    assert report["state"] == "COMPLETED"
    assert report["core_exit_code"] == 4
    assert report["cleanup_complete"] is True
    assert report["run_id"] == run_id
    assert report["host_id"] == capability["host_id"]
    assert control(state, "status", run_id) == report
    assert (state / f"{run_id}.log").read_text() == "result\n"


@pytest.mark.parametrize("locked", [False, True])
def test_worker_and_model_child_share_direct_core_session(run, locked):
    state, run_id = run
    worker_program = """
import json, os, subprocess, sys
session = subprocess.check_output(
    [sys.executable, "-c", "import os; print(os.getsid(0), os.getpgrp())"],
    text=True, start_new_session=True,
)
print(json.dumps({"status": "READY", "worker": [os.getsid(0), os.getpgrp()],
                  "model": list(map(int, session.split()))}), flush=True)
sys.stdin.readline()
print(json.dumps({"status": "BYE"}), flush=True)
"""
    code = f"""
import json, os, sys
from pathlib import Path
from pdffast.providers.workers import JsonLineWorker

worker = JsonLineWorker(python_executable=Path(sys.executable), dependency_probe_code="",
                        worker_code={worker_program!r}, locked_runtime={locked!r})
try:
    info = worker.start()
    print(json.dumps([os.getpid(), info["worker"], info["model"]]))
finally:
    worker.close()
"""
    with supervise(run, code, timeout=10) as (process, _):
        outcome = received(process)
    log = (state / f"{run_id}.log").read_text()
    assert outcome["state"] == "COMPLETED" and outcome["core_exit_code"] == 0, log
    pid, worker, model = json.loads(log)
    assert pid == outcome["scope"]["group"]
    assert worker == model == [pid, pid]
    assert outcome["cleanup_complete"] is True


def test_cancel_before_supervisor_claim_prevents_late_start(run):
    state, run_id = run
    missing = control(state, "status", run_id)
    assert missing["state"] == "MISSING"
    assert missing["cleanup_complete"] is False
    cancelled = control(state, "cancel", run_id)
    assert cancelled["state"] == "CANCELLED"
    assert cancelled["cleanup_complete"] is True
    with supervise(run, "raise SystemExit(99)") as (process, _):
        assert received(process) == cancelled
    assert not (state / f"{run_id}.log").exists()


@pytest.mark.parametrize("kill_supervisor", [False, True])
def test_direct_run_cleans_descendants_after_owner_or_supervisor_exit(run, kill_supervisor):
    state, run_id = run
    ready = state / "ready"
    child_code = "import time; time.sleep(60)"
    code = (
        "from pathlib import Path; import os, subprocess, sys, time; "
        f"p=subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"out=Path({str(ready)!r}); pending=out.with_suffix('.tmp'); "
        "pending.write_text(str(os.getpgrp())); pending.replace(out); time.sleep(60)"
    )
    with supervise(run, code, timeout=15) as (process, close_owner):
        until(ready.exists, bool)
        group = int(ready.read_text())
        if kill_supervisor:
            process.kill()
            assert process.wait(timeout=3) < 0
        else:
            close_owner()
            assert received(process)["cleanup_complete"] is True
        report = until(lambda: control(state, "cancel", run_id), lambda item: item["cleanup_complete"])
        assert report["state"] in {"CANCELLED", "INTERRUPTED"}
        with pytest.raises(ProcessLookupError):
            os.killpg(group, 0)
        assert report["cleanup_evidence"] == "GROUP_EMPTY"



def test_wrong_host_cannot_revoke_attempt(run):
    state, run_id = run
    host = control(state, "capabilities")["host_id"]
    rejected = subprocess.run(
        [*command(state, "cancel", run_id), "--host-id", "unrelated"],
        capture_output=True, text=True, timeout=8,
    )
    assert rejected.returncode != 0
    assert not rejected.stdout
    assert control(state, "status", run_id)["state"] == "MISSING"
    assert control(state, "capabilities")["host_id"] == host


def test_direct_timeout_cleans_provider_before_reporting(run):
    state, run_id = run
    code = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "time.sleep(60)"
    )
    with supervise(run, code, timeout=0.8) as (process, _):
        outcome = received(process)
    assert outcome["state"] == "INTERRUPTED"
    assert outcome["reason"] == "TIMEOUT"
    assert outcome["cleanup_complete"] is True
    assert control(state, "status", run_id) == outcome



def test_group_cleanup_waits_for_definite_absence(monkeypatch):
    from pdffast.direct_process_scope import group_empty

    responses = iter((PermissionError(errno.EPERM, "probe denied"), ProcessLookupError()))
    group = 123

    def probe(pgid, signum):
        assert (pgid, signum) == (group, 0)
        raise next(responses)

    monkeypatch.setattr(os, "killpg", probe)

    assert group_empty(group) is False
    assert group_empty(group) is True


@pytest.mark.parametrize("revoke", [False, True])
def test_launch_authorization_is_checked_against_revocation(run, revoke):
    state, run_id = run
    marker = state / "core-entered"
    code = f"from pathlib import Path; Path({str(marker)!r}).touch()"
    caller, supervisor = socket.socketpair()
    with caller, supervisor, supervise(run, code, start_socket=supervisor) as (process, _):
        supervisor.close()
        caller.settimeout(5)
        assert caller.recv(1) == b"R"
        assert not marker.exists()
        status = control(state, "status", run_id)
        assert status["scope"]
        if revoke:
            control(state, "cancel", run_id)
        try:
            caller.sendall(b"1")
        except BrokenPipeError:
            assert revoke
        result = received(process)
    assert result["cleanup_complete"] is True
    assert marker.exists() is (not revoke)
    assert result["state"] == ("CANCELLED" if revoke else "COMPLETED")
