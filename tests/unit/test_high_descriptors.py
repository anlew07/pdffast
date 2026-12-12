"""High-numbered pipes and sockets are valid in a busy host process."""

import fcntl
import os
import resource
import socket
import sys
import time
from pathlib import Path

import pytest

from pdffast.direct_execution import _await_start
from pdffast.process_supervisor import _stop_reason
from pdffast.providers.runtime.workers import JsonLineWorker


def _high_fd(fd):
    limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    if limit != resource.RLIM_INFINITY and limit <= 1024:
        pytest.skip("file descriptor limit too low to exercise a descriptor above FD_SETSIZE")
    return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 1024)


def test_owner_pipe_recognizes_eof_on_high_fd():
    reader, writer = os.pipe()
    deadline = time.monotonic() + 5
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb") as owner:
        with os.fdopen(_high_fd(source.fileno()), "rb") as high:
            assert _stop_reason(deadline, high.fileno(), lambda: False) is None
            owner.close()
            assert _stop_reason(deadline, high.fileno(), lambda: False) == "OWNER_GONE"


def test_start_authorization_on_high_socket_fd():
    caller, supervisor = socket.socketpair()
    with caller, supervisor:
        caller.settimeout(2)
        caller.sendall(b"1")
        result = _await_start(_high_fd(supervisor.fileno()), time.monotonic() + 5, None, lambda: False)
        assert result is None
        assert caller.recv(1) == b"R"


def test_worker_keeps_stderr_on_high_fd():
    worker = JsonLineWorker(python_executable=Path(sys.executable), dependency_probe_code="")
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb") as log:
        log.write(b"worker diagnostics")
        log.close()
        with os.fdopen(_high_fd(source.fileno()), "rb") as high:
            worker._drain_stderr(high)
    assert worker._stderr_tail == b"worker diagnostics"


def test_worker_reads_fragmented_json_and_next_line_on_high_fd():
    code = r"""
import sys
print('{"status":"READY"}')
sys.stdin.readline()
print('{"text":"' + '图' * 30000 + '"}\n{"status":"NEXT"}')
sys.stdin.readline()
print('{"status":"BYE"}')
"""
    worker = JsonLineWorker(python_executable=Path(sys.executable), dependency_probe_code="", worker_code=code)
    worker.start()
    try:
        process = worker._process
        with process.stdout as original:
            process.stdout = os.fdopen(_high_fd(original.fileno()), "r")
        assert worker.request({"op": "parse"}, timeout_seconds=5) == {"text": "图" * 30000}
        assert worker._read_response(1) == {"status": "NEXT"}
    finally:
        worker.close()
