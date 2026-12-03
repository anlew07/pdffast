"""将 Paddle 的版面解析输出转换为规范预测。"""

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


HTML_IMG_RE = re.compile(
    r"<img\b([^>]*)/?>",
    flags=re.IGNORECASE | re.DOTALL,
)

HTML_SRC_RE = re.compile(
    r"\bsrc\s*=\s*[\"']([^\"']*)[\"']",
    flags=re.IGNORECASE | re.DOTALL,
)

HTML_ALT_RE = re.compile(
    r"\balt\s*=\s*[\"']([^\"']*)[\"']",
    flags=re.IGNORECASE | re.DOTALL,
)

PP_SPECIAL_BLOCK_RE = re.compile(
    r"(<table\b[^>]*>.*?</table>"
    r"|\$\$.*?\$\$"
    r"|!\[[^\]]*\]\([^)]*\)"
    r"|<img\b[^>]*?/?>)",
    flags=re.IGNORECASE | re.DOTALL,
)


def _html_img_attrs(token: str) -> tuple[str, str]:
    src_match = HTML_SRC_RE.search(token)
    alt_match = HTML_ALT_RE.search(token)
    src = src_match.group(1).strip() if src_match else ""
    alt = alt_match.group(1).strip() if alt_match else ""
    return src, alt


def _looks_like_formula_image(src: str, alt: str) -> bool:
    """
    仅识别公式图像的占位证据，不解码或推断公式内容。

    PP-StructureV3 可能输出图像，并通过自己生成的文件名明确指明
    该图像来自公式框，例如 img_in_formula_box_....jpg。
    此时只将该证据保留为未解码的公式占位符。
    """
    signal = f"{src} {alt}".lower()
    return (
        "formula" in signal
        or "equation" in signal
        or "math" in signal
    )


def extract_ppstructure_reading_blocks(
    markdown_text: str,
) -> list[dict[str, Any]]:
    """
    按确定规则保留服务商输出的顺序。

    支持的显式块如下。
      - HTML 表格 <table>...</table>。
      - 已解码的 LaTeX 公式 $$...$$。
      - Markdown 图像。
      - HTML 图像 <img ...>。

    若 PP-StructureV3 生成的路径明确指出某个 HTML 图像来自公式框，
    则该图像记为 formula_placeholder(decoded=False)，
    保留其未解码状态。
    """
    result: list[dict[str, Any]] = []
    cursor = 0
    table_index = 0
    formula_index = 0
    image_index = 0
    formula_placeholder_index = 0

    for match in PP_SPECIAL_BLOCK_RE.finditer(markdown_text):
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

            if _looks_like_formula_image(path, alt_text):
                formula_placeholder_index += 1
                result.append(
                    {
                        "kind": "formula_placeholder",
                        "formula_id": (
                            f"formula_placeholder_{formula_placeholder_index:03d}"
                        ),
                        "text": "",
                        "path": path,
                        "alt": alt_text,
                        "decoded": False,
                        "provider_evidence": "image_path_or_alt",
                    }
                )
            else:
                result.append(
                    {
                        "kind": "image",
                        "image_id": f"image_{image_index:03d}",
                        "text": alt_text,
                        "path": path,
                    }
                )

        elif token_lower.startswith("<img"):
            src, alt = _html_img_attrs(token)

            if _looks_like_formula_image(src, alt):
                formula_placeholder_index += 1
                result.append(
                    {
                        "kind": "formula_placeholder",
                        "formula_id": (
                            f"formula_placeholder_{formula_placeholder_index:03d}"
                        ),
                        "text": "",
                        "path": src,
                        "alt": alt,
                        "decoded": False,
                        "provider_evidence": "html_img_src_or_alt",
                    }
                )
            else:
                image_index += 1
                result.append(
                    {
                        "kind": "image",
                        "image_id": f"image_{image_index:03d}",
                        "text": alt,
                        "path": src,
                    }
                )

        cursor = match.end()

    result.extend(_plain_blocks_from_segment(markdown_text[cursor:]))

    for order, block in enumerate(result):
        block["block_id"] = f"block_{order + 1:03d}"
        block["order"] = order

    return result


def normalize_pp_structure_v3(
    result: dict[str, Any],
    manifest_task: dict[str, Any],
    manifest_path: Path,
    result_path: Path,
    *,
    known_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    PP-StructureV3-light 适配器 v1。

    当前执行结果为 HTML 或 Markdown 字符串。
    规范化只使用其中明确提供的结构。
      - text：按确定规则将 HTML 或 Markdown 转为纯文本。
      - tables：采用显式 HTML <table>...</table>。
      - formulas：仅采用显式 LaTeX $...$ 或 $$...$$。
      - reading_blocks：沿用服务商输出的块顺序。
      - 公式框图像仅保留为未解码的占位符。
      - relations：状态为 UNSUPPORTED。

    无需重新 OCR 图像、解码公式或推断语义关系。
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

    raw_markup = (
        result.get("text")
        if isinstance(result.get("text"), str)
        else ""
    )

    tables = extract_tables(raw_markup)
    formulas = extract_formulas(raw_markup)
    reading_blocks = extract_ppstructure_reading_blocks(raw_markup)
    canonical_text = markdown_to_plain_text(raw_markup, tables)

    success_like = canonical_status in {
        "SUCCESS",
        "SUCCESS_WITH_WARNINGS",
    }

    # 执行结果中没有单独记录能力标志。
    # 缺少表格或公式输出时，状态记为 NOT_EMITTED，
    # 服务商的能力仍保留为未判定。
    table_availability = "AVAILABLE" if tables else "NOT_EMITTED"
    formula_availability = "AVAILABLE" if formulas else "NOT_EMITTED"
    reading_availability = (
        "AVAILABLE"
        if success_like and reading_blocks
        else "NOT_EMITTED"
    )

    formula_placeholder_count = sum(
        1
        for block in reading_blocks
        if block.get("kind") == "formula_placeholder"
    )
    image_block_count = sum(
        1
        for block in reading_blocks
        if block.get("kind") == "image"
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
            "adapter": "pp_structure_v3_light_v1",
        },

        "status": canonical_status,
        "raw_status": raw_status,
        "elapsed_seconds": result.get("elapsed_seconds"),

        "text": text_payload(
            canonical_status,
            canonical_text,
            result.get("confidence"),
            raw_content=raw_markup,
            source_format="html_markdown",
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
                "formula_image_placeholder_count": formula_placeholder_count,
                "image_block_count": image_block_count,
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
            "markup_to_plain_text": True,
            "extract_explicit_html_tables": True,
            "extract_explicit_latex_formulas": True,
            "preserve_explicit_html_images_in_reading_blocks": True,
            "preserve_formula_box_images_as_undecoded_placeholders": True,
            "infer_table_when_no_markup": False,
            "decode_formula_from_image": False,
            "infer_formula_when_no_math_markup": False,
            "infer_relations_from_text": False,
        },
    }

    return prediction


def normalize_paddleocr_vl_16(
    result: dict[str, Any],
    manifest_task: dict[str, Any],
    manifest_path: Path,
    result_path: Path,
    *,
    known_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    PaddleOCR-VL v1.6 适配器 v1。

    当前执行结果为 Markdown 或 HTML，可能明确包含以下内容。
      - HTML 表格。
      - LaTeX 内联公式或独立公式块。
      - HTML 或 Markdown 图像块。
      - 有序 Markdown 或 HTML 块。

    规范化只使用服务商输出的证据。
      - 复用已有 OCR 结果。
      - 复用已有图像解析结果。
      - 仅在有表格标记时提取表格。
      - 仅在有数学标记时提取公式。
      - 保留已有语义证据，不额外推断语义关系。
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

    raw_markup = (
        result.get("text")
        if isinstance(result.get("text"), str)
        else ""
    )

    tables = extract_tables(raw_markup)
    formulas = extract_formulas(raw_markup)

    # 复用 PP-Structure 已使用的显式有序块解析器。
    # 该解析器读取 HTML 表格、Markdown 或 HTML 图像以及 LaTeX 块，
    # 直接使用已有输出，无需重新理解图像。
    reading_blocks = extract_ppstructure_reading_blocks(raw_markup)

    canonical_text = markdown_to_plain_text(
        raw_markup,
        tables,
    )

    success_like = canonical_status in {
        "SUCCESS",
        "SUCCESS_WITH_WARNINGS",
    }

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

    formula_placeholder_count = sum(
        1
        for block in reading_blocks
        if block.get("kind") == "formula_placeholder"
    )
    image_block_count = sum(
        1
        for block in reading_blocks
        if block.get("kind") == "image"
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
            "adapter": "paddleocr_vl_16_v1",
        },

        "status": canonical_status,
        "raw_status": raw_status,
        "elapsed_seconds": result.get("elapsed_seconds"),

        "text": text_payload(
            canonical_status,
            canonical_text,
            result.get("confidence"),
            raw_content=raw_markup,
            source_format="html_markdown",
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
                "formula_image_placeholder_count": formula_placeholder_count,
                "image_block_count": image_block_count,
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
            "markup_to_plain_text": True,
            "extract_explicit_html_tables": True,
            "extract_explicit_latex_formulas": True,
            "preserve_explicit_images_in_reading_blocks": True,
            "preserve_formula_box_images_as_undecoded_placeholders": True,
            "infer_table_when_no_markup": False,
            "decode_formula_from_image": False,
            "infer_formula_when_no_math_markup": False,
            "infer_relations_from_text": False,
        },
    }

    return prediction
