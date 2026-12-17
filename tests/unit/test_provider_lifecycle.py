from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pdffast.providers.base import ProviderTask


class RapidResult:
    txts = ["alpha", "beta"]
    scores = [0.8, 1.0]
    boxes = [[[0, 0], [10, 0], [10, 5], [0, 5]]]
    elapse = 0.25
    elapse_list = [0.1, 0.15]


class FakeRapidEngine:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, image: str, **kwargs):
        self.calls.append((image, kwargs))
        return RapidResult()


class PaddleResult:
    def __init__(self, payload: dict, markdown: str = "") -> None:
        self.json = payload
        self.markdown = markdown


class FakePaddleEngine:
    def __init__(self, results: list[PaddleResult]) -> None:
        self.results = results
        self.calls: list[tuple[str, dict]] = []

    def predict(self, *, input: str, **kwargs):
        self.calls.append((input, kwargs))
        return self.results


class FakeWorker:
    def __init__(self, response: dict) -> None:
        self.response = response
        self.started = 0
        self.closed = 0
        self.commands: list[dict] = []

    def preflight(self):
        return True, "fake worker ready"

    def start(self) -> dict:
        self.started += 1
        return {"status": "READY", "worker": "fake"}

    def request(self, command: dict, *, timeout_seconds: float) -> dict:
        self.commands.append(command)
        return self.response

    def close(self) -> None:
        self.closed += 1


def _task(tmp_path: Path) -> ProviderTask:
    image = tmp_path / "input.png"
    image.write_bytes(b"not-a-real-image")
    return ProviderTask(
        task_id="task-1",
        capability_route="REGION_MULTIMODAL_PARSE",
        input_image=image,
    )


def test_rapidocr_lifecycle_is_lazy_reused_and_idempotently_closed(tmp_path: Path) -> None:
    from pdffast.providers.rapidocr import RapidOCRProvider

    engine = FakeRapidEngine()
    factory_calls: list[dict] = []

    def factory(config: dict):
        factory_calls.append(config)
        return engine

    provider = RapidOCRProvider(
        "rapid",
        {
            "kind": "rapidocr",
            "runtime_enabled": True,
            "benchmark_enabled": True,
            "predict_options": {"use_det": True},
        },
        engine_factory=factory,
        dependency_probe=lambda: (True, "rapidocr=fake"),
    )

    assert provider.preflight().available is True
    assert factory_calls == []
    provider.initialize()
    provider.initialize()
    first = provider.execute(_task(tmp_path))
    second = provider.execute(_task(tmp_path))
    provider.close()
    provider.close()

    assert len(factory_calls) == 1
    assert len(engine.calls) == 2
    assert first.payload["text"] == "alpha\nbeta"
    assert first.payload["confidence"] == pytest.approx(0.9)
    assert first.payload["structure"]["ocr_line_count"] == 2
    assert second.status == "SUCCESS"


@pytest.mark.parametrize(
    ("class_name", "kind", "payload", "markdown", "expected_text"),
    [
        (
            "PaddleOCRTextProvider",
            "paddleocr_text",
            {"rec_texts": ["one", "two"], "rec_scores": [0.7, 0.9]},
            "",
            "one\ntwo",
        ),
        ("PaddleOCRVLProvider", "paddleocr_vl", {"blocks": []}, "# title", "# title"),
        (
            "PPStructureV3Provider",
            "pp_structure_v3",
            {"blocks": []},
            "| a |\n|---|",
            "| a |\n|---|",
        ),
    ],
)
def test_paddle_adapters_share_lifecycle_without_importing_dependency(
    tmp_path: Path,
    class_name: str,
    kind: str,
    payload: dict,
    markdown: str,
    expected_text: str,
) -> None:
    from pdffast.providers import paddleocr

    engine = FakePaddleEngine([PaddleResult(payload, markdown)])
    provider_class = getattr(paddleocr, class_name)
    provider = provider_class(
        "paddle",
        {
            "kind": kind,
            "runtime_enabled": kind != "pp_structure_v3",
            "benchmark_enabled": True,
        },
        engine_factory=lambda config: engine,
        dependency_probe=lambda: (True, "paddleocr=fake"),
    )

    assert provider.preflight().available is True
    result = provider.execute(_task(tmp_path))
    provider.close()
    provider.close()

    assert result.status == "SUCCESS"
    assert result.payload["text"] == expected_text
    assert engine.calls == [(str(tmp_path / "input.png"), {})]


@pytest.mark.parametrize(
    ("module_name", "class_name", "kind", "response_path_key"),
    [
        ("docling", "DoclingProvider", "docling_worker", "markdown_path"),
        ("mineru", "MinerUProvider", "mineru_worker", "markdown_path"),
        ("marker", "MarkerProvider", "marker_worker", "result_path"),
    ],
)
def test_isolated_adapters_use_persistent_worker_and_close_once(
    tmp_path: Path,
    module_name: str,
    class_name: str,
    kind: str,
    response_path_key: str,
) -> None:
    import importlib

    output = tmp_path / "result.md"
    output.write_text("worker markdown", encoding="utf-8")
    worker = FakeWorker(
        {
            "status": "SUCCESS",
            response_path_key: str(output),
            "raw_refs": [str(output)],
            "elapsed_seconds": 1.25,
        }
    )
    module = importlib.import_module(f"pdffast.providers.{module_name}")
    provider_class = getattr(module, class_name)
    provider = provider_class(
        "worker-provider",
        {
            "kind": kind,
            "runtime_enabled": True,
            "benchmark_enabled": False,
            "predict_timeout_seconds": 3,
        },
        worker_factory=lambda config: worker,
    )

    assert provider.preflight().available is True
    provider.initialize()
    result = provider.execute(_task(tmp_path))
    provider.close()
    provider.close()

    assert worker.started == 1
    assert worker.closed == 1
    assert worker.commands[0]["op"] == "parse"
    assert worker.commands[0]["input"] == str(tmp_path / "input.png")
    assert result.payload["text"] == "worker markdown"
    assert result.elapsed_seconds == 1.25


def test_json_line_worker_round_trip_and_idempotent_close() -> None:
    from pdffast.providers.workers import JsonLineWorker

    code = r'''
import json, sys
print(json.dumps({"status": "READY"}), flush=True)
for line in sys.stdin:
    command = json.loads(line)
    if command.get("op") == "close":
        print(json.dumps({"status": "BYE"}), flush=True)
        break
    print(json.dumps({"status": "SUCCESS", "echo": command}), flush=True)
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=1,
    )

    assert worker.preflight() == (True, "probe=ok")
    assert worker.start()["status"] == "READY"
    response = worker.request({"op": "parse", "value": 7}, timeout_seconds=1)
    worker.close()
    worker.close()

    assert response == {
        "status": "SUCCESS",
        "echo": {"op": "parse", "value": 7},
    }


def test_json_line_worker_releases_pipes_after_close_and_timeout() -> None:
    """A retained Popen handle must not keep the worker's pipe descriptors open."""
    from pdffast.providers.workers import JsonLineWorker

    code = r'''
import json, sys, time
print(json.dumps({"status": "READY"}), flush=True)
for line in sys.stdin:
    if json.loads(line).get("op") == "close":
        print(json.dumps({"status": "BYE"}), flush=True)
        break
    time.sleep(60)
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=1,
    )
    worker.start()
    first = worker._process
    assert first is not None and first.stdin is not None and first.stdout is not None
    worker.close()
    assert first.poll() is not None
    assert first.stdin.closed and first.stdout.closed

    worker.start()
    second = worker._process
    assert second is not None and second is not first
    assert second.stdin is not None and second.stdout is not None
    with pytest.raises(TimeoutError, match="response timeout"):
        worker.request({"op": "parse"}, timeout_seconds=0.05)
    assert second.poll() is not None
    assert second.stdin.closed and second.stdout.closed


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS libproc fallback")
def test_worker_discovers_child_identity_when_ps_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocked `ps` must not disable owned-child cleanup on macOS."""
    from pdffast.providers.workers import JsonLineWorker

    original_run = subprocess.run

    def run_without_ps(*args, **kwargs):
        if args and args[0] and args[0][0] == "ps":
            raise PermissionError("ps is unavailable")
        return original_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_without_ps)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        rows = JsonLineWorker._process_rows()
        matches = [row for row in rows if row[0] == child.pid]
        assert len(matches) == 1
        assert matches[0][1] == os.getpid()
        assert matches[0][3].started_at
        assert JsonLineWorker._current_identity(child.pid) == matches[0][3]
    finally:
        child.kill()
        child.wait(timeout=2)


def test_json_line_worker_request_write_failure_closes_worker(tmp_path: Path) -> None:
    """A worker that closes stdin must not survive the failed request write."""
    from pdffast.providers.workers import JsonLineWorker

    marker = tmp_path / "stdin-closed"
    code = f'''
import json, os, time
from pathlib import Path
print(json.dumps({{"status": "READY"}}), flush=True)
os.close(0)
Path({str(marker)!r}).write_text("closed", encoding="utf-8")
time.sleep(60)
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=1,
    )
    worker.start()
    process = worker._process
    assert process is not None and process.stdin is not None and process.stdout is not None
    deadline = time.monotonic() + 2
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists()
    try:
        with pytest.raises(BrokenPipeError):
            worker.request({"op": "parse"}, timeout_seconds=1)
        assert worker._process is None
        assert process.poll() is not None
        assert process.stdin.closed and process.stdout.closed
    finally:
        worker.close()


def test_json_line_worker_start_interruption_closes_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation during READY wait must not leave the spawned worker alive."""
    from pdffast.providers.workers import JsonLineWorker

    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code="import time; time.sleep(60)",
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=1,
    )
    spawned = []
    original = worker._read_response

    def interrupt(_timeout: float):
        spawned.append(worker._process)
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "_read_response", interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            worker.start()
        process = spawned[0]
        assert process is not None and process.stdin is not None and process.stdout is not None
        assert worker._process is None
        assert process.poll() is not None
        assert process.stdin.closed and process.stdout.closed
    finally:
        monkeypatch.setattr(worker, "_read_response", original)
        worker.close()


def test_json_line_worker_close_allows_worker_atexit_cleanup(tmp_path: Path) -> None:
    from pdffast.providers.workers import JsonLineWorker

    cleanup_marker = tmp_path / "child-atexit-ran.txt"
    code = f'''
import atexit, json, sys, time
from pathlib import Path
marker = Path({str(cleanup_marker)!r})
atexit.register(lambda: marker.write_text("clean", encoding="utf-8"))
print(json.dumps({{"status": "READY"}}), flush=True)
for line in sys.stdin:
    command = json.loads(line)
    if command.get("op") == "close":
        print(json.dumps({{"status": "BYE"}}), flush=True)
        time.sleep(0.5)
        break
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=1,
    )
    worker.start()

    worker.close()

    assert cleanup_marker.read_text(encoding="utf-8") == "clean"


def test_json_line_worker_close_reaps_detached_descendants() -> None:
    from pdffast.providers.workers import JsonLineWorker

    code = r'''
import json, subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True,
)
print(json.dumps({"status": "READY", "child_pid": child.pid}), flush=True)
for line in sys.stdin:
    command = json.loads(line)
    if command.get("op") == "close":
        print(json.dumps({"status": "BYE"}), flush=True)
        break
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=1,
    )
    child_pid = int(worker.start()["child_pid"])

    try:
        worker.close()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
    finally:
        subprocess.run(["kill", "-KILL", str(child_pid)], capture_output=True)


def test_json_line_worker_timeout_terminates_process() -> None:
    from pdffast.providers.workers import JsonLineWorker

    code = r'''
import json, sys, time
print(json.dumps({"status": "READY"}), flush=True)
for line in sys.stdin:
    time.sleep(5)
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=1,
    )
    worker.start()

    with pytest.raises(TimeoutError, match="response timeout"):
        worker.request({"op": "parse"}, timeout_seconds=0.01)

    assert worker._process is None


def test_json_line_worker_timeout_reaps_detached_descendants(tmp_path: Path) -> None:
    from pdffast.providers.workers import JsonLineWorker

    child_pid_path = tmp_path / "child.pid"
    code = f'''
import json, subprocess, sys, time
from pathlib import Path
print(json.dumps({{"status": "READY"}}), flush=True)
for line in sys.stdin:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    Path({str(child_pid_path)!r}).write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=1,
    )
    worker.start()

    with pytest.raises(TimeoutError, match="response timeout"):
        worker.request({"op": "parse"}, timeout_seconds=0.2)

    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_json_line_worker_eof_reaps_process_registered_in_new_sentinel(
    tmp_path: Path,
) -> None:
    """Catches a detached server leak when its worker exits before READY."""
    from pdffast.providers.workers import JsonLineWorker

    sentinel = tmp_path / "server.json"
    child_pid_path = tmp_path / "child.pid"
    code = f'''
import json, subprocess, sys
from pathlib import Path
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
Path({str(child_pid_path)!r}).write_text(str(child.pid), encoding="utf-8")
Path({str(sentinel)!r}).write_text(
    json.dumps({{"pid": child.pid}}), encoding="utf-8"
)
raise SystemExit(9)
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        process_sentinel_paths=(sentinel,),
        init_timeout_seconds=1,
    )

    with pytest.raises(RuntimeError, match="worker exited before response"):
        worker.start()

    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_json_line_worker_eof_reaps_grouped_child_before_sentinel_publication(
    tmp_path: Path,
) -> None:
    """Catches the detached-spawn to sentinel-publication crash window."""
    from pdffast.providers.workers import JsonLineWorker

    child_pid_path = tmp_path / "child.pid"
    code = f'''
import subprocess, sys
from pathlib import Path
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
Path({str(child_pid_path)!r}).write_text(str(child.pid), encoding="utf-8")
raise SystemExit(9)
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        force_child_process_group=True,
        init_timeout_seconds=1,
    )

    with pytest.raises(RuntimeError, match="worker exited before response"):
        worker.start()

    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_json_line_worker_does_not_own_unchanged_preexisting_sentinel(
    tmp_path: Path,
) -> None:
    """Catches cleanup of a shared model server that predates this worker."""
    from pdffast.providers.workers import JsonLineWorker

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    sentinel = tmp_path / "server.json"
    sentinel.write_text(json.dumps({"pid": child.pid}), encoding="utf-8")
    try:
        worker = JsonLineWorker(
            python_executable=Path(sys.executable),
            worker_code="raise SystemExit(9)",
            dependency_probe_code="print('probe=ok')",
            process_sentinel_paths=(sentinel,),
            init_timeout_seconds=1,
        )
        with pytest.raises(RuntimeError, match="worker exited before response"):
            worker.start()
        os.kill(child.pid, 0)
    finally:
        child.kill()
        child.wait(timeout=2)


@pytest.mark.parametrize("exit_code", [0, 7, -6])
@pytest.mark.parametrize("locked_runtime", [False, True], ids=["legacy", "locked"])
def test_json_line_worker_distinguishes_bye_from_successful_exit(exit_code, locked_runtime):
    from pdffast.providers.workers import JsonLineWorker

    code = """
import json, os, resource, signal, sys
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
print(json.dumps({"status": "READY"}), flush=True)
sys.stdin.readline()
print(json.dumps({"status": "BYE"}), flush=True)
if sys.argv[1] == "-6":
    os.kill(os.getpid(), signal.SIGABRT)
raise SystemExit(int(sys.argv[1]))
"""
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code.replace('sys.argv[1]', repr(str(exit_code))),
        dependency_probe_code="print('probe=ok')",
        init_timeout_seconds=2,
        locked_runtime=locked_runtime,
    )
    worker.start()
    if locked_runtime and exit_code:
        with pytest.raises(RuntimeError, match=f"returncode={exit_code}"):
            worker.close()
    else:
        worker.close()
    assert worker._process is None
    worker.close()


def test_locked_worker_cannot_import_from_cwd(tmp_path, monkeypatch):
    from pdffast.providers.workers import JsonLineWorker

    (tmp_path / "pdffast_shadow_marker.py").write_text("raise RuntimeError('shadowed')\n")
    monkeypatch.chdir(tmp_path)
    check = "import importlib.util; assert importlib.util.find_spec('pdffast_shadow_marker') is None"
    code = check + """
import json, sys
print(json.dumps({"status": "READY"}), flush=True)
sys.stdin.readline()
print(json.dumps({"status": "BYE"}), flush=True)
"""
    worker = JsonLineWorker(
        python_executable=Path(sys.executable), worker_code=code, dependency_probe_code=check,
        locked_runtime=True,
    )
    assert worker.preflight()[0] is True
    worker.start()
    worker.close()


def test_locked_worker_cannot_restart_after_unexpected_exit(tmp_path):
    from pdffast.providers.workers import JsonLineWorker, WorkerShutdownError

    code = """
import json, sys
print(json.dumps({"status": "READY"}), flush=True)
sys.stdin.readline()
print(json.dumps({"status": "SUCCESS"}), flush=True)
raise SystemExit(7)
"""
    worker = JsonLineWorker(
        python_executable=Path(sys.executable), worker_code=code, dependency_probe_code="",
        locked_runtime=True,
    )
    worker.start()
    assert worker.request({"op": "parse"}, timeout_seconds=2)["status"] == "SUCCESS"
    assert worker._process.wait(timeout=2) == 7
    with pytest.raises(WorkerShutdownError, match="returncode=7"):
        worker.request({"op": "parse"}, timeout_seconds=2)
    assert worker._process is None


@pytest.mark.parametrize(
    ("worker_action", "timeout_seconds", "cause_type"),
    [
        ("time.sleep(30)", 0.2, TimeoutError),
        ("print('not JSON', flush=True)", 2, RuntimeError),
        ("print('[]', flush=True)", 2, RuntimeError),
    ],
    ids=["timeout", "malformed-json", "non-object-response"],
)
def test_locked_worker_transport_fault_is_fatal_and_reaps_process(
    worker_action, timeout_seconds, cause_type,
):
    from pdffast.providers.workers import JsonLineWorker, WorkerShutdownError

    code = """
import json, sys, time
print(json.dumps({"status": "READY"}), flush=True)
sys.stdin.readline()
""" + worker_action + "\nsys.stdin.readline()\n"
    worker = JsonLineWorker(
        python_executable=Path(sys.executable), worker_code=code, dependency_probe_code="",
        locked_runtime=True,
    )
    worker.start()
    process = worker._process
    try:
        with pytest.raises(WorkerShutdownError, match="stage=response") as failure:
            worker.request({"op": "parse"}, timeout_seconds=timeout_seconds)
        assert isinstance(failure.value.__cause__, cause_type)
        assert process is not None and process.poll() is not None
        assert worker._process is None
    finally:
        worker.close()


@pytest.mark.parametrize("operation", ["request", "close"])
def test_locked_cancel_reaps_uncooperative_process_before_outer_grace(operation):
    from threading import Event

    from pdffast.providers.workers import JsonLineWorker
    from pdffast.runtime import ParseCancelledError, cancellable_parse

    code = """
import json, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(json.dumps({"status": "READY"}), flush=True)
sys.stdin.readline()
time.sleep(60)
"""
    worker = JsonLineWorker(
        python_executable=Path(sys.executable), worker_code=code, dependency_probe_code="",
        locked_runtime=True,
    )
    worker.start()
    process = worker._process
    assert process is not None
    cancelled = Event()
    cancelled.set()
    started = time.monotonic()
    try:
        with cancellable_parse(cancelled), pytest.raises(ParseCancelledError):
            if operation == "request":
                worker.request({"op": "parse"}, timeout_seconds=30)
            else:
                worker.close()
        assert process.returncode is not None
        assert time.monotonic() - started < 4
    finally:
        worker.close()


def test_worker_receives_offline_environment_from_production_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pdffast.providers.workers import JsonLineWorker

    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    config = json.loads(Path("configs/providers.json").read_text(encoding="utf-8"))[
        "providers"
    ]["docling_local"]
    code = r'''
import json, os, sys
print(json.dumps({
    "status": "READY",
    "hf_offline": os.environ.get("HF_HUB_OFFLINE"),
    "transformers_offline": os.environ.get("TRANSFORMERS_OFFLINE"),
}), flush=True)
for line in sys.stdin:
    command = json.loads(line)
    if command.get("op") == "close":
        print(json.dumps({"status": "BYE"}), flush=True)
        break
'''
    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code=code,
        dependency_probe_code="print('probe=ok')",
        env=config["env"],
        init_timeout_seconds=1,
    )

    ready = worker.start()
    worker.close()

    assert ready["hf_offline"] == "1"
    assert ready["transformers_offline"] == "1"


def test_workers_expand_nonce_templated_home_into_disjoint_sentinel_namespaces(
    tmp_path: Path,
) -> None:
    """Catches concurrent Marker workers sharing ambiguous sentinel ownership."""
    from pdffast.providers.workers import JsonLineWorker

    code = r'''
import json, os, sys
print(json.dumps({"status": "READY", "home": os.environ["HOME"]}), flush=True)
for line in sys.stdin:
    if json.loads(line).get("op") == "close":
        print(json.dumps({"status": "BYE"}), flush=True)
        break
'''

    def make_worker() -> JsonLineWorker:
        return JsonLineWorker(
            python_executable=Path(sys.executable),
            worker_code=code,
            dependency_probe_code="print('probe=ok')",
            env={
                "HOME": str(tmp_path / "marker-${PDFFAST_WORKER_ID}"),
            },
            process_sentinel_paths=(Path("${HOME}/server.json"),),
            init_timeout_seconds=1,
        )

    first = make_worker()
    second = make_worker()
    try:
        first_home = Path(first.start()["home"])
        second_home = Path(second.start()["home"])
        assert first_home.parent == tmp_path
        assert second_home.parent == tmp_path
        assert first_home != second_home
        assert first._sentinel_paths() == (first_home / "server.json",)
        assert second._sentinel_paths() == (second_home / "server.json",)
    finally:
        first.close()
        second.close()


def test_descendant_cleanup_does_not_signal_recycled_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pdffast.providers.workers import JsonLineWorker, _ProcessIdentity

    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code="",
        dependency_probe_code="",
    )
    original = _ProcessIdentity(4242, "Sun Sep 21 16:00:00 2026", "owned-child")
    recycled = _ProcessIdentity(4242, "Sun Sep 21 16:01:00 2026", "unrelated")
    worker._owned_descendants[original.pid] = original
    monkeypatch.setattr(worker, "_current_identity", lambda pid: recycled)
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append((pid, sig)))

    worker._terminate_descendants()

    assert signals == []
    worker.close()


def test_post_reap_group_scan_rejects_recycled_pgid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches an unrelated replacement process group being claimed after reap."""
    from pdffast.providers.workers import JsonLineWorker, _ProcessIdentity

    worker = JsonLineWorker(
        python_executable=Path(sys.executable),
        worker_code="",
        dependency_probe_code="",
    )
    original = _ProcessIdentity(4243, "Tue Sep 22 09:00:00 2026", "owned-server")
    replacement = _ProcessIdentity(5001, "Tue Sep 22 09:01:00 2026", "unrelated")
    worker._process_group_id = 4242
    worker._owned_group_members[original.pid] = original
    monkeypatch.setattr(worker, "_current_identity", lambda pid: None)
    monkeypatch.setattr(
        worker,
        "_process_group_members",
        lambda pgid: (replacement,),
    )
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append((pid, sig)))

    worker._capture_process_group(require_continuity=True)
    worker._terminate_descendants()

    assert replacement.pid not in worker._owned_descendants
    assert signals == []


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ONNX Runtime shutdown policy")
def test_mineru_disables_ort_telemetry_before_either_child_starts(tmp_path: Path) -> None:
    import base64
    import hashlib

    from pdffast.providers.mineru import MinerUProvider

    tools_config = b'{"models-dir":{"pipeline":"/frozen/snapshot"}}'
    provider = MinerUProvider("mineru_local", {
        "python_executable": str(sys.executable),
        "locked_runtime": True,
        "env": {"ORT_DISABLE_TELEMETRY": "0"},
        "_pdffast_mineru_tools_config_b64": base64.b64encode(tools_config).decode("ascii"),
        "_pdffast_mineru_tools_config_sha256": hashlib.sha256(tools_config).hexdigest(),
    })
    provider.dependency_probe_code = "import os; print(os.environ['ORT_DISABLE_TELEMETRY'])"
    program = tmp_path / "telemetry_worker.py"
    program.write_text("""
import json
import os
import sys

print(json.dumps({"status": "READY", "telemetry_disabled": os.environ["ORT_DISABLE_TELEMETRY"]}))
if json.loads(sys.stdin.readline())["op"] == "close":
    print(json.dumps({"status": "BYE"}))
""", encoding="utf-8")
    provider.worker_program = program
    worker = provider._get_worker()
    try:
        assert worker.preflight() == (True, "1")
        assert worker.start() == {"status": "READY", "telemetry_disabled": "1"}
    finally:
        provider.close()


def test_mineru_mps_default_is_worker_local_and_uses_snapshot(monkeypatch):
    from pdffast.providers.mineru import MinerUProvider

    low = "PYTORCH_MPS_LOW_WATERMARK_RATIO"
    high = "PYTORCH_MPS_HIGH_WATERMARK_RATIO"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv(low, raising=False)
    monkeypatch.setenv(high, "1.1")
    monkeypatch.setenv("MallocSpaceEfficient", "0")
    inherited = {}
    explicit = {"MINERU_MODEL_SOURCE": "local"}
    config = {"backend": "pipeline", "runtime_environment": inherited, "env": explicit}
    env = MinerUProvider("mineru_local", config)._get_worker()._env()

    assert env[low] == "0.01"
    assert env.get("MallocSpaceEfficient") == "1"
    assert os.environ["MallocSpaceEfficient"] == "0"
    assert high not in env
    assert env["MINERU_MODEL_SOURCE"] == "local"
    assert env["ORT_DISABLE_TELEMETRY"] == "1"
    assert inherited == {} and explicit == {"MINERU_MODEL_SOURCE": "local"}
    assert low not in os.environ and os.environ[high] == "1.1"


@pytest.mark.parametrize("source", ["env", "runtime_environment", "process"])
@pytest.mark.parametrize("watermark", ["LOW", "HIGH"])
def test_mineru_respects_explicit_mps_watermarks(monkeypatch, source, watermark):
    from pdffast.providers.mineru import MinerUProvider

    monkeypatch.setattr(sys, "platform", "darwin")
    low = "PYTORCH_MPS_LOW_WATERMARK_RATIO"
    key = f"PYTORCH_MPS_{watermark}_WATERMARK_RATIO"
    config = {"runtime_environment": {}}
    if source == "process":
        monkeypatch.delenv(low, raising=False)
        monkeypatch.setenv(key, "0.6")
        config = {}
    else:
        config[source] = {key: "0.6"}
    env = MinerUProvider("mineru_local", config)._get_worker()._env()
    assert env[key] == "0.6"
    inherited = os.environ if source == "process" else {}
    assert env.get("MallocSpaceEfficient") == inherited.get("MallocSpaceEfficient")
    if watermark == "HIGH":
        assert low not in env


@pytest.mark.parametrize(("platform", "backend", "device", "expected"), [
    ("darwin", "pipeline", "mps", "0.01"),
    ("linux", "pipeline", "cpu", None),
    ("darwin", "vlm-auto-engine", "mps", None),
    ("darwin", "pipeline", "cpu", None),
])
def test_mineru_mps_default_scope(monkeypatch, platform, backend, device, expected):
    from pdffast.providers.mineru import MinerUProvider

    monkeypatch.setattr(sys, "platform", platform)
    config = {"backend": backend, "runtime_environment": {"MINERU_DEVICE_MODE": device}}
    env = MinerUProvider("mineru_local", config)._get_worker()._env()
    assert env.get("PYTORCH_MPS_LOW_WATERMARK_RATIO") == expected
    assert env["MINERU_DEVICE_MODE"] == device
    assert env.get("MallocSpaceEfficient") == ("1" if expected else None)


@pytest.mark.parametrize("source", ["env", "runtime_environment", "process"])
def test_mineru_respects_allocator_opt_out_without_losing_mps_default(monkeypatch, source):
    from pdffast.providers.mineru import MinerUProvider

    monkeypatch.setattr(sys, "platform", "darwin")
    key = "MallocSpaceEfficient"
    config = {"runtime_environment": {}}
    if source == "process":
        for name in ("MINERU_DEVICE_MODE", "PYTORCH_MPS_LOW_WATERMARK_RATIO", "PYTORCH_MPS_HIGH_WATERMARK_RATIO"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(key, "0")
        config = {}
    else:
        config[source] = {key: "0"}

    env = MinerUProvider("mineru_local", config)._get_worker()._env()

    assert env[key] == "0"
    assert env["PYTORCH_MPS_LOW_WATERMARK_RATIO"] == "0.01"
