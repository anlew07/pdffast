"""macOS control protocol for one PDFFast run, independent of launchd."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from pdffast._io import wait_readable
from pdffast.direct_process_scope import (
    GUARDED_BOOTSTRAP,
    boot_identity,
    group_empty,
    group_has_escape,
    group_rows,
    host_identity,
    process_identity,
)
from pdffast.process_supervisor import (
    CORE_TERM_GRACE, GROUP_KILL_GRACE, POLL_INTERVAL, _register_core_exit, _stop_reason,
)
from pdffast.providers.runtime.workers import MANAGED_JOB_PGID, SUPERVISED_CORE_PID

SCHEMA_VERSION = 1
RUN_ID_RE = re.compile(r"judgeai_[a-f0-9]{32}")


def _private_directory(path: Path, *, create: bool) -> Path:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("direct state root must be an absolute, canonical directory")
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("direct state root must be private to the deployment account")
    return path


class Journal:
    def __init__(self, root: Path, *, create: bool):
        self.root = _private_directory(root, create=create)
        token_path = self.root / ".identity.json"
        host = host_identity()
        self.boot_id = boot_identity()
        if create:
            with self.locked():
                if not token_path.exists():
                    self._write(token_path, {"incarnation": uuid4().hex})
        with token_path.open(encoding="utf-8") as stream:
            token = json.load(stream)["incarnation"]
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("direct state root identity is invalid")
        info = self.root.stat()
        identity = (host, token, os.getuid(), str(root), info.st_ino)
        self.host_id = hashlib.sha256(repr(identity).encode()).hexdigest()

    @contextlib.contextmanager
    def locked(self):
        fd = os.open(self.root / ".lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("direct journal lock must be a private regular file")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def read(self, run_id: str) -> dict | None:
        try:
            with (self.root / f"{run_id}.json").open(encoding="utf-8") as stream:
                record = json.load(stream)
        except FileNotFoundError:
            return None
        if (
            record["schema_version"] != SCHEMA_VERSION
            or record["host_id"] != self.host_id
            or record["run_id"] != run_id
        ):
            raise ValueError("direct journal entry belongs to a different host or run")
        if not isinstance(record.get("boot_id"), str) or not record["boot_id"]:
            raise ValueError("direct journal entry lacks kernel boot identity")
        return record

    def write(self, record: dict) -> None:
        self._write(self.root / f"{record['run_id']}.json", record)

    def _write(self, path: Path, record: dict) -> None:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root, delete=False) as stream:
            tmp = Path(stream.name)
            try:
                json.dump(record, stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(tmp, path)
                directory = os.open(self.root, os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                tmp.unlink(missing_ok=True)

    def record(self, run_id: str, state: str, reason: str, *, clean: bool = False) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "host_id": self.host_id,
            "boot_id": self.boot_id,
            "run_id": run_id,
            "state": state,
            "reason": reason,
            "cleanup_complete": clean,
            "core_exit_code": None,
        }


def _public(record: dict) -> dict:
    return {
        key: record[key] for key in (
            "schema_version", "host_id", "run_id", "state", "reason",
            "cleanup_complete", "core_exit_code", "scope", "cleanup_evidence"
        ) if key in record
    }


def _capabilities(journal: Journal) -> dict:
    if process_identity(os.getpid()) is None:
        raise RuntimeError("cannot verify macOS process observations")
    return {
        "schema_version": SCHEMA_VERSION,
        "state": "PASS",
        "host_id": journal.host_id,
        "platform": sys.platform,
        "scope_kind": "process_group",
    }


def _same_supervisor(record: dict) -> bool:
    supervisor = record.get("supervisor")
    return supervisor is not None and process_identity(supervisor["pid"]) == supervisor["started_at"]


def _control(journal: Journal, run_id: str, *, cancel: bool) -> dict:
    with journal.locked():
        record = journal.read(run_id)
        if record is None:
            if not cancel:
                return _public(journal.record(run_id, "MISSING", "NO_CLAIM"))
            record = journal.record(run_id, "CANCELLED", "NEVER_STARTED", clean=True)
            record["cleanup_evidence"] = "START_REVOKED"
            journal.write(record)
            return _public(record)
        if record["cleanup_complete"]:
            return _public(record)
        if record["boot_id"] != journal.boot_id:
            # The installation and machine identity were already matched. Nothing
            # from the old kernel can survive into this boot; do not query its PIDs.
            record.update(
                state="INTERRUPTED", reason="SUPERVISOR_GONE", cleanup_complete=True,
                cleanup_evidence="HOST_REBOOT", cleanup_boot_id=journal.boot_id,
            )
            journal.write(record)
            return _public(record)
        supervisor_alive = _same_supervisor(record)
        if cancel:
            record["cancel_requested"] = True
            if supervisor_alive:
                journal.write(record)
        if supervisor_alive:
            return _public(record)

        scope = record.get("scope")
        if record.get("scope_escape"):
            return _public({**record, "state": "PENDING", "reason": "SCOPE_ESCAPE"})
        if scope is not None and scope["kind"] == "process_group":
            clean = group_empty(scope["group"])
            evidence = "GROUP_EMPTY"
        elif scope is None:
            # The gate cannot have been opened before recording the scope.
            clean = True
            evidence = "GATE_NEVER_RELEASED"
        else:
            return _public({**record, "state": "PENDING", "reason": "SCOPE_MISMATCH"})

        if not clean:
            return _public({**record, "state": "PENDING", "reason": "SUPERVISOR_GONE"})
        record.update(
            state="INTERRUPTED", reason="SUPERVISOR_GONE", cleanup_complete=True,
            cleanup_evidence=evidence,
        )
        journal.write(record)
        return _public(record)


def _guard_exited(descriptor: int) -> bool:
    poller = select.poll()
    poller.register(descriptor, select.POLLOUT)
    return any(flags & (select.POLLHUP | select.POLLERR) for _, flags in poller.poll(0))


def _send_guard(descriptor: int, command: bytes, core: subprocess.Popen) -> bool:
    try:
        os.write(descriptor, command)
        return True
    except BrokenPipeError:
        # Only this supervisor waits on its verified session leader. Before
        # reaping, that PID still anchors the group even if the guard died.
        if core.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(core.pid, signal.SIGKILL)
        return False


def _finished(core: subprocess.Popen, empty, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if core.poll() is not None and empty():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL)


def _record_scope_escape(journal: Journal, run_id: str) -> None:
    with journal.locked():
        record = journal.read(run_id)
        record["scope_escape"] = True
        journal.write(record)


def _observe(
    journal: Journal, record: dict, core: subprocess.Popen,
    guard: int, owner_fd: int, deadline: float, stopped, reason: str | None,
    *, wait_for_exit: Callable[[float], bool],
) -> dict:
    run_id = record["run_id"]

    def cancelled() -> bool:
        return stopped() or bool(journal.read(run_id).get("cancel_requested"))

    core_exited = reason == "CORE_EXITED"
    while reason is None:
        if group_has_escape(core.pid):
            _record_scope_escape(journal, run_id)
            reason = "SCOPE_ESCAPE"
            break
        reason = _stop_reason(deadline, owner_fd, cancelled)
        if reason is None and _guard_exited(guard):
            reason = "GUARD_EXITED"
        if reason is None and wait_for_exit(min(POLL_INTERVAL, max(0, deadline - time.monotonic()))):
            core_exited = True
            reason = _stop_reason(deadline, owner_fd, cancelled) or "CORE_EXITED"

    # Keep the session leader unreaped until the last possible group signal.
    guard_notified = True
    if not core_exited:
        guard_notified = _send_guard(guard, b"T", core)
        core_exited = wait_for_exit(CORE_TERM_GRACE)
    # Keep the guard alive until no live members remain besides itself.
    rows = group_rows()
    # A provider can create a new process group while handling TERM. Persist
    # that evidence before the guard removes the remaining parent processes.
    if reason != "SCOPE_ESCAPE" and group_has_escape(core.pid, rows):
        _record_scope_escape(journal, run_id)
        reason = "SCOPE_ESCAPE"
    guard_pid = record["scope"]["guard_pid"]
    remnants = not core_exited or any(
        pgid == core.pid and pid not in (core.pid, guard_pid)
        for pid, _, pgid, _ in rows
    )
    if guard_notified:
        guard_notified = _send_guard(guard, b"K" if remnants else b"D", core)
    if not guard_notified and reason == "CORE_EXITED":
        reason = "GUARD_EXITED"
    clean = _finished(core, lambda: group_empty(core.pid), GROUP_KILL_GRACE)
    cleanup_evidence = "GROUP_EMPTY"
    residual_on_exit = reason == "CORE_EXITED" and remnants

    clean = clean and reason != "SCOPE_ESCAPE"
    if residual_on_exit:
        reason = "RESIDUAL_ON_CORE_EXIT"
    with journal.locked():
        record = journal.read(run_id)
        if record.get("cancel_requested") and reason == "CORE_EXITED":
            reason = "CANCELLED"
        state = "PENDING"
        if clean:
            if reason == "CORE_EXITED" and core.returncode is not None and core.returncode >= 0:
                state = "COMPLETED"
            else:
                state = "CANCELLED" if reason == "CANCELLED" else "INTERRUPTED"
        record.update(
            state=state, reason=reason, core_exit_code=core.returncode,
            cleanup_complete=clean,
        )
        if clean:
            record["cleanup_evidence"] = cleanup_evidence
        journal.write(record)
    return _public(record)


class _Pipes(contextlib.ExitStack):
    def __init__(self) -> None:
        super().__init__()
        self.descriptors: set[int] = set()

    def open_pipe(self) -> tuple[int, int]:
        read, write = os.pipe()
        for descriptor in (read, write):
            self.descriptors.add(descriptor)
            self.callback(self.close_fd, descriptor)
        return read, write

    def close_fd(self, descriptor: int) -> None:
        if descriptor in self.descriptors:
            self.descriptors.remove(descriptor)
            os.close(descriptor)


def _await_start(descriptor: int, deadline: float, owner_fd: int, cancelled) -> str | None:
    try:
        os.write(descriptor, b"R")
        while True:
            reason = _stop_reason(deadline, owner_fd, cancelled)
            if reason:
                return reason
            if wait_readable(descriptor, POLL_INTERVAL):
                return None if os.read(descriptor, 2) == b"1" else "START_NOT_AUTHORIZED"
    except (BrokenPipeError, ConnectionResetError):
        return "START_NOT_AUTHORIZED"
    finally:
        os.close(descriptor)


def _run(
    journal: Journal, run_id: str, log_path: Path,
    timeout: float, owner_fd: int, command: list[str], stopped, start_fd: int | None,
) -> dict:
    if not math.isfinite(timeout) or timeout <= 0 or not command:
        raise ValueError("direct execution requires a Core command and finite positive budget")
    if not log_path.is_absolute() or not stat.S_ISFIFO(os.fstat(owner_fd).st_mode):
        raise ValueError("direct execution requires an absolute log and an owner lifetime pipe")
    if start_fd is not None and not stat.S_ISSOCK(os.fstat(start_fd).st_mode):
        raise ValueError("start authorization requires a bidirectional socket")
    identity = process_identity(os.getpid())
    if identity is None:
        raise RuntimeError("cannot establish direct supervisor identity")
    deadline = time.monotonic() + timeout

    with _Pipes() as pipes, contextlib.closing(select.kqueue()) as queue:
        with journal.locked():
            recorded = journal.read(run_id)
            if recorded is not None:
                return _public(recorded)
            reason = _stop_reason(deadline, owner_fd, stopped)
            if reason:
                record = journal.record(run_id, "INTERRUPTED", reason, clean=True)
                record["cleanup_evidence"] = "GATE_NEVER_RELEASED"
                journal.write(record)
                return _public(record)
            record = journal.record(run_id, "RUNNING", "STARTING")
            record["supervisor"] = {"pid": os.getpid(), "started_at": identity}
            journal.write(record)

            ready_read, ready_write = pipes.open_pipe()
            gate_read, gate_write = pipes.open_pipe()
            guard_read, guard_write = pipes.open_pipe()
            with log_path.open("xb", buffering=0) as log:
                core = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", GUARDED_BOOTSTRAP,
                     str(guard_read), str(ready_write), str(gate_read),
                     SUPERVISED_CORE_PID, MANAGED_JOB_PGID, "", *command],
                    pass_fds=(ready_write, gate_read, guard_read), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    start_new_session=True, env={**os.environ, "PDFFAST_DIRECT_RUN_ID": run_id},
                )
            for descriptor in (guard_read, gate_read, ready_write):
                pipes.close_fd(descriptor)
            if not wait_readable(ready_read, min(3, timeout)):
                raise RuntimeError("Core did not establish its start gate")
            guard_pid = int(os.read(ready_read, 32))
            pipes.close_fd(ready_read)
            if guard_pid <= 1 or os.getpgid(guard_pid) != core.pid or os.getsid(core.pid) != core.pid:
                raise RuntimeError("Core or guard is outside the independent process scope")
            _register_core_exit(queue, core.pid)
            record["scope"] = {
                "kind": "process_group", "group": core.pid, "guard_pid": guard_pid,
            }
            record["reason"] = "READY"
            journal.write(record)

        reason = None
        if start_fd is not None:
            reason = _await_start(
                start_fd, deadline, owner_fd,
                lambda: stopped() or bool(journal.read(run_id).get("cancel_requested")),
            )
        with journal.locked():
            record = journal.read(run_id)
            reason = reason or _stop_reason(
                deadline, owner_fd, lambda: stopped() or bool(record.get("cancel_requested")),
            )
            if not reason and _guard_exited(guard_write):
                reason = "GUARD_EXITED"
            if not reason:
                record["reason"] = "CORE_START_AUTHORIZED"
                journal.write(record)
                # Persisting authorization may outlast the owner or the deadline.
                reason = _stop_reason(deadline, owner_fd, stopped)
                if not reason and _guard_exited(guard_write):
                    reason = "GUARD_EXITED"
            os.write(gate_write, b"0" if reason else b"1")
            pipes.close_fd(gate_write)

        return _observe(
            journal, record, core, guard_write, owner_fd, deadline, stopped, reason,
            wait_for_exit=lambda seconds: bool(queue.control(None, 1, seconds)),
        )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = []
    if "--" in args:
        delimiter = args.index("--")
        command, args = args[delimiter + 1:], args[:delimiter]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capabilities", "run", "status", "cancel"))
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--host-id")
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--log-path", type=Path)
    parser.add_argument("--owner-fd", type=int)
    parser.add_argument("--start-fd", type=int)
    options = parser.parse_args(args)
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    try:
        if sys.platform != "darwin":
            raise ValueError("PDFFast direct execution requires macOS")
        journal = Journal(options.state_root, create=options.action == "capabilities")
        if options.host_id is not None and options.host_id != journal.host_id:
            raise ValueError("direct execution host, boot or state root differs from the recorded owner")
        if options.action == "capabilities":
            report = _capabilities(journal)
        else:
            if options.run_id is None or not RUN_ID_RE.fullmatch(options.run_id):
                raise ValueError("invalid direct execution run ID")
            if options.action == "run":
                if options.timeout is None or options.log_path is None or options.owner_fd is None:
                    raise ValueError("direct run requires --timeout, --log-path and --owner-fd")
                # The launcher may ignore SIGCHLD. Own the wait status until
                # the final group cleanup command, including on guard failure.
                signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                signal.signal(signal.SIGTERM, stop)
                signal.signal(signal.SIGINT, stop)
                report = _run(
                    journal, options.run_id, options.log_path, options.timeout,
                    options.owner_fd, command, lambda: stopped, options.start_fd,
                )
            else:
                report = _control(journal, options.run_id, cancel=options.action == "cancel")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        print(f"direct execution: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, allow_nan=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
