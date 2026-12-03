from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pdffast.providers.base import ProviderPreflight, RawProviderResult
from pdffast.providers.runtime.registry import ProviderRegistry
from tools.provider_benchmark.report import build_report
from tools.provider_benchmark.run import choose_input, main, read_jsonl, run_benchmark


class FakeProvider:
    def __init__(self, name, config):
        self.name = name
        self.config = config
        self.calls = 0
        self.closed = False

    def preflight(self):
        return ProviderPreflight(self.name, True)

    def initialize(self):
        pass

    def execute(self, task):
        self.calls += 1
        return RawProviderResult(
            self.name, task.task_id, "SUCCESS", {"text": "测试文本"}, markdown="测试文本",
        )

    def close(self):
        self.closed = True


class FakeRegistry:
    def __init__(self):
        self.created = []

    def create(self, name, cfg):
        item = FakeProvider(name, cfg)
        self.created.append(item)
        return item


def fake_normalizer(raw, task, **kwargs):
    return {"status": "SUCCESS", "text": {"content": raw.markdown}}


def test_benchmark_runs_real_provider_contract_and_keeps_prod_disabled(tmp_path):
    img = tmp_path / "p.png"
    img.write_bytes(b"image-placeholder")
    rows = [{"page_id": "x:p001", "image": img.name, "page_number": 1}]
    original = {"mock": {"kind": "rapidocr", "benchmark_enabled": True, "runtime_enabled": False}}
    registry = FakeRegistry()
    result = run_benchmark(
        rows=rows, names=["mock"], provider_configs=original, registry=registry,
        output_dir=tmp_path / "out", input_base=tmp_path, normalizer=fake_normalizer,
    )
    assert result[0]["status"] == "SUCCESS"
    assert result[0]["text"] == "测试文本"
    assert result[0]["input_sha256"]
    assert original["mock"]["runtime_enabled"] is False
    assert registry.created[0].config["runtime_enabled"] is True
    assert registry.created[0].closed
    assert registry.created[0].calls == 1
    assert (tmp_path / "out/predictions.jsonl").is_file()
    assert (tmp_path / "out/run_manifest.json").is_file()


def test_missing_input_is_explicit_not_fake_success(tmp_path):
    result = run_benchmark(
        rows=[{"page_id": "missing", "image": "absent.png"}], names=["mock"],
        provider_configs={"mock": {"kind": "rapidocr", "benchmark_enabled": True}},
        registry=FakeRegistry(), output_dir=tmp_path / "out", input_base=tmp_path,
        normalizer=fake_normalizer,
    )
    assert result[0]["status"] == "SKIPPED_INPUT"
    assert result[0]["text"] is None


def test_benchmark_unapproved_requires_opt_in(tmp_path):
    with pytest.raises(ValueError, match="benchmark_enabled"):
        run_benchmark(
            rows=[{"page_id": "x", "image": "missing"}], names=["x"],
            provider_configs={"x": {"benchmark_enabled": False}}, registry=FakeRegistry(),
            output_dir=tmp_path, input_base=tmp_path,
        )


def test_inputs_use_pdf_for_workers_and_image_for_ocr(tmp_path):
    row = {"image": "x.png", "pdf": "x.pdf"}
    assert choose_input(row, {"kind": "mineru_worker"}, tmp_path) == tmp_path / "x.pdf"
    assert choose_input(row, {"kind": "rapidocr"}, tmp_path) == tmp_path / "x.png"
    assert choose_input(row, {"kind": "custom", "benchmark_input": "pdf"}, tmp_path) == tmp_path / "x.pdf"


def test_jsonl_rejects_duplicate_page_ids(tmp_path):
    p = tmp_path / "manifest.jsonl"
    p.write_text('{"page_id":"x"}\n{"page_id":"x"}\n')
    with pytest.raises(ValueError, match="duplicate"):
        read_jsonl(p)


def test_benchmark_normalizes_named_instance_through_registry(tmp_path, monkeypatch):
    (tmp_path / "page.png").write_bytes(b"image")
    name = "rapidocr_experiment"
    cfg = {name: {"kind": "rapidocr", "benchmark_enabled": True, "runtime_enabled": False}}
    registry = ProviderRegistry()
    monkeypatch.setattr(registry, "create", FakeRegistry().create)
    result = run_benchmark(
        rows=[{"page_id": "page", "image": "page.png"}], names=[name],
        provider_configs=cfg, registry=registry, output_dir=tmp_path / "run",
        input_base=tmp_path,
    )
    assert result[0]["status"] == "SUCCESS"
    assert result[0]["text"] == "测试文本"
    assert cfg[name]["runtime_enabled"] is False


def test_benchmark_does_not_reuse_output_directory(tmp_path):
    args = dict(
        rows=[{"page_id": "first", "image": "unavailable.png"}], names=["mock"],
        provider_configs={"mock": {"benchmark_enabled": True}},
        registry=FakeRegistry(), output_dir=tmp_path / "run", input_base=tmp_path,
    )
    run_benchmark(**args)
    original_plan = (args["output_dir"] / "plan.json").read_bytes()
    args["rows"][0]["page_id"] = "second"
    with pytest.raises(ValueError, match="output"):
        run_benchmark(**args, dry_run=True)
    assert (args["output_dir"] / "plan.json").read_bytes() == original_plan


def test_benchmark_cli_returns_failure_when_all_inputs_are_missing(tmp_path, monkeypatch, capsys):
    manifest = tmp_path / "pages.jsonl"
    manifest.write_text('{"page_id":"page","image":"missing.png"}\n')
    config = tmp_path / "providers.json"
    config.write_text(json.dumps({"providers": {"mock": {"benchmark_enabled": True}}}))
    out = tmp_path / "run"
    monkeypatch.setattr(sys, "argv", [
        "run", "--manifest", str(manifest), "--providers", "mock",
        "--provider-config", str(config), "--out", str(out),
    ])
    assert main() == 1
    assert json.loads(capsys.readouterr().out)["status"] == "FAILED"
    assert json.loads((out / "run_manifest.json").read_text())["status"] == "FAILED"


def test_task_artifacts_are_opt_in(tmp_path):
    (tmp_path / "page.png").write_bytes(b"image")
    args = dict(
        rows=[{"page_id": "page", "image": "page.png"}], names=["mock"],
        provider_configs={"mock": {"benchmark_enabled": True}},
        registry=FakeRegistry(), input_base=tmp_path, normalizer=fake_normalizer,
    )
    result = run_benchmark(**args, output_dir=tmp_path / "compact")
    assert not (tmp_path / "compact/raw").exists()
    assert "canonical_path" not in result[0]
    assert result[0]["canonical_summary"] == {}
    result = run_benchmark(**args, output_dir=tmp_path / "debug", keep_artifacts=True)
    assert Path(result[0]["canonical_path"]).is_file()


def test_compact_benchmark_cleans_each_page_and_retains_report_fields(tmp_path, monkeypatch):
    rows = [
        {"page_id": "one", "image": "one.png", "pdf": "one.pdf"},
        {"page_id": "two", "image": "two.png"},
        {"page_id": "missing", "image": "missing.png"},
    ]
    manifest = tmp_path / "pages.jsonl"
    manifest.write_text("".join(json.dumps(row) + "\n" for row in rows))
    for filename in ("one.png", "one.pdf", "two.png"):
        (tmp_path / filename).write_bytes(b"fixture")
    used = []

    def normalize(raw, task, *, result_path, manifest_path):
        assert all(not path.exists() for path in used)
        used.append(result_path.parent)
        result_path.write_text("逐页调试文件")
        return {
            "status": "SUCCESS", "text": {"content": raw.markdown},
            "warnings": ["needs_review"], "tables": {"availability": "UNSUPPORTED"},
        }

    out = tmp_path / "run"
    result = run_benchmark(
        rows=rows, names=["mock"], provider_configs={"mock": {"benchmark_enabled": True}},
        registry=FakeRegistry(), input_base=tmp_path, output_dir=out, normalizer=normalize,
    )
    assert len(used) == 2 and all(not path.exists() for path in used)
    assert result[1]["canonical_summary"]["tables"] == {"availability": "UNSUPPORTED"}
    metadata = json.loads((out / "run_manifest.json").read_text())
    assert metadata["status"] == "PARTIAL"
    assert set(metadata["input_assets"]["one"]) == {"image", "pdf"}
    report_dir = tmp_path / "report"
    build_report(manifest=manifest, prediction_files=[out / "predictions.jsonl"], out=report_dir)
    assert "needs_review" in (report_dir / "page_provider_details.csv").read_text()
