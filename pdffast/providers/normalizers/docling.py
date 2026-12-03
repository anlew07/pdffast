"""将 Docling 的 Markdown 和占位证据转换为规范预测。"""

from __future__ import annotations

import re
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
    IMAGE_RE,
    _plain_blocks_from_segment,
    extract_formulas,
    extract_tables,
    markdown_to_plain_text,
    parse_html_table,
    table_plain_text,
)


DOC_COMMENT_RE = re.compile(
    r"<!--\s*(.*?)\s*-->",
    flags=re.IGNORECASE | re.DOTALL,
)

DOC_SPECIAL_BLOCK_RE = re.compile(
    r"(<table\b[^>]*>.*?</table>"
    r"|\$\$.*?\$\$"
    r"|!\[[^\]]*\]\([^)]*\)"
    r"|<!--.*?-->)",
    flags=re.IGNORECASE | re.DOTALL,
)


def extract_docling_reading_blocks(
    markdown_text: str,
) -> list[dict[str, Any]]:
    """
    只保留 Docling 明确输出到 Markdown 的块。

    除通用 Markdown 块外，Docling 有时也输出
    以下显式占位符。
      <!-- image -->
      <!-- formula-not-decoded -->

    将这些占位符作为有序证据块保留，
    保留其占位状态，避免误报为已解码图像或公式。
    """
    result: list[dict[str, Any]] = []
    cursor = 0
    table_index = 0
    formula_index = 0
    image_index = 0
    formula_placeholder_index = 0

    for match in DOC_SPECIAL_BLOCK_RE.finditer(markdown_text):
        before = markdown_text[cursor:match.start()]
        result.extend(_plain_blocks_from_segment(before))

        token = match.group(0)
        token_lower = token.lower()

        if token_lower.startswith("<table"):
            table_index += 1
            table_item = parse_html_table(token, table_index)
            result.append(
                {
                    "kind": "table",
                    "table_id": table_item["table_id"],
                    "text": table_plain_text(table_item),
                }
            )

        elif token.startswith("$$"):
            formula_index += 1
            result.append(
                {
                    "kind": "formula",
                    "formula_id": f"formula_block_{formula_index:03d}",
                    "text": token[2:-2].strip(),
                }
            )

        elif token.startswith("!["):
            image_index += 1
            m = IMAGE_RE.fullmatch(token)
            alt_text = ""
            path = ""
            if m:
                alt_text = m.group(1).strip()
                path = m.group(2).strip()
            result.append(
                {
                    "kind": "image",
                    "image_id": f"image_{image_index:03d}",
                    "text": alt_text,
                    "path": path,
                }
            )

        elif token.startswith("<!--"):
            m = DOC_COMMENT_RE.fullmatch(token)
            label = m.group(1).strip() if m else ""
            normalized_label = label.lower().replace("_", "-")

            if normalized_label == "image":
                image_index += 1
                result.append(
                    {
                        "kind": "image_placeholder",
                        "image_id": f"image_placeholder_{image_index:03d}",
                        "text": "",
                        "provider_marker": label,
                    }
                )
            elif normalized_label == "formula-not-decoded":
                formula_placeholder_index += 1
                result.append(
                    {
                        "kind": "formula_placeholder",
                        "formula_id": (
                            f"formula_placeholder_{formula_placeholder_index:03d}"
                        ),
                        "text": "",
                        "provider_marker": label,
                        "decoded": False,
                    }
                )
            # 其他 HTML 注释属于实现元数据，
            # 因此规范阅读块只保留实际文档内容，
            # 过滤这些注释。

        cursor = match.end()

    result.extend(_plain_blocks_from_segment(markdown_text[cursor:]))

    for order, block in enumerate(result):
        block["block_id"] = f"block_{order + 1:03d}"
        block["order"] = order

    return result


def normalize_docling(
    result: dict[str, Any],
    manifest_task: dict[str, Any],
    manifest_path: Path,
    result_path: Path,
    *,
    known_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    Docling 适配器 v1。

    当前执行结果包含 Docling 的 Markdown 文本及 result.md、
    result.json 引用，其中没有完整的 Docling 文档对象。
    因此适配器只规范化
    Markdown 明确提供的结构。
      - text：将 Markdown 转为规范纯文本。
      - tables：仅采用显式 HTML <table>。
      - formulas：仅采用显式 LaTeX $...$ 或 $$...$$。
      - reading_blocks：沿用 Markdown 块顺序，并保留 Docling 的显式
          image 和 formula-not-decoded 占位符。
      - relations：未输出语义关系对象，状态为 UNSUPPORTED。

    <!-- formula-not-decoded --> 标记表明发现了尚未解码的公式。
    因此公式保持 NOT_EMITTED，
    直到获得实际 LaTeX 内容。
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
    reading_blocks = extract_docling_reading_blocks(raw_markdown)
    canonical_text = markdown_to_plain_text(raw_markdown, tables)

    success_like = canonical_status in {
        "SUCCESS",
        "SUCCESS_WITH_WARNINGS",
    }

    # 当前执行结果未单独说明 Docling 的能力。
    # 缺少输出只记录为 NOT_EMITTED，服务商能力仍保留为未判定。
    table_availability = "AVAILABLE" if tables else "NOT_EMITTED"
    formula_availability = "AVAILABLE" if formulas else "NOT_EMITTED"
    reading_availability = (
        "AVAILABLE"
        if success_like and reading_blocks
        else "NOT_EMITTED"
    )

    comment_labels = [
        m.group(1).strip()
        for m in DOC_COMMENT_RE.finditer(raw_markdown)
    ]
    formula_not_decoded_count = sum(
        1
        for x in comment_labels
        if x.lower().replace("_", "-") == "formula-not-decoded"
    )
    image_placeholder_count = sum(
        1
        for x in comment_labels
        if x.lower().replace("_", "-") == "image"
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
            "adapter": "docling_local_v1",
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
                "formula_not_decoded_count": formula_not_decoded_count,
                "image_placeholder_count": image_placeholder_count,
                "reading_block_count": len(reading_blocks),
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
            "preserve_docling_image_placeholders_in_reading_blocks": True,
            "preserve_formula_not_decoded_placeholders_in_reading_blocks": True,
            "infer_table_when_no_markup": False,
            "infer_formula_when_no_math_markup": False,
            "infer_relations_from_text": False,
        },
    }

    return prediction
