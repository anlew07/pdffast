"""Live RawProviderResult normalization keeps the frozen file adapter as replay input."""

from __future__ import annotations

import copy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from pdffast.providers.base import RawProviderResult
from pdffast.fallback.executor import _evaluate
from pdffast.providers.normalization import normalize_prediction
from pdffast.providers.runtime_normalization import normalize_runtime_result, _runtime_manifest


@pytest.mark.parametrize("provider", ["docling_local", "marker_local", "mineru_local"])
def test_worker_file_references_are_visible_for_replay(tmp_path, provider, monkeypatch):
    from pdffast.providers.base import ProviderTask
    from pdffast.providers.runtime.workers import IsolatedWorkerProvider

    ref = tmp_path / "result.md"
    ref.write_text("正文", encoding="utf-8")
    worker = IsolatedWorkerProvider(provider, {})
    monkeypatch.setattr(worker, "request_prediction", lambda task: {
        "status": "SUCCESS", "markdown_path": str(ref), "raw_refs": [str(ref)],
    })
    raw = worker.execute(ProviderTask("one", "REGION_MULTIMODAL_PARSE", tmp_path / "page.png"))
    assert raw.payload["worker_response"]["raw_refs"] == raw.payload["provider_raw_refs"] == [str(ref)]
    prediction = normalize_runtime_result(
        raw, {"task_id": "one"}, result_path=tmp_path / "task_result.json",
        manifest_path=tmp_path / "runtime_manifest.json",
    )
    assert prediction["source_artifacts"]["provider_raw_refs"] == [str(ref)]


@pytest.mark.parametrize("minimal", [False, True])
def test_attempts_can_be_replayed_after_other_tasks_and_escalation(tmp_path, minimal):
    from test_fallback_executor import FakeProvider, FakeRegistry, _task
    from pdffast.fallback.executor import execute_provider_plan
    from pdffast.fallback.policy import ProviderExecutionPlan
    from pdffast.providers.normalization import selected_task_map

    first, second = "rapidocr_ch_light", "mineru_local"
    tasks = [_task(key, [first, second]) for key in ("one", "two")]
    for task in tasks:
        task["input_image"] = str(tmp_path / (task["task_id"] + ".png"))
    original = copy.deepcopy(tasks)

    class OutputProvider(FakeProvider):
        def execute(self, task):
            # Worker implementations may reuse the same filename for every request.
            directory = Path(task.metadata.get("raw_output_dir", task.input_image.parent))
            directory.mkdir(parents=True, exist_ok=True)
            ref = directory / "result.md"
            ref.write_text(f"{self.name}/{task.task_id}", encoding="utf-8")
            return RawProviderResult(
                self.name, task.task_id, "SUCCESS",
                {"text": "" if self.name == first else "保留正文", "provider_raw_refs": [str(ref)]},
            )

    result = execute_provider_plan(
        execution_plan=ProviderExecutionPlan({"tasks": tasks}),
        provider_configs={
            first: {"kind": "rapidocr", "runtime_enabled": True},
            second: {"kind": "mineru_worker", "runtime_enabled": True},
        },
        registry=FakeRegistry({name: OutputProvider(name, {}) for name in (first, second)}),
        normalizer=normalize_runtime_result, output_dir=tmp_path, compact_selected_predictions=minimal,
    )
    assert tasks == original
    assert result.manifest["summary"]["attempt_provider_counts"] == {first: 2, second: 2}
    for wrapper in result.selected_predictions:
        assert wrapper["selected_provider"] == second
        saved = json.loads((tmp_path / "selected_predictions" / f"{wrapper['task_id']}.json").read_bytes())
        for attempt in saved["attempts"]:
            canonical = attempt.get("canonical", saved["selected_canonical"])
            source = canonical["source_artifacts"]
            manifest_path = Path(source["benchmark_manifest"])
            raw_path = Path(source["task_result"])
            assert sha256(manifest_path.read_bytes()).hexdigest() == source["benchmark_manifest_sha256"]
            assert sha256(raw_path.read_bytes()).hexdigest() == source["task_result_sha256"]
            ref, = source["provider_raw_refs"]
            assert Path(ref).read_text() == f"{attempt['provider']}/{wrapper['task_id']}"
            manifest = json.loads(manifest_path.read_bytes())
            assert normalize_prediction(
                manifest=manifest, manifest_path=manifest_path, task_map=selected_task_map(manifest),
                provider=attempt["provider"], result_path=raw_path,
            ) == canonical


@pytest.mark.parametrize(("provider", "status", "text"), [
    ("rapidocr_ch_light", "SUCCESS", "第一行\n第二行"),
    ("paddleocr_v5_mobile", "SUCCESS", "第一行\n第二行"),
    *[(provider, "SUCCESS", "# 标题\n\n<table><tr><th>A</th></tr><tr><td>1</td></tr></table>\n\n$x$")
      for provider in ("mineru_local", "marker_local", "docling_local", "pp_structure_v3_light", "paddleocr_vl_16")],
    ("rapidocr_ch_light", "FAILED", ""),
    ("rapidocr_ch_light", "TIMEOUT", ""),
])
def test_object_and_file_normalization_match_for_provider_shapes(
    provider: str, status: str, text: str, tmp_path: Path,
) -> None:
    task = {
        "task_id": "synthetic-1", "task_type": "REGION_FALLBACK", "page_number": 1,
        "source_id": "region-1", "capability_route": "REGION_MULTIMODAL_PARSE",
        "input_image": str(tmp_path / "region.png"),
    }
    raw = RawProviderResult(
        provider=provider, task_id="synthetic-1", status=status,
        payload={"text": text, "confidence": 0.9, "structure": {
            "spatial_text_items": [{"text": "第一行", "bbox": [0, 0, 30, 10], "confidence": 0.9}]
            if provider == "rapidocr_ch_light" and status == "SUCCESS" else [],
        }},
        markdown=text if provider not in {"rapidocr_ch_light", "paddleocr_v5_mobile"} else None,
        warnings=("FAILED",) if status == "FAILED" else (),
    )
    result_path = tmp_path / "raw.json"
    manifest_path = tmp_path / "manifest.json"
    live = normalize_runtime_result(raw, task, result_path=result_path, manifest_path=manifest_path)
    manifest, task_map = _runtime_manifest(raw, task, result_path)
    replay = normalize_prediction(manifest=manifest, manifest_path=manifest_path,
                                  task_map=task_map, provider=provider, result_path=result_path)
    assert live == replay
    assert live["task_id"] == raw.task_id
    assert live["provider"]["name"] == provider
    if provider == "rapidocr_ch_light" and status == "SUCCESS":
        assert live["spatial_text"]["availability"] == "AVAILABLE"
        assert len(live["spatial_text"]["items"]) == 1
    if provider == "paddleocr_v5_mobile":
        assert live["reading_blocks"]["availability"] == "NOT_EMITTED"
    if provider in {"mineru_local", "marker_local", "docling_local", "pp_structure_v3_light", "paddleocr_vl_16"}:
        assert all(live[channel]["availability"] == "AVAILABLE" for channel in ("reading_blocks", "tables", "formulas"))
    if status in {"FAILED", "TIMEOUT"}:
        assert live["status"] in {"ERROR", "TIMEOUT"}


def test_object_path_preserves_json_wire_shape_without_reloading(tmp_path: Path) -> None:
    task = {
        "task_id": "wire-shape-1", "task_type": "PAGE_FALLBACK", "page_number": 1,
        "source_id": "page-1", "capability_route": "PAGE_DOCUMENT_OCR",
    }
    raw = RawProviderResult(
        provider="rapidocr_ch_light", task_id="wire-shape-1", status="SUCCESS",
        payload={"text": "扫描文字", "structure": {
            "provider_stage_elapse_seconds": (0.1, 0.2),
            "diagnostic_path": tmp_path / "provider-output.json",
        }},
    )
    original = copy.deepcopy(raw)
    result_path = tmp_path / "raw.json"
    manifest_path = tmp_path / "manifest.json"
    live = normalize_runtime_result(raw, task, result_path=result_path, manifest_path=manifest_path)
    manifest, task_map = _runtime_manifest(raw, task, result_path)
    replay = normalize_prediction(manifest=manifest, manifest_path=manifest_path,
                                  task_map=task_map, provider=raw.provider, result_path=result_path)
    assert raw == original
    assert live == replay
