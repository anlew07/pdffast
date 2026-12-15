"""汇总原生解析证据，生成供质量判定使用的页级清单。"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .evidence_common import NON_TEXT_UNASSESSED, normalize_bbox
from .evidence_diagnostics import render_markdown
from .evidence_regions import (
    build_regions_for_page,
    cluster_unaccounted_words,
    finalize_regions_from_word_accounting,
    table_diagnostics_by_block,
)
from .evidence_sources import (
    auto_remove_noise_occurrences,
    index_logical_tables,
    index_page_structure_validation,
    index_pages,
    index_table_boundaries,
    index_tables_by_page,
    load_json,
    load_snapshot,
    normalized_non_text_index,
    page_table_evidence,
    reading_excluded_noise_regions,
    validate_final_flow_contract,
    validate_inputs,
)
from .evidence_text import (
    account_words,
    index_final_flow_text_evidence,
    index_final_flow_word_ownership,
    index_final_table_bboxes,
)

if TYPE_CHECKING:
    from pdffast.native.text_flow import TextFlowResult


@dataclass(frozen=True)
class EvidenceReport:
    """原生解析内容的去向和来源，供质量判定使用。"""

    data: dict[str, Any]


STAGE = 7
VERSION = "0.3.2"
MANIFEST_SCHEMA_VERSION = "1.2"


def build_manifest(
    profile: dict[str, Any],
    snapshot_meta: dict[str, Any],
    snapshot_pages: dict[int, dict[str, Any]],
    alignment: dict[str, Any],
    structure: dict[str, Any],
    stage5: dict[str, Any],
    noise: dict[str, Any],
    reading: dict[str, Any],
    paragraphs: dict[str, Any],
    normalized: dict[str, Any],
    input_paths: dict[str, str | None],
) -> dict[str, Any]:
    source_file, page_count = validate_inputs(
        snapshot_meta,
        snapshot_pages,
        {
            "profile": profile,
            "alignment": alignment,
            "structure": structure,
            "stage5": stage5,
            "noise": noise,
            "reading": reading,
            "paragraphs": paragraphs,
            "normalized": normalized,
        },
    )

    validate_final_flow_contract(normalized)

    profile_pages = index_pages(profile)
    alignment_pages = index_pages(alignment)
    structure_pages = index_pages(structure)
    validation_pages = index_page_structure_validation(structure)
    reading_pages = index_pages(reading)
    paragraph_pages = index_pages(paragraphs)

    stage5_tables = index_tables_by_page(stage5)
    stage5_logical = index_logical_tables(stage5)
    stage5_boundary = index_table_boundaries(stage5)
    normalized_by_block, normalized_by_table = normalized_non_text_index(normalized)
    noise_occurrences = auto_remove_noise_occurrences(noise)
    stage6_final_evidence = index_final_flow_text_evidence(normalized)
    stage6_final_word_ownership = index_final_flow_word_ownership(normalized)
    final_table_bboxes = index_final_table_bboxes(normalized)

    pages_out: list[dict[str, Any]] = []
    doc_word_counts: Counter[str] = Counter()
    doc_region_status: Counter[str] = Counter()
    doc_region_types: Counter[str] = Counter()
    pages_with_unaccounted_native: list[int] = []
    pages_with_final_flow_accounted: list[int] = []
    pages_with_non_text_unassessed: list[int] = []
    total_primary_regions = 0
    total_overlay_regions = 0

    for page_number in range(1, page_count + 1):
        raw_page = snapshot_pages[page_number]
        profile_page = profile_pages.get(page_number, {})
        alignment_page = alignment_pages.get(page_number, {})
        structure_page = structure_pages.get(page_number, {})
        validation_page = validation_pages.get(page_number, {})
        reading_page = reading_pages.get(page_number, {})
        paragraph_page = paragraph_pages.get(page_number, {})

        table_diag = table_diagnostics_by_block(paragraph_page)
        layout_container_bboxes: list[dict[str, float]] = []
        data_table_bboxes: list[dict[str, float]] = list(final_table_bboxes.get(page_number, []))
        image_bboxes: list[dict[str, float]] = []

        for block in structure_page.get("blocks", []):
            if not isinstance(block, dict):
                continue
            bbox = normalize_bbox(block.get("bbox"))
            if bbox is None:
                continue
            block_type = str(block.get("block_type") or "")
            if block_type == "image":
                image_bboxes.append(bbox)
            if block_type != "table":
                continue
            block_id = str(block.get("block_id") or "")
            classification = str(table_diag.get(block_id, {}).get("classification") or "")
            if classification == "layout_container":
                layout_container_bboxes.append(bbox)


        # 被结构提取过滤掉的原始图片也用于标记词是否位于图片内。
        for image in raw_page.get("images", []) if isinstance(raw_page.get("images"), list) else []:
            if isinstance(image, dict):
                bbox = normalize_bbox(image)
                if bbox is not None:
                    image_bboxes.append(bbox)

        excluded_regions = reading_excluded_noise_regions(reading_page)
        word_records, word_summary = account_words(
            raw_page=raw_page,
            paragraphs=paragraph_page.get("paragraphs", []) if isinstance(paragraph_page.get("paragraphs"), list) else [],
            layout_container_bboxes=layout_container_bboxes,
            data_table_bboxes=data_table_bboxes,
            noise_occurrences=noise_occurrences.get(page_number, []),
            excluded_noise_regions=excluded_regions,
            image_bboxes=image_bboxes,
            stage6_final_evidence=stage6_final_evidence.get(page_number, []),
            stage6_final_word_ownership=stage6_final_word_ownership.get(page_number, {}),
        )

        residual_clusters = cluster_unaccounted_words(
            word_records,
            float(raw_page.get("width", 0.0) or 0.0),
        )

        regions = build_regions_for_page(
            page_number=page_number,
            raw_page=raw_page,
            structure_page=structure_page,
            reading_page=reading_page,
            paragraph_page=paragraph_page,
            normalized_by_block=normalized_by_block,
            normalized_by_table=normalized_by_table,
            stage5_tables=stage5_tables,
            stage5_logical=stage5_logical,
            residual_clusters=residual_clusters,
        )

        finalize_regions_from_word_accounting(regions, word_records)

        region_status_counts = Counter(str(item.get("accounting_status") or "UNKNOWN") for item in regions)
        region_type_counts = Counter(str(item.get("region_type") or "unknown") for item in regions)
        primary_region_count = sum(1 for item in regions if not item.get("overlay"))
        overlay_region_count = sum(1 for item in regions if item.get("overlay"))
        total_primary_regions += primary_region_count
        total_overlay_regions += overlay_region_count

        for key, value in word_summary.items():
            if key.endswith("_word_count") and isinstance(value, int):
                doc_word_counts[key] += value
        doc_region_status.update(region_status_counts)
        doc_region_types.update(region_type_counts)

        if word_summary["unaccounted_native_word_count"] > 0:
            pages_with_unaccounted_native.append(page_number)
        if word_summary["accounted_final_flow_word_count"] > 0:
            pages_with_final_flow_accounted.append(page_number)
        if region_status_counts[NON_TEXT_UNASSESSED] > 0:
            pages_with_non_text_unassessed.append(page_number)

        assignment_diag = paragraph_page.get("assignment_diagnostics", {})
        if not isinstance(assignment_diag, dict):
            assignment_diag = {}

        page_out = {
            "page_number": page_number,
            "page_geometry": {
                "width": raw_page.get("width"),
                "height": raw_page.get("height"),
                "rotation": raw_page.get("rotation", 0),
            },
            "page_profile": {
                key: profile_page.get(key)
                for key in (
                    "primary_type", "native_char_count", "word_count", "image_count",
                    "image_ratio", "largest_image_ratio", "char_in_image_ratio",
                    "native_char_count_outside_images", "vector_object_count", "multi_column",
                    "column_split_support_rows", "column_split_support_ratio",
                    "column_split_vertical_span", "table_candidate_count", "table_detection_status",
                )
                if key in profile_page
            },
            "document_structure": {
                "section_id": alignment_page.get("section_id") or structure_page.get("document_structure", {}).get("section_id"),
                "section_title": alignment_page.get("title") or structure_page.get("document_structure", {}).get("section_title"),
                "zone_type": alignment_page.get("zone_type") or structure_page.get("document_structure", {}).get("zone_type"),
                "boundary_confidence": alignment_page.get("boundary_confidence") or structure_page.get("document_structure", {}).get("boundary_confidence"),
                "match_mode": alignment_page.get("match_mode") or structure_page.get("document_structure", {}).get("match_mode"),
                "complexity_prior": structure_page.get("document_structure", {}).get("complexity_prior"),
            },
            "upstream_status": {
                "stage4_validation": validation_page.get("status"),
                "stage4_error_count": validation_page.get("error_count", 0),
                "stage4_warning_count": validation_page.get("warning_count", 0),
                "stage4_degenerate_candidate_count": len(structure_page.get("degenerate_candidates", [])) if isinstance(structure_page.get("degenerate_candidates"), list) else 0,
                "stage6_reading_status": reading_page.get("status"),
                "stage6_reading_confidence": reading_page.get("confidence"),
                "stage6_reading_ambiguity_count": reading_page.get("ambiguity_count", 0),
                "stage6_invalid_block_count": reading_page.get("invalid_block_count", 0),
                "stage6_paragraph_status": paragraph_page.get("status"),
                "stage6_paragraph_confidence": paragraph_page.get("confidence"),
                "stage6_inherited_reading_risk": paragraph_page.get("inherited_reading_risk", False),
                "stage6_risky_unsupported_empty_text_unit_count": assignment_diag.get("risky_unsupported_empty_text_unit_count", 0),
            },
            "stage5_table_evidence": page_table_evidence(page_number, stage5_boundary, stage5_logical),
            "word_accounting": word_summary,
            "word_records": word_records,
            "region_count": len(regions),
            "primary_region_count": primary_region_count,
            "overlay_region_count": overlay_region_count,
            "region_status_counts": dict(region_status_counts),
            "region_type_counts": dict(region_type_counts),
            "regions": regions,
        }
        pages_out.append(page_out)

    total_valid_words = doc_word_counts["valid_raw_word_count"]
    total_accounted_words = doc_word_counts["accounted_word_count"]

    return {
        "stage": STAGE,
        "name": "native_evidence_manifest",
        "version": VERSION,
        "manifest_schema_version": MANIFEST_SCHEMA_VERSION,
        "source_file": source_file,
        "page_count": page_count,
        "artifact_role": "native_pipeline_final_evidence_manifest",
        "quality_gate_completed": False,
        "pdf_reopened": False,
        "content_repaired": False,
        "final_flow_accounting_completed": True,
        "inputs": input_paths,
        "upstream_versions": {
            "page_scan_version": snapshot_meta.get("page_scan_version"),
            "snapshot_schema_version": snapshot_meta.get("snapshot_schema_version"),
            "profiler_version": profile.get("profiler_version"),
            "section_aligner_version": alignment.get("aligner_version"),
            "stage4_builder_version": structure.get("builder_version"),
            "stage5_version": stage5.get("version"),
            "stage6_pipeline_version": normalized.get("pipeline_version") or paragraphs.get("pipeline_version"),
        },
        "document_context": {
            "structure_mode": alignment.get("structure_mode") or structure.get("structure_mode"),
        },
        "pipeline_integrity_evidence": {
            "stage4_validation": structure.get("validation", {}),
            "stage6_normalized_status": normalized.get("status"),
            "stage6_mapping_integrity": normalized.get("mapping_integrity"),
            "stage6_missing_logical_records": normalized.get("missing_logical_records", []),
            "stage6_partial_source_pages": normalized.get("partial_source_pages", []),
            "stage6_artifact_role": normalized.get("artifact_role"),
            "stage6_table_finalization": normalized.get("stage66_table_finalization", {}),
            "stage6_readable_renderer_mutates_content": (
                normalized.get("text_policy", {}).get("readable_renderer_mutates_content")
                if isinstance(normalized.get("text_policy"), dict)
                else None
            ),
        },
        "summary": {
            "region_count": sum(doc_region_status.values()),
            "primary_region_count": total_primary_regions,
            "overlay_region_count": total_overlay_regions,
            "region_status_counts": dict(doc_region_status),
            "region_type_counts": dict(doc_region_types),
            "valid_raw_word_count": total_valid_words,
            "accounted_word_count": total_accounted_words,
            "accounted_text_word_count": doc_word_counts["accounted_text_word_count"],
            "accounted_table_word_count": doc_word_counts["accounted_table_word_count"],
            "accounted_noise_word_count": doc_word_counts["accounted_noise_word_count"],
            "accounted_final_flow_word_count": doc_word_counts["accounted_final_flow_word_count"],
            "initial_residual_word_count": doc_word_counts["initial_residual_word_count"],
            "unaccounted_native_word_count": doc_word_counts["unaccounted_native_word_count"],
            "unaccounted_native_inside_image_word_count": doc_word_counts["unaccounted_native_inside_image_word_count"],
            "native_word_accounting_ratio": (
                round(total_accounted_words / total_valid_words, 6)
                if total_valid_words else 1.0
            ),
            "pages_with_unaccounted_native_words": pages_with_unaccounted_native,
            "pages_with_final_flow_accounted_words": pages_with_final_flow_accounted,
            "pages_with_non_text_unassessed": pages_with_non_text_unassessed,
            "note": (
                "Stage1 raw evidence may be accounted directly by geometry/provenance or by matching "
                "the Stage6 final machine flow. Only evidence still unaccounted after Stage6 remains unresolved. "
                "These are accounting facts, not Stage8 quality decisions."
            ),
        },
        "pages": pages_out,
        "stage_status": {
            "scope": "stage1_to_stage6_final_evidence_aggregation_and_accounting_only",
            "historical_anomaly_policy": "preserve_provenance_but_final_unresolved_comes_from_stage6_end_state",
            "final_unresolved_policy": "only_evidence_unaccounted_after_stage6_final_flow_is_forwarded_to_stage8",
            "quality_decision": "forbidden",
            "ocr": "forbidden",
            "layout_fallback": "forbidden",
            "pdf_reopen": "forbidden",
            "next_stage": "stage_8_quality_gate_and_routing",
        },
    }


def create_evidence_report(
    *,
    profile_path: Path,
    snapshot_path: Path,
    alignment_path: Path,
    structure_path: Path,
    stage5_path: Path,
    stage6_dir: Path,
    text_flow: TextFlowResult | None = None,
    table_result: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
    snapshot_meta: dict[str, Any] | None = None,
    snapshot_pages: dict[int, dict[str, Any]] | None = None,
    section_alignment: dict[str, Any] | None = None,
    page_structure: dict[str, Any] | None = None,
) -> EvidenceReport:
    """使用内存对象或已有机器产物生成证据清单。"""
    stage6_dir = Path(stage6_dir)
    noise_path = stage6_dir / "noise_candidates.json"
    reading_path = stage6_dir / "reading_order.json"
    paragraphs_path = stage6_dir / "paragraphs.json"
    normalized_path = stage6_dir / "normalized_text_flow.json"

    if (snapshot_meta is None) != (snapshot_pages is None):
        raise ValueError("snapshot_meta and snapshot_pages must be provided together")
    profile = profile if profile is not None else load_json(Path(profile_path))
    if snapshot_meta is None:
        snapshot_meta, snapshot_pages = load_snapshot(Path(snapshot_path))
    alignment = section_alignment if section_alignment is not None else load_json(Path(alignment_path))
    structure = page_structure if page_structure is not None else load_json(Path(structure_path))
    stage5 = table_result if table_result is not None else load_json(Path(stage5_path))
    noise = text_flow.noise if text_flow is not None else load_json(noise_path)
    reading = text_flow.reading_order if text_flow is not None else load_json(reading_path)
    paragraphs = text_flow.paragraphs if text_flow is not None else load_json(paragraphs_path)
    normalized = text_flow.normalized_flow if text_flow is not None else load_json(normalized_path)

    input_paths = {
        "stage1_profile": str(profile_path),
        "stage1_snapshot": None if profile.get("snapshot_file", "") is None else str(snapshot_path),
        "stage3_alignment": str(alignment_path),
        "stage4_structure": str(structure_path),
        "stage5_result": str(stage5_path),
        "stage6_noise": str(noise_path),
        "stage6_reading_order": str(reading_path),
        "stage6_paragraphs": str(paragraphs_path),
        "stage6_normalized_text_flow": str(normalized_path),
    }
    manifest = build_manifest(
        profile=profile,
        snapshot_meta=snapshot_meta,
        snapshot_pages=snapshot_pages,
        alignment=alignment,
        structure=structure,
        stage5=stage5,
        noise=noise,
        reading=reading,
        paragraphs=paragraphs,
        normalized=normalized,
        input_paths=input_paths,
    )

    return EvidenceReport(manifest)


def write_evidence_report(
    report: EvidenceReport, output_dir: Path, *, include_markdown: bool = True, compact: bool = False,
) -> None:
    """写出机器 JSON，并按需生成 Markdown 诊断报告。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "evidence_manifest.json").write_text(
        json.dumps(
            report.data, ensure_ascii=False, indent=None if compact else 2,
            separators=(",", ":") if compact else None,
        ) + "\n",
        encoding="utf-8",
    )
    if include_markdown:
        (output_dir / "evidence_manifest.md").write_text(
            render_markdown(report.data),
            encoding="utf-8",
        )


def run_evidence_manifest(
    *,
    profile_path: Path,
    snapshot_path: Path,
    alignment_path: Path,
    structure_path: Path,
    stage5_path: Path,
    stage6_dir: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """兼容入口，从文件读取输入并写出证据清单和人工诊断报告。"""
    report = create_evidence_report(
        profile_path=profile_path,
        snapshot_path=snapshot_path,
        alignment_path=alignment_path,
        structure_path=structure_path,
        stage5_path=stage5_path,
        stage6_dir=stage6_dir,
    )
    write_evidence_report(report, output_dir)
    return report.data
