import pytest

from pdffast.audit.structure_boundary import audit
from pdffast.canonical.builder import build_document
from pdffast.render.llm_ready import build_rendered_document


@pytest.fixture(params=[False, True], ids=["anchored", "detached"])
def confirmed_image(request, v3_pipeline_inputs, tmp_path):
    """从 Stage 10.1 的消费边界验证渲染，同时保留原始 Stage 6/8 证据。"""
    inputs = v3_pipeline_inputs
    native, quality = inputs["native_flow"], inputs["quality_gate"]
    region = quality["pages"][0]["non_text_assessment"]["regions"][0]
    hints = {"source_photo_candidate": True}
    region["raster_probe"] = {"probe_hints": hints}
    if request.param:
        native["records"].pop()
        native["sections"][0]["record_ids"].pop()
        native["record_count"] = 1
        region["source_refs"] = ["stage1:image:0"]
    task = inputs["capability_plan"]["tasks"][0]
    task.update(source_hints=hints, input_image="input/crop.png", output_contract={"scope": "region"})
    primary, last = "rapidocr_ch_light", "mineru_local"
    task_id = task["task_id"]
    earlier = {
        "task_id": task_id, "provider": {"name": primary}, "status": "SUCCESS",
        "text": {"availability": "AVAILABLE", "content": ""},
    }
    selected = {
        "task_id": task_id, "provider": {"name": last}, "status": "SUCCESS",
        "text": {"availability": "AVAILABLE", "content": "", "raw_content": "![](images/crop.jpg)"},
        "reading_blocks": {"availability": "AVAILABLE", "items": [
            {"kind": "image", "text": "", "image_id": "img1", "path": "images/crop.jpg"},
        ]},
    }
    inputs["selected_predictions"][0].update(
        terminal_fallback_applied=False, terminal_fallback_action=None, runtime_outcome="ACCEPTED",
        selection_kind="SOURCE_IMAGE", selected_provider=last, selected_canonical=selected,
        provider_chain=[primary, last], attempts=[
            {"provider": primary, "accepted": False, "canonical": earlier,
             "escalation_triggers": ["EMPTY_TEXT_WHEN_REQUIRED"]},
            {"provider": last, "accepted": True, "escalation_triggers": []},
        ],
    )
    doc = build_document(
        tmp_path / "native", tmp_path / "quality", tmp_path / "plan", tmp_path / "index",
        tmp_path / "predictions", native_flow_data=native, quality_data=quality,
        plan_data=inputs["capability_plan"], selected_index_data=inputs["selected_index"],
        selected_predictions=inputs["selected_predictions"],
    )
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


@pytest.mark.parametrize("change", ["image_link_only", "caption", "no_photo_hint", "malformed_blocks"])
def test_standalone_audit_rechecks_saved_source_and_image_blocks(confirmed_image, change):
    native, quality, doc, detached = confirmed_image
    overlay = doc["fallback_overlays"]["region_fallbacks"][0]
    content = overlay["fallback_content"]
    if change == "no_photo_hint":
        quality["pages"][0]["non_text_assessment"]["regions"][0].pop("raster_probe")
    elif change == "image_link_only":
        content["reading_blocks"]["items"] = []
    elif change == "caption":
        content["text"]["content"] = "Image caption"
    else:
        content["reading_blocks"] = ["invalid"]
    if not detached:
        doc["records"][1]["stage10_resolution"]["fallback_content"] = content
    markdown, manifest = build_rendered_document(doc)
    assert audit(native, quality, doc, manifest, markdown=markdown)["status"] == "FAIL"
