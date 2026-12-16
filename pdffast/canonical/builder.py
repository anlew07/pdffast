"""PDFFast Core 的规范文档构建入口。"""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable, Mapping

from pdffast.structure_reconciliation.anchor_admission import DocumentAnchorAdmissionDecision
from pdffast.structure_reconciliation.coverage import DocumentCoverageResult

from ._assembly import assemble_document
from .document_units import with_document_units


def canonical_digest(document: dict[str, Any]) -> str:
    """对规范文档内容计算摘要，供渲染和验收核对同一份输入。"""
    content = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(content.encode("utf-8")).hexdigest()


def build_document(
    native_flow: Path,
    quality_gate: Path,
    provider_plan: Path,
    selected_index: Path,
    selected_dir: Path,
    *,
    document_units: Iterable[DocumentCoverageResult] = (),
    admissions: Iterable[DocumentAnchorAdmissionDecision] = (),
    selected_index_data: Mapping[str, Any] | None = None,
    selected_predictions: Iterable[Mapping[str, Any]] | None = None,
    native_flow_data: Mapping[str, Any] | None = None,
    quality_data: Mapping[str, Any] | None = None,
    plan_data: Mapping[str, Any] | None = None,
    written_sha256: Mapping[Path, str] | None = None,
    compact_fallback_content: bool = False,
) -> dict[str, Any]:
    """从原生解析与回退处理产物构建规范文档。"""
    base = assemble_document(
        Path(native_flow),
        Path(quality_gate),
        Path(provider_plan),
        Path(selected_index),
        Path(selected_dir),
        selected_index_data=selected_index_data,
        selected_predictions=selected_predictions,
        native_flow_data=native_flow_data,
        quality_data=quality_data,
        plan_data=plan_data,
        written_sha256=written_sha256,
        compact_fallback_content=compact_fallback_content,
    )
    return with_document_units(base, document_units, admissions)
