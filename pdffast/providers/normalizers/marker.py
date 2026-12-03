"""将 Marker 的 Markdown 输出转换为规范预测。"""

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
from .markdown import (
    extract_formulas,
    extract_reading_blocks,
    extract_tables,
    markdown_to_plain_text,
)


def normalize_marker(
    result: dict[str, Any],
    manifest_task: dict[str, Any],
    manifest_path: Path,
    result_path: Path,
    *,
    known_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    Marker 适配器 v1。

    Marker 的执行结果为 Markdown。
    仅公开其中明确表示的结构。
      - text：按确定规则将 Markdown 转为规范纯文本。
      - tables：仅采用显式 HTML <table>...</table>。
      - formulas：仅采用显式 LaTeX $...$ 或 $$...$$。
      - reading_blocks：沿用显式 Markdown 或 HTML 块顺序。
      - relations：未输出语义关系图，状态为 UNSUPPORTED。

    只使用现有输出，无需重新 OCR、处理图像或推断结构。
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

    raw_markdown = (
        result.get("text")
        if isinstance(result.get("text"), str)
        else ""
    )

    tables = extract_tables(raw_markdown)
    formulas = extract_formulas(raw_markdown)
    reading_blocks = extract_reading_blocks(raw_markdown)
    canonical_text = markdown_to_plain_text(raw_markdown, tables)

    success_like = canonical_status in {
        "SUCCESS",
        "SUCCESS_WITH_WARNINGS",
    }

    # Marker 的基准测试元数据未注明表格或公式能力。
    # 因此，缺少相应结构只表示当前输出没有明确提供，
    # 状态记录为 NOT_EMITTED，
    # 服务商的能力仍未判定为 UNSUPPORTED。
    table_availability = (
        "AVAILABLE"
        if tables
        else "NOT_EMITTED"
    )
    formula_availability = (
        "AVAILABLE"
        if formulas
        else "NOT_EMITTED"
    )
    reading_availability = (
        "AVAILABLE"
        if success_like and reading_blocks
        else "NOT_EMITTED"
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
            "adapter": "marker_local_v1",
        },

        "status": canonical_status,
        "raw_status": raw_status,
        "elapsed_seconds": result.get("elapsed_seconds"),

        "text": text_payload(
            canonical_status,
            canonical_text,
            result.get("confidence"),
            raw_content=raw_markdown,
            source_format="markdown",
        ),

        "tables": availability(
            table_availability,
            tables,
        ),
        "formulas": availability(
            formula_availability,
            formulas,
        ),
        "reading_blocks": availability(
            reading_availability,
            reading_blocks,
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
            "standardization": {
                "explicit_html_table_count": len(tables),
                "explicit_formula_count": len(formulas),
                "reading_block_count": len(reading_blocks),
                "image_block_count": sum(
                    1
                    for block in reading_blocks
                    if block.get("kind") == "image"
                ),
            },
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
            "markdown_to_plain_text": True,
            "extract_explicit_html_tables": True,
            "extract_explicit_latex_formulas": True,
            "segment_explicit_markdown_blocks": True,
            "preserve_explicit_image_blocks_in_reading_blocks": True,
            "infer_table_when_no_markup": False,
            "infer_formula_when_no_math_markup": False,
            "infer_relations_from_text": False,
        },
    }

    return prediction
