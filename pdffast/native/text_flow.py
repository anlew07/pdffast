"""
原生文本流整理入口。

页面快照和页面结构依次用于噪声识别、恢复阅读顺序、重建段落和判断跨页续接。
规范化文本流汇总逻辑段落、表格恢复结果与图像引用，保留可追溯的原始证据。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._text_flow.cross_page import build_cross_page_paragraph_result
from ._text_flow.diagnostics import write_text_flow_result
from ._text_flow.inputs import load_json, load_snapshot
from ._text_flow.noise import build_noise_result
from ._text_flow.normalized import (
    build_normalized_text_flow_result,
    finalize_native_flow,
)
from ._text_flow.paragraphs import build_paragraph_result
from ._text_flow.reading_order import build_reading_order_result
from ._text_flow.shared import TextFlowResult

__all__ = ["TextFlowResult", "create_text_flow_result", "run_text_flow", "write_text_flow_result"]


def create_text_flow_result(
    *,
    snapshot_path: Path,
    structure_path: Path,
    table_result_path: Path,
    table_result: dict[str, Any] | None = None,
    snapshot_meta: dict[str, Any] | None = None,
    snapshot_pages: dict[int, dict[str, Any]] | None = None,
    page_structure: dict[str, Any] | None = None,
) -> TextFlowResult:
    """用内存证据或指定输入文件计算原生文本流。"""
    if (snapshot_meta is None) != (snapshot_pages is None):
        raise ValueError("snapshot_meta and snapshot_pages must be provided together")
    if snapshot_meta is None:
        snapshot_meta, snapshot_pages = load_snapshot(Path(snapshot_path))
    structure = page_structure if page_structure is not None else load_json(Path(structure_path))
    recovered_tables = table_result if table_result is not None else load_json(Path(table_result_path))

    noise_result = build_noise_result(
        snapshot_meta,
        snapshot_pages,
        structure,
    )
    reading_result = build_reading_order_result(
        structure,
        snapshot_pages,
        noise_result,
    )
    paragraph_result = build_paragraph_result(
        snapshot_pages,
        reading_result,
    )
    cross_page_result = build_cross_page_paragraph_result(
        snapshot_pages,
        reading_result,
        paragraph_result,
    )
    normalized_result = build_normalized_text_flow_result(
        reading_result,
        paragraph_result,
        cross_page_result,
    )
    normalized_result = finalize_native_flow(
        normalized_result,
        recovered_tables,
        snapshot_pages,
        noise_result,
    )

    return TextFlowResult(
        noise=noise_result,
        reading_order=reading_result,
        paragraphs=paragraph_result,
        cross_page_paragraphs=cross_page_result,
        normalized_flow=normalized_result,
    )


def run_text_flow(
    *,
    snapshot_path: Path,
    structure_path: Path,
    table_result_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """从文件计算并保存原生文本流，返回规范化记录。"""
    flow = create_text_flow_result(
        snapshot_path=snapshot_path,
        structure_path=structure_path,
        table_result_path=table_result_path,
    )
    write_text_flow_result(flow, output_dir)
    return flow.normalized_flow
