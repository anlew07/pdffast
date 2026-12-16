"""汇总页面和区域的质量判定，生成回退规划依据。"""

from __future__ import annotations

import json
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from pdffast._json_artifact import write_json_artifact
from pdffast._raster import PageRasterCache

from .evidence import EvidenceReport
from .gate_diagnostics import render_markdown
from .gate_inline import (
    INLINE_CLUSTER_MIN_MEMBERS,
    INLINE_CONTEXT_COVERAGE_RATIO,
    INLINE_CONTEXT_MAX_COVERED_AREA_RATIO,
    INLINE_CONTEXT_PADDING_PT,
    INLINE_SINGLETON_MAX_TIGHT_GAP_PT,
    INLINE_SINGLETON_MIN_HORIZONTAL_OVERLAP_RATIO,
    INLINE_SINGLETON_MIN_VERTICAL_OVERLAP_RATIO,
    INLINE_TEXT_HORIZONTAL_GAP_PT,
    INLINE_TEXT_VERTICAL_GAP_PT,
)
from .gate_page import (
    DECISION_LAYOUT_FALLBACK_REQUIRED,
    DECISION_NATIVE_PASS,
    DECISION_NATIVE_PASS_WITH_NON_TEXT,
    DECISION_OCR_REQUIRED,
    FRAGMENT_CLUSTER_MAX_TOTAL_AREA_RATIO,
    FRAGMENT_CLUSTER_MIN_COUNT,
    FULL_PAGE_SCAN_MIN_AREA_RATIO,
    GATE_UNCERTAIN,
    IMAGE_DOMINANT_LARGEST_RATIO,
    IMAGE_DOMINANT_TOTAL_RATIO,
    MEDIUM_NON_TEXT_MAX_AREA_RATIO,
    REGION_ACTION_PAGE_OCR,
    REGION_ACTION_PRESERVE,
    REGION_FULL_PAGE_SCAN,
    REGION_LARGE,
    REGION_MEDIUM,
    REGION_SMALL,
    REGION_TINY_FRAGMENT,
    SMALL_NON_TEXT_MAX_AREA_RATIO,
    TINY_NON_TEXT_MAX_AREA_RATIO,
    page_quality_gate,
    safe_int,
)
from .gate_raster import (
    AUXILIARY_PHOTO_MAX_TEXT_SCORE,
    AUXILIARY_PHOTO_MIN_ENTROPY,
    AUXILIARY_PHOTO_MIN_SCORE,
    DEFAULT_PROBE_DPI,
    FINAL_REGION_ACTION_FALLBACK,
    MAX_ADAPTIVE_PROBE_DPI,
    MIN_STRUCTURE_LINE_RATIO,
    MIN_TEXT_ROW_BANDS,
    PHOTO_SCORE_THRESHOLD,
    RASTER_AMBIGUOUS_CONTENT,
    RASTER_AUXILIARY_IMAGE,
    RASTER_CONTENT_BEARING,
    RASTER_COVERED_INLINE_CONTEXT,
    RASTER_INLINE_CLUSTER_MEMBER,
    RASTER_LOW_INFORMATION,
    RASTER_SKIPPED_PAGE_OCR,
    STRUCTURE_SCORE_THRESHOLD,
    TEXT_SCORE_THRESHOLD,
    require_probe_dependencies,
)
from .gate_regions import (
    FINAL_REGION_ACTION_COVERED_INLINE_CONTEXT,
    FINAL_REGION_ACTION_DEFER_INLINE_CLUSTER,
    assess_non_text_regions,
)


STAGE8_VERSION = "0.3.2"
QUALITY_GATE_SCHEMA_VERSION = "1.4"


@dataclass(frozen=True)
class QualityReport:
    """质量判定结果，供回退规划和诊断使用。"""

    data: dict[str, Any]


def load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"JSON 顶层必须是对象：{path}")
    return data


def validate_manifest(manifest: dict[str, Any]) -> None:
    if safe_int(manifest.get("stage"), -1) != 7:
        raise ValueError("Stage8 输入必须是 Stage7 evidence manifest。")

    if manifest.get("artifact_role") != "native_pipeline_final_evidence_manifest":
        raise ValueError(
            "Stage8 输入 artifact_role 必须是 "
            "'native_pipeline_final_evidence_manifest'。"
        )

    if manifest.get("final_flow_accounting_completed") is not True:
        raise ValueError("Stage7 final_flow_accounting_completed 必须为 true。")

    if manifest.get("quality_gate_completed") is True:
        raise ValueError("输入不应已经完成 Quality Gate。")

    pages = manifest.get("pages")
    if not isinstance(pages, list):
        raise ValueError("Stage7 manifest 缺少 pages 列表。")

    page_count = safe_int(manifest.get("page_count"), -1)
    if page_count < 0 or page_count != len(pages):
        raise ValueError(
            f"Stage7 page_count 不一致：header={page_count}, pages={len(pages)}"
        )


@contextmanager
def _open_verified_pdf(
    manifest: dict[str, Any], pdf_path: Path, pdfplumber: Any,
) -> Iterator[tuple[Any, dict[str, Any]]]:
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF 不存在：{pdf_path}")
    expected_name = str(manifest.get("source_file") or "")
    if expected_name and pdf_path.name != Path(expected_name).name:
        raise ValueError(
            f"PDF 文件名与 Stage7 source_file 不一致：manifest={expected_name}, pdf={pdf_path.name}"
        )
    with pdfplumber.open(pdf_path) as doc:
        pdf_page_count = len(doc.pages)
        manifest_page_count = safe_int(manifest.get("page_count"), -1)
        if pdf_page_count != manifest_page_count:
            raise ValueError(
                f"PDF 页数与 Stage7 不一致：manifest={manifest_page_count}, pdf={pdf_page_count}"
            )
        yield doc, {
            "path": str(pdf_path),
            "name": pdf_path.name,
            "page_count": pdf_page_count,
            "identity_check": "filename_and_page_count_match_stage7",
        }


def validate_pdf_identity(manifest: dict[str, Any], pdf_path: Path, pdfplumber: Any) -> dict[str, Any]:
    with _open_verified_pdf(manifest, pdf_path, pdfplumber) as (_, identity):
        return identity


def build_quality_gate(
    manifest: dict[str, Any],
    input_path: Path,
    pdf_path: Path | None,
    probe_dpi: int,
    debug_crop_dir: Path | None,
) -> dict[str, Any]:
    validate_manifest(manifest)
    manifest_pages = [page for page in manifest.get("pages", []) if isinstance(page, dict)]

    # 先用清单证据确定页面状态，仅在需要探针时打开 PDF。
    staged: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (page, page_quality_gate(page)) for page in manifest_pages
    ]
    uncertain_count = sum(
        1 for _page, result in staged
        if result.get("gate_state") == GATE_UNCERTAIN
    )

    pdf_identity: dict[str, Any] | None = None
    pdf_doc: Any = None
    ImageFilter: Any = None

    page_results: list[dict[str, Any]] = []
    with ExitStack() as stack:
        if uncertain_count > 0:
            if pdf_path is None:
                raise RuntimeError(
                    f"Stage8 发现 {uncertain_count} 个 UNCERTAIN_NEEDS_PROBE 页面；"
                    "只有这些页面需要 --pdf 做轻量视觉 probe。"
                )
            pdfplumber, ImageFilter = require_probe_dependencies()
            pdf_doc, pdf_identity = stack.enter_context(_open_verified_pdf(manifest, pdf_path, pdfplumber))

        for page, result in staged:
            page_number = safe_int(page.get("page_number"), -1)
            pdf_page = None
            if result.get("gate_state") == GATE_UNCERTAIN:
                if pdf_doc is None:
                    raise RuntimeError("UNCERTAIN page 缺少 PDF probe context。")
                if page_number < 1 or page_number > len(pdf_doc.pages):
                    raise ValueError(f"Stage7 page_number 越界：{page_number}")
                pdf_page = pdf_doc.pages[page_number - 1]

            with closing(PageRasterCache()) as raster_cache:
                result["non_text_assessment"] = assess_non_text_regions(
                    page, result, ImageFilter, pdf_page, probe_dpi, debug_crop_dir, raster_cache,
                )
            nta = result["non_text_assessment"]
            if nta.get("region_fallback_required_region_ids") or nta.get("inline_raster_clusters"):
                result["region_followup"] = "execute_generic_region_fallback_in_stage9"
            elif result.get("decision") == DECISION_NATIVE_PASS_WITH_NON_TEXT:
                result["region_followup"] = "preserve_non_text_with_native"
            page_results.append(result)

    decision_counts = Counter(result["decision"] for result in page_results)
    route_counts = Counter(result["route"] for result in page_results)
    gate_state_counts = Counter(result["gate_state"] for result in page_results)

    pages_by_decision = {
        decision: [item["page_number"] for item in page_results if item["decision"] == decision]
        for decision in (
            DECISION_NATIVE_PASS,
            DECISION_NATIVE_PASS_WITH_NON_TEXT,
            DECISION_OCR_REQUIRED,
            DECISION_LAYOUT_FALLBACK_REQUIRED,
        )
    }

    fallback_pages = pages_by_decision[DECISION_OCR_REQUIRED] + pages_by_decision[DECISION_LAYOUT_FALLBACK_REQUIRED]

    region_class_counts: Counter[str] = Counter()
    region_action_counts: Counter[str] = Counter()
    raster_class_counts: Counter[str] = Counter()
    pages_region_fallback: list[int] = []
    pages_with_fragment_clusters: list[int] = []
    pages_with_inline_clusters: list[int] = []
    raster_probe_completed_count = 0
    raster_probe_skipped_count = 0
    skipped_page_ocr_count = 0
    inline_cluster_member_count = 0
    inline_cluster_count = 0
    inline_cluster_probe_completed_count = 0
    covered_by_inline_context_count = 0

    for page in page_results:
        nta = page.get("non_text_assessment") or {}
        region_class_counts.update(nta.get("classification_counts") or {})
        region_action_counts.update(nta.get("action_counts") or {})
        raster_class_counts.update(nta.get("raster_classification_counts") or {})
        if nta.get("region_fallback_required_region_ids") or nta.get("inline_raster_clusters"):
            pages_region_fallback.append(page["page_number"])
        if nta.get("fragment_cluster_detected"):
            pages_with_fragment_clusters.append(page["page_number"])
        clusters = nta.get("inline_raster_clusters") or []
        covered_by_inline_context_count += len(nta.get("covered_by_inline_context_region_ids") or [])
        if clusters:
            pages_with_inline_clusters.append(page["page_number"])
            inline_cluster_count += len(clusters)
            inline_cluster_member_count += sum(safe_int(c.get("member_count")) for c in clusters)
            inline_cluster_probe_completed_count += sum(1 for c in clusters if (c.get("raster_probe") or {}).get("probe_completed"))
        for region in nta.get("regions") or []:
            probe = region.get("raster_probe") or {}
            if probe.get("probe_completed"):
                raster_probe_completed_count += 1
            elif probe.get("probe_skipped"):
                raster_probe_skipped_count += 1
                if probe.get("classification") == RASTER_SKIPPED_PAGE_OCR:
                    skipped_page_ocr_count += 1

    routed_region_pages = sorted(set(pages_region_fallback))
    document_status = "ROUTING_REQUIRED" if (fallback_pages or routed_region_pages) else "NATIVE_COMPLETE"

    return {
        "stage": 8,
        "name": "quality_gate",
        "version": STAGE8_VERSION,
        "quality_gate_schema_version": QUALITY_GATE_SCHEMA_VERSION,
        "source_file": manifest.get("source_file"),
        "page_count": manifest.get("page_count"),
        "artifact_role": "page_and_region_quality_gate_and_routing_plan",
        "quality_gate_completed": True,
        "scope": "hard_gate_plus_uncertain_only_generic_region_fallback_v3",
        "pdf_reopened": uncertain_count > 0,
        "raster_inspected": raster_probe_completed_count > 0,
        "raster_probe_scope": "uncertain_pages_only",
        "raster_probe_provider": "pdfplumber_plus_pillow_no_ocr",
        "ocr_executed": False,
        "fallback_executed": False,
        "content_repaired": False,
        "input": {
            "stage7_manifest": str(input_path),
            "stage7_version": manifest.get("version"),
            "stage7_schema_version": manifest.get("manifest_schema_version"),
            "stage7_artifact_role": manifest.get("artifact_role"),
            "pdf": pdf_identity,
        },
        "policy": {
            "decisions": [
                DECISION_NATIVE_PASS,
                DECISION_NATIVE_PASS_WITH_NON_TEXT,
                DECISION_OCR_REQUIRED,
                DECISION_LAYOUT_FALLBACK_REQUIRED,
            ],
            "geometry_region_classifications": [
                REGION_FULL_PAGE_SCAN,
                REGION_TINY_FRAGMENT,
                REGION_SMALL,
                REGION_MEDIUM,
                REGION_LARGE,
            ],
            "raster_probe_classifications": [
                RASTER_LOW_INFORMATION,
                RASTER_AUXILIARY_IMAGE,
                RASTER_CONTENT_BEARING,
                RASTER_AMBIGUOUS_CONTENT,
                RASTER_INLINE_CLUSTER_MEMBER,
                RASTER_COVERED_INLINE_CONTEXT,
                RASTER_SKIPPED_PAGE_OCR,
            ],
            "final_region_actions": [
                REGION_ACTION_PAGE_OCR,
                REGION_ACTION_PRESERVE,
                FINAL_REGION_ACTION_FALLBACK,
                FINAL_REGION_ACTION_DEFER_INLINE_CLUSTER,
                FINAL_REGION_ACTION_COVERED_INLINE_CONTEXT,
            ],
            "principles": [
                "Stage8 judges final page usability; it does not redo Stage7 accounting.",
                "NON_TEXT_UNASSESSED alone never triggers whole-page OCR.",
                "scan_like + weak native content + dominant non-text evidence routes to OCR.",
                "native/structure integrity failures route to layout fallback.",
                "ACCOUNTED_FINAL_FLOW is provenance, not an automatic quality failure.",
                "complexity prior is context, not a failure unless upstream explicitly marks it as such.",
                "Hard PASS and hard FALLBACK are decided only from Stage1~7 evidence; they never need the visual probe.",
                "Only UNCERTAIN_NEEDS_PROBE pages are rendered locally; this avoids probing pages whose route is already known.",
                "Geometry is a triage signal only; small regions are not declared safe by size alone.",
                "Lightweight probe reuses pdfplumber + Pillow visual features only; it does not OCR, recognize text, call a parser, or claim semantic truth.",
                "Raster text/structure/photo scores are non-binding hints; Stage8 does not choose OCR vs layout vs vision parser.",
                "Only low-information or clear continuous-tone auxiliary images may be preserved directly; otherwise uncertain/content-bearing regions become generic Stage9 fallback candidates.",
                "Tiny raster fragments use generic accounted-text adjacency/overlap evidence to form inline contexts; singleton contexts are allowed only when spatial evidence is strong.",
                "A small standalone raster already covered by the same inline text context is suppressed from duplicate Stage9 fallback.",
                "Native page routing and whole-page content completeness are separate concepts.",
            ],
            "thresholds": {
                "image_dominant_largest_ratio": IMAGE_DOMINANT_LARGEST_RATIO,
                "image_dominant_total_ratio": IMAGE_DOMINANT_TOTAL_RATIO,
                "full_page_scan_min_region_area_ratio": FULL_PAGE_SCAN_MIN_AREA_RATIO,
                "tiny_non_text_max_area_ratio": TINY_NON_TEXT_MAX_AREA_RATIO,
                "small_non_text_max_area_ratio": SMALL_NON_TEXT_MAX_AREA_RATIO,
                "medium_non_text_max_area_ratio": MEDIUM_NON_TEXT_MAX_AREA_RATIO,
                "fragment_cluster_min_count": FRAGMENT_CLUSTER_MIN_COUNT,
                "fragment_cluster_max_total_area_ratio": FRAGMENT_CLUSTER_MAX_TOTAL_AREA_RATIO,
                "probe_dpi": probe_dpi,
                "max_adaptive_probe_dpi": MAX_ADAPTIVE_PROBE_DPI,
                "text_score_threshold": TEXT_SCORE_THRESHOLD,
                "structure_score_threshold": STRUCTURE_SCORE_THRESHOLD,
                "photo_score_threshold": PHOTO_SCORE_THRESHOLD,
                "auxiliary_photo_min_score": AUXILIARY_PHOTO_MIN_SCORE,
                "auxiliary_photo_min_entropy": AUXILIARY_PHOTO_MIN_ENTROPY,
                "auxiliary_photo_max_text_score": AUXILIARY_PHOTO_MAX_TEXT_SCORE,
                "min_text_row_bands": MIN_TEXT_ROW_BANDS,
                "min_structure_line_ratio": MIN_STRUCTURE_LINE_RATIO,
                "inline_text_vertical_gap_pt": INLINE_TEXT_VERTICAL_GAP_PT,
                "inline_text_horizontal_gap_pt": INLINE_TEXT_HORIZONTAL_GAP_PT,
                "inline_context_padding_pt": INLINE_CONTEXT_PADDING_PT,
                "inline_cluster_min_members": INLINE_CLUSTER_MIN_MEMBERS,
                "inline_singleton_min_vertical_overlap_ratio": INLINE_SINGLETON_MIN_VERTICAL_OVERLAP_RATIO,
                "inline_singleton_min_horizontal_overlap_ratio": INLINE_SINGLETON_MIN_HORIZONTAL_OVERLAP_RATIO,
                "inline_singleton_max_tight_gap_pt": INLINE_SINGLETON_MAX_TIGHT_GAP_PT,
                "inline_context_coverage_ratio": INLINE_CONTEXT_COVERAGE_RATIO,
                "inline_context_max_covered_area_ratio": INLINE_CONTEXT_MAX_COVERED_AREA_RATIO,
            },
        },
        "summary": {
            "decision_counts": dict(decision_counts),
            "route_counts": dict(route_counts),
            "gate_state_counts": dict(gate_state_counts),
            "pages_by_decision": pages_by_decision,
            "fallback_required_page_count": len(fallback_pages),
            "fallback_required_pages": sorted(fallback_pages),
            "non_text_region_count": sum(region_class_counts.values()),
            "geometry_region_classification_counts": dict(region_class_counts),
            "raster_probe_classification_counts": dict(raster_class_counts),
            "final_region_action_counts": dict(region_action_counts),
            "raster_probe_completed_region_count": raster_probe_completed_count,
            "raster_probe_skipped_region_count": raster_probe_skipped_count,
            "raster_probe_skipped_page_ocr_region_count": skipped_page_ocr_count,
            "region_fallback_required_page_count": len(pages_region_fallback),
            "region_fallback_required_pages": sorted(set(pages_region_fallback)),
            "inline_raster_cluster_count": inline_cluster_count,
            "inline_raster_cluster_member_count": inline_cluster_member_count,
            "inline_raster_cluster_probe_completed_count": inline_cluster_probe_completed_count,
            "covered_by_inline_context_region_count": covered_by_inline_context_count,
            "inline_raster_cluster_page_count": len(set(pages_with_inline_clusters)),
            "inline_raster_cluster_pages": sorted(set(pages_with_inline_clusters)),
            "fragment_cluster_page_count": len(pages_with_fragment_clusters),
            "fragment_cluster_pages": sorted(pages_with_fragment_clusters),
            "document_status": document_status,
            "note": (
                "Stage8 v0.3.2 keeps HARD_PASS / HARD_FALLBACK / UNCERTAIN_NEEDS_PROBE and generic preserve/fallback routing. "
                "Tiny rasters form generic inline contexts from spatial evidence, including strong singleton contexts; small regions already covered by the same context are deduplicated before Stage9."
            ),
        },
        "pages": page_results,
    }


def evaluate_evidence_report(
    evidence_report: EvidenceReport,
    *,
    manifest_path: Path,
    pdf_path: Path | None,
    output_dir: Path,
    probe_dpi: int = DEFAULT_PROBE_DPI,
    save_probe_crops: bool = False,
) -> QualityReport:
    """直接使用内存中的证据清单执行质量判定。"""
    if probe_dpi < 96 or probe_dpi > 400:
        raise ValueError("--probe-dpi 建议范围为 96~400。")

    manifest_path = Path(manifest_path)
    resolved_pdf = Path(pdf_path) if pdf_path is not None else None
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    debug_crop_dir = output_dir / "probe_crops" if save_probe_crops else None
    result = build_quality_gate(
        evidence_report.data,
        manifest_path,
        resolved_pdf,
        probe_dpi,
        debug_crop_dir,
    )
    return QualityReport(result)


def create_quality_report(
    *,
    manifest_path: Path,
    pdf_path: Path | None,
    output_dir: Path,
    probe_dpi: int = DEFAULT_PROBE_DPI,
    save_probe_crops: bool = False,
) -> QualityReport:
    """从已有的证据清单 JSON 创建质量判定结果。"""
    if probe_dpi < 96 or probe_dpi > 400:
        raise ValueError("--probe-dpi 建议范围为 96~400。")
    return evaluate_evidence_report(
        EvidenceReport(load_json(Path(manifest_path))),
        manifest_path=manifest_path,
        pdf_path=pdf_path,
        output_dir=output_dir,
        probe_dpi=probe_dpi,
        save_probe_crops=save_probe_crops,
    )


def write_quality_report(report: QualityReport, output_dir: Path, *, include_markdown: bool = True) -> str:
    """写出机器 JSON，并按需生成 Markdown 诊断报告。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    digest = write_json_artifact(output_dir / "quality_gate.json", report.data)
    if include_markdown:
        (output_dir / "quality_gate.md").write_text(
            render_markdown(report.data),
            encoding="utf-8",
        )
    return digest


def run_quality_gate(
    *,
    manifest_path: Path,
    pdf_path: Path | None,
    output_dir: Path,
    probe_dpi: int = DEFAULT_PROBE_DPI,
    save_probe_crops: bool = False,
) -> dict[str, Any]:
    """兼容入口，从文件读取证据并写出质量判定和人工诊断报告。"""
    report = create_quality_report(
        manifest_path=manifest_path,
        pdf_path=pdf_path,
        output_dir=output_dir,
        probe_dpi=probe_dpi,
        save_probe_crops=save_probe_crops,
    )
    write_quality_report(report, output_dir)
    return report.data
