"""在独立的 macOS 进程组中运行可信的 PDFFast Core。"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import select
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from pdffast._io import wait_readable
from pdffast.providers.runtime.workers import SUPERVISED_CORE_PID, JsonLineWorker

BOOTSTRAP = """
import os, sys
fd = int(sys.argv[1])
ready = os.read(fd, 1)
os.close(fd)
if ready != b"1":
    sys.exit(125)
os.environ[sys.argv[2]] = str(os.getpid())
os.execvpe(sys.argv[3], sys.argv[3:], os.environ)
"""
POLL_INTERVAL = 0.025
CORE_TERM_GRACE = 2.5
GROUP_TERM_GRACE = 0.25
GROUP_KILL_GRACE = 1.0


def _members(group: int) -> list[int]:
    rows = JsonLineWorker._darwin_process_rows()
    if rows is None:
        raise RuntimeError("cannot verify the run process group with libproc")
    return sorted(pid for pid, _, pgid, _ in rows if pgid == group and pid != group)


def _send(target: int, sig: signal.Signals, *, group: bool = False) -> None:
    try:
        (os.killpg if group else os.kill)(target, sig)
    except ProcessLookupError:
        pass


def _register_core_exit(queue, pid: int) -> None:
    """在放行 Core 前注册退出通知，观察退出时不回收进程组首进程。"""
    queue.control([
        select.kevent(
            pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD,
            fflags=select.KQ_NOTE_EXIT,
        ),
    ], 0, 0)


def supervise(
    command: Sequence[str], *, log_path: Path, timeout: float,
    owner_fd: int | None = None, cancelled: Callable[[], bool] = lambda: False,
) -> dict:
    """在验收前返回 Core 的原始状态及已验证的清理状态。"""
    if sys.platform != "darwin":
        raise RuntimeError("process supervision is verified and supported on Darwin only")
    if not command or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("a Core command and finite positive timeout are required")
    if owner_fd is not None and not stat.S_ISFIFO(os.fstat(owner_fd).st_mode):
        raise ValueError("owner_fd must be a dedicated lifetime pipe")

    started = time.monotonic()
    with (
        log_path.open("xb", buffering=0) as log,
        contextlib.closing(select.kqueue()) as queue,
    ):
        read_gate, write_gate = os.pipe()
        core = None
        try:
            core = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", BOOTSTRAP, str(read_gate),
                 SUPERVISED_CORE_PID, *command],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, pass_fds=(read_gate,),
            )
            if os.getpgid(core.pid) != core.pid or os.getsid(core.pid) != core.pid:
                raise RuntimeError("Core is outside its dedicated run scope")
            _register_core_exit(queue, core.pid)
            reason = _stop_reason(started + timeout, owner_fd, cancelled)
            os.write(write_gate, b"0" if reason else b"1")
        except BaseException:
            # 启动闸门打开前，bootstrap 不能启动服务商进程。
            if core is not None:
                core.kill()
                core.wait(timeout=GROUP_KILL_GRACE)
            raise
        finally:
            os.close(read_gate)
            os.close(write_gate)

        try:
            return _monitor(core, queue, timeout, started, owner_fd, cancelled, initial_reason=reason)
        except BaseException:
            if core.returncode is None:
                _send(core.pid, signal.SIGKILL, group=True)
                core.wait(timeout=GROUP_KILL_GRACE)
            raise


def _stop_reason(deadline, owner_fd, cancelled):
    if cancelled():
        return "CANCELLED"
    if owner_fd is not None and wait_readable(owner_fd, 0):
        return "OWNER_GONE"
    return "TIMEOUT" if time.monotonic() >= deadline else None


def _monitor(core, queue, timeout, started, owner_fd, cancelled, *, initial_reason=None) -> dict:
    exited = False
    reason = initial_reason
    until = started + timeout
    while reason is None:
        reason = _stop_reason(until, owner_fd, cancelled)
        if reason is not None:
            break
        left = max(0, until - time.monotonic())
        if queue.control(None, 1, min(left, POLL_INTERVAL)):
            exited = True
            reason = _stop_reason(until, owner_fd, cancelled) or "CORE_EXITED"

    cleanup_started = time.monotonic()
    if not exited:
        _send(core.pid, signal.SIGTERM)
        exited = bool(queue.control(None, 1, CORE_TERM_GRACE))

    remaining = _members(core.pid)
    residual_on_core_exit = reason == "CORE_EXITED" and bool(remaining)
    if remaining or not exited:
        _send(core.pid, signal.SIGTERM, group=True)
        deadline = time.monotonic() + GROUP_TERM_GRACE
        exited, remaining = _wait_group(core.pid, queue, exited, deadline)
        if remaining or not exited:
            _send(core.pid, signal.SIGKILL, group=True)
            deadline = time.monotonic() + GROUP_KILL_GRACE
            exited, remaining = _wait_group(core.pid, queue, exited, deadline)

    # 在最后一次可能的组信号发送前，避免轮询或回收 Core。
    # 未回收的 PID 可阻止此 PGID 被无关任务复用。
    code = core.wait(timeout=0) if exited else None
    clean = exited and not remaining
    return {
        "reason": reason,
        "core_pid": core.pid,
        "core_returncode": code,
        "cleanup_complete": clean,
        "remaining_pids": remaining,
        "residual_on_core_exit": residual_on_core_exit,
        "cleanup_seconds": round(time.monotonic() - cleanup_started, 4),
        "elapsed_seconds": round(time.monotonic() - started, 4),
        "accepted_exit": reason == "CORE_EXITED" and code == 0 and clean and not residual_on_core_exit,
    }


def _wait_group(group, queue, exited, deadline):
    while True:
        remaining = _members(group)
        if exited and not remaining:
            return exited, remaining
        left = deadline - time.monotonic()
        if left <= 0:
            return exited, remaining
        if exited:
            time.sleep(min(left, POLL_INTERVAL))
        else:
            exited = bool(queue.control(None, 1, min(left, POLL_INTERVAL)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", required=True, type=float)
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("--owner-fd", type=int)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        report = supervise(
            command, log_path=args.log, timeout=args.timeout,
            owner_fd=args.owner_fd, cancelled=lambda: stopped,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report = {
            "reason": "SUPERVISION_ERROR", "core_returncode": None,
            "cleanup_complete": False, "accepted_exit": False, "error": str(exc),
        }
    print(json.dumps(report, allow_nan=False), flush=True)
    return 0 if report["accepted_exit"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
