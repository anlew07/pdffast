import pytest

from pdffast.audit.structure_boundary import audit
from pdffast.canonical.builder import build_document
from pdffast.render.llm_ready import build_rendered_document


@pytest.fixture(params=[False, True], ids=["anchored", "detached"])
def confirmed_image(request, v3_pipeline_inputs, tmp_path):
    """从 Stage 10.1 的消费边界验证渲染，同时保留原始 Stage 6/8 证据。"""
    inputs = v3_pipeline_inputs
    native, quality = inputs["native_flow"], inputs["quality_gate"]
    if request.param:
        native["records"].pop()
        native["sections"][0]["record_ids"].pop()
        native["record_count"] = 1
        quality["pages"][0]["non_text_assessment"]["regions"][0]["source_refs"] = ["stage1:image:0"]
    doc = build_document(
        tmp_path / "native", tmp_path / "quality", tmp_path / "plan", tmp_path / "index",
        tmp_path / "predictions", native_flow_data=native, quality_data=quality,
        plan_data=inputs["capability_plan"], selected_index_data=inputs["selected_index"],
        selected_predictions=inputs["selected_predictions"],
    )
    overlay = doc["fallback_overlays"]["region_fallbacks"][0]
    policy = "PRESERVE_CONFIRMED_IMAGE"
    overlay.update(
        render_policy=policy, terminal_fallback_applied=False, terminal_fallback_action=None,
        selected_provider="mineru_local", runtime_outcome="ACCEPTED",
        fallback_content={"text": {"availability": "AVAILABLE", "content": "images/crop.jpg"}},
    )
    if not request.param:
        doc["records"][1]["stage10_resolution"].update(
            mode="REGION_IMAGE_CONFIRMED", render_policy=policy, selected_provider="mineru_local",
            runtime_outcome="ACCEPTED", fallback_content=overlay["fallback_content"],
        )
    doc["summary"].update(terminal_preserve_count=0, region_confirmed_image_count=1)
    return native, quality, doc, request.param


def test_confirmed_image_has_one_source_marker_without_ocr_text(confirmed_image):
    native, quality, doc, detached = confirmed_image
    markdown, manifest = build_rendered_document(doc)
    assert manifest["validation"]["errors"] == []
    assert markdown.count("保留原始图像") == 1
    assert "第1页｜区域=region-1" in markdown
    assert "images/crop.jpg" not in markdown
    assert "未解析" not in markdown
    assert ("正文相对位置未恢复" in markdown) == detached
    summary = manifest["summary"]
    assert summary["region_confirmed_image_rendered_count"] == 1
    assert summary["region_text_enrichment_rendered_count"] == summary["region_unresolved_placeholder_count"] == 0
    if detached:
        entry = manifest["detached_region_overlay_dispositions"]["task-region-1"]
        assert entry["disposition"] == "RENDERED_DETACHED_REGION_IMAGE_CONFIRMED"
        assert (entry["page_number"], entry["source_id"]) == (1, "region-1")
    else:
        entry = manifest["record_dispositions"]["native-image-1"]
        assert entry["disposition"] == "RENDERED_REGION_IMAGE_CONFIRMED"
        assert entry["rendered_fallback_task_id"] == "task-region-1"
    report = audit(native, quality, doc, manifest, markdown=markdown)
    assert report["validation"]["errors"] == []
    assert report["summary"]["region_confirmed_image_count"] == 1


def test_image_marker_alone_is_not_usable_document_text(confirmed_image):
    _, _, doc, _ = confirmed_image
    doc["sections"][0]["section_title"] = None
    doc["records"][0]["text"] = ""
    markdown, manifest = build_rendered_document(doc)
    assert "保留原始图像" in markdown
    assert manifest["summary"]["has_usable_content"] is False


def test_structure_audit_rejects_wrong_confirmed_image_disposition_and_count(confirmed_image):
    native, quality, doc, detached = confirmed_image
    markdown, manifest = build_rendered_document(doc)
    if detached:
        entry = manifest["detached_region_overlay_dispositions"]["task-region-1"]
    else:
        entry = manifest["record_dispositions"]["native-image-1"]
    previous = entry["disposition"]
    entry["disposition"] = "RENDERED_REGION_TEXT_ENRICHMENT"
    assert audit(native, quality, doc, manifest, markdown=markdown)["status"] == "FAIL"
    entry["disposition"] = previous
    manifest["summary"]["region_confirmed_image_rendered_count"] = 0
    assert audit(native, quality, doc, manifest, markdown=markdown)["status"] == "FAIL"
