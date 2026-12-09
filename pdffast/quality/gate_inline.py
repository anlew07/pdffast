"""按几何关系将行内栅格碎片和邻近原生文字组合成局部上下文。"""

from __future__ import annotations

from typing import Any

from .gate_page import (
    REGION_SMALL,
    REGION_TINY_FRAGMENT,
    SMALL_NON_TEXT_MAX_AREA_RATIO,
    safe_float,
    safe_int,
)
from .gate_raster import FINAL_REGION_ACTION_FALLBACK


# 按行聚合微小栅格，减少相邻符号生成的重复回退请求。
INLINE_TEXT_VERTICAL_GAP_PT = 8.0
INLINE_TEXT_HORIZONTAL_GAP_PT = 24.0
INLINE_CONTEXT_PADDING_PT = 8.0
INLINE_CLUSTER_MIN_MEMBERS = 2
INLINE_SINGLETON_MIN_VERTICAL_OVERLAP_RATIO = 0.50
INLINE_SINGLETON_MIN_HORIZONTAL_OVERLAP_RATIO = 0.25
INLINE_SINGLETON_MAX_TIGHT_GAP_PT = 12.0
PDF_IMAGE_EDGE_TOLERANCE_PT = 0.05
INLINE_CONTEXT_COVERAGE_RATIO = 0.95
INLINE_CONTEXT_MAX_COVERED_AREA_RATIO = SMALL_NON_TEXT_MAX_AREA_RATIO


def _bbox_union_dict(bboxes: list[dict[str, Any]]) -> dict[str, float] | None:
    valid = [b for b in bboxes if isinstance(b, dict) and safe_float(b.get("x1")) > safe_float(b.get("x0")) and safe_float(b.get("bottom")) > safe_float(b.get("top"))]
    if not valid:
        return None
    return {
        "x0": min(safe_float(b.get("x0")) for b in valid),
        "top": min(safe_float(b.get("top")) for b in valid),
        "x1": max(safe_float(b.get("x1")) for b in valid),
        "bottom": max(safe_float(b.get("bottom")) for b in valid),
    }


def _interval_gap(a0: float, a1: float, b0: float, b1: float) -> float:
    if a1 < b0:
        return b0 - a1
    if b1 < a0:
        return a0 - b1
    return 0.0


def _clip_expand_bbox(bbox: dict[str, Any], page: dict[str, Any], padding: float) -> dict[str, float]:
    geom = page.get("page_geometry") or {}
    pw = safe_float(geom.get("width"))
    ph = safe_float(geom.get("height"))
    return {
        "x0": round(max(0.0, safe_float(bbox.get("x0")) - padding), 4),
        "top": round(max(0.0, safe_float(bbox.get("top")) - padding), 4),
        "x1": round(min(pw, safe_float(bbox.get("x1")) + padding), 4),
        "bottom": round(min(ph, safe_float(bbox.get("bottom")) + padding), 4),
    }


def _axis_overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _bbox_coverage_ratio(inner: dict[str, Any], outer: dict[str, Any]) -> float:
    ix0 = max(safe_float(inner.get("x0")), safe_float(outer.get("x0")))
    iy0 = max(safe_float(inner.get("top")), safe_float(outer.get("top")))
    ix1 = min(safe_float(inner.get("x1")), safe_float(outer.get("x1")))
    iy1 = min(safe_float(inner.get("bottom")), safe_float(outer.get("bottom")))
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inner_w = max(0.0, safe_float(inner.get("x1")) - safe_float(inner.get("x0")))
    inner_h = max(0.0, safe_float(inner.get("bottom")) - safe_float(inner.get("top")))
    denom = inner_w * inner_h
    return (iw * ih / denom) if denom > 0 else 0.0


def _inline_context_affinity(raster_bbox: dict[str, Any], text_bbox: dict[str, Any]) -> dict[str, Any]:
    rx0 = safe_float(raster_bbox.get("x0")); rx1 = safe_float(raster_bbox.get("x1"))
    rt = safe_float(raster_bbox.get("top")); rb = safe_float(raster_bbox.get("bottom"))
    tx0 = safe_float(text_bbox.get("x0")); tx1 = safe_float(text_bbox.get("x1"))
    tt = safe_float(text_bbox.get("top")); tb = safe_float(text_bbox.get("bottom"))
    rw = max(0.0, rx1 - rx0); rh = max(0.0, rb - rt)
    h_overlap = _axis_overlap(rx0, rx1, tx0, tx1)
    v_overlap = _axis_overlap(rt, rb, tt, tb)
    h_overlap_ratio = h_overlap / rw if rw > 0 else 0.0
    v_overlap_ratio = v_overlap / rh if rh > 0 else 0.0
    hgap = _interval_gap(rx0, rx1, tx0, tx1)
    vgap = _interval_gap(rt, rb, tt, tb)
    tight_adjacent = vgap <= INLINE_SINGLETON_MAX_TIGHT_GAP_PT and hgap <= INLINE_SINGLETON_MAX_TIGHT_GAP_PT
    strong_overlap = (
        v_overlap_ratio >= INLINE_SINGLETON_MIN_VERTICAL_OVERLAP_RATIO
        and (h_overlap_ratio >= INLINE_SINGLETON_MIN_HORIZONTAL_OVERLAP_RATIO or hgap <= INLINE_TEXT_HORIZONTAL_GAP_PT)
    )
    return {
        "eligible": bool(strong_overlap or tight_adjacent),
        "vertical_overlap_ratio": round(v_overlap_ratio, 6),
        "horizontal_overlap_ratio": round(h_overlap_ratio, 6),
        "vertical_gap_pt": round(vgap, 4),
        "horizontal_gap_pt": round(hgap, 4),
        "strong_overlap": bool(strong_overlap),
        "tight_adjacent": bool(tight_adjacent),
    }


def _localized_inline_context_bbox(
    page: dict[str, Any],
    member_bbox: dict[str, Any],
    context_regions: list[dict[str, Any]],
) -> dict[str, float] | None:
    context_union = _bbox_union_dict([(ctx.get("bbox") or {}) for ctx in context_regions])
    if not context_union:
        return None
    # 横向保留原生正文上下文，纵向限制在栅格成员附近，避免单个符号产生大裁图。
    local = {
        "x0": min(safe_float(member_bbox.get("x0")), safe_float(context_union.get("x0"))),
        "top": safe_float(member_bbox.get("top")),
        "x1": max(safe_float(member_bbox.get("x1")), safe_float(context_union.get("x1"))),
        "bottom": safe_float(member_bbox.get("bottom")),
    }
    return _clip_expand_bbox(local, page, INLINE_CONTEXT_PADDING_PT)


def _nearest_accounted_text_context(page: dict[str, Any], tiny_bbox: dict[str, Any]) -> dict[str, Any] | None:
    tx0 = safe_float(tiny_bbox.get("x0")); tx1 = safe_float(tiny_bbox.get("x1"))
    tt = safe_float(tiny_bbox.get("top")); tb = safe_float(tiny_bbox.get("bottom"))
    best: tuple[float, dict[str, Any]] | None = None
    for region in page.get("regions") or []:
        if not isinstance(region, dict):
            continue
        if region.get("region_type") != "text" or region.get("accounting_status") != "ACCOUNTED_TEXT":
            continue
        b = region.get("bbox") or {}
        x0 = safe_float(b.get("x0")); x1 = safe_float(b.get("x1"))
        top = safe_float(b.get("top")); bottom = safe_float(b.get("bottom"))
        if x1 <= x0 or bottom <= top:
            continue
        vgap = _interval_gap(tt, tb, top, bottom)
        hgap = _interval_gap(tx0, tx1, x0, x1)
        if vgap > INLINE_TEXT_VERTICAL_GAP_PT or hgap > INLINE_TEXT_HORIZONTAL_GAP_PT:
            continue
        # 优先选择最近的行或块，并适度降低过大文本容器的优先级。
        score = 2.0 * vgap + hgap + 0.002 * ((x1 - x0) * (bottom - top))
        if best is None or score < best[0]:
            best = (score, region)
    return best[1] if best else None


def _adjoining_image_strips(upper: dict[str, Any], lower: dict[str, Any]) -> bool:
    """匹配 PDF 导出器把一幅栅格切成的等宽、等高水平条带。"""
    a = _bbox_union_dict([upper.get("bbox")])
    b = _bbox_union_dict([lower.get("bbox")])
    if a is None or b is None:
        return False
    height = a["bottom"] - a["top"]
    tolerance = PDF_IMAGE_EDGE_TOLERANCE_PT
    return (
        abs(upper["source_image_index"] - lower["source_image_index"]) == 1
        and 0 < height <= (a["x1"] - a["x0"]) / 3
        and abs(a["x0"] - b["x0"]) <= tolerance
        and abs(a["x1"] - b["x1"]) <= tolerance
        and abs(height - (b["bottom"] - b["top"])) <= tolerance
        and abs(a["bottom"] - b["top"]) <= tolerance
    )


def _image_strip_members(tiny: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    images = sorted(
        (r for r in tiny if r.get("region_type") == "image"
         and isinstance(r.get("source_image_index"), int)),
        key=lambda r: r["source_image_index"],
    )
    members: dict[str, list[dict[str, Any]]] = {}
    run: list[dict[str, Any]] = []
    direction = 0
    for image in images:
        if run:
            if _adjoining_image_strips(run[-1], image):
                step = 1
            elif _adjoining_image_strips(image, run[-1]):
                step = -1
            else:
                step = 0
            if not step or (direction and step != direction):
                run = []
                direction = 0
            else:
                direction = step
        run.append(image)
        if len(run) == 2:
            members[run[0]["region_id"]] = run
        if len(run) >= 2:
            members[image["region_id"]] = run
    return members


def _include_cut_context_words(
    crop: dict[str, float], page: dict[str, Any], contexts: list[dict[str, Any]],
) -> dict[str, float]:
    # 只扩大到这次裁图切中的已归账词边界，不把整个相邻段落卷入 OCR。
    boxes = [crop]
    for word in page.get("word_records") or []:
        bbox = word.get("bbox") or {}
        if word.get("accounting_status") != "ACCOUNTED_TEXT" or not _bbox_coverage_ratio(bbox, crop):
            continue
        if any(_bbox_coverage_ratio(bbox, ctx["bbox"]) >= INLINE_CONTEXT_COVERAGE_RATIO
               for ctx in contexts):
            boxes.append(bbox)
    return _clip_expand_bbox(_bbox_union_dict(boxes), page, 0.0)


def build_inline_raster_clusters(
    page: dict[str, Any],
    assessments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按几何邻近性汇集栅格碎片。单个碎片需要与已归账正文有明显重叠或紧邻关系。"""
    tiny = [a for a in assessments if a.get("classification") == REGION_TINY_FRAGMENT]
    if not tiny:
        return []

    raw_groups: dict[str, dict[str, Any]] = {}
    strips = _image_strip_members(tiny)
    processed = set()
    for item in tiny:
        rid = item.get("region_id")
        if rid in processed:
            continue
        members = strips.get(rid, [item])
        processed.update(m.get("region_id") for m in members)
        b = _bbox_union_dict([m.get("bbox") for m in members])
        if b is None:
            continue
        ctx = _nearest_accounted_text_context(page, b)
        if not ctx:
            continue
        ctx_id = str(ctx.get("region_id") or "")
        if not ctx_id:
            continue
        slot = raw_groups.setdefault(ctx_id, {"context_regions": [ctx], "members": [], "member_evidence": {}})
        for member in sorted(members, key=lambda m: safe_float(m["bbox"]["top"])):
            member_id = member["region_id"]
            evidence = _inline_context_affinity(member["bbox"], ctx["bbox"])
            if len(members) > 1:
                evidence["contiguous_image_strip"] = True
            slot["members"].append(member)
            slot["member_evidence"][member_id] = evidence

    # 同一视觉行的栅格成员可跨相邻原生文本块合并。
    groups = list(raw_groups.values())
    changed = True
    while changed:
        changed = False
        merged: list[dict[str, Any]] = []
        used = [False] * len(groups)
        for i, g in enumerate(groups):
            if used[i]:
                continue
            base = {
                "context_regions": list(g["context_regions"]),
                "members": list(g["members"]),
                "member_evidence": dict(g.get("member_evidence") or {}),
            }
            used[i] = True
            for j in range(i + 1, len(groups)):
                if used[j]:
                    continue
                a_bbox = _bbox_union_dict([m.get("bbox") or {} for m in base["members"]])
                b_bbox = _bbox_union_dict([m.get("bbox") or {} for m in groups[j]["members"]])
                if not a_bbox or not b_bbox:
                    continue
                ac = (safe_float(a_bbox.get("top")) + safe_float(a_bbox.get("bottom"))) / 2.0
                bc = (safe_float(b_bbox.get("top")) + safe_float(b_bbox.get("bottom"))) / 2.0
                hgap = _interval_gap(
                    safe_float(a_bbox.get("x0")), safe_float(a_bbox.get("x1")),
                    safe_float(b_bbox.get("x0")), safe_float(b_bbox.get("x1")),
                )
                if abs(ac - bc) <= 12.0 and hgap <= 180.0:
                    base["members"].extend(groups[j]["members"])
                    base["context_regions"].extend(groups[j]["context_regions"])
                    base["member_evidence"].update(groups[j].get("member_evidence") or {})
                    used[j] = True
                    changed = True
            merged.append(base)
        groups = merged

    clusters: list[dict[str, Any]] = []
    page_number = safe_int(page.get("page_number"), -1)
    seq = 1
    for group in groups:
        members = group["members"]
        if not members:
            continue
        mode = "multi_member_cluster" if len(members) >= INLINE_CLUSTER_MIN_MEMBERS else "singleton_inline_context"
        if len(members) == 1:
            rid = str(members[0].get("region_id") or "")
            evidence = (group.get("member_evidence") or {}).get(rid) or {}
            if not evidence.get("eligible"):
                continue

        member_bbox = _bbox_union_dict([m.get("bbox") or {} for m in members])
        context_regions = []
        seen_ctx: set[str] = set()
        for ctx in group["context_regions"]:
            rid = str(ctx.get("region_id") or "")
            if rid and rid not in seen_ctx:
                seen_ctx.add(rid)
                context_regions.append(ctx)
        if not member_bbox or not context_regions:
            continue
        context_bbox = _localized_inline_context_bbox(page, member_bbox, context_regions)
        if not context_bbox:
            continue
        if any(member.get("region_id") in strips for member in members):
            mode = "contiguous_pdf_image_strips"
            context_bbox = _include_cut_context_words(context_bbox, page, context_regions)
        cluster_id = f"p{page_number:04d}_inline_context_{seq:03d}"
        seq += 1
        reason = (
            "tiny raster 与 accounted native-text 具有稳定邻接/重叠关系；Stage9 应按局部上下文处理，而不是逐 glyph 调用。"
            if mode == "singleton_inline_context"
            else "多个 tiny raster 共享相邻 accounted native-text 上下文；Stage9 应按局部上下文一次处理，而不是逐 glyph 调用。"
        )
        clusters.append({
            "cluster_id": cluster_id,
            "classification": "INLINE_RASTER_CONTEXT",
            "context_mode": mode,
            "action": FINAL_REGION_ACTION_FALLBACK,
            "member_region_ids": [str(m.get("region_id")) for m in members],
            "member_count": len(members),
            "member_union_bbox": member_bbox,
            "context_region_ids": [str(ctx.get("region_id")) for ctx in context_regions],
            "context_bbox": context_bbox,
            "member_context_evidence": group.get("member_evidence") or {},
            "reason": reason,
        })
    return clusters


def covered_by_inline_context(
    page: dict[str, Any],
    item: dict[str, Any],
    inline_contexts: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """查找几乎完整覆盖小区域且引用同一原生文本的行内上下文。"""
    if item.get("classification") not in {REGION_TINY_FRAGMENT, REGION_SMALL}:
        return None
    area_ratio = safe_float((item.get("geometry") or {}).get("area_ratio"))
    if area_ratio > INLINE_CONTEXT_MAX_COVERED_AREA_RATIO:
        return None
    bbox = item.get("bbox") or {}
    nearest = _nearest_accounted_text_context(page, bbox)
    nearest_id = str((nearest or {}).get("region_id") or "")
    if not nearest_id:
        return None
    for context in inline_contexts:
        if str(item.get("region_id") or "") in set(context.get("member_region_ids") or []):
            continue
        if nearest_id not in set(context.get("context_region_ids") or []):
            continue
        coverage = _bbox_coverage_ratio(bbox, context.get("context_bbox") or {})
        if coverage >= INLINE_CONTEXT_COVERAGE_RATIO:
            return {
                "cluster_id": context.get("cluster_id"),
                "coverage_ratio": round(coverage, 6),
                "shared_context_region_id": nearest_id,
            }
    return None
