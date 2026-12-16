"""合并区域几何、栅格探针和行内上下文的判定结果。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from pdffast._raster import PageRasterCache

from .gate_inline import build_inline_raster_clusters, covered_by_inline_context
from .gate_page import (
    DECISION_LAYOUT_FALLBACK_REQUIRED,
    DECISION_OCR_REQUIRED,
    FRAGMENT_CLUSTER_MAX_TOTAL_AREA_RATIO,
    FRAGMENT_CLUSTER_MIN_COUNT,
    GATE_UNCERTAIN,
    REGION_ACTION_PAGE_OCR,
    REGION_ACTION_PRESERVE,
    REGION_TINY_FRAGMENT,
    classify_non_text_region,
    safe_float,
)
from .gate_raster import (
    FINAL_REGION_ACTION_FALLBACK,
    RASTER_COVERED_INLINE_CONTEXT,
    RASTER_INLINE_CLUSTER_MEMBER,
    RASTER_SKIPPED_PAGE_OCR,
    raster_probe_inline_cluster,
    raster_probe_region,
)


FINAL_REGION_ACTION_DEFER_INLINE_CLUSTER = "DEFER_TO_INLINE_RASTER_CONTEXT"
FINAL_REGION_ACTION_COVERED_INLINE_CONTEXT = "COVERED_BY_INLINE_RASTER_CONTEXT"


def assess_non_text_regions(
    page: dict[str, Any],
    page_result: dict[str, Any],
    ImageFilter: Any,
    pdf_page: Any,
    probe_dpi: int,
    debug_crop_dir: Path | None,
    raster_cache: PageRasterCache | None = None,
) -> dict[str, Any]:
    candidates = [
        region
        for region in page.get("regions", [])
        if isinstance(region, dict)
        and region.get("accounting_status") == "NON_TEXT_UNASSESSED"
    ]

    assessments = [
        classify_non_text_region(page, page_result, region)
        for region in candidates
    ]

    tiny = [item for item in assessments if item.get("classification") == REGION_TINY_FRAGMENT]
    tiny_total_area = sum(safe_float((item.get("geometry") or {}).get("area_ratio")) for item in tiny)
    fragment_cluster = (
        len(tiny) >= FRAGMENT_CLUSTER_MIN_COUNT
        and tiny_total_area <= FRAGMENT_CLUSTER_MAX_TOTAL_AREA_RATIO
    )

    inline_clusters = build_inline_raster_clusters(page, assessments)
    if len(candidates) + len(inline_clusters) <= 1:
        raster_cache = None
    member_to_cluster: dict[str, str] = {}
    for cluster in inline_clusters:
        for rid in cluster.get("member_region_ids") or []:
            member_to_cluster[str(rid)] = str(cluster.get("cluster_id"))

    for item in assessments:
        rid = str(item.get("region_id") or "")
        item["fragment_cluster_member"] = item.get("classification") == REGION_TINY_FRAGMENT and fragment_cluster
        item["inline_cluster_id"] = member_to_cluster.get(rid)
        item["covered_by_inline_context"] = (
            None if item.get("inline_cluster_id") else covered_by_inline_context(page, item, inline_clusters)
        )

    source_by_id = {region.get("region_id"): region for region in candidates}

    for item in assessments:
        source_region = source_by_id.get(item.get("region_id")) or {}
        cluster_id = item.get("inline_cluster_id")
        covered_context = item.get("covered_by_inline_context")
        if page_result.get("gate_state") == GATE_UNCERTAIN and cluster_id:
            probe = {
                "probe_completed": False,
                "probe_skipped": True,
                "skip_reason": "inline_cluster_member_uses_context_probe",
                "classification": RASTER_INLINE_CLUSTER_MEMBER,
                "final_action": FINAL_REGION_ACTION_DEFER_INLINE_CLUSTER,
                "probe_confidence": "high",
                "metrics": {},
                "probe_hints": {},
                "reason": f"该 tiny raster 已并入 {cluster_id}；不单独做视觉判定/Stage9 调用。",
            }
        elif page_result.get("gate_state") == GATE_UNCERTAIN and covered_context:
            probe = {
                "probe_completed": False,
                "probe_skipped": True,
                "skip_reason": "standalone_region_covered_by_inline_context",
                "classification": RASTER_COVERED_INLINE_CONTEXT,
                "final_action": FINAL_REGION_ACTION_COVERED_INLINE_CONTEXT,
                "probe_confidence": "high",
                "metrics": {},
                "probe_hints": {},
                "reason": (
                    f"该小区域已被 {covered_context.get('cluster_id')} 的局部上下文覆盖，"
                    "且共享同一 accounted-text context；Stage9 不重复处理。"
                ),
                "coverage": covered_context,
            }
        elif page_result.get("gate_state") == GATE_UNCERTAIN:
            probe = raster_probe_region(
                ImageFilter,
                pdf_page,
                page,
                source_region,
                item,
                probe_dpi,
                debug_crop_dir,
                raster_cache,
            )
        else:
            final_action = REGION_ACTION_PAGE_OCR if item.get("geometry_action") == REGION_ACTION_PAGE_OCR else item.get("geometry_action")
            probe = {
                "probe_completed": False,
                "probe_skipped": True,
                "skip_reason": "gate_state_not_uncertain",
                "classification": RASTER_SKIPPED_PAGE_OCR if final_action == REGION_ACTION_PAGE_OCR else "SKIPPED_NOT_NEEDED",
                "final_action": final_action,
                "probe_confidence": page_result.get("route_confidence"),
                "metrics": {},
                "probe_hints": {},
                "reason": "页面已经由硬证据完成路由；lightweight probe 仅用于 UNCERTAIN_NEEDS_PROBE。",
            }
        item["raster_probe"] = probe
        item["action"] = probe.get("final_action") or item.get("geometry_action")
        item["content_semantics"] = "not_semantically_classified_stage8"

    if page_result.get("gate_state") == GATE_UNCERTAIN:
        for cluster in inline_clusters:
            cluster["raster_probe"] = raster_probe_inline_cluster(
                ImageFilter,
                pdf_page,
                page,
                cluster,
                probe_dpi,
                debug_crop_dir,
                raster_cache,
            )

    class_counts = Counter(item["classification"] for item in assessments)
    geometry_action_counts = Counter(item["geometry_action"] for item in assessments)
    final_action_counts = Counter(item["action"] for item in assessments)
    raster_class_counts = Counter(
        (item.get("raster_probe") or {}).get("classification")
        for item in assessments
        if (item.get("raster_probe") or {}).get("classification")
    )

    region_fallback_ids = [item["region_id"] for item in assessments if item["action"] == FINAL_REGION_ACTION_FALLBACK]
    inline_deferred_ids = [item["region_id"] for item in assessments if item["action"] == FINAL_REGION_ACTION_DEFER_INLINE_CLUSTER]
    covered_inline_ids = [item["region_id"] for item in assessments if item["action"] == FINAL_REGION_ACTION_COVERED_INLINE_CONTEXT]
    page_ocr_ids = [item["region_id"] for item in assessments if item["action"] == REGION_ACTION_PAGE_OCR]
    preserve_ids = [item["region_id"] for item in assessments if item["action"] == REGION_ACTION_PRESERVE]

    if page_result.get("decision") == DECISION_OCR_REQUIRED:
        completeness = "NATIVE_INCOMPLETE_PAGE_OCR_REQUIRED"
    elif page_result.get("decision") == DECISION_LAYOUT_FALLBACK_REQUIRED:
        completeness = "NATIVE_STRUCTURE_UNRELIABLE"
    elif region_fallback_ids or inline_clusters:
        completeness = "NATIVE_TEXT_COMPLETE_REGION_FALLBACK_REQUIRED"
    elif assessments:
        completeness = "NATIVE_TEXT_COMPLETE_NON_TEXT_RASTER_ASSESSED"
    else:
        completeness = "NATIVE_CONTENT_COMPLETE_FOR_AVAILABLE_EVIDENCE"

    return {
        "assessment_completed": True,
        "assessment_scope": "hard_gate_then_uncertain_only_probe_generic_region_fallback_v3",
        "region_count": len(assessments),
        "classification_counts": dict(class_counts),
        "geometry_action_counts": dict(geometry_action_counts),
        "raster_classification_counts": dict(raster_class_counts),
        "action_counts": dict(final_action_counts),
        "fragment_cluster_detected": fragment_cluster,
        "fragment_cluster_tiny_region_count": len(tiny) if fragment_cluster else 0,
        "fragment_cluster_total_area_ratio": round(tiny_total_area, 6) if fragment_cluster else 0.0,
        "inline_raster_cluster_count": len(inline_clusters),
        "inline_raster_clusters": inline_clusters,
        "inline_raster_cluster_member_region_ids": inline_deferred_ids,
        "covered_by_inline_context_region_ids": covered_inline_ids,
        "preserve_region_ids": preserve_ids,
        "region_fallback_required_region_ids": region_fallback_ids,
        "page_ocr_region_ids": page_ocr_ids,
        "content_completeness": completeness,
        "regions": assessments,
    }
