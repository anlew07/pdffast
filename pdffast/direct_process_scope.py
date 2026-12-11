"""macOS process boundaries for one independently supervised Core process."""

from __future__ import annotations

import os
import re
import subprocess
from uuid import UUID

from pdffast.process_supervisor import BOOTSTRAP
from pdffast.providers.runtime.workers import JsonLineWorker

# The Darwin guard occupies the Core's new session. It can signal its own
# process group without guessing whether an old numeric PGID was recycled.
GUARDED_BOOTSTRAP = """
import os, signal, sys
guard_fd, ready_fd = map(int, sys.argv[1:3])
del sys.argv[1:3]
child = os.fork()
if child == 0:
    os.close(int(sys.argv[1]))
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(ready_fd, (str(os.getpid()) + "\\n").encode())
    os.close(ready_fd)
    while True:
        action = os.read(guard_fd, 1)
        if action == b"D":
            os._exit(0)
        if action == b"T":
            os.killpg(os.getpgrp(), signal.SIGTERM)
            continue
        os.killpg(os.getpgrp(), signal.SIGKILL)
os.close(guard_fd)
os.close(ready_fd)
""" + BOOTSTRAP


def host_identity() -> str:
    output = subprocess.run(
        ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
        check=True, capture_output=True, text=True, timeout=3,
    ).stdout
    match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', output)
    if match is None:
        raise ValueError("cannot establish the Mac platform identity")
    value = UUID(match.group(1))
    if not value.int:
        raise ValueError("cannot establish a nonzero machine identity")
    return f"darwin:{value.hex}"


def boot_identity() -> str:
    value = subprocess.run(
        ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
        check=True, capture_output=True, text=True, timeout=3,
    ).stdout.strip()
    if not value:
        raise ValueError("cannot establish the host boot identity")
    return value


def process_identity(pid: int) -> str | None:
    return next((identity.started_at for proc, _, _, identity in group_rows() if proc == pid), None)


def group_empty(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # Darwin can deny a probe while the cancelled process group is being reaped.
        return False
    return False


def group_rows():
    rows = JsonLineWorker._darwin_process_rows()
    if rows is None:
        raise RuntimeError("cannot query process scope with libproc")
    return rows


def group_has_escape(group: int) -> bool:
    rows = group_rows()
    tracked = {pid for pid, _, pgid, _ in rows if pgid == group}
    previous_size = -1
    while len(tracked) != previous_size:
        previous_size = len(tracked)
        for pid, parent, pgid, _ in rows:
            if parent in tracked:
                if pgid != group:
                    return True
                tracked.add(pid)
    return False
