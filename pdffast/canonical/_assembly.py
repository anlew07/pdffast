"""从原生记录和已选回退结果组装规范文档。"""

from __future__ import annotations

import copy
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping

from ._inputs import load_json, load_selection, sha256_artifact_data, sha256_file, validate_inputs
from .records import bbox_area, bbox_close, bbox_intersection_area, finite_bbox, record_bbox_on_page, record_is_contained_on_page, record_pages

# 产物保留现有的格式标识，供已发布的读取器识别。
ARTIFACT_STAGE = 10
ARTIFACT_SUBSTAGE = "10.1"
VERSION = "0.1.6"
SCHEMA_VERSION = "1.1"
ARTIFACT_ROLE = "canonical_document_with_native_and_fallback_provenance"


def safe_list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def compact_canonical(canonical: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(canonical, dict):
        return None
    out = {
        "schema_version": canonical.get("schema_version"),
        "version": canonical.get("version"),
        "status": canonical.get("status"),
        "provider": copy.deepcopy(canonical.get("provider")),
        "elapsed_seconds": canonical.get("elapsed_seconds"),
        "text": copy.deepcopy(canonical.get("text")),
        "tables": copy.deepcopy(canonical.get("tables")),
        "formulas": copy.deepcopy(canonical.get("formulas")),
        "reading_blocks": copy.deepcopy(canonical.get("reading_blocks")),
        "spatial_text": copy.deepcopy(canonical.get("spatial_text")),
        "relations": copy.deepcopy(canonical.get("relations")),
        "diagnostics": copy.deepcopy(canonical.get("diagnostics")),
        "warnings": copy.deepcopy(canonical.get("warnings")),
        "exception": copy.deepcopy(canonical.get("exception")),
        "normalization_policy": copy.deepcopy(canonical.get("normalization_policy")),
    }
    # 坐标不可用时保留识别文本，避免把非有限值写入规范 JSON。
    spatial = out.get("spatial_text")
    if isinstance(spatial, dict):
        for item in safe_list(spatial.get("items")):
            if isinstance(item, dict):
                for key in ("bbox", "relative_bbox"):
                    if key in item and finite_bbox(item[key]) is None:
                        del item[key]
    return out


def build_qg_region_index(qg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for page in safe_list(qg.get("pages")):
        pn = int(page.get("page_number"))
        assessment = page.get("non_text_assessment") or {}
        for reg in safe_list(assessment.get("regions")):
            rid = str(reg.get("region_id") or "")
            if not rid:
                continue
            if rid in out:
                raise ValueError(f"Quality Gate region_id 重复：{rid}")
            item = copy.deepcopy(reg)
            item["page_number"] = pn
            out[rid] = item
    return out


def build_record_index(native: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[int, list[str]]]:
    records = copy.deepcopy(safe_list(native.get("records")))
    by_id: dict[str, dict[str, Any]] = {}
    by_page: dict[int, list[str]] = defaultdict(list)
    for i, rec in enumerate(records):
        rid = str(rec.get("record_id") or "")
        if not rid or rid in by_id:
            raise ValueError(f"native record_id 缺失或重复：{rid}")
        rec["stage10_record_index"] = i
        rec["stage10_resolution"] = {
            "mode": "NATIVE",
            "render_policy": "USE_NATIVE_RECORD",
            "fallback_task_ids": [],
        }
        by_id[rid] = rec
        for pn in record_pages(rec):
            by_page[pn].append(rid)
    return records, by_id, by_page


def qg_region_expected_record_types(qg_region: dict[str, Any]) -> set[str]:
    """返回可作为此回退区域锚点的原生非文本记录类型。

    质量判定根据 NON_TEXT_UNASSESSED 证据创建区域回退。
    该证据通常来自图像、矢量或未来新增的其他非文本块。
    映射排除 table_ref，
    以免纯文本区域 OCR 替换已经恢复的原生表格。
    """
    region_type = str(qg_region.get("region_type") or "").strip().lower()
    if region_type:
        candidate = f"{region_type}_ref"
        if candidate != "table_ref":
            return {candidate}
    return {"image_ref", "vector_ref", "object_ref", "unknown_ref"}


def map_qg_region_to_native_record(
    region_id: str,
    qg_region: dict[str, Any],
    by_id: dict[str, dict[str, Any]],
    by_page: dict[int, list[str]],
    allowed_record_types: set[str] | None = None,
) -> str:
    pn = int(qg_region["page_number"])
    source_refs = [str(x) for x in safe_list(qg_region.get("source_refs"))]
    block_ids = [x.split("stage4:block:", 1)[1] for x in source_refs if x.startswith("stage4:block:")]

    expected_types = qg_region_expected_record_types(qg_region)
    if allowed_record_types is not None:
        expected_types &= set(allowed_record_types)
    if not expected_types:
        raise ValueError(
            f"region -> native non-text ref 类型不匹配：region={region_id} "
            f"region_type={qg_region.get('region_type')} allowed={sorted(allowed_record_types or [])}"
        )

    # 优先依据质量证据与判定中保留的原始页面结构块 ID 定位。
    candidates: list[str] = []
    for rec_id in by_page.get(pn, []):
        rec = by_id[rec_id]
        if str(rec.get("record_type") or "") not in expected_types:
            continue
        if rec.get("source_block_id") in block_ids or rec.get("block_id") in block_ids:
            candidates.append(rec_id)

    # 旧版记录或未生成原生记录的来源对象使用保守的几何匹配。
    # 要求边界框近似一致，有歧义时匹配失败，避免按最近距离猜测。
    if not candidates:
        target_bbox = qg_region.get("bbox")
        for rec_id in by_page.get(pn, []):
            rec = by_id[rec_id]
            if str(rec.get("record_type") or "") not in expected_types:
                continue
            if bbox_close(record_bbox_on_page(rec, pn), target_bbox):
                candidates.append(rec_id)

    # block_id 和 source_block_id 可能指向同一记录，需去重。
    candidates = list(dict.fromkeys(candidates))
    if len(candidates) != 1:
        raise ValueError(
            "region -> native non-text ref 映射必须唯一："
            f"region={region_id} region_type={qg_region.get('region_type')} "
            f"expected_types={sorted(expected_types)} candidates={candidates}"
        )
    return candidates[0]


def region_can_be_detached_overlay(qg_region: dict[str, Any]) -> bool:
    """仅当质量证据明确将该非文本对象留在原生文本流之外时返回 True。

    页面结构和原生文本流确定记录布局后，质量证据仍可能纳入源文件
    中尚未建立原生引用的视觉对象。
    这种区域即使没有可挂载的原生 ``*_ref`` 记录，也可进行回退 OCR。
    构建规范文档时应将其作为明确的页内补充内容保留，
    避免猜测原生锚点或丢弃识别结果。

    排除已恢复的表格、文本和原生残留内容的补充项。
    """
    region_type = str(qg_region.get("region_type") or "").strip().lower()
    if region_type in {"", "text", "table", "native_residual"}:
        return False

    refs = [str(x) for x in safe_list(qg_region.get("source_refs"))]
    # 质量判定 v0.3.2 保留 source_refs，未传递质量证据中的 region_origin。
    # 因此，可根据这些来源前缀稳定地判断该区域
    # 是否从未生成过原生文本流记录。
    return any(
        ref.startswith("stage1:image:")
        or ref.startswith("stage1:vector:")
        or ref.startswith("stage4:degenerate:")
        for ref in refs
    ) and not any(ref.startswith("stage4:block:") for ref in refs)


def assemble_document(
    native_path: Path,
    qg_path: Path,
    plan_path: Path,
    selected_index_path: Path,
    selected_dir: Path,
    *,
    selected_index_data: Mapping[str, Any] | None = None,
    selected_predictions: Iterable[Mapping[str, Any]] | None = None,
    native_flow_data: Mapping[str, Any] | None = None,
    quality_data: Mapping[str, Any] | None = None,
    plan_data: Mapping[str, Any] | None = None,
    written_sha256: Mapping[Path, str] | None = None,
    compact_fallback_content: bool = False,
) -> dict[str, Any]:
    native = native_flow_data if native_flow_data is not None else load_json(native_path)
    qg = quality_data if quality_data is not None else load_json(qg_path)
    plan = plan_data if plan_data is not None else load_json(plan_path)
    if (selected_index_data is None) != (selected_predictions is None):
        raise ValueError("selected_index_data and selected_predictions must be supplied together")
    selected_index = selected_index_data if selected_index_data is not None else load_json(selected_index_path)

    index_by_id, selected_wrappers = load_selection(selected_index, selected_dir, selected_predictions)
    plan_by_id = validate_inputs(native, qg, plan, selected_index, index_by_id, selected_wrappers)
    qg_regions = build_qg_region_index(qg)
    records, by_id, by_page = build_record_index(native)
    referenced_ids: set[str] = set()
    for section in safe_list(native.get("sections")):
        for record_id in section.get("record_ids") or []:
            rid = str(record_id)
            if rid in referenced_ids:
                raise ValueError(f"章节重复引用记录：{rid}")
            referenced_ids.add(rid)
    qg_page_by_num = {int(x["page_number"]): x for x in safe_list(qg.get("pages"))}

    # 内联上下文索引只跟踪栅格图像，因此仅收录 image_ref。
    # REGION_FALLBACK 本身也可挂在 vector_ref 上。
    image_region_map: dict[str, str] = {}
    qg_region_to_record: dict[str, str] = {}
    for region_id, reg in qg_regions.items():
        try:
            rec_id = map_qg_region_to_native_record(
                region_id, reg, by_id, by_page, allowed_record_types={"image_ref"}
            )
        except ValueError:
            # 此索引只收录图像引用，排除矢量区域，
            # 以及过小或未生成引用的栅格区域。
            continue
        qg_region_to_record[region_id] = rec_id
        if rec_id in image_region_map:
            raise ValueError(f"一个原生 image_ref 映射到多个质量判定区域：{rec_id}")
        image_region_map[rec_id] = region_id

    native_image_ids = [r["record_id"] for r in records if r.get("record_type") == "image_ref"]
    missing_qg_for_image = [rid for rid in native_image_ids if rid not in image_region_map]
    if missing_qg_for_image:
        raise ValueError(f"原生 image_ref 缺少质量判定区域映射：{missing_qg_for_image[:10]}")

    page_fallbacks: dict[int, dict[str, Any]] = {}
    region_fallbacks: dict[str, dict[str, Any]] = {}
    inline_contexts: list[dict[str, Any]] = []

    selected_provider_counts: Counter[str] = Counter()
    runtime_outcome_counts: Counter[str] = Counter()
    task_type_counts: Counter[str] = Counter()
    terminal_count = 0

    for tid, task in plan_by_id.items():
        wrapper = selected_wrappers[tid]
        task_type = str(task["task_type"])
        pn = int(task["page_number"])
        task_type_counts[task_type] += 1
        terminal = bool(wrapper.get("terminal_fallback_applied"))
        outcome = wrapper.get("runtime_outcome") or ("TERMINAL_UNRESOLVED" if terminal else "ACCEPTED")
        runtime_outcome_counts[outcome] += 1
        attempts = wrapper.get("attempts")
        if isinstance(attempts, list):
            attempt_count = len(attempts)
            escalated = attempt_count > 1
        else:
            attempt_count = wrapper.get("attempt_count")
            escalated = bool(wrapper.get("escalated", isinstance(attempt_count, int) and attempt_count > 1))
        if wrapper.get("selected_provider"):
            selected_provider_counts[str(wrapper["selected_provider"])] += 1
        terminal_count += int(terminal)

        common = {
            "task_id": tid,
            "task_type": task_type,
            "page_number": pn,
            "source_id": task.get("source_id"),
            "source_bbox": copy.deepcopy(task.get("source_bbox")),
            "input_image": task.get("input_image"),
            "capability_route": task.get("capability_route"),
            "stage8_decision": task.get("stage8_decision"),
            "stage8_route": task.get("stage8_route"),
            "stage8_gate_state": task.get("stage8_gate_state"),
            "route_hints": copy.deepcopy(task.get("route_hints")),
            "policy_class": wrapper.get("policy_class"),
            "provider_chain": copy.deepcopy(wrapper.get("provider_chain")),
            "attempt_count": attempt_count,
            "escalated": escalated,
            "selected_provider": wrapper.get("selected_provider"),
            "runtime_outcome": outcome,
            "terminal_fallback_applied": bool(wrapper.get("terminal_fallback_applied")),
            "source_content_preserved": terminal or bool(wrapper.get("source_content_preserved")),
            "pipeline_failure": bool(wrapper.get("pipeline_failure")),
            "capability_gaps": copy.deepcopy(wrapper.get("capability_gaps")),
            "fallback_content": compact_canonical(wrapper.get("selected_canonical")),
            "selected_prediction_file": str((selected_dir / f"{tid}.json")),
        }

        if task_type == "PAGE_FALLBACK":
            if pn in page_fallbacks:
                raise ValueError(f"同一页存在多个 PAGE_FALLBACK：p{pn}")
            qgp = qg_page_by_num.get(pn) or {}
            decision = str(qgp.get("decision") or "")
            capability_route = str(task.get("capability_route") or "")

            if decision == "OCR_REQUIRED":
                if capability_route != "PAGE_DOCUMENT_OCR":
                    raise ValueError(
                        f"OCR_REQUIRED 页 capability_route 非 PAGE_DOCUMENT_OCR："
                        f"p{pn}={capability_route}"
                    )
                fallback_kind = "OCR"
                source_mode = "PAGE_FALLBACK_SOURCE"
                render_policy = "AUTHORITATIVE_PAGE_OCR_FALLBACK_TEXT"
                source_render_policy = "SUPPRESS_NATIVE_USE_PAGE_OCR_FALLBACK"
            elif decision == "LAYOUT_FALLBACK_REQUIRED":
                if capability_route != "PAGE_DOCUMENT_LAYOUT_PARSE":
                    raise ValueError(
                        f"LAYOUT_FALLBACK_REQUIRED 页 capability_route 非 PAGE_DOCUMENT_LAYOUT_PARSE："
                        f"p{pn}={capability_route}"
                    )
                fallback_kind = "LAYOUT"
                source_mode = "PAGE_LAYOUT_FALLBACK_SOURCE"
                render_policy = "AUTHORITATIVE_PAGE_LAYOUT_FALLBACK"
                source_render_policy = "SUPPRESS_NATIVE_USE_PAGE_LAYOUT_FALLBACK"
            else:
                raise ValueError(
                    f"PAGE_FALLBACK 页质量判定不受支持：p{pn}={decision!r}"
                )

            # 原生文本流记录作为来源信息保留，已接受的整页回退成为该物理页的权威结果。
            # 分别处理版面回退和 OCR 回退，
            # 避免用纯文本 OCR 结果接管需要恢复版面的页面。
            page_record_ids = list(by_page.get(pn, []))
            local_records = [by_id[rec_id] for rec_id in page_record_ids if record_pages(by_id[rec_id]) == [pn]]
            if not any(not str(rec.get("effective_visibility") or "").startswith("suppressed_") for rec in local_records):
                common["render_without_native_anchor"] = True
            common["source_native_record_ids"] = page_record_ids
            common["fallback_kind"] = fallback_kind
            common["quality_gate_decision"] = decision
            common["render_policy"] = render_policy
            page_fallbacks[pn] = common
            # 仅标记完全属于本页的记录。跨页原文仍保留。
            for rec in local_records:
                rec["stage10_resolution"] = {
                    "mode": source_mode,
                    "render_policy": source_render_policy,
                    "fallback_task_ids": [tid],
                    "fallback_kind": fallback_kind,
                    "quality_gate_decision": decision,
                    "selected_provider": wrapper.get("selected_provider"),
                    "runtime_outcome": outcome,
                }
                if not compact_fallback_content:
                    rec["stage10_resolution"]["fallback_content"] = copy.deepcopy(common["fallback_content"])

        elif task_type == "REGION_FALLBACK":
            source_id = str(task.get("source_id") or "")
            reg = qg_regions.get(source_id)
            if reg is None:
                raise ValueError(f"REGION_FALLBACK source_id 不在 Quality Gate：{tid} {source_id}")
            if reg["page_number"] != pn:
                raise ValueError(f"region 与回退任务不在同一页：{source_id} region={reg['page_number']} task={pn}")
            if reg.get("action") != "REGION_FALLBACK_REQUIRED":
                raise ValueError(f"REGION_FALLBACK 对应 QG action 非 REGION_FALLBACK_REQUIRED：{source_id}={reg.get('action')}")
            rec_id: str | None = None
            mapping_error: str | None = None
            try:
                rec_id = map_qg_region_to_native_record(source_id, reg, by_id, by_page)
            except ValueError as exc:
                # 仅由质量证据记录的源视觉对象可能没有原生引用。
                # 保留为独立的补充内容，
                # 并由渲染器标明其阅读顺序位置未确定。
                if not region_can_be_detached_overlay(reg):
                    raise
                mapping_error = str(exc)

            common["source_native_record_id"] = rec_id
            common["anchor_status"] = (
                "STAGE6_NATIVE_NON_TEXT_REF"
                if rec_id is not None
                else "DETACHED_SOURCE_REGION_NOT_IN_STAGE6_FLOW"
            )
            common["detached_from_stage6"] = rec_id is None
            if mapping_error:
                common["anchor_diagnostic"] = mapping_error
            common["quality_gate_region"] = {
                "region_id": source_id,
                "action": reg.get("action"),
                "region_type": reg.get("region_type"),
                "source_image_index": reg.get("source_image_index"),
                "source_refs": copy.deepcopy(reg.get("source_refs")),
                "classification": reg.get("classification"),
                "raster_classification": (reg.get("raster_probe") or {}).get("classification"),
                "bbox": copy.deepcopy(reg.get("bbox")),
            }
            if wrapper.get("terminal_fallback_applied"):
                common["render_policy"] = "PRESERVE_VISUAL_EMIT_UNRESOLVED_PLACEHOLDER"
                mode = "REGION_PRESERVED_UNRESOLVED"
            elif wrapper.get("selection_kind") == "SOURCE_IMAGE":
                hints = (reg.get("raster_probe") or {}).get("probe_hints") or {}
                image_index = reg.get("source_image_index")
                source_identified = (type(image_index) is int and image_index >= 0) or any(
                    isinstance(ref, str) and ref.startswith(("stage4:block:", "stage1:image:"))
                    for ref in safe_list(reg.get("source_refs"))
                )
                if (reg.get("region_type") != "image"
                        or hints.get("source_photo_candidate") is not True or not source_identified):
                    raise ValueError(f"选中的图像缺少原始区域证据：{source_id}")
                bbox = reg.get("bbox")
                if bbox_area(bbox) <= 0 or not bbox_close(task.get("source_bbox"), bbox, tol=0):
                    raise ValueError(f"选中的图像裁图坐标与原始区域不一致：{source_id}")
                common["source_content_preserved"] = True
                common["render_policy"] = "PRESERVE_CONFIRMED_IMAGE"
                mode = "REGION_IMAGE_CONFIRMED"
            else:
                common["render_policy"] = "PRESERVE_VISUAL_WITH_TEXT_ENRICHMENT"
                mode = "REGION_TEXT_ENRICHMENT"
            region_fallbacks[source_id] = common
            if rec_id is not None:
                rec = by_id[rec_id]
                rec["stage10_resolution"] = {
                    "mode": mode,
                    "render_policy": common["render_policy"],
                    "fallback_task_ids": [tid],
                    "source_region_id": source_id,
                    "source_region_type": reg.get("region_type"),
                    "selected_provider": wrapper.get("selected_provider"),
                    "runtime_outcome": outcome,
                    "source_visual_preserved": True,
                    "capability_gaps": copy.deepcopy(wrapper.get("capability_gaps")),
                }
                if not compact_fallback_content:
                    rec["stage10_resolution"]["fallback_content"] = copy.deepcopy(common["fallback_content"])

        elif task_type == "INLINE_CONTEXT_FALLBACK":
            context_bbox = task.get("source_bbox")
            if not isinstance(context_bbox, dict):
                raise ValueError(f"INLINE_CONTEXT_FALLBACK 缺少 source_bbox：{tid}")
            member_region_ids = [str(x) for x in safe_list((task.get("route_hints") or {}).get("member_region_ids"))]
            context_region_ids = [str(x) for x in safe_list((task.get("route_hints") or {}).get("context_region_ids"))]
            for rgid in (*member_region_ids, *context_region_ids):
                region = qg_regions.get(rgid)
                if region is not None and region["page_number"] != pn:
                    raise ValueError(f"内联区域与回退任务不在同一页：task={tid} region={rgid}")
            member_image_record_ids: list[str] = []
            covered_image_record_ids: list[str] = []
            unmaterialized_member_region_ids: list[str] = []
            for rgid in member_region_ids:
                rec_id = qg_region_to_record.get(rgid)
                if rec_id:
                    member_image_record_ids.append(rec_id)
                else:
                    unmaterialized_member_region_ids.append(rgid)

            # 质量判定可能隐藏已完全纳入内联上下文的独立非文本区域。
            # 其原生 image_ref 记录也须隐藏，
            # 以免在最终文档中重复显示独立占位符。
            covered_region_ids: list[str] = []
            context_source_id = str(task.get("source_id") or "")
            for rgid, qgr in qg_regions.items():
                covered = qgr.get("covered_by_inline_context")
                if not isinstance(covered, dict) or str(covered.get("cluster_id") or "") != context_source_id:
                    continue
                if qgr["page_number"] != pn:
                    raise ValueError(f"内联覆盖区域与回退任务不在同一页：task={tid} region={rgid}")
                covered_region_ids.append(rgid)
                rec_id = qg_region_to_record.get(rgid)
                if rec_id:
                    covered_image_record_ids.append(rec_id)

            overlaps: list[dict[str, Any]] = []
            fully_contained: list[str] = []
            partial: list[str] = []
            for rec_id in by_page.get(pn, []):
                rec = by_id[rec_id]
                rb = record_bbox_on_page(rec, pn)
                inter = bbox_intersection_area(rb, context_bbox)
                if inter <= 0:
                    continue
                area = bbox_area(rb)
                ratio = inter / area if area > 0 else 0.0
                overlaps.append({
                    "record_id": rec_id,
                    "record_type": rec.get("record_type"),
                    "overlap_ratio_of_record": round(ratio, 6),
                })
                if record_is_contained_on_page(rec, pn, context_bbox):
                    fully_contained.append(rec_id)
                else:
                    partial.append(rec_id)

            common.update({
                "render_policy": "CONTEXT_ENRICHMENT_NO_AUTOMATIC_NATIVE_TEXT_REWRITE",
                "member_region_ids": member_region_ids,
                "context_region_ids": context_region_ids,
                "member_image_record_ids": member_image_record_ids,
                "covered_region_ids": covered_region_ids,
                "covered_image_record_ids": covered_image_record_ids,
                "unmaterialized_member_region_ids": unmaterialized_member_region_ids,
                "overlap_diagnostics": overlaps,
                "fully_contained_native_record_ids": fully_contained,
                "partially_overlapping_native_record_ids": partial,
                "merge_note": (
                    "The canonical document preserves native text and stores inline recognition as an overlay. "
                    "The renderer preserves partially overlapping native paragraphs and may "
                    "deduplicate supplemental content when the source matches."
                ),
            })
            assessment = qg_page_by_num[pn].get("non_text_assessment") or {}
            if any(cluster.get("cluster_id") == context_source_id
                   and cluster.get("context_mode") == "contiguous_pdf_image_strips"
                   for cluster in assessment.get("inline_raster_clusters") or []):
                common["context_mode"] = "contiguous_pdf_image_strips"
            inline_contexts.append(common)
            for rec_id in member_image_record_ids + covered_image_record_ids:
                rec = by_id[rec_id]
                if record_pages(rec) != [pn]:
                    raise ValueError(f"内联图像记录与回退任务不在同一页：task={tid} record={rec_id}")
                existing = rec.get("stage10_resolution") or {}
                task_ids = list(existing.get("fallback_task_ids") or [])
                if tid not in task_ids:
                    task_ids.append(tid)
                is_covered = rec_id in covered_image_record_ids
                rec["stage10_resolution"] = {
                    "mode": "INLINE_CONTEXT_COVERED" if is_covered else "INLINE_CONTEXT_MEMBER",
                    "render_policy": "SUPPRESS_STANDALONE_IMAGE_REF_USE_INLINE_CONTEXT_OVERLAY",
                    "fallback_task_ids": task_ids,
                }
        else:
            raise ValueError(f"未知回退任务类型：{task_type}")

    # 质量判定明确保留的原生图像引用继续作为视觉引用。
    preserved_native_visuals = 0
    inline_image_refs = 0
    page_fallback_image_refs = 0
    page_layout_fallback_image_refs = 0
    region_image_refs = 0
    for rec in records:
        if rec.get("record_type") != "image_ref":
            continue
        mode = str((rec.get("stage10_resolution") or {}).get("mode") or "NATIVE")
        if mode == "NATIVE":
            qg_region_id = image_region_map.get(str(rec["record_id"]))
            qgr = qg_regions.get(qg_region_id or "") or {}
            action = qgr.get("action")
            rec["stage10_resolution"] = {
                "mode": "PRESERVED_NATIVE_VISUAL",
                "render_policy": "EMIT_VISUAL_REFERENCE_PLACEHOLDER",
                "fallback_task_ids": [],
                "source_region_id": qg_region_id,
                "quality_gate_action": action,
            }
            preserved_native_visuals += 1
        elif mode in {"INLINE_CONTEXT_MEMBER", "INLINE_CONTEXT_COVERED"}:
            inline_image_refs += 1
        elif mode == "PAGE_FALLBACK_SOURCE":
            page_fallback_image_refs += 1
        elif mode == "PAGE_LAYOUT_FALLBACK_SOURCE":
            page_layout_fallback_image_refs += 1
        elif mode in {"REGION_TEXT_ENRICHMENT", "REGION_PRESERVED_UNRESOLVED", "REGION_IMAGE_CONFIRMED"}:
            region_image_refs += 1

    # 为渲染器构建按页索引的路由信息。
    page_index_native = {int(x["page_number"]): x for x in safe_list(native.get("page_index"))}
    section_by_page: dict[int, dict[str, Any]] = {}
    for section in safe_list(native.get("sections")):
        for pn in safe_list(section.get("page_numbers")):
            section_by_page[int(pn)] = {
                "section_key": section.get("section_key"),
                "section_id": section.get("section_id"),
                "section_title": section.get("section_title"),
                "zone_type": section.get("zone_type"),
            }

    regions_by_page: dict[int, list[str]] = defaultdict(list)
    for source_id, info in region_fallbacks.items():
        regions_by_page[int(info["page_number"])].append(source_id)
    inline_by_page: dict[int, list[str]] = defaultdict(list)
    for ctx in inline_contexts:
        inline_by_page[int(ctx["page_number"])].append(str(ctx["task_id"]))

    pages: list[dict[str, Any]] = []
    for pn in range(1, int(native["page_count"]) + 1):
        qgp = qg_page_by_num.get(pn) or {}
        sec = section_by_page.get(pn) or {}
        pages.append({
            "page_number": pn,
            "section": sec,
            "native_page_status": (page_index_native.get(pn) or {}).get("status"),
            "quality_gate_decision": qgp.get("decision"),
            "quality_gate_route": qgp.get("route"),
            "render_mode": "PAGE_FALLBACK" if pn in page_fallbacks else "NATIVE_WITH_OPTIONAL_OVERLAYS",
            "native_record_ids": list(by_page.get(pn, [])),
            "page_fallback_task_id": page_fallbacks.get(pn, {}).get("task_id"),
            "region_fallback_source_ids": sorted(regions_by_page.get(pn, [])),
            "inline_context_task_ids": sorted(inline_by_page.get(pn, [])),
        })

    # 一致性摘要。
    resolution_modes = Counter(str((r.get("stage10_resolution") or {}).get("mode")) for r in records)
    region_record_type_counts = Counter(
        str(r.get("record_type") or "")
        for r in records
        if str((r.get("stage10_resolution") or {}).get("mode") or "")
        in {"REGION_TEXT_ENRICHMENT", "REGION_PRESERVED_UNRESOLVED", "REGION_IMAGE_CONFIRMED"}
    )
    wrapper_count = len(selected_wrappers)

    def source(path: Path, data: Mapping[str, Any] | None, *, index: bool = False) -> dict[str, str]:
        # Only the live object handoff has writer digests. Replay always hashes its own inputs.
        if data is None:
            digest = sha256_file(path)
        elif written_sha256 is not None and path in written_sha256:
            digest = written_sha256[path]
        else:
            digest = sha256_artifact_data(data, newline=index)
        return {"path": str(path), "sha256": digest}

    source_files = {
        "native_flow": {**source(native_path, native_flow_data), "version": native.get("version")},
        "quality_gate": {**source(qg_path, quality_data), "version": qg.get("version")},
        "provider_plan": {**source(plan_path, plan_data), "version": plan.get("version")},
        "selected_prediction_index": source(selected_index_path, selected_index_data, index=True),
        "selected_prediction_dir": str(selected_dir),
    }

    output = {
        "schema_version": SCHEMA_VERSION,
        "stage": ARTIFACT_STAGE,
        "substage": ARTIFACT_SUBSTAGE,
        "name": "canonical_document_builder",
        "version": VERSION,
        "artifact_role": ARTIFACT_ROLE,
        "status": "CANONICAL_DOCUMENT_READY_FOR_LLM_RENDERING",
        "source_file": native.get("source_file"),
        "page_count": native.get("page_count"),
        "principles": [
            "The builder never re-opens the PDF and never runs OCR or a parser.",
            "Native records remain the provenance backbone.",
            "Whole-page OCR fallback is authoritative only on OCR_REQUIRED pages.",
            "Whole-page layout fallback is authoritative only on LAYOUT_FALLBACK_REQUIRED pages and remains semantically distinct from flat OCR.",
            "Region fallback enriches a preserved native non-text anchor when one exists; source-only visuals remain explicit detached overlays and are never force-mapped to unrelated native records.",
            "Unresolved regions remain explicit source-preserved placeholders; no text is invented.",
            "Inline-context fallback is stored as a richer overlay; partially overlapping native paragraphs are not automatically rewritten during assembly.",
            "No Ground Truth, benchmark labels, or holdout labels are used at runtime.",
        ],
        "inputs": source_files,
        "summary": {
            "native_record_count": len(records),
            "native_record_type_counts": dict(Counter(str(r.get("record_type")) for r in records)),
            "stage10_resolution_mode_counts": dict(resolution_modes),
            "fallback_task_count": wrapper_count,
            "fallback_task_type_counts": dict(task_type_counts),
            "selected_provider_counts": dict(selected_provider_counts),
            "runtime_outcome_counts": dict(runtime_outcome_counts),
            "page_fallback_count": len(page_fallbacks),
            "page_ocr_fallback_count": sum(1 for x in page_fallbacks.values() if x.get("fallback_kind") == "OCR"),
            "page_layout_fallback_count": sum(1 for x in page_fallbacks.values() if x.get("fallback_kind") == "LAYOUT"),
            "region_fallback_count": len(region_fallbacks),
            "region_confirmed_image_count": sum(
                item["render_policy"] == "PRESERVE_CONFIRMED_IMAGE" for item in region_fallbacks.values()
            ),
            "detached_region_fallback_count": sum(
                1 for x in region_fallbacks.values() if not x.get("source_native_record_id")
            ),
            "region_fallback_record_type_counts": dict(region_record_type_counts),
            "inline_context_count": len(inline_contexts),
            "terminal_preserve_count": terminal_count,
            "pipeline_failure_count": 0,
            "preserved_native_visual_count": preserved_native_visuals,
            "page_fallback_source_image_ref_count": page_fallback_image_refs,
            "page_layout_fallback_source_image_ref_count": page_layout_fallback_image_refs,
            "region_image_ref_count": region_image_refs,
            "inline_context_member_image_ref_count": inline_image_refs,
            "ground_truth_used": False,
        },
        "sections": copy.deepcopy(native.get("sections")),
        "pages": pages,
        "records": records,
        "document_units": [],
        "fallback_overlays": {
            "page_fallbacks": [page_fallbacks[p] for p in sorted(page_fallbacks)],
            "region_fallbacks": [region_fallbacks[k] for k in sorted(region_fallbacks, key=lambda x: (region_fallbacks[x]["page_number"], x))],
            "inline_contexts": sorted(inline_contexts, key=lambda x: (x["page_number"], float((x.get("source_bbox") or {}).get("top", 0.0)), x["task_id"])),
        },
        "renderer_contract": {
            "next_stage": "10.2",
            "native_pages": "render native records in preserved semantic order, applying region/inline overlays conservatively",
            "page_fallback_pages": "OCR_REQUIRED pages render accepted OCR text; LAYOUT_FALLBACK_REQUIRED pages render accepted layout-parser output under an explicit structure boundary",
            "region_enrichment": "render anchored region enrichment at the native visual position; source-only regions without a native record render as explicit page-local detached overlays with unresolved relative position",
            "terminal_region": "render an explicit unresolved visual placeholder; never synthesize text",
            "inline_context": "prefer rich reading_blocks/formulas where available; do not duplicate partially overlapping native text without conservative deduplication",
        },
    }

    # 最终产物通用约束。
    # 规范文档必须与当前服务商执行计划的结构一致，
    # 避免写死样本、页数或任务数。
    expected_page = int(task_type_counts.get("PAGE_FALLBACK", 0))
    expected_region = int(task_type_counts.get("REGION_FALLBACK", 0))
    expected_inline = int(task_type_counts.get("INLINE_CONTEXT_FALLBACK", 0))

    actual_page = len(page_fallbacks)
    actual_region = len(region_fallbacks)
    actual_inline = len(inline_contexts)

    if (
        actual_page != expected_page
        or actual_region != expected_region
        or actual_inline != expected_inline
    ):
        raise ValueError(
            "回退结果拓扑 与当前 provider-plan 不一致："
            f"expected PAGE={expected_page} REGION={expected_region} INLINE={expected_inline}; "
            f"actual PAGE={actual_page} REGION={actual_region} INLINE={actual_inline}"
        )

    if len(records) != int(native.get("record_count", -1)):
        raise ValueError(
            "native record_count 不一致："
            f"declared={native.get('record_count')} actual={len(records)}"
        )

    return output
