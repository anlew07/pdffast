"""CLI output contracts: no OCR body in terminal; preserve full smoke logs."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


def test_run_pipeline_prints_artifact_paths_not_document_body(tmp_path, monkeypatch, capsys):
    from scripts import run_pipeline

    pdf = tmp_path / "fixture.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    config = tmp_path / "providers.json"
    config.write_text(json.dumps({"providers": {}}), encoding="utf-8")

    class FakeParser:
        def parse(self, pdf_path, *, run_id, case_id):
            return {
                "canonical": {"text": "SECRET_DOCUMENT_BODY_SENTINEL"},
                "markdown": "SECRET_DOCUMENT_BODY_SENTINEL",
                "structure_audit": {"validation": {"pass": True},
                                    "payload": "SECRET_AUDIT_BODY_SENTINEL"},
                "result_document": tmp_path / "result/document.json",
                "result_markdown": tmp_path / "result/document.md",
                "result_audit": tmp_path / "result/audit.json",
                "result_manifest": tmp_path / "result/manifest.json",
            }

    monkeypatch.setattr(run_pipeline, "PDFFastParser", lambda **kwargs: FakeParser())
    monkeypatch.setattr(sys, "argv", [
        "run_pipeline.py", str(pdf), "--project-root", str(tmp_path),
        "--provider-config", str(config), "--run-id", "test-cli",
    ])
    assert run_pipeline.main() == 0
    stdout = capsys.readouterr().out
    assert "Status: PASS" in stdout
    assert "result/document.md" in stdout
    assert "result/audit.json" in stdout
    assert "SECRET_DOCUMENT_BODY_SENTINEL" not in stdout
    assert "SECRET_AUDIT_BODY_SENTINEL" not in stdout


def test_locked_cli_reports_pipeline_failure_and_nonzero_exit(tmp_path, monkeypatch, capsys):
    from pdffast import ParseResult
    from scripts import run_pipeline

    pdf = tmp_path / "fixture.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    result = ParseResult(
        canonical={}, markdown="body", audit={"validation": {"pass": True}},
        artifacts={f"result_{key}": tmp_path / key for key in ("document", "markdown", "audit", "manifest")},
        parser_provenance={"execution_status": "COMPLETED_WITH_PIPELINE_FAILURES"},
    )

    class FakeParser:
        def parse(self, *args, **kwargs):
            return result

    monkeypatch.setattr(run_pipeline, "PDFFastParser", lambda **kwargs: FakeParser())
    monkeypatch.setattr(sys, "argv", [
        "run_pipeline.py", str(pdf), "--provider-profile", "production.json",
    ])
    assert run_pipeline.main() == 3
    output = capsys.readouterr().out
    assert "Status: COMPLETED_WITH_PIPELINE_FAILURES" in output
    assert "Status: PASS" not in output


def test_indra_smoke_keeps_full_log_and_prints_only_summary(tmp_path, monkeypatch, capsys):
    from scripts import verify_indra_runtime

    pdf = tmp_path / "fixture.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")

    def fake_subprocess(command, *, cwd, stdout, stderr, timeout):
        assert stderr == subprocess.STDOUT
        assert timeout > 0
        assert "--run-id" in command
        stdout.write("PRIVATE_OCR_TEXT\n" * 200)
        return 0

    monkeypatch.setattr(verify_indra_runtime, "run_acceptance_child", fake_subprocess)
    run_dir = verify_indra_runtime.smoke_pdf(tmp_path, pdf)
    output = capsys.readouterr().out
    assert "PASS: PDF smoke" in output
    assert "PRIVATE_OCR_TEXT" not in output
    assert "result/document.md" in output
    log = run_dir / "smoke_console.log"
    assert log.is_file()
    assert log.read_text(encoding="utf-8").count("PRIVATE_OCR_TEXT") == 200


def test_indra_smoke_failure_keeps_full_log_but_tails_error(tmp_path, monkeypatch, capsys):
    from scripts import verify_indra_runtime

    pdf = tmp_path / "fixture.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")

    def fail_subprocess(command, *, cwd, stdout, stderr, timeout):
        stdout.write("ERROR_SENTINEL\n" * 60)
        return 2

    monkeypatch.setattr(verify_indra_runtime, "run_acceptance_child", fail_subprocess)
    with pytest.raises(SystemExit) as exc:
        verify_indra_runtime.smoke_pdf(tmp_path, pdf)
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert output.err.count("ERROR_SENTINEL") == 25
    assert "FAIL: PDF smoke" in output.err
    logs = list((tmp_path / "outputs/indra_triple_smoke").glob("*/smoke_console.log"))
    assert len(logs) == 1
    assert logs[0].read_text(encoding="utf-8").count("ERROR_SENTINEL") == 60


@pytest.mark.parametrize(("name", "run_id", "digest", "code"), [
    ("absent.pdf", "judge-missing", "a" * 64, "INPUT_UNAVAILABLE"),
    ("fixture.pdf", "judge-mismatch", "a" * 64, "INPUT_SHA256_MISMATCH"),
    ("fixture.pdf", "../invalid", "a" * 64, "INVALID_CONFIGURATION_OR_REQUEST"),
    ("fixture.pdf", "judge-bad-digest", "not-hex", "INVALID_CONFIGURATION_OR_REQUEST"),
])
def test_embedded_cli_serializes_blocked_requests(tmp_path, name, run_id, digest, code):
    from jsonschema import Draft202012Validator

    root = Path(__file__).resolve().parents[2]
    (tmp_path / "fixture.pdf").write_bytes(b"fixture")
    output = tmp_path / "runs"
    entry_point = ["scripts/run_pipeline.py"] if name == "absent.pdf" else ["-m", "scripts.run_pipeline"]
    child = subprocess.run([
        sys.executable, *entry_point, str(tmp_path / name),
        "--provider-profile", str(root / "configs/profiles/production.indra-triple.json"),
        "--output-root", str(output), "--run-id", run_id, "--expected-input-sha256", digest,
    ], cwd=root, text=True, capture_output=True)
    assert child.returncode == 2
    response = json.loads(child.stdout)
    schema = json.loads((root / "docs/contracts/embedded_execution_error.v1.schema.json").read_bytes())
    Draft202012Validator(schema).validate(response)
    assert response["status"] == "BLOCKED"
    assert response["error"]["code"] == code
    assert response["run_id"] == (None if run_id == "../invalid" else run_id)
    assert str(tmp_path) not in child.stdout
    assert not output.exists()


@pytest.mark.parametrize(("status", "exit_code"), [("SUCCESS", 0), ("PARTIAL_SUCCESS", 4)])
def test_embedded_cli_status_and_single_json_output(tmp_path, monkeypatch, capsys, status, exit_code):
    from types import SimpleNamespace

    from scripts import run_pipeline

    class FakeParser:
        def parse_request(self, path, request, *, case_id):
            assert request["run_id"] == "judge-cli"
            assert request["input"]["sha256"] == "a" * 64
            print("internal parser progress")
            return SimpleNamespace(execution_contract={
                "schema_version": "pdffast.execution.v1", "status": status, "run_id": "judge-cli",
            })

    monkeypatch.setattr(run_pipeline, "PDFFastParser", lambda **kwargs: FakeParser())
    monkeypatch.setattr(sys, "argv", [
        "run_pipeline.py", str(tmp_path / "fixture.pdf"), "--provider-profile", "profile.json",
        "--run-id", "judge-cli", "--expected-input-sha256", "a" * 64,
    ])
    assert run_pipeline.main() == exit_code
    output = capsys.readouterr()
    assert json.loads(output.out)["status"] == status
    assert "internal parser progress" in output.err


@pytest.mark.parametrize("has_default", [False, True])
def test_explicit_config_does_not_read_checkout_defaults(tmp_path, monkeypatch, has_default):
    from scripts import run_pipeline

    from pdffast.application import parse_service
    from pdffast.result import ParseResult

    pdf = tmp_path / "input.pdf"
    pdf.touch()
    explicit = tmp_path / "explicit.json"
    explicit.write_text('{"providers":{}}')
    if has_default:
        defaults = tmp_path / "configs"
        defaults.mkdir()
        (defaults / "providers.json").write_text(
            '{"providers":{},"provider_chain_overrides":{"PAGE_DOCUMENT_OCR":["default_only"]}}'
        )

    def fake_pipeline(context, **options):
        assert context.providers == explicit
        assert not options["provider_chain_overrides"]
        return ParseResult({}, "正文", {"validation": {"pass": True}}, {
            key: explicit for key in ("result_document", "result_markdown", "result_audit", "result_manifest")
        })

    monkeypatch.setattr(parse_service, "run_core_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", [
        "run_pipeline", str(pdf), "--project-root", str(tmp_path), "--output-root", str(tmp_path / "out"),
        "--provider-config", str(explicit),
    ])
    assert run_pipeline.main() == 0


def test_ordinary_cli_reports_audit_failure_and_uses_unique_generated_ids(tmp_path, monkeypatch, capsys):
    from datetime import datetime, timezone

    from pdffast import OutputValidationError
    from scripts import run_pipeline

    pdf = tmp_path / "fixture.pdf"
    pdf.write_bytes(b"%PDF-fixture")
    ids = []

    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 1, 12, tzinfo=timezone.utc)

    class FakeParser:
        def parse(self, path, *, run_id, case_id):
            ids.append(run_id)
            raise OutputValidationError("故障注入")

    monkeypatch.setattr(run_pipeline, "PDFFastParser", lambda **kwargs: FakeParser())
    monkeypatch.setattr(run_pipeline, "datetime", Clock)
    monkeypatch.setattr(sys, "argv", ["run_pipeline", str(pdf)])
    assert run_pipeline.main() == run_pipeline.main() == 2
    assert ids[0] != ids[1]
    err = capsys.readouterr().err
    assert err.count("Status: AUDIT_FAILED") == 2
    assert "Traceback" not in err
