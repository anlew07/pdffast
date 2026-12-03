"""Offline contract tests for real-PDF regression orchestration; no OCR model needed."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts import run_indra_triple_regression as regression


def test_default_pdf_directory_is_project_relative():
    assert regression.DEFAULT_PDF_DIR == Path("benchmark/samples/real")


def fixture_root(tmp_path: Path):
    root = tmp_path / "project"
    for path in (regression.PROFILE, regression.CONFIG,
                 Path("scripts/run_pipeline.py"), Path(".venv/bin/python")):
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("{}", encoding="utf-8")
    pdfs = root / "benchmark/samples/real"
    pdfs.mkdir(parents=True)
    for name in regression.ALL_CASES:
        (pdfs / f"{name}.pdf").write_bytes(b"%PDF-1.4")
    return root, pdfs


def success(cmd, *, compact_predictions=False, source_pdf=None, **kwargs):
    assert cmd[cmd.index("--provider-profile") + 1].endswith(
        "configs/profiles/production.indra-triple.json"
    )
    case = cmd[cmd.index("--run-id") + 1]
    run = Path(cmd[cmd.index("--output-root") + 1]) / case
    out = run / "result"
    out.mkdir(parents=True, exist_ok=True)
    (out / "document.md").write_text("正文", encoding="utf-8")
    (out / "document.json").write_text("{}", encoding="utf-8")
    (out / "audit.json").write_text(json.dumps({"validation": {
        "pass": True, "errors": [], "warnings": []
    }}), encoding="utf-8")
    stage = run / "09_8_production_fallback"
    stage.mkdir()
    selected = stage / "selected_predictions"
    selected.mkdir()
    accepted_canonical = {
        "task_id": "t1", "provider": {"name": "rapidocr_ch_light"},
        "text": {"content": "005119116173\n006119116173"},
        "diagnostics": {"machine_code": {
            "action": "SUPPRESS_AMBIGUOUS_LONG_NUMERIC_OCR",
            "long_numeric_candidates": ["005119116173", "006119116173"],
        }},
    }
    prediction = {
        "task_id": "t1", "selected_provider": "rapidocr_ch_light",
        "terminal_fallback_applied": False, "terminal_fallback_action": None, "pipeline_failure": False,
        "selected_canonical": accepted_canonical, "attempts": [
            {"provider": "indra_local", "chain_index": 0, "accepted": False,
             "escalation_triggers": ["EMPTY_TEXT_WHEN_REQUIRED"],
             "canonical": {"task_id": "t1", "provider": {"name": "indra_local"},
                           "text": {"content": ""}}},
            {"provider": "rapidocr_ch_light", "chain_index": 1, "accepted": True},
        ],
    }
    if not compact_predictions:
        prediction["canonical_prediction"] = accepted_canonical
        prediction["attempts"][-1]["canonical"] = accepted_canonical
    prediction_path = selected / "t1.json"
    prediction_path.write_text(json.dumps(prediction), encoding="utf-8")
    index = [{key: prediction[key] for key in (
        "task_id", "selected_provider", "terminal_fallback_applied", "pipeline_failure",
    )} | {"selected_prediction": str(prediction_path)}]
    summary = {
        "task_count": 1, "accepted_task_count": 1, "escalated_count": 1,
        "terminal_preserve_count": 0, "pipeline_failure_count": 0, "selected_artifact_count": 1,
        "attempt_provider_counts": {"indra_local": 1, "rapidocr_ch_light": 1},
        "selected_provider_counts": {"rapidocr_ch_light": 1},
    }
    paths = regression.ArtifactPaths.for_run(run)
    paths.observability.execution_plan.parent.mkdir(parents=True)
    paths.observability.execution_plan.write_text(json.dumps({
        "tasks": [{"task_id": "t1", "provider_chain": [
            {"provider": "indra_local"}, {"provider": "rapidocr_ch_light"},
        ]}],
        "summary": {"task_count": 1},
    }), encoding="utf-8")
    paths.providers.selected_index.write_text(json.dumps({"task_count": 1, "items": index}), encoding="utf-8")
    paths.providers.production_manifest.write_text(json.dumps({
        "summary": summary, "status": "COMPLETED", "selected_predictions": index,
        "batch_history": [
            {"wave": 0, "provider": "indra_local", "task_ids": ["t1"]},
            {"wave": 1, "provider": "rapidocr_ch_light", "task_ids": ["t1"]},
        ],
    }), encoding="utf-8")
    profile = Path(cmd[cmd.index("--provider-profile") + 1])
    repo = profile.parents[2]
    pdf = source_pdf or repo / regression.DEFAULT_PDF_DIR / f"{case}.pdf"
    paths.result.manifest_json.write_text(json.dumps({
        "run_id": case,
        "result": {"document": str(out / "document.json"), "markdown": str(out / "document.md"),
                   "audit": str(out / "audit.json")},
        "input": {"sha256": regression.sha256(pdf)},
        "parser_provenance": {
            "allowed_providers": ["indra_local", "rapidocr_ch_light"], "profile_locked": True,
            "audit_passed": True, "outputs_written": True, "preflight_status": "PASS",
            "profile_sha256": regression.sha256(profile), "providers_config_sha256": regression.sha256(repo / regression.CONFIG),
            "planned_task_count": 1, "attempted_provider_counts": summary["attempt_provider_counts"],
            "provider_execution_required": True, "execution_status": "COMPLETED",
            **{key: summary[key] for key in (
                "selected_provider_counts", "accepted_task_count", "terminal_preserve_count", "pipeline_failure_count",
            )},
        },
    }), encoding="utf-8")
    kwargs["stdout"].write("SENSITIVE_OCR_BODY\n")
    return 0


@pytest.mark.parametrize("compact_predictions", [False, True])
def test_four_pdf_batch_produces_independent_artifacts(
    tmp_path, monkeypatch, capsys, compact_predictions,
):
    root, pdf_dir = fixture_root(tmp_path)
    monkeypatch.setattr(
        regression, "run_acceptance_child",
        lambda *args, **kwargs: success(*args, compact_predictions=compact_predictions, **kwargs),
    )
    batch, folder = regression.run_batch(root, pdf_dir, root / "outputs")
    assert batch["status"] == "COMPLETED"
    assert batch["summary"]["machine_pass"] == 4
    assert batch["summary"]["manual_review_pending"] == 4
    assert [c["case_id"] for c in batch["cases"]] == list(regression.DEFAULT_CASES)
    for case in batch["cases"]:
        assert case["machine_status"] == "PASS"
        assert case["final_acceptance"] == "PENDING_MANUAL_REVIEW"
        assert case["indra_empty_text_attempts"] == 1
        assert case["rejection_counts"] == {"indra_local:EMPTY_TEXT_WHEN_REQUIRED": 1}
        assert case["machine_code_guard_counts"] == {
            "SUPPRESS_AMBIGUOUS_LONG_NUMERIC_OCR": 1
        }
        assert Path(case["artifacts"]["log"]).is_file()
    report = (folder / "regression_report.md").read_text(encoding="utf-8")
    assert "复核第 22 页中文标识" in report
    assert "005119116173" not in report
    assert "006119116173" not in report
    assert "SENSITIVE_OCR_BODY" not in capsys.readouterr().out
    assert (folder / "regression_summary.json").exists()


def test_failed_pipeline_does_not_count_as_pass(tmp_path, monkeypatch):
    root, pdf_dir = fixture_root(tmp_path)

    def failed(cmd, **kwargs):
        kwargs["stdout"].write("parse failed\n")
        return 2

    monkeypatch.setattr(regression, "run_acceptance_child", failed)
    batch, _ = regression.run_batch(root, pdf_dir, root / "outputs", cases=("case_001",))
    assert batch["status"] == "COMPLETED_WITH_FAILURES"
    assert batch["summary"]["machine_fail"] == 1
    assert batch["cases"][0]["machine_status"] == "FAIL"
    assert batch["cases"][0]["audit_pass"] is None


def test_missing_pdf_fails_before_creating_output(tmp_path):
    root, pdf_dir = fixture_root(tmp_path)
    (pdf_dir / "case_005.pdf").unlink()
    with pytest.raises(FileNotFoundError, match="case_005"):
        regression.run_batch(root, pdf_dir, root / "outputs")
    assert not (root / "outputs").exists()


def test_existing_case002_is_reference_only(tmp_path, monkeypatch):
    root, pdf_dir = fixture_root(tmp_path)
    monkeypatch.setattr(regression, "run_acceptance_child", success)
    old = root / "existing_case002"
    log = root / "log"
    with log.open("w", encoding="utf-8") as stream:
        success(["python", "--run-id", "existing_case002", "--output-root", str(root),
                 "--provider-profile", str(root / regression.PROFILE)], stdout=stream, source_pdf=pdf_dir / "case_002.pdf")
    assert old.is_dir()
    batch, folder = regression.run_batch(
        root, pdf_dir, root / "outputs", cases=("case_003",),
        case_002_existing=old,
    )
    assert batch["summary"]["completed_new_cases"] == 1
    assert batch["summary"]["machine_pass"] == 1
    assert batch["cases"][0]["source"] == "EXISTING_NOT_REPROCESSED"
    assert batch["cases"][1]["source"] == "NEW_RUN"
    assert "EXISTING_NOT_REPROCESSED" in (
        folder / "regression_report.md"
    ).read_text(encoding="utf-8")


def test_success_exit_and_audit_need_published_receipt_and_execution_evidence(tmp_path):
    run = tmp_path / "sample"
    output = run / "result"
    output.mkdir(parents=True)
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(b"%PDF-fixture")
    (output / "document.md").write_text("正文")
    (output / "document.json").write_text("{}")
    (output / "audit.json").write_text('{"validation":{"pass":true}}')
    report = regression.inspect_run(run, "sample", pdf, 0, 1)
    assert report["machine_status"] == "FAIL"
    assert "result_manifest" in report["missing_artifacts"]
    assert "provider_manifest" in report["missing_artifacts"]


def test_batch_records_timeout_and_keeps_case_log(tmp_path, monkeypatch):
    root, pdf_dir = fixture_root(tmp_path)

    def timeout(command, *, timeout, stdout, **kwargs):
        assert timeout == 1
        stdout.write("started\n")
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(regression, "run_acceptance_child", timeout)
    batch, _ = regression.run_batch(root, pdf_dir, root / "runs", cases=("case_001",), timeout_seconds=1)
    row = batch["cases"][0]
    assert row["timed_out"] and row["exit_code"] == 124 and row["machine_status"] == "FAIL"
    assert "started" in Path(row["artifacts"]["log"]).read_text()
