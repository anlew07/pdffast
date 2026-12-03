"""依据原生证据判定页面分流，并按几何尺寸评估非文本区域。"""

from __future__ import annotations

from typing import Any


# 页面证据用于分流判定，不汇总为单一质量分。
IMAGE_DOMINANT_LARGEST_RATIO = 0.50
IMAGE_DOMINANT_TOTAL_RATIO = 0.60
ACCOUNTING_RATIO_EPSILON = 1e-9

# 区域面积衡量布局影响，内容类型由后续证据判断。
FULL_PAGE_SCAN_MIN_AREA_RATIO = 0.50
TINY_NON_TEXT_MAX_AREA_RATIO = 0.005
SMALL_NON_TEXT_MAX_AREA_RATIO = 0.03
MEDIUM_NON_TEXT_MAX_AREA_RATIO = 0.10
FRAGMENT_CLUSTER_MIN_COUNT = 3
FRAGMENT_CLUSTER_MAX_TOTAL_AREA_RATIO = 0.02
DECISION_NATIVE_PASS = "NATIVE_PASS"
DECISION_NATIVE_PASS_WITH_NON_TEXT = "NATIVE_PASS_WITH_NON_TEXT"
DECISION_OCR_REQUIRED = "OCR_REQUIRED"
DECISION_LAYOUT_FALLBACK_REQUIRED = "LAYOUT_FALLBACK_REQUIRED"
GATE_HARD_PASS = "HARD_PASS"
GATE_HARD_FALLBACK = "HARD_FALLBACK"
GATE_UNCERTAIN = "UNCERTAIN_NEEDS_PROBE"
REGION_FULL_PAGE_SCAN = "FULL_PAGE_SCAN"
REGION_TINY_FRAGMENT = "TINY_NON_TEXT_FRAGMENT"
REGION_SMALL = "SMALL_NON_TEXT_REGION"
REGION_MEDIUM = "MEDIUM_NON_TEXT_REGION"
REGION_LARGE = "LARGE_NON_TEXT_REGION"
REGION_ACTION_PAGE_OCR = "PAGE_OCR_REQUIRED"
REGION_ACTION_PRESERVE = "PRESERVE_WITH_NATIVE"
REGION_ACTION_REVIEW = "REGION_REVIEW_REQUIRED"


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def add_fact(
    facts: list[dict[str, Any]],
    code: str,
    severity: str,
    observed: Any,
    reason: str,
) -> None:
    facts.append(
        {
            "code": code,
            "severity": severity,
            "observed": observed,
            "reason": reason,
        }
    )


def bbox_geometry(
    bbox: Any,
    page_width: float,
    page_height: float,
) -> dict[str, Any]:
    if not isinstance(bbox, dict) or page_width <= 0 or page_height <= 0:
        return {
            "valid": False,
            "width": 0.0,
            "height": 0.0,
            "width_ratio": 0.0,
            "height_ratio": 0.0,
            "area_ratio": 0.0,
            "center_x_ratio": None,
            "center_y_ratio": None,
        }

    x0 = safe_float(bbox.get("x0"))
    x1 = safe_float(bbox.get("x1"))
    top = safe_float(bbox.get("top"))
    bottom = safe_float(bbox.get("bottom"))
    width = max(0.0, x1 - x0)
    height = max(0.0, bottom - top)
    area = width * height
    page_area = page_width * page_height

    return {
        "valid": width > 0 and height > 0,
        "width": round(width, 4),
        "height": round(height, 4),
        "width_ratio": round(width / page_width, 6),
        "height_ratio": round(height / page_height, 6),
        "area_ratio": round(area / page_area, 6),
        "center_x_ratio": round(((x0 + x1) / 2.0) / page_width, 6),
        "center_y_ratio": round(((top + bottom) / 2.0) / page_height, 6),
    }


def page_observations(page: dict[str, Any]) -> dict[str, Any]:
    profile = page.get("page_profile") or {}
    structure = page.get("document_structure") or {}
    upstream = page.get("upstream_status") or {}
    accounting = page.get("word_accounting") or {}
    region_status = page.get("region_status_counts") or {}

    accounted_text = safe_int(accounting.get("accounted_text_word_count"))
    accounted_table = safe_int(accounting.get("accounted_table_word_count"))
    accounted_final_flow = safe_int(accounting.get("accounted_final_flow_word_count"))

    complexity = structure.get("complexity_prior") or {}

    return {
        "primary_type": str(profile.get("primary_type") or "unknown"),
        "section_id": structure.get("section_id"),
        "zone_type": structure.get("zone_type"),
        "complexity_level": str(complexity.get("level") or "unknown"),
        "useful_native_word_count": accounted_text + accounted_table + accounted_final_flow,
        "accounted_noise_word_count": safe_int(accounting.get("accounted_noise_word_count")),
        "accounted_final_flow_word_count": accounted_final_flow,
        "unaccounted_native_word_count": safe_int(accounting.get("unaccounted_native_word_count")),
        "native_word_accounting_ratio": safe_float(accounting.get("native_word_accounting_ratio"), 0.0),
        "non_text_unassessed_region_count": safe_int(region_status.get("NON_TEXT_UNASSESSED")),
        "unaccounted_table_region_count": safe_int(region_status.get("UNACCOUNTED_TABLE_REGION")),
        "image_count": safe_int(profile.get("image_count")),
        "image_ratio": safe_float(profile.get("image_ratio")),
        "largest_image_ratio": safe_float(profile.get("largest_image_ratio")),
        "char_in_image_ratio": safe_float(profile.get("char_in_image_ratio")),
        "native_char_count": safe_int(profile.get("native_char_count")),
        "native_char_count_outside_images": safe_int(profile.get("native_char_count_outside_images")),
        "multi_column": bool(profile.get("multi_column")),
        "stage4_validation": str(upstream.get("stage4_validation") or "unknown"),
        "stage6_reading_status": str(upstream.get("stage6_reading_status") or "unknown"),
        "stage6_paragraph_status": str(upstream.get("stage6_paragraph_status") or "unknown"),
        "stage6_reading_ambiguity_count": safe_int(upstream.get("stage6_reading_ambiguity_count")),
        "stage6_invalid_block_count": safe_int(upstream.get("stage6_invalid_block_count")),
        "stage6_inherited_reading_risk": bool(upstream.get("stage6_inherited_reading_risk")),
        "stage6_risky_unsupported_empty_text_unit_count": safe_int(upstream.get("stage6_risky_unsupported_empty_text_unit_count")),
        "complexity_is_quality_failure": bool(complexity.get("is_quality_failure")),
        "complexity_reason_code": complexity.get("reason_code"),
    }


def page_quality_gate(page: dict[str, Any]) -> dict[str, Any]:
    page_number = safe_int(page.get("page_number"), -1)
    obs = page_observations(page)

    primary_type = obs["primary_type"]
    image_count = obs["image_count"]
    image_ratio = obs["image_ratio"]
    largest_image_ratio = obs["largest_image_ratio"]
    native_chars_outside_images = obs["native_char_count_outside_images"]
    useful_native_words = obs["useful_native_word_count"]
    accounted_final_flow = obs["accounted_final_flow_word_count"]
    non_text_unassessed = obs["non_text_unassessed_region_count"]
    unresolved_native = obs["unaccounted_native_word_count"]
    unaccounted_table_regions = obs["unaccounted_table_region_count"]
    accounting_ratio = obs["native_word_accounting_ratio"]
    stage4_status = obs["stage4_validation"]
    reading_status = obs["stage6_reading_status"]
    paragraph_status = obs["stage6_paragraph_status"]
    ambiguity_count = obs["stage6_reading_ambiguity_count"]
    invalid_block_count = obs["stage6_invalid_block_count"]
    inherited_reading_risk = obs["stage6_inherited_reading_risk"]
    risky_empty_count = obs["stage6_risky_unsupported_empty_text_unit_count"]
    complexity_level = obs["complexity_level"]
    complexity_is_failure = obs["complexity_is_quality_failure"]

    facts: list[dict[str, Any]] = []

    if primary_type == "scan_like":
        add_fact(facts, "SCAN_LIKE_PAGE", "high", primary_type, "Stage1 将页面判为 scan_like；这表示主要内容可能不在可靠 native 文本层中。")
    elif primary_type == "mixed_image_text":
        add_fact(facts, "MIXED_IMAGE_TEXT_PAGE", "info", primary_type, "页面同时包含 native text 与较明显图像内容，本身不构成失败。")
    elif primary_type == "sparse":
        add_fact(facts, "SPARSE_PAGE", "info", primary_type, "native 内容较稀疏；只作为页面形态信息，不单独触发 fallback。")

    if useful_native_words == 0:
        add_fact(facts, "NO_USEFUL_NATIVE_CONTENT", "high" if primary_type == "scan_like" else "medium", useful_native_words, "最终 native flow 中没有正文、表格或 final-flow 可用 word。")

    image_dominant = largest_image_ratio >= IMAGE_DOMINANT_LARGEST_RATIO or image_ratio >= IMAGE_DOMINANT_TOTAL_RATIO
    if image_dominant:
        add_fact(facts, "IMAGE_DOMINANT", "medium", {"image_ratio": round(image_ratio, 4), "largest_image_ratio": round(largest_image_ratio, 4)}, "图像覆盖占比较高；该事实只辅助 scan-like/OCR 判断，不单独触发整页 OCR。")

    if non_text_unassessed > 0:
        add_fact(facts, "UNASSESSED_NON_TEXT_PRESENT", "low", non_text_unassessed, "Stage7 保留了尚未判断语义价值的非文本区域。")
    if unresolved_native > 0:
        add_fact(facts, "UNACCOUNTED_NATIVE_EVIDENCE", "high", unresolved_native, "Stage1 native word 在 Stage1~6 final flow 后仍无法解释。")
    if unaccounted_table_regions > 0:
        add_fact(facts, "UNACCOUNTED_TABLE_REGION", "high", unaccounted_table_regions, "存在未被最终 flow 正式解释的 table region。")
    if accounting_ratio + ACCOUNTING_RATIO_EPSILON < 1.0:
        add_fact(facts, "INCOMPLETE_NATIVE_ACCOUNTING", "high", round(accounting_ratio, 6), "Stage7 native accounting 未达到完整归账。")
    if stage4_status != "PASS":
        add_fact(facts, "STAGE4_VALIDATION_NOT_PASS", "high", stage4_status, "Stage4 结构构建内部一致性未通过。")
    if reading_status != "resolved":
        add_fact(facts, "STAGE6_READING_NOT_RESOLVED", "high", reading_status, "Stage6 阅读顺序没有达到 resolved。")
    if paragraph_status != "completed":
        add_fact(facts, "STAGE6_PARAGRAPH_NOT_COMPLETED", "high", paragraph_status, "Stage6 段落重建没有达到 completed。")
    if ambiguity_count > 0:
        add_fact(facts, "STAGE6_READING_AMBIGUITY", "medium", ambiguity_count, "Stage6 reading order 仍存在显式 ambiguity。")
    if invalid_block_count > 0:
        add_fact(facts, "STAGE6_INVALID_BLOCKS", "high", invalid_block_count, "Stage6 reading order 中仍存在 invalid block。")
    if inherited_reading_risk:
        add_fact(facts, "INHERITED_READING_RISK", "medium", True, "Stage6 paragraph 继承了上游 reading-order 风险。")
    if risky_empty_count > 0:
        add_fact(facts, "RISKY_UNSUPPORTED_EMPTY_TEXT", "high", risky_empty_count, "存在缺少 Stage1 word 支持的非平凡空 text unit。")
    if accounted_final_flow > 0:
        add_fact(facts, "FINAL_FLOW_RECONCILIATION_USED", "info", accounted_final_flow, "历史 Stage1 raw anomaly 已由 Stage6 final flow 解释；保留 provenance，但不自动判失败。")
    if obs["multi_column"]:
        add_fact(facts, "MULTI_COLUMN_PAGE", "info", True, "页面具有多栏证据；若 Stage6 已 resolved，则不单独触发 fallback。")
    if complexity_level in {"high", "very_high"}:
        add_fact(facts, "HIGH_COMPLEXITY_PRIOR", "info", {"level": complexity_level, "reason_code": obs["complexity_reason_code"]}, "模板/章节先验提示页面复杂，但 complexity prior 本身不是质量失败。")
    if complexity_is_failure:
        add_fact(facts, "UPSTREAM_COMPLEXITY_FAILURE", "high", True, "上游 complexity prior 明确标记为 quality failure。")

    scan_evidence_present = non_text_unassessed > 0 or image_count > 0 or image_dominant
    scan_native_is_weak = useful_native_words == 0 or native_chars_outside_images <= 20 or image_dominant

    if primary_type == "scan_like" and scan_evidence_present and scan_native_is_weak:
        decision = DECISION_OCR_REQUIRED
        route = "ocr"
        route_confidence = "high" if useful_native_words == 0 else "medium"
        reason = "页面被 Stage1 判为 scan_like，且 image/non-text 证据占主导，native final flow 无法代表主要页面内容。"
    else:
        layout_failure = (
            unresolved_native > 0
            or unaccounted_table_regions > 0
            or accounting_ratio + ACCOUNTING_RATIO_EPSILON < 1.0
            or stage4_status != "PASS"
            or reading_status != "resolved"
            or paragraph_status != "completed"
            or ambiguity_count > 0
            or invalid_block_count > 0
            or inherited_reading_risk
            or risky_empty_count > 0
            or complexity_is_failure
        )

        if layout_failure:
            decision = DECISION_LAYOUT_FALLBACK_REQUIRED
            route = "layout_fallback"
            route_confidence = "high" if any([
                unresolved_native > 0,
                unaccounted_table_regions > 0,
                stage4_status != "PASS",
                reading_status != "resolved",
                paragraph_status != "completed",
                invalid_block_count > 0,
                risky_empty_count > 0,
            ]) else "medium"
            reason = "native 内容/结构证据仍存在未闭合或上游结构风险，应交给成熟 layout parser 重新解析。"
        elif non_text_unassessed > 0:
            decision = DECISION_NATIVE_PASS_WITH_NON_TEXT
            route = "native"
            route_confidence = "high"
            reason = "native 正文/表格证据闭合，但仍有未评估的非文本区域；保留 native 结果，不执行整页 fallback。"
        else:
            decision = DECISION_NATIVE_PASS
            route = "native"
            route_confidence = "high"
            reason = "native 内容与结构证据闭合，当前页无需 fallback。"

    if decision in {DECISION_OCR_REQUIRED, DECISION_LAYOUT_FALLBACK_REQUIRED}:
        gate_state = GATE_HARD_FALLBACK
    elif decision == DECISION_NATIVE_PASS_WITH_NON_TEXT:
        gate_state = GATE_UNCERTAIN
    else:
        gate_state = GATE_HARD_PASS

    return {
        "page_number": page_number,
        "decision": decision,
        "route": route,
        "gate_state": gate_state,
        # 兼容已有字段，优先使用下方含义更明确的字段名。
        "confidence": route_confidence,
        "route_confidence": route_confidence,
        "reason": reason,
        "risk_facts": facts,
        "observations": obs,
        "region_followup": "lightweight_probe" if gate_state == GATE_UNCERTAIN else None,
    }


def classify_non_text_region(
    page: dict[str, Any],
    page_result: dict[str, Any],
    region: dict[str, Any],
) -> dict[str, Any]:
    geometry_page = page.get("page_geometry") or {}
    page_width = safe_float(geometry_page.get("width"))
    page_height = safe_float(geometry_page.get("height"))
    geom = bbox_geometry(region.get("bbox"), page_width, page_height)
    area_ratio = safe_float(geom.get("area_ratio"))

    obs = page_result.get("observations") or {}
    primary_type = str(obs.get("primary_type") or "unknown")
    useful_native_words = safe_int(obs.get("useful_native_word_count"))
    page_decision = page_result.get("decision")

    if (
        page_decision == DECISION_OCR_REQUIRED
        and primary_type == "scan_like"
        and useful_native_words == 0
        and area_ratio >= FULL_PAGE_SCAN_MIN_AREA_RATIO
    ):
        classification = REGION_FULL_PAGE_SCAN
        geometry_action = REGION_ACTION_PAGE_OCR
        confidence = "high"
        review_priority = "high"
        rationale = "scan_like 页面无 useful native 内容，且该非文本区域覆盖至少半页；几何证据足以支持整页 OCR。"
    elif area_ratio <= TINY_NON_TEXT_MAX_AREA_RATIO:
        classification = REGION_TINY_FRAGMENT
        geometry_action = REGION_ACTION_PRESERVE
        confidence = "high" if page_result.get("route") == "native" else "medium"
        review_priority = "very_low"
        rationale = "区域面积极小；几何层只降低优先级，不再把它直接宣布为语义安全。"
    elif area_ratio <= SMALL_NON_TEXT_MAX_AREA_RATIO:
        classification = REGION_SMALL
        geometry_action = REGION_ACTION_PRESERVE
        confidence = "medium"
        review_priority = "low"
        rationale = "区域占页较小；几何层只保留 native 主结果，最终是否需要区域 fallback 交给 raster probe。"
    elif area_ratio <= MEDIUM_NON_TEXT_MAX_AREA_RATIO:
        classification = REGION_MEDIUM
        geometry_action = REGION_ACTION_REVIEW
        confidence = "medium"
        review_priority = "medium"
        rationale = "区域占页达到可感知规模；进入 raster probe 判断是否需要 region OCR / layout fallback。"
    else:
        classification = REGION_LARGE
        geometry_action = REGION_ACTION_REVIEW
        confidence = "high" if area_ratio >= 0.15 else "medium"
        review_priority = "high"
        rationale = "区域占页较大；native 主文本不整页回退，但该区域必须进入 raster probe。"

    return {
        "region_id": region.get("region_id"),
        "region_type": region.get("region_type"),
        "source_image_index": region.get("source_image_index"),
        "source_refs": region.get("source_refs") or [],
        "bbox": region.get("bbox"),
        "geometry": geom,
        "classification": classification,
        "geometry_action": geometry_action,
        "action": geometry_action,
        "assessment_confidence": confidence,
        "review_priority": review_priority,
        "assessment_basis": "stage7_geometry_and_upstream_evidence_plus_stage8_raster_probe",
        "content_semantics": "not_claimed_without_parser_or_ocr",
        "rationale": rationale,
    }
