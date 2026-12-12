"""核对规范记录、回退内容和 Markdown 的结构边界。"""

from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import sha256
from typing import Any

from pdffast.canonical.builder import canonical_digest
from pdffast.canonical.records import record_is_contained_on_page, record_pages
from pdffast.render.fallback import MODE_REGION_IMAGE_CONFIRMED, PRESERVE_CONFIRMED_IMAGE, is_recovered_native_table
from pdffast.render.llm_ready import build_rendered_document

from .document_units import audit_document_units
from .fallback_links import check_anchored_region_links, check_page_links, confirmed_image_source_matches

VERSION = "0.1.6"
ARTIFACT_STAGE = "10.2.1"


def canonical_order(doc: dict[str, Any]) -> list[str]:
    records = [x for x in doc.get("records", []) if isinstance(x, dict)]
    all_ids = [str(x.get("record_id") or "") for x in records]
    all_set = set(all_ids)
    seen: set[str] = set()
    ordered: list[str] = []
    for section in doc.get("sections", []):
        if not isinstance(section, dict):
            continue
        for rid in section.get("record_ids") or []:
            rid = str(rid)
            if rid in all_set:
                seen.add(rid)
                ordered.append(rid)
    for rid in all_ids:
        if rid and rid not in seen:
            seen.add(rid)
            ordered.append(rid)
    return ordered


def qg_page_decisions(qg: dict[str, Any]) -> dict[int, str]:
    result: dict[int, str] = {}
    for page in qg.get("pages", []):
        if not isinstance(page, dict):
            continue
        try:
            p = int(page.get("page_number"))
        except (TypeError, ValueError):
            continue
        decision = str(page.get("decision") or page.get("page_decision") or "")
        if not decision:
            # 稍后从摘要中补取
            continue
        result[p] = decision

    pages_by_decision = ((qg.get("summary") or {}).get("pages_by_decision") or {})
    for decision, pages in pages_by_decision.items():
        if not isinstance(pages, list):
            continue
        for p in pages:
            try:
                result.setdefault(int(p), str(decision))
            except (TypeError, ValueError):
                pass
    return result


def qg_region_index(qg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for page in qg.get("pages", []):
        if not isinstance(page, dict):
            continue
        try:
            pn = int(page.get("page_number"))
        except (TypeError, ValueError):
            continue
        assessment = page.get("non_text_assessment") or {}
        for region in assessment.get("regions") or []:
            if not isinstance(region, dict):
                continue
            rid = str(region.get("region_id") or "")
            if not rid:
                continue
            item = dict(region)
            item["page_number"] = pn
            out[rid] = item
    return out


def detached_region_provenance_is_source_only(region: dict[str, Any]) -> bool:
    region_type = str(region.get("region_type") or "").strip().lower()
    if region_type in {"", "text", "table", "native_residual"}:
        return False
    refs = [str(x) for x in (region.get("source_refs") or [])]
    return any(
        ref.startswith("stage1:image:")
        or ref.startswith("stage1:vector:")
        or ref.startswith("stage4:degenerate:")
        for ref in refs
    ) and not any(ref.startswith("stage4:block:") for ref in refs)


def visible_text_signature(record: dict[str, Any]) -> tuple[Any, ...]:
    """规范文档必须原样保留的原生段落字段。"""
    return (
        record.get("record_type"),
        record.get("text"),
        record.get("logical_paragraph_id"),
        tuple(record_pages(record)),
        record.get("section_id"),
        record.get("flow_role"),
        record.get("column_role"),
        record.get("reading_order"),
        record.get("page_flow_order"),
        record.get("effective_visibility"),
    )


def _markdown_error(canonical: dict[str, Any], manifest: dict[str, Any], markdown: str | None) -> str | None:
    if markdown is None or not markdown.strip():
        return "Markdown 缺失或为空，无法完成审计"
    if "markdown_sha256" in manifest:
        if sha256(markdown.encode("utf-8")).hexdigest() != manifest["markdown_sha256"]:
            return "Markdown 正文与渲染清单不一致"
    if "canonical_sha256" in manifest and canonical_digest(canonical) != manifest["canonical_sha256"]:
        return "规范文档与渲染清单不一致"
    if not {"canonical_sha256", "markdown_sha256"}.issubset(manifest) and not canonical.get("document_units"):
        # 历史清单缺少规范文档摘要，回放正文核对配对。带文档单元的旧产物由单元审计回放。
        try:
            expected, _ = build_rendered_document(canonical)
        except (TypeError, ValueError, KeyError, ArithmeticError):
            return "历史渲染清单缺少正文摘要，且无法从规范文档重建正文"
        legacy_markdown = markdown.replace("原始区域未进入Stage6主结构流", "原始区域未进入原生文本流")
        if expected not in (markdown, legacy_markdown):
            return "Markdown 正文与规范文档的回放结果不一致"
    return None


def audit(native: dict[str, Any], qg: dict[str, Any], canonical: dict[str, Any], manifest: dict[str, Any], *, markdown: str | None = None) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    markdown_error = _markdown_error(canonical, manifest, markdown)
    if markdown_error:
        errors.append(markdown_error)
    if (manifest.get("validation") or {}).get("pass") is False:
        errors.append("渲染清单记录了校验失败")
    check_rendered_tasks = "markdown_sha256" in manifest

    source_files = {
        str(native.get("source_file") or ""),
        str(qg.get("source_file") or ""),
        str(canonical.get("source_file") or ""),
        str(manifest.get("source_file") or ""),
    }
    source_files.discard("")
    if len(source_files) != 1:
        errors.append(f"source_file mismatch: {sorted(source_files)}")

    native_records = [x for x in native.get("records", []) if isinstance(x, dict)]
    canonical_records = [x for x in canonical.get("records", []) if isinstance(x, dict)]
    native_ids = [str(x.get("record_id") or "") for x in native_records]
    canonical_ids_raw = [str(x.get("record_id") or "") for x in canonical_records]

    native_by_id = {str(x.get("record_id")): x for x in native_records}
    canonical_by_id = {str(x.get("record_id")): x for x in canonical_records}

    # 1. 规范文档完整保留原生记录骨架。
    backbone_exact = native_ids == canonical_ids_raw
    if not backbone_exact:
        errors.append("Canonical record IDs/order differ from the native text flow")

    changed_base_records = [
        rid for rid in native_ids
        if rid not in canonical_by_id or {
            key: value for key, value in canonical_by_id[rid].items()
            if key not in {"stage10_record_index", "stage10_resolution"}
        } != native_by_id[rid]
    ]
    if changed_base_records:
        errors.append(f"Canonical changed {len(changed_base_records)} native base records")

    section_backbone_exact = canonical.get("sections") == native.get("sections")
    if not section_backbone_exact:
        errors.append("Canonical sections differ from native sections")

    corder = canonical_order(canonical)
    canonical_semantic_order_matches_native = corder == native_ids
    if not canonical_semantic_order_matches_native:
        errors.append("Canonical section/record order differs from the native text flow")

    # 2. 规范文档保留原生段落的权威内容。
    paragraph_ids = [rid for rid in native_ids if native_by_id[rid].get("record_type") == "paragraph"]
    changed_paragraphs: list[str] = []
    for rid in paragraph_ids:
        c = canonical_by_id.get(rid)
        if c is None or visible_text_signature(native_by_id[rid]) != visible_text_signature(c):
            changed_paragraphs.append(rid)
    if changed_paragraphs:
        errors.append(f"Canonical changed {len(changed_paragraphs)} native paragraph authority records")

    decisions = qg_page_decisions(qg)
    native_route_pages = sorted(p for p, d in decisions.items() if d in {"NATIVE_PASS", "NATIVE_PASS_WITH_NON_TEXT"})
    native_route_page_set = set(native_route_pages)
    strict_native_pages = sorted(p for p, d in decisions.items() if d == "NATIVE_PASS")
    native_with_non_text_pages = sorted(p for p, d in decisions.items() if d == "NATIVE_PASS_WITH_NON_TEXT")
    ocr_pages = sorted(p for p, d in decisions.items() if d == "OCR_REQUIRED")
    layout_pages = sorted(p for p, d in decisions.items() if d == "LAYOUT_FALLBACK_REQUIRED")

    # record_dispositions 的插入顺序记录渲染器的实际处理顺序。
    dispositions = manifest.get("record_dispositions") or {}
    if not isinstance(dispositions, dict):
        dispositions = {}
    processed_ids = list(dispositions.keys())
    processed_pos = {rid: i for i, rid in enumerate(processed_ids)}

    allowed_para_dispositions = {
        "RENDERED_NATIVE_PARAGRAPH",
        "SUPPRESSED_BY_INLINE_CONTEXT_REPLACEMENT",
        "SUPPRESSED_BY_CANONICAL_VISIBILITY",
        "SUPPRESSED_DUPLICATE_SECTION_HEADING",
        "EMPTY_NATIVE_PARAGRAPH_SKIPPED",
    }

    native_page_paragraph_ids: set[str] = set()
    paragraph_disp_counts = Counter()
    unexpected_para_dispositions: list[dict[str, Any]] = []
    for rid in paragraph_ids:
        r = native_by_id[rid]
        pages = record_pages(r)
        if not any(p in native_route_page_set for p in pages):
            continue
        native_page_paragraph_ids.add(rid)
        disp = str((dispositions.get(rid) or {}).get("disposition") or "MISSING")
        paragraph_disp_counts[disp] += 1
        if disp not in allowed_para_dispositions:
            unexpected_para_dispositions.append({"record_id": rid, "pages": pages, "disposition": disp})
    if unexpected_para_dispositions:
        errors.append(f"Unexpected render disposition on {len(unexpected_para_dispositions)} native-route paragraphs")

    # 渲染器实际处理的所有原生路径段落记录的相对顺序。
    expected_para_order = [rid for rid in native_ids if rid in native_page_paragraph_ids]
    actual_para_order = sorted(
        [rid for rid in expected_para_order if rid in processed_pos],
        key=lambda rid: processed_pos[rid],
    )
    paragraph_relative_order_preserved = actual_para_order == expected_para_order
    if not paragraph_relative_order_preserved:
        errors.append("Renderer processed native-route paragraphs in a different relative order")

    # 3. REGION 必须保持在原生文本流的非文本视觉锚点上。
    # 质量证据及判定中的 NON_TEXT_UNASSESSED 可以来自图像或矢量。
    # 排除 table_ref，避免区域 OCR 替换已经恢复的原生表格。
    # 将来新增的未知视觉类型需保留 *_ref 形式，
    # 并与原生文本流中的记录类型和 ID 完全一致。
    region_modes = {"REGION_TEXT_ENRICHMENT", "REGION_PRESERVED_UNRESOLVED", MODE_REGION_IMAGE_CONFIRMED}
    region_records = [
        r for r in canonical_records
        if str((r.get("stage10_resolution") or {}).get("mode") or "") in region_modes
    ]

    def is_region_visual_ref_type(record_type: Any) -> bool:
        value = str(record_type or "")
        return value.endswith("_ref") and value != "table_ref"

    bad_region_types: list[str] = []
    bad_region_position: list[str] = []
    region_record_type_counts: Counter[str] = Counter()
    for r in region_records:
        rid = str(r.get("record_id"))
        rtype = str(r.get("record_type") or "")
        region_record_type_counts[rtype] += 1
        if not is_region_visual_ref_type(rtype):
            bad_region_types.append(rid)
        nr = native_by_id.get(rid)
        if (
            nr is None
            or str(nr.get("record_type") or "") != rtype
            or not is_region_visual_ref_type(nr.get("record_type"))
        ):
            bad_region_position.append(rid)
    if bad_region_types:
        errors.append(f"REGION fallback attached to invalid non-text records: {bad_region_types[:8]}")
    if bad_region_position:
        errors.append(f"REGION fallback lost original native non-text anchor/type: {bad_region_position[:8]}")

    # 检查 REGION 的处理位置是否保持周围规范记录和原生记录的顺序。
    region_processing_order_ok = True
    native_pos = {rid: i for i, rid in enumerate(native_ids)}
    region_ids = [str(r.get("record_id")) for r in region_records]
    region_id_set = set(region_ids)
    if [rid for rid in processed_ids if rid in region_id_set] != region_ids:
        region_processing_order_ok = False
        errors.append("区域回退的渲染记录与原生锚点顺序不一致")

    # REGION 也可来自仅存在于质量证据中的视觉对象，
    # 例如没有进入原生文本流的源图像。
    # 这些补充内容须保持独立，避免强行挂到无关引用上。
    region_overlays = [
        x for x in ((canonical.get("fallback_overlays") or {}).get("region_fallbacks") or [])
        if isinstance(x, dict)
    ]
    detached_region_overlays = [x for x in region_overlays if not x.get("source_native_record_id")]
    qg_regions = qg_region_index(qg)
    region_link_errors = check_anchored_region_links(
        region_overlays, region_ids, qg_regions, native_by_id, canonical_by_id, dispositions,
        check_rendered_tasks=check_rendered_tasks,
    )
    errors.extend(region_link_errors)
    detached_region_issues: list[dict[str, Any]] = []
    detached_manifest = manifest.get("detached_region_overlay_dispositions") or {}
    if not isinstance(detached_manifest, dict):
        detached_manifest = {}

    for ov in detached_region_overlays:
        source_id = str(ov.get("source_id") or "")
        tid = str(ov.get("task_id") or "")
        qgr = qg_regions.get(source_id) or {}
        reasons: list[str] = []
        if str(ov.get("anchor_status") or "") != "DETACHED_SOURCE_REGION_NOT_IN_STAGE6_FLOW":
            reasons.append("unexpected anchor_status")
        if not qgr:
            reasons.append("source region missing from the quality decision")
        else:
            if str(qgr.get("action") or "") != "REGION_FALLBACK_REQUIRED":
                reasons.append("quality decision is not REGION_FALLBACK_REQUIRED")
            if not detached_region_provenance_is_source_only(qgr):
                reasons.append("region provenance does not prove source-only/unmaterialized evidence")
            try:
                if int(qgr.get("page_number")) != int(ov.get("page_number")):
                    reasons.append("page mismatch")
            except Exception:
                reasons.append("invalid page number")
        entry = detached_manifest.get(tid) or {}
        if entry.get("page_number") != ov.get("page_number") or entry.get("source_id") != source_id:
            reasons.append("独立区域的渲染页码或来源不匹配")
        confirmed_image = ov.get("render_policy") == PRESERVE_CONFIRMED_IMAGE
        if confirmed_image and not confirmed_image_source_matches(ov, qgr):
            reasons.append("已确认图像与原始图像来源不一致")
        if confirmed_image != (entry.get("disposition") == "RENDERED_DETACHED_REGION_IMAGE_CONFIRMED"):
            reasons.append("已确认图像的渲染类型与独立任务不一致")
        if reasons:
            detached_region_issues.append({
                "task_id": tid,
                "source_id": source_id,
                "reasons": reasons,
            })

    confirmed_image_count = sum(ov.get("render_policy") == PRESERVE_CONFIRMED_IMAGE for ov in region_overlays)
    confirmed_image_count_matches = (
        confirmed_image_count == (canonical.get("summary") or {}).get("region_confirmed_image_count", 0)
        and confirmed_image_count == (manifest.get("summary") or {}).get("region_confirmed_image_rendered_count", 0)
    )
    if not confirmed_image_count_matches:
        errors.append("已确认图像的区域任务数与规范文档或渲染清单不一致")
    expected_region_overlay_count = int((canonical.get("summary") or {}).get("region_fallback_count", len(region_overlays)))
    if len(region_overlays) != expected_region_overlay_count:
        errors.append(
            f"REGION overlay count mismatch: overlays={len(region_overlays)} expected={expected_region_overlay_count}"
        )
    if len(region_records) + len(detached_region_overlays) != len(region_overlays):
        errors.append(
            "REGION accounting does not close across anchored records + detached overlays"
        )
    if detached_region_issues:
        errors.append(f"Detached REGION provenance/render issues: {len(detached_region_issues)}")

    # 4. INLINE 的局部性与隐藏边界。
    inline_overlays = ((canonical.get("fallback_overlays") or {}).get("inline_contexts") or [])
    inline_overlay_issues: list[dict[str, Any]] = []
    inline_full_ids: set[str] = set()
    inline_partial_ids: set[str] = set()
    expected_inline_tasks: set[str] = set()
    for ov in inline_overlays:
        if not isinstance(ov, dict):
            continue
        page = int(ov.get("page_number"))
        task_id = str(ov.get("task_id") or "")
        expected_inline_tasks.add(task_id)
        full = set(map(str, ov.get("fully_contained_native_record_ids") or []))
        partial = set(map(str, ov.get("partially_overlapping_native_record_ids") or []))
        image_ids = {
            str(record_id)
            for key in ("member_image_record_ids", "covered_image_record_ids")
            for record_id in (ov.get(key) or [])
        }
        for rid in image_ids:
            record = native_by_id.get(rid)
            if record is None or record_pages(record) != [page]:
                inline_overlay_issues.append({
                    "task_id": task_id, "record_id": rid, "reason": "内联图像记录与任务不在同一页",
                })

        overlap_ids = {
            str(x.get("record_id"))
            for x in (ov.get("overlap_diagnostics") or [])
            if isinstance(x, dict) and x.get("record_id")
        }
        if not full.issubset(overlap_ids) or not partial.issubset(overlap_ids):
            inline_overlay_issues.append({"task_id": ov.get("task_id"), "reason": "inline IDs not backed by overlap_diagnostics"})
        for rid in full | partial:
            r = native_by_id.get(rid)
            if r is None:
                inline_overlay_issues.append({"task_id": ov.get("task_id"), "record_id": rid, "reason": "inline target missing from the native text flow"})
                continue
            pages = record_pages(r)
            if page not in pages:
                inline_overlay_issues.append({"task_id": task_id, "record_id": rid, "reason": "inline target crosses outside overlay page"})
            elif rid in full and rid not in partial and record_is_contained_on_page(r, page, ov.get("source_bbox")):
                inline_full_ids.add(rid)
            else:
                inline_partial_ids.add(rid)

    actual_inline_tasks = manifest.get("rendered_inline_task_ids")
    if actual_inline_tasks is not None and (
        not isinstance(actual_inline_tasks, list) or sorted(expected_inline_tasks) != actual_inline_tasks
    ):
        errors.append("内联识别任务与实际写入 Markdown 的任务不一致")

    # 渲染器可隐藏完全被覆盖的记录，部分重叠的记录仍应保留。
    inline_suppressed_ids = {
        rid for rid, d in dispositions.items()
        if isinstance(d, dict) and d.get("disposition") == "SUPPRESSED_BY_INLINE_CONTEXT_REPLACEMENT"
    }
    if not inline_suppressed_ids.issubset(inline_full_ids):
        extra = sorted(inline_suppressed_ids - inline_full_ids)
        errors.append(f"INLINE renderer suppressed records not fully contained by context: {extra[:8]}")
    partial_wrongly_suppressed = sorted(inline_partial_ids & inline_suppressed_ids)
    if partial_wrongly_suppressed:
        errors.append(f"INLINE renderer suppressed partial-overlap native records: {partial_wrongly_suppressed[:8]}")
    suppressed_native_tables = sorted(
        rid for rid in inline_suppressed_ids if is_recovered_native_table(native_by_id.get(rid) or {})
    )
    if suppressed_native_tables:
        errors.append(f"内联替换隐藏了已恢复的原生表格：{suppressed_native_tables[:8]}")
    if inline_overlay_issues:
        errors.append(f"INLINE locality issues: {len(inline_overlay_issues)}")

    # 5. 整页 OCR 与版面回退分别核对。
    page_ocr_records = [
        r for r in canonical_records
        if str((r.get("stage10_resolution") or {}).get("mode") or "") == "PAGE_FALLBACK_SOURCE"
    ]
    page_layout_records = [
        r for r in canonical_records
        if str((r.get("stage10_resolution") or {}).get("mode") or "") == "PAGE_LAYOUT_FALLBACK_SOURCE"
    ]

    detached_pages = {"OCR": set(), "LAYOUT": set()}
    detached_dispositions = manifest.get("detached_page_fallback_dispositions") or {}
    page_overlays = (canonical.get("fallback_overlays") or {}).get("page_fallbacks") or []
    page_link_errors = check_page_links(
        page_overlays, page_ocr_records + page_layout_records, decisions, dispositions,
        check_rendered_tasks=check_rendered_tasks,
    )
    errors.extend(page_link_errors)
    expected_detached_task_ids = set()
    for overlay in page_overlays:
        if not overlay.get("render_without_native_anchor"):
            continue
        task_id = overlay["task_id"]
        expected_detached_task_ids.add(task_id)
        kind, page = overlay["fallback_kind"], overlay["page_number"]
        expected = {"fallback_kind": kind, "page_number": page}
        if detached_dispositions.get(task_id) == expected and kind in detached_pages:
            detached_pages[kind].add(page)
        else:
            errors.append(f"未核对到独立整页回退的渲染结果：{task_id}")
    if set(detached_dispositions) - expected_detached_task_ids:
        errors.append("渲染结果包含未声明的独立整页回退")
    page_ocr_fallback_pages = sorted({p for r in page_ocr_records for p in record_pages(r)} | detached_pages["OCR"])
    page_layout_fallback_pages = sorted({p for r in page_layout_records for p in record_pages(r)} | detached_pages["LAYOUT"])

    page_ocr_set_exact = page_ocr_fallback_pages == ocr_pages
    if not page_ocr_set_exact:
        errors.append(
            f"PAGE OCR fallback pages != OCR_REQUIRED pages: "
            f"page_fallback={page_ocr_fallback_pages}, ocr_required={ocr_pages}"
        )

    page_layout_set_exact = page_layout_fallback_pages == layout_pages
    if not page_layout_set_exact:
        errors.append(
            f"PAGE layout fallback pages != LAYOUT_FALLBACK_REQUIRED pages: "
            f"page_layout={page_layout_fallback_pages}, layout_required={layout_pages}"
        )

    # 整页回退以 PDF 的物理分页为边界和定位依据。
    # 原生文本流提供页面间的逻辑结构骨架，
    # 因此疑似扫描件或 OCR_REQUIRED 页面可能没有 image_ref。
    # 结构恢复后，扫描页也可能包含 table_ref、段落或其他页内记录。
    # 因此审计约束如下。
    # 1) 整页 OCR 回退的页面集合与质量判定的 OCR_REQUIRED 页面完全一致。
    # 2) 整页结果只能接管本页记录。
    # 整页版面回退采用相同的页内约束，
    # 因为质量判定认为该页的原生阅读顺序或结构不可靠。
    bad_ocr_cross_page_records = [
        str(r.get("record_id"))
        for r in page_ocr_records
        if len(record_pages(r)) != 1
    ]
    if bad_ocr_cross_page_records:
        errors.append(
            "PAGE OCR fallback must not fully supersede cross-page native records: "
            f"{bad_ocr_cross_page_records[:8]}"
        )

    # 记录各 OCR_REQUIRED 页面是否有原生 image_ref，供诊断使用。
    # 整页回退以物理页码定位，
    # 因此这一审计允许页面没有对应的原生视觉记录。
    ocr_image_anchor_pages = sorted({
        p
        for r in page_ocr_records
        if r.get("record_type") == "image_ref"
        for p in record_pages(r)
    })
    ocr_pages_without_stage6_image_ref = sorted(
        set(ocr_pages) - set(ocr_image_anchor_pages)
    )
    page_ocr_physical_page_boundary_ok = page_ocr_set_exact and not bad_ocr_cross_page_records and not page_link_errors

    bad_layout_cross_page_records = [
        str(r.get("record_id"))
        for r in page_layout_records
        if len(record_pages(r)) != 1
    ]
    if bad_layout_cross_page_records:
        errors.append(
            "PAGE layout fallback must not fully supersede cross-page native records: "
            f"{bad_layout_cross_page_records[:8]}"
        )

    page_nonocr = sorted(set(page_ocr_fallback_pages) - set(ocr_pages))
    missing_ocr = sorted(set(ocr_pages) - set(page_ocr_fallback_pages))
    page_nonlayout = sorted(set(page_layout_fallback_pages) - set(layout_pages))
    missing_layout = sorted(set(layout_pages) - set(page_layout_fallback_pages))

    # 6. 只有整页回退合法接管页面时，段落解析模式才可离开 NATIVE。
    # 这适用于 OCR_REQUIRED 页中从该页文字层提取的段落，
    # 以及 LAYOUT_FALLBACK_REQUIRED 页中的原生段落。
    # 其他变化均视为审计错误。
    paragraph_modes = Counter()
    paragraph_fallback_mutations: list[dict[str, Any]] = []
    unexpected_paragraph_resolution_records: list[dict[str, Any]] = []
    for r in canonical_records:
        if r.get("record_type") != "paragraph":
            continue
        mode = str((r.get("stage10_resolution") or {}).get("mode") or "")
        pages = record_pages(r)
        paragraph_modes[mode] += 1
        if mode in {"", "NATIVE"}:
            continue

        item = {
            "record_id": r.get("record_id"),
            "pages": pages,
            "mode": mode,
        }
        paragraph_fallback_mutations.append(item)

        expected = False
        if len(pages) == 1:
            page = pages[0]
            if mode == "PAGE_FALLBACK_SOURCE" and page in ocr_pages:
                expected = True
            elif mode == "PAGE_LAYOUT_FALLBACK_SOURCE" and page in layout_pages:
                expected = True

        if not expected:
            unexpected_paragraph_resolution_records.append(item)

    if unexpected_paragraph_resolution_records:
        errors.append(
            "Paragraph carries non-NATIVE resolution outside matching full-page fallback decision: "
            f"{unexpected_paragraph_resolution_records[:8]}"
        )

    document_unit_audit = audit_document_units(canonical, markdown)
    errors.extend(document_unit_audit["errors"])

    result = {
        "stage": ARTIFACT_STAGE,
        "version": VERSION,
        "source_file": next(iter(source_files)) if len(source_files) == 1 else None,
        "status": "PASS" if not errors else "FAIL",
        "ground_truth_used": False,
        "summary": {
            "stage6_record_count": len(native_records),
            "canonical_record_count": len(canonical_records),
            "changed_stage6_base_record_count": len(changed_base_records),
            "stage6_paragraph_count": len(paragraph_ids),
            "native_route_page_count": len(native_route_pages),
            "strict_native_page_count": len(strict_native_pages),
            "native_with_non_text_page_count": len(native_with_non_text_pages),
            "ocr_required_page_count": len(ocr_pages),
            "layout_fallback_required_page_count": len(layout_pages),
            "native_route_paragraph_count": len(native_page_paragraph_ids),
            "region_fallback_record_count": len(region_records),
            "region_fallback_overlay_count": len(region_overlays),
            "region_confirmed_image_count": confirmed_image_count,
            "detached_region_fallback_count": len(detached_region_overlays),
            "region_fallback_record_type_counts": dict(region_record_type_counts),
            "inline_context_count": len(inline_overlays),
            "inline_full_contained_record_count": len(inline_full_ids),
            "inline_partial_overlap_record_count": len(inline_partial_ids),
            "inline_renderer_suppressed_record_count": len(inline_suppressed_ids),
            "page_fallback_record_count": len(page_ocr_records) + len(page_layout_records),
            "page_ocr_fallback_record_count": len(page_ocr_records),
            "page_ocr_image_anchor_page_count": len(ocr_image_anchor_pages),
            "page_ocr_without_stage6_image_ref_page_count": len(ocr_pages_without_stage6_image_ref),
            "page_layout_fallback_record_count": len(page_layout_records),
            "document_unit_count": document_unit_audit["units"],
            "document_unit_marker_count": document_unit_audit["rendered_markers"],
        },
        "checks": {
            "canonical_backbone_exact_stage6_ids_and_order": backbone_exact,
            "canonical_base_records_exact_stage6": not changed_base_records,
            "canonical_sections_exact_stage6": section_backbone_exact,
            "canonical_semantic_order_matches_stage6": canonical_semantic_order_matches_native,
            "canonical_native_paragraph_authority_unchanged": len(changed_paragraphs) == 0,
            "stage10_2_native_paragraph_relative_order_preserved": paragraph_relative_order_preserved,
            "region_only_on_original_non_text_anchors": not bad_region_types and not bad_region_position and not region_link_errors,
            # 兼容旧名称的别名。从 v0.1.3 起以上方职责名称为准。
            "region_only_on_original_image_ref_anchors": not bad_region_types and not bad_region_position and not region_link_errors,
            "region_anchor_order_monotonic": region_processing_order_ok,
            "region_confirmed_image_count_matches": confirmed_image_count_matches,
            "detached_region_overlays_are_source_only_and_rendered": not detached_region_issues,
            "region_accounting_closes_anchored_plus_detached": len(region_records) + len(detached_region_overlays) == len(region_overlays),
            "inline_suppression_subset_of_fully_contained": inline_suppressed_ids.issubset(inline_full_ids),
            "inline_partial_overlap_not_suppressed": not partial_wrongly_suppressed,
            "inline_recovered_native_tables_not_suppressed": not suppressed_native_tables,
            "inline_targets_page_local_and_overlap_backed": not inline_overlay_issues,
            "page_ocr_fallback_pages_exactly_match_ocr_required": page_ocr_set_exact,
            "page_ocr_fallback_sources_are_page_local": not bad_ocr_cross_page_records,
            "page_ocr_fallback_uses_physical_page_boundary": page_ocr_physical_page_boundary_ok,
            "page_layout_fallback_pages_exactly_match_layout_required": page_layout_set_exact,
            "page_layout_fallback_sources_are_page_local": not bad_layout_cross_page_records,
            "page_fallback_paragraph_modes_match_stage8_decision": not unexpected_paragraph_resolution_records,
            "no_unexpected_native_route_paragraph_disposition": not unexpected_para_dispositions,
        },
        "native_route": {
            "pages": native_route_pages,
            "strict_native_pages": strict_native_pages,
            "native_with_non_text_pages": native_with_non_text_pages,
            "paragraph_disposition_counts": dict(paragraph_disp_counts),
            "unexpected_paragraph_dispositions": unexpected_para_dispositions,
            "changed_native_paragraph_record_ids": changed_paragraphs,
        },
        "region": {
            "record_ids": region_ids,
            "record_type_counts": dict(region_record_type_counts),
            "bad_invalid_non_text_record_ids": bad_region_types,
            "bad_missing_or_type_changed_stage6_anchor_record_ids": bad_region_position,
            "overlay_count": len(region_overlays),
            "detached_overlay_count": len(detached_region_overlays),
            "detached_overlay_issues": detached_region_issues,
        },
        "inline": {
            "fully_contained_record_ids": sorted(inline_full_ids, key=lambda rid: native_pos.get(rid, 10**9)),
            "partially_overlapping_record_ids": sorted(inline_partial_ids, key=lambda rid: native_pos.get(rid, 10**9)),
            "renderer_suppressed_record_ids": sorted(inline_suppressed_ids, key=lambda rid: native_pos.get(rid, 10**9)),
            "partial_wrongly_suppressed_record_ids": partial_wrongly_suppressed,
            "overlay_issues": inline_overlay_issues,
        },
        "page_fallback": {
            "ocr_required_pages": ocr_pages,
            "layout_fallback_required_pages": layout_pages,
            "page_ocr_fallback_pages": page_ocr_fallback_pages,
            "page_layout_fallback_pages": page_layout_fallback_pages,
            "unexpected_non_ocr_pages": page_nonocr,
            "missing_ocr_required_pages": missing_ocr,
            "unexpected_non_layout_pages": page_nonlayout,
            "missing_layout_required_pages": missing_layout,
            "bad_ocr_cross_page_record_ids": bad_ocr_cross_page_records,
            "ocr_image_anchor_pages": ocr_image_anchor_pages,
            "ocr_pages_without_stage6_image_ref": ocr_pages_without_stage6_image_ref,
            "bad_layout_cross_page_record_ids": bad_layout_cross_page_records,
        },
        "paragraph_resolution_mode_counts": dict(paragraph_modes),
        "paragraph_non_native_resolution_records": paragraph_fallback_mutations,
        "unexpected_paragraph_resolution_records": unexpected_paragraph_resolution_records,
        "document_unit_audit": document_unit_audit,
        "validation": {
            "pass": not errors,
            "errors": errors,
            "warnings": warnings,
        },
    }
    return result
