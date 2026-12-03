"""将 MinerU 的 Markdown 输出转换为规范预测。"""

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


def normalize_mineru(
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
    if not isinstance(structure, dict):
        structure = {}

    raw_markdown = (
        result.get("text")
        if isinstance(result.get("text"), str)
        else ""
    )

    tables = extract_tables(raw_markdown)
    formulas = extract_formulas(raw_markdown)
    reading_blocks = extract_reading_blocks(
        raw_markdown
    )

    canonical_text = markdown_to_plain_text(
        raw_markdown,
        tables,
    )

    table_enabled = structure.get("table_enable") is True
    formula_enabled = (
        structure.get("formula_enable") is True
    )

    if tables:
        table_availability = "AVAILABLE"
    elif table_enabled:
        table_availability = "NOT_EMITTED"
    else:
        table_availability = "UNSUPPORTED"

    if formulas:
        formula_availability = "AVAILABLE"
    elif formula_enabled:
        formula_availability = "NOT_EMITTED"
    else:
        formula_availability = "UNSUPPORTED"

    if canonical_status in {
        "SUCCESS",
        "SUCCESS_WITH_WARNINGS",
    } and raw_markdown:
        reading_availability = (
            "AVAILABLE"
            if reading_blocks
            else "NOT_EMITTED"
        )
    else:
        reading_availability = "NOT_EMITTED"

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
            "adapter": "mineru_local_v1",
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

        # 只公开服务商明确输出的结构。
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

        # 当前 MinerU 执行结果未输出语义父子关系或字段关系，
        # 此处也不推断这些关系。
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
                "reading_block_count": len(
                    reading_blocks
                ),
            },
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
            "markdown_to_plain_text": True,
            "extract_explicit_html_tables": True,
            "extract_explicit_latex_formulas": True,
            "segment_explicit_markdown_blocks": True,
            "infer_table_when_no_markup": False,
            "infer_formula_when_no_math_markup": False,
            "infer_relations_from_text": False,
        },
    }

    return prediction
