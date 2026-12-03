"""将 PP-OCRv5 的纯文本输出转换为规范预测。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .common import (
    SCHEMA_VERSION,
    STATUS_MAP,
    VERSION,
    availability,
    source_sha256,
    text_payload,
)


def normalize_paddleocr_v5_mobile(
    result: dict[str, Any],
    manifest_task: dict[str, Any],
    manifest_path: Path,
    result_path: Path,
    *,
    known_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    PP-OCRv5 mobile 适配器 v1。

    当前执行结果保留以下内容。
      - 展平的 OCR 文本。
      - 整体置信度。
      - ocr_line_count 摘要。

    执行结果缺少文本行多边形、有序阅读块对象、表格单元格
    以及解码后的公式对象。各通道状态如下。
      - text：执行成功时为 AVAILABLE，允许文本为空。
      - tables：状态为 UNSUPPORTED。
      - formulas：状态为 UNSUPPORTED。
      - reading_blocks：状态为 NOT_EMITTED。
      - relations：状态为 UNSUPPORTED。

    换行分隔的 OCR 文本仍保留为纯文本，不据此生成阅读块。
    形似公式的 OCR 文本也保留为纯文本，不据此创建公式对象。
    """
    task_id = result.get("task_id")
    provider_obj = result.get("provider") or {}

    provider_name = provider_obj.get("name")
    provider_kind = provider_obj.get("kind")
    provider_model = provider_obj.get("model_or_engine")

    raw_status = str(result.get("status") or "").upper()
    canonical_status = STATUS_MAP.get(raw_status, "ERROR")

    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []

    exception = result.get("exception")
    quality_hints = result.get("quality_hints")
    structure = result.get("structure")
    if not isinstance(structure, dict):
        structure = {}

    raw_text = (
        result.get("text")
        if isinstance(result.get("text"), str)
        else ""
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
            "adapter": "paddleocr_v5_mobile_v1",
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
            "provider_structure_summary": structure,
        },

        "source_artifacts": {
            "benchmark_manifest": str(manifest_path),
            "benchmark_manifest_sha256": source_sha256(manifest_path, known_hashes),
            "task_result": str(result_path),
            "task_result_sha256": source_sha256(result_path, known_hashes),
            "provider_raw_refs": result.get("provider_raw_refs") or [],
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
            "promote_formula_like_ocr_text_to_formula_object": False,
        },
    }

    return prediction
