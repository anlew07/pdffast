from __future__ import annotations

import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from pdffast.audit.structure_boundary import audit
from pdffast.canonical.builder import build_document
from pdffast.pipeline.context import PipelineContext
from pdffast.pipeline.runner import run_stage10
from pdffast.render.llm_ready import build_rendered_document, validate_canonical
from pdffast.fallback.executor import ProviderExecutionResult
from pdffast.fallback.router import CapabilityPlan
from pdffast.native.text_flow import TextFlowResult
from pdffast.quality.gate import QualityReport


def _build_canonical(inputs: dict, root: Path, **options) -> dict:
    return build_document(
        root / "native-flow.json",
        root / "quality-gate.json",
        root / "capability-plan.json",
        root / "selected-index.json",
        root / "selected-predictions",
        selected_index_data=inputs["selected_index"],
        selected_predictions=inputs["selected_predictions"],
        native_flow_data=inputs["native_flow"],
        quality_data=inputs["quality_gate"],
        plan_data=inputs["capability_plan"],
        **options,
    )


def _objects(inputs: dict):
    selection = ProviderExecutionResult(
        manifest={"status": "COMPLETED"},
        selected_index=inputs["selected_index"],
        selected_predictions=inputs["selected_predictions"],
    )
    text_flow = TextFlowResult({}, {}, {}, {}, inputs["native_flow"])
    quality = QualityReport(inputs["quality_gate"])
    capability = CapabilityPlan(inputs["capability_plan"])
    return selection, text_flow, quality, capability


def test_canonical_builder_consumes_v3_in_memory_inputs(tmp_path: Path, v3_pipeline_inputs: dict) -> None:
    document = _build_canonical(v3_pipeline_inputs, tmp_path)

    assert document["status"] == "CANONICAL_DOCUMENT_READY_FOR_LLM_RENDERING"
    assert document["schema_version"] == "1.1"
    assert document["summary"]["native_record_count"] == 2
    assert document["summary"]["fallback_task_count"] == 1
    assert document["summary"]["terminal_preserve_count"] == 1
    assert document["records"][1]["stage10_resolution"]["mode"] == "REGION_PRESERVED_UNRESOLVED"
    assert document["document_units"] == []


def test_renderer_is_pure_and_accepts_v3_canonical_output(
    tmp_path: Path, v3_pipeline_inputs: dict,
) -> None:
    document = _build_canonical(v3_pipeline_inputs, tmp_path)
    before = deepcopy(document)

    validate_canonical(document)
    markdown, manifest = build_rendered_document(document)

    assert document == before
    assert manifest["validation"]["pass"] is True
    assert "V3 原生正文" in markdown


def test_renderer_does_not_invent_a_heading_for_unresolved_section(
    tmp_path: Path, v3_pipeline_inputs: dict,
) -> None:
    document = _build_canonical(v3_pipeline_inputs, tmp_path)
    document["sections"][0]["section_title"] = None
    markdown, _ = build_rendered_document(document)

    assert "# None" not in markdown
    assert "# 未命名章节" not in markdown


def test_structure_audit_accepts_v3_object_inputs(
    tmp_path: Path, v3_pipeline_inputs: dict,
) -> None:
    inputs = v3_pipeline_inputs
    document = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(document)

    result = audit(
        inputs["native_flow"],
        inputs["quality_gate"],
        document,
        manifest,
        markdown=markdown,
    )

    assert result["validation"]["pass"] is True


def test_canonical_builder_uses_normal_package_imports(
    tmp_path: Path, monkeypatch, v3_pipeline_inputs: dict,
) -> None:
    from pdffast.canonical import builder

    monkeypatch.setattr(builder, "__file__", str(tmp_path / "missing-package" / "builder.py"))

    document = builder.build_document(
        tmp_path / "native-flow.json",
        tmp_path / "quality-gate.json",
        tmp_path / "capability-plan.json",
        tmp_path / "selected-index.json",
        tmp_path / "selected-predictions",
        selected_index_data=v3_pipeline_inputs["selected_index"],
        selected_predictions=v3_pipeline_inputs["selected_predictions"],
        native_flow_data=v3_pipeline_inputs["native_flow"],
        quality_data=v3_pipeline_inputs["quality_gate"],
        plan_data=v3_pipeline_inputs["capability_plan"],
    )

    assert document["status"] == "CANONICAL_DOCUMENT_READY_FOR_LLM_RENDERING"
    assert document["summary"]["native_record_count"] == 2


def test_render_and_audit_use_normal_package_imports(tmp_path, monkeypatch, v3_pipeline_inputs):
    from pdffast.audit import structure_boundary
    from pdffast.render import llm_ready

    missing = str(tmp_path / "missing-package" / "implementation.py")
    document = _build_canonical(v3_pipeline_inputs, tmp_path)
    monkeypatch.setattr(llm_ready, "__file__", missing)
    monkeypatch.setattr(structure_boundary, "__file__", missing)
    llm_ready.validate_canonical(document)
    markdown, manifest = llm_ready.build_rendered_document(document)
    result = structure_boundary.audit(
        v3_pipeline_inputs["native_flow"], v3_pipeline_inputs["quality_gate"],
        document, manifest, markdown=markdown,
    )
    assert manifest["validation"]["pass"] and result["validation"]["pass"]


def test_v3_runner_writes_only_declared_outputs(
    tmp_path: Path, v3_pipeline_inputs: dict,
) -> None:
    context = PipelineContext.create(
        project_root=tmp_path / "project",
        pdf=tmp_path / "input.pdf",
        output_root=tmp_path / "outputs",
        run_id="v3-output-contract",
        case_id="synthetic",
        page_dpi=200,
        region_dpi=300,
        rapidocr_workers=1,
        table_mode="auto",
    )
    selection, text_flow, quality, capability = _objects(v3_pipeline_inputs)
    result = run_stage10(
        context,
        selection=selection,
        text_flow=text_flow,
        quality_report=quality,
        capability_plan=capability,
    )

    expected = {
        context.artifacts.observability.render_manifest,
        context.artifacts.result.document_json,
        context.artifacts.result.document_md,
        context.artifacts.result.audit_json,
        context.artifacts.result.manifest_json,
    }
    actual = {path for path in context.run_dir.rglob("*") if path.is_file()}
    assert actual == expected
    render = json.loads(context.artifacts.observability.render_manifest.read_text(encoding="utf-8"))
    assert Path(render["inputs"]["canonical_document"]) == context.artifacts.result.document_json
    assert Path(render["outputs"]["llm_ready_markdown"]) == context.artifacts.result.document_md
    assert "diagnostics" not in json.loads(context.artifacts.result.manifest_json.read_text(encoding="utf-8"))
    assert result["structure_audit"]["validation"]["pass"] is True


def test_cli_missing_pdf_does_not_advertise_unimplemented_artifact_mode() -> None:
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "scripts/run_pipeline.py", "missing-input.pdf"],
        text=True,
        capture_output=True,
        cwd=root,
        check=False,
    )

    assert result.returncode == 2
    assert "PDF 不存在" in result.stderr
    assert "--from-artifacts" not in result.stderr


def test_only_verified_machine_code_counts_as_rendered_content(tmp_path, v3_pipeline_inputs):

    from pdffast.render.fallback import MODE_REGION_TEXT

    document = _build_canonical(v3_pipeline_inputs, tmp_path)
    document["sections"][0]["section_title"] = None
    document["summary"]["terminal_preserve_count"] = 0
    document["records"][0]["text"] = ""
    region = document["records"][1]
    original_resolution = deepcopy(region["stage10_resolution"])
    overlay = document["fallback_overlays"]["region_fallbacks"][0]

    for detached in (False, True):
        for verified in (False, True):
            action = "USE_VERIFIED_MACHINE_CODE_DECODE" if verified else "SUPPRESS_UNVERIFIED_MACHINE_CODE_OCR"
            fallback = {
                "text": {"availability": "AVAILABLE", "content": "suppressed-numeric-candidate"},
                "diagnostics": {"machine_code": {
                    "action": action, "kind": "BARCODE",
                    "decoded_values": ["verified-decoded-value"] if verified else [],
                }},
            }
            if detached:
                region["stage10_resolution"] = {"mode": "PRESERVED_VISUAL"}
            else:
                region["stage10_resolution"] = {
                    **original_resolution, "mode": MODE_REGION_TEXT, "fallback_content": fallback,
                }
            overlay["source_native_record_id"] = None if detached else region["record_id"]
            overlay["terminal_fallback_applied"] = False
            overlay["fallback_content"] = fallback
            document["summary"]["detached_region_fallback_count"] = int(detached)

            markdown, report = build_rendered_document(document)
            assert report["summary"]["has_usable_content"] is verified
            assert ("verified-decoded-value" in markdown) is verified
            assert "suppressed-numeric-candidate" not in markdown


def _select_provider(inputs: dict, text: str = "实际识别结果") -> dict:
    wrapper = inputs["selected_predictions"][0]
    wrapper.update(
        selected_provider="test_ocr",
        selected_canonical={
            "provider": {"name": "test_ocr"}, "status": "SUCCESS",
            "text": {"availability": "AVAILABLE", "content": text, "raw_content": text},
        },
        terminal_fallback_applied=False, terminal_fallback_action=None,
    )
    wrapper.pop("runtime_outcome", None)
    wrapper.pop("source_content_preserved", None)
    return wrapper


def _add_second_page(inputs: dict) -> None:
    native = inputs["native_flow"]
    native["page_count"] = 2
    native["page_index"].append({"page_number": 2, "status": "NATIVE"})
    native["sections"][0]["page_numbers"] = [1, 2]
    inputs["capability_plan"]["page_count"] = 2
    gate = inputs["quality_gate"]
    gate["page_count"] = 2
    gate["pages"].append({"page_number": 2, "decision": "NATIVE_PASS", "route": "NATIVE"})


def test_duplicate_selection_index_entry_is_rejected(tmp_path, v3_pipeline_inputs):
    index = v3_pipeline_inputs["selected_index"]
    index["items"].append(dict(index["items"][0]))
    index["task_count"] = 2

    with pytest.raises(ValueError, match="selected-index.*task_id"):
        _build_canonical(v3_pipeline_inputs, tmp_path)


def test_selection_index_and_wrapper_must_agree(tmp_path, v3_pipeline_inputs):
    wrapper = _select_provider(v3_pipeline_inputs)
    v3_pipeline_inputs["selected_index"]["items"][0]["selected_provider"] = "different"
    with pytest.raises(ValueError, match="selected_provider"):
        _build_canonical(v3_pipeline_inputs, tmp_path)
    v3_pipeline_inputs["selected_index"]["items"][0]["selected_provider"] = wrapper["selected_provider"]
    wrapper["selected_canonical"]["provider"]["name"] = "different"
    with pytest.raises(ValueError, match="selected_provider"):
        _build_canonical(v3_pipeline_inputs, tmp_path)


def test_region_task_cannot_attach_to_a_record_on_another_page(tmp_path, v3_pipeline_inputs):
    _add_second_page(v3_pipeline_inputs)
    v3_pipeline_inputs["capability_plan"]["tasks"][0]["page_number"] = 2
    v3_pipeline_inputs["selected_predictions"][0]["page_number"] = 2

    with pytest.raises(ValueError, match="region.*页"):
        _build_canonical(v3_pipeline_inputs, tmp_path)


def test_current_provider_attempts_supply_canonical_outcome(tmp_path, v3_pipeline_inputs):
    wrapper = _select_provider(v3_pipeline_inputs)
    wrapper["attempts"] = [{"provider": "first", "accepted": False}, {"provider": "test_ocr", "accepted": True}]
    document = _build_canonical(v3_pipeline_inputs, tmp_path)
    overlay = document["fallback_overlays"]["region_fallbacks"][0]

    assert document["summary"]["runtime_outcome_counts"] == {"ACCEPTED": 1}
    assert overlay["runtime_outcome"] == "ACCEPTED"
    assert overlay["attempt_count"] == 2
    assert overlay["escalated"] is True

    wrapper["terminal_fallback_applied"] = True
    wrapper["terminal_fallback_action"] = "PRESERVE_SOURCE_REGION_UNRESOLVED"
    wrapper["selected_provider"] = wrapper["selected_canonical"] = None
    wrapper["attempts"] = []
    terminal = _build_canonical(v3_pipeline_inputs, tmp_path)
    overlay = terminal["fallback_overlays"]["region_fallbacks"][0]
    assert terminal["summary"]["runtime_outcome_counts"] == {"TERMINAL_UNRESOLVED": 1}
    assert overlay["source_content_preserved"] is True
    assert overlay["attempt_count"] == 0


def test_minimal_canonical_stores_an_accepted_prediction_once(tmp_path, v3_pipeline_inputs):
    _select_provider(v3_pipeline_inputs)
    full = _build_canonical(v3_pipeline_inputs, tmp_path)
    minimal = _build_canonical(v3_pipeline_inputs, tmp_path, compact_fallback_content=True)

    assert "fallback_content" not in minimal["records"][1]["stage10_resolution"]
    assert minimal["fallback_overlays"]["region_fallbacks"] == full["fallback_overlays"]["region_fallbacks"]
    full_markdown, _ = build_rendered_document(full)
    markdown, manifest = build_rendered_document(minimal)
    assert markdown == full_markdown
    assert "实际识别结果" in markdown
    assert audit(v3_pipeline_inputs["native_flow"], v3_pipeline_inputs["quality_gate"],
                 minimal, manifest, markdown=markdown)["validation"]["pass"] is True


def test_inline_crop_cannot_replace_a_cross_page_paragraph(tmp_path, v3_pipeline_inputs):
    _add_second_page(v3_pipeline_inputs)
    wrapper = _select_provider(v3_pipeline_inputs, "单页局部补充")
    task = v3_pipeline_inputs["capability_plan"]["tasks"][0]
    bbox = dict(task["source_bbox"])
    for item in (task, wrapper):
        item.update(task_type="INLINE_CONTEXT_FALLBACK", capability_route="INLINE_CONTEXT_PARSE", source_id="context-1")
    paragraph = v3_pipeline_inputs["native_flow"]["records"][0]
    paragraph.update(bbox=bbox, source_pages=[1, 2], source_fragment_geometry=[
        {"page_number": 1, "bbox": bbox},
        {"page_number": 2, "bbox": bbox},
    ])
    document = _build_canonical(v3_pipeline_inputs, tmp_path)
    overlay = document["fallback_overlays"]["inline_contexts"][0]
    assert paragraph["record_id"] not in overlay["fully_contained_native_record_ids"]
    assert paragraph["record_id"] in overlay["partially_overlapping_native_record_ids"]
    markdown, manifest = build_rendered_document(document)
    assert "V3 原生正文" in markdown
    assert "单页局部补充" in markdown
    assert manifest["record_dispositions"][paragraph["record_id"]]["disposition"] == "RENDERED_NATIVE_PARAGRAPH"


@pytest.mark.parametrize(("decision", "route"), [
    ("OCR_REQUIRED", "PAGE_DOCUMENT_OCR"),
    ("LAYOUT_FALLBACK_REQUIRED", "PAGE_DOCUMENT_LAYOUT_PARSE"),
])
@pytest.mark.parametrize("has_cross_page_record", [False, True])
def test_whole_page_fallback_renders_without_a_page_local_native_record(
    tmp_path, v3_pipeline_inputs, decision, route, has_cross_page_record,
):
    _add_second_page(v3_pipeline_inputs)
    wrapper = _select_provider(v3_pipeline_inputs, "第二页 OCR 正文")
    task = v3_pipeline_inputs["capability_plan"]["tasks"][0]
    for item in (task, wrapper):
        item.update(task_type="PAGE_FALLBACK", page_number=2, capability_route=route, source_id="page-2")
    gate = v3_pipeline_inputs["quality_gate"]
    gate["pages"][1]["decision"] = decision
    gate["pages"][0]["non_text_assessment"]["regions"][0]["action"] = "PRESERVE_NATIVE_VISUAL"
    paragraph = v3_pipeline_inputs["native_flow"]["records"][0]
    if has_cross_page_record:
        paragraph["source_pages"] = [1, 2]

    document = _build_canonical(v3_pipeline_inputs, tmp_path)
    assert document["records"][0]["stage10_resolution"]["mode"] == "NATIVE"
    markdown, manifest = build_rendered_document(document)
    assert "V3 原生正文" in markdown
    assert markdown.count("第二页 OCR 正文") == 1
    assert manifest["validation"]["pass"] is True
    assert audit(v3_pipeline_inputs["native_flow"], gate, document, manifest, markdown=markdown)["validation"]["pass"] is True


def _set_inline_context(inputs, text, *, page=1, bbox=None, hints=None):
    task = inputs["capability_plan"]["tasks"][0]
    wrapper = _select_provider(inputs, text)
    for item in (task, wrapper):
        item.update(task_type="INLINE_CONTEXT_FALLBACK", capability_route="INLINE_CONTEXT_PARSE",
                    source_id="inline-1", page_number=page)
    if bbox is not None:
        task["source_bbox"] = bbox
    task["route_hints"] = hints or {}
    region = inputs["quality_gate"]["pages"][0]["non_text_assessment"]["regions"][0]
    region["action"] = "PRESERVE_NATIVE_VISUAL"
    return task, wrapper


@pytest.mark.parametrize("has_separate_fragment", [False, True])
def test_inline_crop_preserves_native_text_outside_crop(tmp_path, v3_pipeline_inputs, has_separate_fragment):
    inputs = v3_pipeline_inputs
    bbox = {"x0": 10, "top": 10, "x1": 90, "bottom": 90}
    paragraph = inputs["native_flow"]["records"][0]
    paragraph.update(bbox=bbox, text="正文开头，裁剪框外的句尾。")
    crop = {**bbox, "x1": 87}
    if has_separate_fragment:
        paragraph["source_fragment_geometry"] = [
            {"page_number": 1, "bbox": crop},
            {"page_number": 1, "bbox": {**bbox, "x0": 87}},
        ]
    _set_inline_context(inputs, "局部识别结果", bbox=crop)
    document = _build_canonical(inputs, tmp_path)
    overlay = document["fallback_overlays"]["inline_contexts"][0]
    record_id = paragraph["record_id"]
    assert record_id in overlay["partially_overlapping_native_record_ids"]
    assert record_id not in overlay["fully_contained_native_record_ids"]

    # 旧版规范文档可能把这一裁剪框错标为完全覆盖。
    for use_old_output in (False, True):
        replay = deepcopy(document)
        if use_old_output:
            old = replay["fallback_overlays"]["inline_contexts"][0]
            old["partially_overlapping_native_record_ids"].remove(record_id)
            old["fully_contained_native_record_ids"].append(record_id)
        markdown, manifest = build_rendered_document(replay)
        assert "裁剪框外的句尾" in markdown
        assert markdown.count("局部识别结果") == 1
        assert manifest["validation"]["pass"] is True


@pytest.mark.parametrize("second_is_partial", [False, True])
def test_inline_results_sharing_a_native_anchor_are_all_rendered(
    tmp_path, v3_pipeline_inputs, second_is_partial,
):
    inputs = v3_pipeline_inputs
    first, selected = _set_inline_context(inputs, "第一项识别结果")
    bbox = dict(first["source_bbox"])
    inputs["native_flow"]["records"][0]["bbox"] = bbox
    inputs["native_flow"]["records"][1]["bbox"] = {"x0": 10, "top": 105, "x1": 90, "bottom": 120}
    second, second_selected = deepcopy(first), deepcopy(selected)
    for item in (second, second_selected):
        item.update(task_id="second-inline", source_id="inline-2")
    second_selected["selected_canonical"]["text"].update(content="第二项识别结果", raw_content="第二项识别结果")
    if second_is_partial:
        second["source_bbox"] = {**bbox, "x1": 70}
    inputs["capability_plan"]["tasks"].append(second)
    inputs["selected_predictions"].append(second_selected)
    index = inputs["selected_index"]
    index["task_count"] = 2
    index["items"].append({"task_id": "second-inline"})

    document = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(document)
    assert markdown.count("第一项识别结果") == markdown.count("第二项识别结果") == 1
    if second_is_partial:
        assert "V3 原生正文" in markdown
    assert manifest["validation"]["pass"] is True
    rendered_tasks = manifest["rendered_inline_task_ids"]
    assert rendered_tasks == ["second-inline", first["task_id"]]
    assert audit(inputs["native_flow"], inputs["quality_gate"],
                 document, manifest, markdown=markdown)["validation"]["pass"] is True
    incomplete = {**manifest, "rendered_inline_task_ids": rendered_tasks[:1]}
    result = audit(inputs["native_flow"], inputs["quality_gate"], document, incomplete, markdown=markdown)
    assert result["validation"]["pass"] is False
    assert "内联识别任务与实际写入 Markdown 的任务不一致" in result["validation"]["errors"]


@pytest.mark.parametrize("same_section", [True, False])
def test_page_fallback_without_an_anchor_follows_physical_page_order(
    tmp_path, v3_pipeline_inputs, same_section,
):
    inputs = v3_pipeline_inputs
    _add_second_page(inputs)
    native, gate, plan = inputs["native_flow"], inputs["quality_gate"], inputs["capability_plan"]
    native["page_count"] = gate["page_count"] = plan["page_count"] = 3
    native["page_index"].append({"page_number": 3, "status": "NATIVE"})
    native["records"].append({"source_page": 3, "record_id": "paragraph-3", "record_type": "paragraph", "text": "第三页原文"})
    native["record_count"] += 1
    section = native["sections"][0]
    if same_section:
        section["page_numbers"].append(3)
        section["record_ids"].append("paragraph-3")
    else:
        section["page_numbers"] = [1]
        native["sections"].append({"section_id": "section-3", "section_title": "第三页章节",
                                   "page_numbers": [3], "record_ids": ["paragraph-3"]})
    gate["pages"].append({"page_number": 3, "decision": "NATIVE_PASS", "route": "NATIVE"})
    gate["pages"][1]["decision"] = "OCR_REQUIRED"
    gate["pages"][0]["non_text_assessment"]["regions"][0]["action"] = "PRESERVE_NATIVE_VISUAL"
    for item in (plan["tasks"][0], _select_provider(inputs, "第二页识别结果")):
        item.update(task_type="PAGE_FALLBACK", page_number=2, capability_route="PAGE_DOCUMENT_OCR", source_id="page-2")

    document = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(document)
    assert markdown.index("V3 原生正文") < markdown.index("第二页识别结果") < markdown.index("第三页原文")
    if not same_section:
        assert markdown.index("第二页识别结果") < markdown.index("# 第三页章节")
    assert manifest["validation"]["pass"] is True


@pytest.mark.parametrize("reference", ["member", "covered"])
def test_inline_region_reference_cannot_hide_another_pages_image(tmp_path, v3_pipeline_inputs, reference):
    inputs = v3_pipeline_inputs
    _add_second_page(inputs)
    hints = {"member_region_ids": ["region-1"]} if reference == "member" else {}
    task, _ = _set_inline_context(inputs, "第二页局部识别", page=2, hints=hints)
    if reference == "covered":
        region = inputs["quality_gate"]["pages"][0]["non_text_assessment"]["regions"][0]
        region["covered_by_inline_context"] = {"cluster_id": task["source_id"]}

    with pytest.raises(ValueError, match="内联.*同一页"):
        _build_canonical(inputs, tmp_path)


@pytest.mark.parametrize("legacy_manifest", [False, True])
def test_audit_checks_delivered_markdown_without_document_units(
    tmp_path, monkeypatch, v3_pipeline_inputs, legacy_manifest,
):
    inputs = v3_pipeline_inputs
    document = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(document)
    if legacy_manifest:
        manifest.pop("markdown_sha256", None)
    else:
        def unexpected_render(_):
            pytest.fail("新渲染清单不需要重渲染正文")

        monkeypatch.setattr("pdffast.audit.structure_boundary.build_rendered_document", unexpected_render)

    def check(body):
        return audit(inputs["native_flow"], inputs["quality_gate"], document, manifest, markdown=body)["validation"]

    assert document["document_units"] == []
    assert check(markdown)["pass"] is True
    for altered in (markdown.replace("V3 原生正文", ""), "不同文档的非空正文\n", "", None):
        assert check(altered)["pass"] is False


def test_audit_checks_anchored_region_result_is_on_its_source_page(tmp_path, v3_pipeline_inputs):
    inputs = v3_pipeline_inputs
    _add_second_page(inputs)
    _select_provider(inputs, "第一页区域 OCR")
    native, gate = inputs["native_flow"], inputs["quality_gate"]
    bbox = native["records"][1]["bbox"]
    native["records"].append({"record_id": "image-2", "record_type": "image_ref",
                              "source_page": 2, "source_block_id": "block-image-2", "bbox": bbox})
    native["record_count"] += 1
    native["sections"][0]["record_ids"].append("image-2")
    gate["pages"][1]["non_text_assessment"] = {"regions": [
        {"region_id": "region-2", "region_type": "image", "action": "PRESERVE_NATIVE_VISUAL",
         "source_refs": ["stage4:block:block-image-2"], "bbox": bbox},
    ]}
    document = _build_canonical(inputs, tmp_path, compact_fallback_content=True)
    first, second = document["records"][1:]
    first["stage10_resolution"], second["stage10_resolution"] = second["stage10_resolution"], first["stage10_resolution"]
    markdown, manifest = build_rendered_document(document)
    assert "第2页｜区域=region-1" in markdown
    assert audit(native, gate, document, manifest, markdown=markdown)["validation"]["pass"] is False


def test_audit_checks_whole_page_tasks_are_on_their_source_pages(tmp_path, v3_pipeline_inputs):
    inputs = v3_pipeline_inputs
    _add_second_page(inputs)
    native, gate, plan = inputs["native_flow"], inputs["quality_gate"], inputs["capability_plan"]
    native["records"].append({"record_id": "page-2", "record_type": "paragraph", "source_page": 2, "text": "第二页原文"})
    native["record_count"] += 1
    native["sections"][0]["record_ids"].append("page-2")
    gate["pages"][0]["non_text_assessment"]["regions"][0]["action"] = "PRESERVE_NATIVE_VISUAL"
    for page in gate["pages"]:
        page["decision"] = "OCR_REQUIRED"
    task, wrapper = plan["tasks"][0], _select_provider(inputs, "第一页 OCR")
    for item in (task, wrapper):
        item.update(task_type="PAGE_FALLBACK", capability_route="PAGE_DOCUMENT_OCR", source_id="page-1")
    second, second_wrapper = deepcopy(task), deepcopy(wrapper)
    for item in (second, second_wrapper):
        item.update(task_id="ocr-page-2", page_number=2, source_id="page-2")
    second_wrapper["selected_canonical"]["text"].update(content="第二页 OCR", raw_content="第二页 OCR")
    plan["tasks"].append(second)
    inputs["selected_predictions"].append(second_wrapper)
    inputs["selected_index"]["items"].append({"task_id": second["task_id"]})
    inputs["selected_index"]["task_count"] = 2
    document = _build_canonical(inputs, tmp_path)
    correct, correct_manifest = build_rendered_document(document)
    assert audit(native, gate, document, correct_manifest, markdown=correct)["validation"]["pass"] is True
    incomplete = deepcopy(correct_manifest)
    incomplete["record_dispositions"]["page-2"].pop("rendered_fallback_task_id")
    assert audit(native, gate, document, incomplete, markdown=correct)["validation"]["pass"] is False

    for record in document["records"]:
        record["stage10_resolution"]["fallback_task_ids"] = [
            second["task_id"] if record["source_page"] == 1 else task["task_id"]
        ]
    markdown, manifest = build_rendered_document(document)
    assert "【整页识别开始｜第1页】\n第二页 OCR" in markdown
    assert audit(native, gate, document, manifest, markdown=markdown)["validation"]["pass"] is False


def test_audit_fills_missing_individual_quality_decisions_from_summary(tmp_path, v3_pipeline_inputs):
    inputs = v3_pipeline_inputs
    _add_second_page(inputs)
    inputs["native_flow"]["records"][0]["source_page"] = 2
    document = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(document)
    gate = inputs["quality_gate"]
    gate["pages"][1].pop("decision")
    gate["summary"] = {"pages_by_decision": {"OCR_REQUIRED": [1, 2]}}

    result = audit(inputs["native_flow"], gate, document, manifest, markdown=markdown)
    assert result["page_fallback"]["missing_ocr_required_pages"] == [2]
    assert result["validation"]["pass"] is False



@pytest.mark.parametrize("legacy_manifest", [False, True])
def test_audit_rejects_markdown_from_another_canonical(tmp_path, v3_pipeline_inputs, legacy_manifest):
    inputs = v3_pipeline_inputs
    _select_provider(inputs, "第一次识别的正文")
    original = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(original)
    if legacy_manifest:
        manifest.pop("canonical_sha256", None)
    _select_provider(inputs, "第二次识别的正文")
    current = _build_canonical(inputs, tmp_path)

    def validate(document):
        return audit(inputs["native_flow"], inputs["quality_gate"], document, manifest, markdown=markdown)

    assert validate(original)["validation"]["pass"]
    assert not validate(current)["validation"]["pass"]


@pytest.mark.parametrize(("paragraph", "preserved"), [("四、试验方案", True), ("三、试验方案", False)])
def test_heading_comparison_respects_chapter_number(tmp_path, v3_pipeline_inputs, paragraph, preserved):
    inputs = v3_pipeline_inputs
    inputs["native_flow"]["sections"][0]["section_title"] = "第三章 试验方案"
    inputs["native_flow"]["records"][0]["text"] = paragraph
    document = _build_canonical(inputs, tmp_path)

    markdown, manifest = build_rendered_document(document)
    assert (paragraph in markdown) is preserved
    assert audit(inputs["native_flow"], inputs["quality_gate"], document, manifest, markdown=markdown)["validation"]["pass"]


@pytest.mark.parametrize("across_sections", [False, True])
def test_duplicate_section_record_reference(tmp_path, v3_pipeline_inputs, across_sections):
    inputs = v3_pipeline_inputs
    document = _build_canonical(inputs, tmp_path)

    def repeat_reference(sections):
        if across_sections:
            sections.append({**sections[0], "section_id": "second", "record_ids": ["native-paragraph-1"]})
        else:
            sections[0]["record_ids"].append("native-paragraph-1")

    repeat_reference(inputs["native_flow"]["sections"])
    with pytest.raises(ValueError, match="重复引用.*native-paragraph-1"):
        _build_canonical(inputs, tmp_path)

    repeat_reference(document["sections"])
    markdown, manifest = build_rendered_document(document)
    assert markdown.count("V3 原生正文") == 1
    assert not manifest["validation"]["pass"]
    assert not audit(inputs["native_flow"], inputs["quality_gate"], document, manifest, markdown=markdown)["validation"]["pass"]


@pytest.mark.parametrize("invalid_coordinate", [float("nan"), float("inf"), float("-inf")])
def test_invalid_spatial_coordinates_fall_back_to_plain_ocr(tmp_path, v3_pipeline_inputs, invalid_coordinate):
    inputs = v3_pipeline_inputs
    prediction = _select_provider(inputs, "插件识别正文")["selected_canonical"]
    prediction["spatial_text"] = {"availability": "AVAILABLE", "items": [
        {
            "text": f"坐标无效的标签{i}",
            "relative_bbox": {"x0": 0.1, "x1": 0.2, "top": invalid_coordinate, "bottom": invalid_coordinate},
        }
        for i in range(24)
    ]}
    document = _build_canonical(inputs, tmp_path)
    def reject_non_finite(token):
        pytest.fail(f"规范文档包含非有限值：{token}")

    document = json.loads(json.dumps(document), parse_constant=reject_non_finite)
    markdown, manifest = build_rendered_document(document)

    assert "插件识别正文" in markdown
    assert "坐标无效的标签" not in markdown
    assert audit(inputs["native_flow"], inputs["quality_gate"], document, manifest, markdown=markdown)["validation"]["pass"]


@pytest.mark.parametrize("detached", [False, True])
def test_complex_region_ocr_explanation_is_not_usable_content(tmp_path, v3_pipeline_inputs, detached):
    inputs = v3_pipeline_inputs
    prediction = _select_provider(inputs, " ".join(chr(65 + i) for i in range(24)))["selected_canonical"]
    prediction["spatial_text"] = {"availability": "AVAILABLE", "items": [
        {
            "text": chr(65 + i), "confidence": 0.99,
            "relative_bbox": {"x0": 0.1, "x1": 0.2, "top": i * 0.04, "bottom": i * 0.04 + 0.01},
        }
        for i in range(24)
    ]}
    native = inputs["native_flow"]
    native["records"].pop(0)
    native["record_count"] = 1
    native["sections"][0].update(section_title=None, record_ids=["native-image-1"])
    document = _build_canonical(inputs, tmp_path)
    if detached:
        document["records"][0]["stage10_resolution"] = {"mode": "PRESERVED_VISUAL"}
        document["fallback_overlays"]["region_fallbacks"][0]["source_native_record_id"] = None
        document["summary"]["detached_region_fallback_count"] = 1

    markdown, manifest = build_rendered_document(document)

    assert "LLM正文不展开具体片段" in markdown
    assert manifest["validation"]["pass"]
    assert manifest["summary"]["has_usable_content"] is False
    if not detached:
        assert audit(native, inputs["quality_gate"], document, manifest, markdown=markdown)["validation"]["pass"]


@pytest.mark.parametrize("recognized", ["V3 原生正文", "NEW 5729", "V3 原生正"])
def test_joined_image_strips_cannot_replace_printed_caption(tmp_path, v3_pipeline_inputs, recognized):
    inputs = v3_pipeline_inputs
    task, _ = _set_inline_context(inputs, recognized, hints={"member_region_ids": ["region-1"]})
    paragraph = inputs["native_flow"]["records"][0]
    paragraph["bbox"] = dict(task["source_bbox"])
    assessment = inputs["quality_gate"]["pages"][0]["non_text_assessment"]
    assessment["inline_raster_clusters"] = [{
        "cluster_id": task["source_id"], "context_mode": "contiguous_pdf_image_strips",
    }]
    document = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(document)
    assert markdown.count("V3 原生正文") == 1
    caption_id = paragraph["record_id"]
    assert manifest["record_dispositions"][caption_id]["disposition"] == "RENDERED_NATIVE_PARAGRAPH"
    if recognized == "V3 原生正文":
        assert "region-1" in markdown
        assert manifest["inline_overlay_dispositions"][task["task_id"]]["duplicate_native_record_id"] == caption_id
    else:
        assert recognized in markdown.splitlines()
    assert audit(inputs["native_flow"], inputs["quality_gate"], document, manifest, markdown=markdown)["validation"]["pass"]


@pytest.mark.parametrize(("ocr", "copies", "expected_ocr"), [
    ("NEW 5729\nPrinted caption", 1, "NEW 5729"),
    ("NEW 5729 Printed caption", 1, "NEW 5729 Printed caption"),
    ("NEW 5729\nPrinted caption\nPrinted caption", 1, "NEW 5729\nPrinted caption\nPrinted caption"),
    ("NEW 5729\nPrinted caption", 2, "NEW 5729\nPrinted caption"),
])
def test_joined_image_mixed_ocr_deduplicates_only_unambiguous_caption_lines(
    tmp_path, v3_pipeline_inputs, ocr, copies, expected_ocr,
):
    inputs = v3_pipeline_inputs
    task, _ = _set_inline_context(inputs, ocr, hints={"member_region_ids": ["region-1"]})
    native = inputs["native_flow"]
    caption = native["records"][0]
    caption.update(bbox=dict(task["source_bbox"]), text="Printed caption")
    if copies == 2:
        duplicate = {**deepcopy(caption), "record_id": "native-caption-2"}
        native["records"].append(duplicate)
        native["record_count"] += 1
        native["sections"][0]["record_ids"].append(duplicate["record_id"])
    assessment = inputs["quality_gate"]["pages"][0]["non_text_assessment"]
    assessment["inline_raster_clusters"] = [{
        "cluster_id": task["source_id"], "context_mode": "contiguous_pdf_image_strips",
    }]
    document = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(document)
    assert f"【局部识别替换开始｜第1页】\n{expected_ocr}\n【局部识别替换结束】" in markdown
    assert markdown.count("Printed caption") == copies + expected_ocr.count("Printed caption")
    assert audit(native, inputs["quality_gate"], document, manifest, markdown=markdown)["validation"]["pass"]


@pytest.mark.parametrize("replacement", [False, True])
def test_joined_image_keeps_new_text_and_all_formulas(
    tmp_path, v3_pipeline_inputs, replacement,
):
    inputs = v3_pipeline_inputs
    task, wrapper = _set_inline_context(
        inputs, "New serial XY-731\n$x^2$", bbox={"x0": 10, "top": 10, "x1": 60, "bottom": 90},
        hints={"member_region_ids": ["region-1"]},
    )
    paragraph = inputs["native_flow"]["records"][0]
    paragraph["bbox"] = {"x0": 10, "top": 10, "x1": 90, "bottom": 90}
    if replacement:
        task["source_bbox"] = paragraph["bbox"]
    wrapper["selected_canonical"]["formulas"] = {
        "availability": "AVAILABLE",
        "items": [{"kind": "inline", "latex": f"x^{n}"} for n in range(2, 11)],
    }
    quality = inputs["quality_gate"]
    quality["pages"][0]["non_text_assessment"]["inline_raster_clusters"] = [{
        "cluster_id": task["source_id"], "context_mode": "contiguous_pdf_image_strips",
    }]

    doc = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(doc)

    expected_mode = "INLINE_CONTEXT_REPLACEMENT" if replacement else "INLINE_CONTEXT_PARTIAL_SUPPLEMENT"
    assert manifest["inline_overlay_dispositions"][task["task_id"]]["mode"] == expected_mode
    assert paragraph["text"] in markdown
    assert "New serial XY-731" in markdown
    assert all(markdown.count(f"$x^{n}$") == 1 for n in range(2, 11))
    assert audit(inputs["native_flow"], quality, doc, manifest, markdown=markdown)["status"] == "PASS"


def _inline_crop_with_native_table(inputs, table_fields):
    task, _ = _set_inline_context(inputs, "Local OCR label", hints={"member_region_ids": ["region-1"]})
    native = inputs["native_flow"]
    native["records"].append({
        "record_id": "native-table-1", "record_type": "table_ref", "source_page": 1,
        "page_flow_order": 3, "section_id": "section-1", "effective_visibility": "visible",
        "bbox": {"x0": 15, "top": 20, "x1": 70, "bottom": 50}, **table_fields,
    })
    native["record_count"] += 1
    native["sections"][0]["record_ids"].append("native-table-1")
    return task


@pytest.mark.parametrize("status", ["materialized", "materialized_empty", None])
def test_inline_crop_preserves_recovered_native_table(tmp_path, v3_pipeline_inputs, status):
    inputs = v3_pipeline_inputs
    fields = {} if status is None else {"materialization_status": status}
    has_rows = status != "materialized_empty"
    if has_rows:
        fields["table_rows"] = [["Metric", "Value"], ["Alpha", "12345"]]
    _inline_crop_with_native_table(inputs, fields)

    doc = _build_canonical(inputs, tmp_path)
    assert "native-table-1" in doc["fallback_overlays"]["inline_contexts"][0]["fully_contained_native_record_ids"]
    markdown, manifest = build_rendered_document(doc)

    assert "Local OCR label" in markdown
    assert ("Alpha | 12345" in markdown) is has_rows
    expected = "RENDERED_NATIVE_TABLE" if has_rows else "SUPPRESSED_BY_INLINE_CONTEXT_REPLACEMENT"
    assert manifest["record_dispositions"]["native-table-1"]["disposition"] == expected
    assert audit(inputs["native_flow"], inputs["quality_gate"], doc, manifest, markdown=markdown)["status"] == "PASS"


def test_inline_audit_rejects_recovered_native_table_suppression(tmp_path, v3_pipeline_inputs):
    inputs = v3_pipeline_inputs
    _inline_crop_with_native_table(inputs, {
        "materialization_status": "materialized", "table_rows": [["Metric", "Value"], ["Alpha", "12345"]],
    })
    doc = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(doc)
    manifest["record_dispositions"]["native-table-1"]["disposition"] = "SUPPRESSED_BY_INLINE_CONTEXT_REPLACEMENT"

    assert audit(inputs["native_flow"], inputs["quality_gate"], doc, manifest, markdown=markdown)["status"] == "FAIL"


def test_joined_image_text_matching_a_partly_visible_caption_still_renders(tmp_path, v3_pipeline_inputs):
    inputs = v3_pipeline_inputs
    caption = inputs["native_flow"]["records"][0]
    task, _ = _set_inline_context(inputs, caption["text"], hints={"member_region_ids": ["region-1"]})
    bbox = dict(task["source_bbox"])
    caption["bbox"] = {**bbox, "bottom": bbox["bottom"] + 10}
    assessment = inputs["quality_gate"]["pages"][0]["non_text_assessment"]
    assessment["inline_raster_clusters"] = [{
        "cluster_id": task["source_id"], "context_mode": "contiguous_pdf_image_strips",
    }]
    document = _build_canonical(inputs, tmp_path)
    markdown, manifest = build_rendered_document(document)
    assert markdown.count(caption["text"]) == 2
    assert "duplicate_native_record_id" not in manifest["inline_overlay_dispositions"][task["task_id"]]


@pytest.mark.parametrize("evidence", ["confirmed", "missing_provider", "missing_source", "missing_source_reference"])
def test_visual_selection_requires_provider_and_source_evidence(
    tmp_path, monkeypatch, v3_pipeline_inputs, evidence,
):
    from pdffast.fallback import predictions

    inputs = v3_pipeline_inputs
    wrapper = _select_provider(inputs, "")
    wrapper["selection_kind"] = "SOURCE_IMAGE"
    task = inputs["capability_plan"]["tasks"][0]

    def verify(selected, planned_task):
        assert selected is wrapper and planned_task is task
        return evidence != "missing_provider"

    monkeypatch.setattr(predictions, "verified_source_image_selection", verify, raising=False)
    region = inputs["quality_gate"]["pages"][0]["non_text_assessment"]["regions"][0]
    region["raster_probe"] = {"probe_hints": {"source_photo_candidate": evidence != "missing_source"}}
    if evidence == "missing_source_reference":
        region.update(source_refs=[], source_image_index=-1)
    if evidence != "confirmed":
        with pytest.raises(ValueError, match="图像"):
            _build_canonical(inputs, tmp_path)
        return

    document = _build_canonical(inputs, tmp_path)
    assert document["records"][1]["stage10_resolution"]["mode"] == "REGION_IMAGE_CONFIRMED"
    overlay = document["fallback_overlays"]["region_fallbacks"][0]
    assert overlay["render_policy"] == "PRESERVE_CONFIRMED_IMAGE"
    assert overlay["source_content_preserved"] is True
    assert overlay["quality_gate_region"]["source_refs"] == region["source_refs"]
    assert document["summary"]["region_confirmed_image_count"] == 1
    assert document["summary"]["region_image_ref_count"] == 1
