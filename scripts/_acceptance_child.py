"""运行带外部时限的验收子进程。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import IO

from pdffast.providers.runtime.workers import MANAGED_JOB_PGID, SUPERVISED_CORE_PID

DEFAULT_TIMEOUT_SECONDS = 1860.0
TIMEOUT_EXIT_CODE = 124

_EXEC_CORE = """
import os, sys
os.environ.pop(sys.argv[1], None)
os.environ[sys.argv[2]] = str(os.getpid())
os.execvpe(sys.argv[3], sys.argv[3:], os.environ)
"""


def run_acceptance_child(
    command: list[str], *, timeout: float, cwd: Path,
    stdout: IO[str], stderr: IO[str] | int,
) -> int:
    """把 Core 和受管识别 Worker 放入同一进程组，超时时回收该组。"""
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", _EXEC_CORE, MANAGED_JOB_PGID, SUPERVISED_CORE_PID, *command],
        cwd=cwd, stdout=stdout, stderr=stderr, start_new_session=True,
    )
    try:
        return process.wait(timeout=timeout)
    except BaseException:
        # 发信号前保留组长的 PID，避免向后续复用该编号的进程发信号。
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
        raise
