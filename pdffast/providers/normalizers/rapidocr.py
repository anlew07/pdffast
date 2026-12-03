"""将 RapidOCR 文本和行框转换为规范预测。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .common import (
    SCHEMA_VERSION,
    STATUS_MAP,
    VERSION,
    availability,
    load_json,
    source_sha256,
    text_payload,
)
from .ocr_geometry import (
    _bbox_from_polygon,
    _machine_code_safety_diagnostics,
    _normalize_spatial_items,
    _resolve_raw_ref,
    _spatial_layout_diagnostics,
)


def _rapidocr_spatial_items(
    result: dict[str, Any],
    *,
    result_path: Path,
    manifest_path: Path,
) -> tuple[list[dict[str, Any]], str]:
    structure = result.get("structure")
    if isinstance(structure, dict):
        direct = structure.get("spatial_text_items")
        if isinstance(direct, list):
            normalized = _normalize_spatial_items(direct)
            if normalized:
                return normalized, "task_result.structure.spatial_text_items"

    # 兼容版本 ≤ 0.1.17 的回退执行产物。RapidOCR 已将 txts、scores 和 boxes
    # 写入服务商的原始 result.json，任务结果则只保留汇总数量。
    # 直接使用原始文件中的证据即可，无需重新 OCR。
    for ref in result.get("provider_raw_refs") or []:
        if not isinstance(ref, str) or not ref.lower().endswith(".json"):
            continue
        raw_path = _resolve_raw_ref(ref, result_path=result_path, manifest_path=manifest_path)
        if raw_path is None:
            continue
        try:
            payload = load_json(raw_path)
        except Exception:
            continue

        direct = payload.get("spatial_text_items")
        if isinstance(direct, list):
            normalized = _normalize_spatial_items(direct)
            if normalized:
                return normalized, f"provider_raw_ref:{raw_path}"

        txts = payload.get("txts")
        scores = payload.get("scores")
        boxes = payload.get("boxes")
        if not isinstance(txts, list) or not isinstance(boxes, list):
            continue
        if not isinstance(scores, list):
            scores = []
        items: list[dict[str, Any]] = []
        for idx, raw_txt in enumerate(txts):
            text = str(raw_txt).strip()
            if not text:
                continue
            polygon, bbox = _bbox_from_polygon(boxes[idx] if idx < len(boxes) else None)
            score = scores[idx] if idx < len(scores) else None
            if not isinstance(score, (int, float)):
                score = None
            items.append({
                "item_id": f"ocr_{len(items) + 1:03d}",
                "text": text,
                "confidence": score,
                "polygon": polygon,
                "bbox": bbox,
                "provider_order": idx,
            })
        if items:
            return items, f"provider_raw_ref:{raw_path}"
    return [], "NOT_AVAILABLE"


def normalize_rapidocr(
    result: dict[str, Any],
    manifest_task: dict[str, Any],
    manifest_path: Path,
    result_path: Path,
    *,
    known_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    task_id = result.get("task_id")
    provider_obj = result.get("provider") or {}

    provider_name = provider_obj.get("name")
    provider_kind = provider_obj.get("kind")
    provider_model = provider_obj.get("model_or_engine")

    raw_status = str(
        result.get("status") or ""
    ).upper()
    canonical_status = STATUS_MAP.get(
        raw_status,
        "ERROR",
    )

    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []

    exception = result.get("exception")
    quality_hints = result.get("quality_hints")
    structure = result.get("structure")

    raw_text = (
        result.get("text")
        if isinstance(result.get("text"), str)
        else ""
    )

    spatial_items, spatial_source = _rapidocr_spatial_items(
        result,
        result_path=result_path,
        manifest_path=manifest_path,
    )
    spatial_diag = _spatial_layout_diagnostics(spatial_items)
    machine_code_diag = _machine_code_safety_diagnostics(
        provider_structure=structure if isinstance(structure, dict) else {},
        spatial_items=spatial_items,
    )

    prediction = {
        "schema_version": SCHEMA_VERSION,
        "stage": 9,
        "substage": "9.5.1",
        "name": "canonical_prediction",
        "version": VERSION,

        "task_id": task_id,
        "task_type": (
            result.get("task_type")
            or manifest_task.get("task_type")
        ),
        "page_number": result.get(
            "page_number",
            manifest_task.get("page_number"),
        ),
        "source_id": (
            result.get("source_id")
            or manifest_task.get("source_id")
        ),
        "capability_route": (
            result.get("capability_route")
            or manifest_task.get("capability_route")
        ),

        "provider": {
            "name": provider_name,
            "kind": provider_kind,
            "model_or_engine": provider_model,
            "adapter": "rapidocr_ch_light_v1",
        },

        "status": canonical_status,
        "raw_status": raw_status,
        "elapsed_seconds": result.get("elapsed_seconds"),

        "text": text_payload(
            canonical_status,
            raw_text,
            result.get("confidence"),
            raw_content=raw_text,
            source_format="plain_text",
        ),

        # RapidOCR 输出文本行的几何位置，缺少语义阅读顺序和关系。
        # 将位置单独保存在 spatial_text 中，
        # 方便下游保留图示和图表的布局证据，以免拼成虚假的正文。
        "spatial_text": {
            "availability": "AVAILABLE" if spatial_items else "NOT_EMITTED",
            "items": spatial_items,
            "coordinate_system": "provider_image_pixels",
            "relative_coordinate_basis": "ocr_item_union_bbox",
            "semantics": "GEOMETRY_ONLY_NO_READING_ORDER_NO_RELATIONS",
        },
        "tables": availability(
            "UNSUPPORTED",
            [],
        ),
        "formulas": availability(
            "UNSUPPORTED",
            [],
        ),
        "reading_blocks": availability(
            "NOT_EMITTED",
            [],
        ),
        "relations": availability(
            "UNSUPPORTED",
            [],
        ),

        "warnings": warnings,
        "exception": exception,

        "diagnostics": {
            "quality_hints": (
                quality_hints
                if isinstance(quality_hints, dict)
                else {}
            ),
            "provider_structure_summary": (
                structure
                if isinstance(structure, dict)
                else {}
            ),
            "spatial_text_source": spatial_source,
            "spatial_layout": spatial_diag,
            "machine_code": machine_code_diag,
        },

        "source_artifacts": {
            "benchmark_manifest": str(manifest_path),
            "benchmark_manifest_sha256": (
                source_sha256(manifest_path, known_hashes)
            ),
            "task_result": str(result_path),
            "task_result_sha256": (
                source_sha256(result_path, known_hashes)
            ),
            "provider_raw_refs": (
                result.get("provider_raw_refs") or []
            ),
            "input_image": (
                result.get("input_image")
                or manifest_task.get("input_image")
            ),
        },

        "normalization_policy": {
            "re_ocr": False,
            "secondary_image_understanding": False,
            "infer_tables_from_text": False,
            "infer_formulas_from_text": False,
            "infer_relations_from_text": False,
            "split_plain_text_into_fake_reading_blocks": False,
            "preserve_provider_spatial_text_geometry": True,
            "infer_semantic_relations_from_geometry": False,
            "select_machine_code_value_from_plain_ocr": False,
            "suppress_ambiguous_machine_code_ocr_in_llm_render": True,
        },
    }

    return prediction
