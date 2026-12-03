"""运行边界的回归测试。"""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from pdffast import PDFFastParser, ParserConfig
from pdffast.errors import ConfigurationError, ParseExecutionError, OutputValidationError
from pdffast.result import ParseResult
from test_native_only_provider_plan import NoProviders, native_pdf, no_normalization


def parser_at(path, **options):
    return PDFFastParser(config=ParserConfig(
        output_root=path, capture_output=False, provider_configs={},
        registry=NoProviders(), normalizer=no_normalization, **options,
    ))


def test_shared_run_cannot_replace_another_parses_files(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pdffast.pipeline import runner

    first, second = tmp_path / "first.pdf", tmp_path / "second.pdf"
    first.write_bytes(native_pdf())
    second.write_bytes(native_pdf())
    publish = runner.publish_manifest
    at_publish, resume = threading.Event(), threading.Event()

    def pause(path, payload, **options):
        if payload["input"]["filename"] == first.name:
            at_publish.set()
            assert resume.wait(5)
        return publish(path, payload, **options)

    monkeypatch.setattr(runner, "publish_manifest", pause)
    with ThreadPoolExecutor(1) as threads:
        pending = threads.submit(parser_at(tmp_path / "out").parse, first)
        try:
            assert at_publish.wait(5)
            with pytest.raises(ConfigurationError) as failure:
                parser_at(tmp_path / "out").parse(second)
            assert failure.value.to_contract()["error"]["code"] == "RUN_RESERVATION_FAILED"
        finally:
            resume.set()
        result = pending.result(timeout=5)
    manifest = json.loads(result.artifacts["result_manifest"].read_text())
    assert manifest["input"]["filename"] == first.name
    assert result.artifacts["result_markdown"].read_text() == result.markdown


def test_native_budget_has_own_error_and_stops_at_first_stage_boundary(tmp_path, monkeypatch):
    from pdffast.pipeline import runner

    pdf = tmp_path / "input.pdf"
    pdf.write_bytes(native_pdf())
    monkeypatch.setattr(runner, "run_profiler", lambda **kwargs: time.sleep(0.06))
    monkeypatch.setattr(runner, "run_section_discovery", lambda **kwargs: pytest.fail("budget already expired"))
    with pytest.raises(ParseExecutionError) as failure:
        parser_at(tmp_path / "out", max_wall_seconds=0.03).parse(pdf)
    response = failure.value.to_contract()
    assert response["error"]["code"] == "EXECUTION_TIMEOUT"
    assert response["error"]["stage"] == "native_observation"


def test_completed_and_busy_recovery_entries_do_not_block_peers(tmp_path, monkeypatch):
    from pdffast import deployment_recovery as recovery
    if sys.platform != "darwin":
        monkeypatch.setattr(recovery, "_root", lambda root: root)
    ids = ["a" * 32, "b" * 32, "c" * 32]
    for identifier in ids:
        path = tmp_path / identifier
        path.mkdir(mode=0o700)
        (path / "plan.json").write_text(json.dumps({"domain":f"user/{os.getuid()}","expires_at":time.time()+60}))
    (tmp_path / ids[1] / "result.json").write_text(json.dumps({"accepted_exit": True, "cleanup_complete": True}))
    monkeypatch.setattr(recovery, "_sweep_identity", lambda *args: {})
    monkeypatch.setattr(recovery, "code_identity", lambda: {})
    inspected, unloaded = [], []
    def inspect(path, target, **kwargs):
        inspected.append(path.name)
        return "last exit code = 0" if path.name == ids[1] and not unloaded else None
    monkeypatch.setattr(recovery, "_inspect", inspect)
    monkeypatch.setattr(recovery, "_bootout", lambda *args: unloaded.append(args[0].name))
    lock = recovery._controller_lock
    @contextlib.contextmanager
    def lock_must_be_bounded(path, *, deadline=None):
        if path.name == ids[0]:
            assert deadline is not None
            raise recovery.ControlError("DEADLINE_EXCEEDED")
        with lock(path, deadline=deadline):
            yield
    monkeypatch.setattr(recovery, "_controller_lock", lock_must_be_bounded)
    replies = recovery.reconcile_all(tmp_path)
    assert replies[1]["state"] == "COMPLETED"
    assert unloaded == [ids[1]]
    assert json.loads((tmp_path / ids[1] / "completed.json").read_text()) == replies[1]
    assert ids[2] in inspected
    inspected.clear()
    assert recovery.reconcile(tmp_path, ids[1])["state"] == "COMPLETED"
    assert not inspected


@pytest.mark.skipif(sys.platform != "darwin", reason="kqueue 监督仅支持 macOS")
def test_supervisor_cancels_before_core_start(tmp_path):
    from pdffast.process_supervisor import supervise

    marker = tmp_path / "started"
    cancelled = threading.Event()
    cancelled.set()
    def stop():
        until = time.monotonic() + 0.2
        while not marker.exists() and time.monotonic() < until:
            time.sleep(0.005)
        return cancelled.is_set()
    result = supervise(
        [sys.executable, "-c", "from pathlib import Path; import sys,time; Path(sys.argv[1]).touch(); time.sleep(5)", str(marker)],
        log_path=tmp_path / "child.log", timeout=2, cancelled=stop,
    )
    assert result["reason"] == "CANCELLED"
    assert result["cleanup_complete"]
    assert not marker.exists()


def test_blocked_heartbeat_does_not_stop_parse_exit(monkeypatch):
    from pdffast import runtime

    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    class SlowHeartbeat(runtime.logging.Handler):
        def emit(self, record):
            if getattr(record, "event", None) == "parse_heartbeat":
                entered.set()
                release.wait(5)
    monkeypatch.setattr(runtime._events, "handlers", [SlowHeartbeat()])
    def parse():
        with runtime.observe_parse("test", heartbeat_interval=0.01):
            assert entered.wait(2)
        done.set()
    thread = threading.Thread(target=parse)
    thread.start()
    try:
        assert done.wait(1)
    finally:
        release.set()
        thread.join(3)


@pytest.mark.parametrize("options", [
    {"page_dpi":float("nan")}, {"region_dpi":float("inf")},
    {"rapidocr_workers":1.5}, {"rapidocr_workers":2}, {"capture_output":"false"},
])
def test_configuration_rejects_bad_or_unsupported_options(options):
    with pytest.raises(ConfigurationError):
        ParserConfig(**options)


def test_preflight_invalid_log_mode_is_structured():
    result = subprocess.run(
        [sys.executable, "-B", "-m", "pdffast.preflight", "--provider-profile", "missing.json"],
        env=dict(os.environ, PDFFAST_LOG_MODE="typo"), capture_output=True, text=True, timeout=7,
    )
    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["status"] == "CONFIGURATION_FAILED"
    assert "PDFFAST_LOG_MODE" in report["error"]


def test_result_is_a_mapping_including_provenance():
    value = ParseResult({}, "正文", {}, {"result_dir": Path("out")}, parser_provenance={"test": True})
    assert dict(value)["parser_provenance"] == {"test": True}
    assert value.get("parser_provenance") == value.parser_provenance
    assert dict(value)["result_dir"] == Path("out")


def test_http_preserves_output_validation_code(monkeypatch):
    from fastapi.testclient import TestClient
    from pdffast.service import app as service

    class RejectingParser:
        def parse(self, *args, **kwargs):
            raise OutputValidationError("audit rejected the Markdown")
    monkeypatch.setattr(service, "create_parser", RejectingParser)
    with TestClient(service.app) as client:
        response = client.post("/parse", files={"file": ("test.pdf", native_pdf(), "application/pdf")})
    assert response.status_code == 500
    assert response.json()["detail"]["error"]["code"] == "OUTPUT_VALIDATION_FAILED"


def test_locked_budget_includes_preflight(tmp_path, monkeypatch):
    from pdffast.application import parse_service

    pdf = tmp_path / "input.pdf"
    pdf.write_bytes(native_pdf())
    monkeypatch.setattr(parse_service, "load_production_profile", lambda config: object())
    def slow_preflight(snapshot, config, *, deadline):
        assert deadline > time.monotonic()
        time.sleep(0.08)
        return {"status": "PASS"}
    monkeypatch.setattr(parse_service, "preflight_snapshot", slow_preflight)
    parser = PDFFastParser(config=ParserConfig(
        output_root=tmp_path / "out", provider_profile=tmp_path / "profile.json", max_wall_seconds=0.05,
    ))
    with pytest.raises(ParseExecutionError) as failure:
        parser.parse(pdf, run_id="preflight-timeout")
    error = failure.value.to_contract()["error"]
    assert (error["code"], error["stage"]) == ("EXECUTION_TIMEOUT", "production_preflight")
    assert not (tmp_path / "out" / "preflight-timeout").exists()


def test_completed_receipt_stays_available_when_bootout_needs_retry(tmp_path, monkeypatch):
    from pdffast import deployment_recovery as recovery

    if sys.platform != "darwin":
        monkeypatch.setattr(recovery, "_root", lambda root: root)
    identifier = "a" * 32
    path = tmp_path / identifier
    path.mkdir(mode=0o700)
    (path / "plan.json").write_text(json.dumps({"domain": f"user/{os.getuid()}","expires_at":time.time()+60}))
    (path / "result.json").write_text(json.dumps({"accepted_exit": True, "cleanup_complete": True}))
    monkeypatch.setattr(recovery, "_inspect", lambda *args, **kwargs: "last exit code = 0")
    def fail_to_unload(*args):
        raise recovery.ControlError("LAUNCHD_UNAVAILABLE")
    monkeypatch.setattr(recovery, "_bootout", fail_to_unload)
    assert recovery.reconcile(tmp_path, identifier) == {
        "run_id": identifier, "state": "COMPLETED", "accepted_exit": True,
    }
    assert (path / "completed.json").is_file()
    with pytest.raises(recovery.ControlError, match="LAUNCHD_UNAVAILABLE"):
        recovery.reconcile(tmp_path, identifier, require_cleanup=True)
