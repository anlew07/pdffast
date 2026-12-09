"""按规范记录的顺序生成 Markdown 和渲染清单。"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from hashlib import sha256
from typing import Any

from pdffast.canonical.builder import canonical_digest
from pdffast.canonical.records import record_pages

from .fallback import (
    MODE_INLINE_COVERED,
    MODE_INLINE_MEMBER,
    MODE_PAGE_FALLBACK,
    MODE_PAGE_LAYOUT_FALLBACK,
    MODE_PRESERVED_VISUAL,
    MODE_REGION_IMAGE_CONFIRMED,
    MODE_REGION_TEXT,
    MODE_REGION_UNRESOLVED,
    build_inline_plan,
    render_detached_region_overlay,
    render_inline_partial_supplement,
    render_inline_replacement,
    render_page_fallback,
    render_page_overlay,
    render_region_record,
)
from .markdown import (
    append_block,
    clean_markdown_text,
    first_page_comment,
    heading_equivalent,
    record_page,
    render_document_unit_boundary,
    render_table,
)

# 保留渲染清单用来标识产物类型的字段。
ARTIFACT_STAGE = 10
ARTIFACT_SUBSTAGE = "10.2"
VERSION = "0.1.12"
SCHEMA_VERSION = "1.0"
ARTIFACT_ROLE = "llm_ready_markdown_renderer"


def record_mode(record: dict[str, Any]) -> str:
    return str((record.get("stage10_resolution") or {}).get("mode") or "")


def visibility(record: dict[str, Any]) -> str:
    return str(record.get("effective_visibility") or "visible")


def validate_canonical(doc: dict[str, Any]) -> None:
    if int(doc.get("stage", -1)) != 10:
        raise ValueError("输入必须是规范文档")
    if str(doc.get("substage") or "") != "10.1":
        raise ValueError(f"规范文档的产物标识不匹配，实际 substage={doc.get('substage')}")
    if str(doc.get("status") or "") != "CANONICAL_DOCUMENT_READY_FOR_LLM_RENDERING":
        raise ValueError(f"canonical document 尚未准备好渲染：status={doc.get('status')}")
    if not isinstance(doc.get("sections"), list):
        raise ValueError("canonical document 缺少 sections")
    if not isinstance(doc.get("records"), list):
        raise ValueError("canonical document 缺少 records")
    overlays = doc.get("fallback_overlays")
    if not isinstance(overlays, dict):
        raise ValueError("canonical document 缺少 fallback_overlays")
    for k in ("page_fallbacks", "region_fallbacks", "inline_contexts"):
        if not isinstance(overlays.get(k), list):
            raise ValueError(f"fallback_overlays.{k} 缺失或不是数组")

    records = doc["records"]
    ids = [str(r.get("record_id") or "") for r in records if isinstance(r, dict)]
    if any(not x for x in ids):
        raise ValueError("存在缺少 record_id 的 record")
    if len(ids) != len(set(ids)):
        raise ValueError("record_id 存在重复")

    record_set = set(ids)
    for sec in doc["sections"]:
        if not isinstance(sec, dict):
            raise ValueError("sections 中存在非对象")
        for rid in sec.get("record_ids") or []:
            if rid not in record_set:
                raise ValueError(f"section 引用了不存在的 record_id：{rid}")

    summary = doc.get("summary") or {}
    declared = int(summary.get("native_record_count", -1))
    if declared != len(records):
        raise ValueError(f"native_record_count 不一致：summary={declared}, actual={len(records)}")
    if bool(summary.get("ground_truth_used", False)):
        raise ValueError("渲染器不接受使用人工标注参考结果的文档")


def build_rendered_document(doc: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    records = [r for r in doc["records"] if isinstance(r, dict)]
    records_by_id = {str(r["record_id"]): r for r in records}

    # 全局语义顺序由章节顺序和各节的 record_ids 顺序决定。
    ordered_ids: list[str] = []
    seen: set[str] = set()
    duplicate_references: set[str] = set()
    for sec in doc["sections"]:
        for rid in sec.get("record_ids") or []:
            rid = str(rid)
            if rid in seen:
                duplicate_references.add(rid)
            else:
                seen.add(rid)
                ordered_ids.append(rid)
    # 意外出现的记录以确定性顺序追加到末尾。
    for r in records:
        rid = str(r["record_id"])
        if rid not in seen:
            seen.add(rid)
            ordered_ids.append(rid)
    order_index = {rid: i for i, rid in enumerate(ordered_ids)}

    inline_plan = build_inline_plan(doc, order_index, records_by_id)
    replacements_by_anchor = inline_plan["replacements_by_anchor"]
    partial_before = inline_plan["partial_before"]
    partial_after = inline_plan["partial_after"]
    suppress_ids: set[str] = inline_plan["suppress_ids"]
    inline_dispositions = inline_plan["overlay_dispositions"]

    page_overlays = list((doc.get("fallback_overlays") or {}).get("page_fallbacks") or [])
    page_overlay_by_task = {str(x.get("task_id") or ""): x for x in page_overlays if isinstance(x, dict)}
    detached_page_overlays = {
        int(overlay["page_number"]): overlay
        for overlay in page_overlay_by_task.values() if overlay.get("render_without_native_anchor")
    }

    pending_page_numbers = deque(sorted(detached_page_overlays))

    document_units_by_page: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
    for unit in doc.get("document_units") or []:
        document_units_by_page[int(unit["anchor"]["page"])].append(unit)

    # 恢复出的标题可能位于本页其他内容之后。
    # 渲染后若仍有完全匹配的标题行，则使用第一行。
    # 否则仅保留保守的页级标记，不推断记录归属。
    anchor_units_by_record: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    matched_document_unit_ids: set[str] = set()
    for page_number, units in document_units_by_page.items():
        for unit in units:
            first_part = str((unit["anchor"].get("title_parts") or [""])[0])
            if not first_part:
                continue
            for rid in ordered_ids:
                record = records_by_id[rid]
                if page_number not in record_pages(record) or rid in suppress_ids:
                    continue
                mode = record_mode(record)
                if mode in {MODE_PAGE_FALLBACK, MODE_PAGE_LAYOUT_FALLBACK}:
                    candidate = render_page_fallback(record, page_overlay_by_task)
                else:
                    continue
                if first_part in candidate:
                    anchor_units_by_record[rid].append(unit)
                    matched_document_unit_ids.add(str(unit["document_id"]))
                    break

    region_overlays = [
        x for x in ((doc.get("fallback_overlays") or {}).get("region_fallbacks") or [])
        if isinstance(x, dict)
    ]
    region_overlay_by_task = {str(overlay.get("task_id") or ""): overlay for overlay in region_overlays}
    detached_region_overlays = [x for x in region_overlays if not x.get("source_native_record_id")]
    detached_regions_by_page: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
    for ov in detached_region_overlays:
        try:
            detached_regions_by_page[int(ov.get("page_number"))].append(ov)
        except Exception:
            continue
    for pn in detached_regions_by_page:
        detached_regions_by_page[pn].sort(
            key=lambda x: (
                float(((x.get("quality_gate_region") or {}).get("bbox") or {}).get("top", 10**9)),
                str(x.get("task_id") or ""),
            )
        )

    chunks: list[str] = []
    record_dispositions: dict[str, dict[str, Any]] = {}
    rendered_section_count = 0
    rendered_record_count = 0
    content_record_count = 0

    def has_wrapped_content(rendered: str) -> bool:
        # 整页结果和表格在内容缺失时只输出一个标记。
        return "\n" in rendered

    page_fallback_rendered = 0
    page_ocr_fallback_rendered = 0
    page_layout_fallback_rendered = 0
    page_fallback_duplicate_source_suppressed = 0
    rendered_page_fallback_task_ids: set[str] = set()
    region_text_rendered = 0
    region_confirmed_image_rendered = 0
    region_unresolved_rendered = 0
    preserved_visual_rendered = 0
    table_rendered = 0
    paragraph_rendered = 0
    suppressed_duplicate_count = 0
    inline_replacement_count = 0
    inline_partial_supplement_count = 0
    rendered_inline_task_ids: set[str] = set()
    detached_region_rendered_count = 0
    detached_region_rendered_task_ids: set[str] = set()
    detached_region_overlay_dispositions: dict[str, dict[str, Any]] = {}
    current_page_marker: tuple[int, ...] | None = None
    emitted_document_unit_ids: set[str] = set()

    def emit_inline(overlay: dict[str, Any], *, replacement: bool = False) -> None:
        nonlocal inline_replacement_count, inline_partial_supplement_count
        task_id = str(overlay["task_id"])
        if task_id in rendered_inline_task_ids:
            return
        remaining = inline_plan["strip_text_by_task"].get(task_id)
        if remaining == "":
            regions = ", ".join(overlay["member_region_ids"])
            text = f"【保留图示｜第{overlay['page_number']}页｜区域={regions}】"
        else:
            render = render_inline_replacement if replacement else render_inline_partial_supplement
            text = render(overlay, remaining)
        if text:
            append_block(chunks, text)
            rendered_inline_task_ids.add(task_id)
            inline_replacement_count += int(replacement)
            inline_partial_supplement_count += int(not replacement)

    def emit_document_units_for_page(page_number: int) -> None:
        for unit in document_units_by_page.get(page_number, []):
            document_id = str(unit["document_id"])
            if document_id in emitted_document_unit_ids or document_id in matched_document_unit_ids:
                continue
            append_block(chunks, render_document_unit_boundary(unit))
            emitted_document_unit_ids.add(document_id)

    detached_page_dispositions: dict[str, dict[str, Any]] = {}

    def emit_unanchored_page_fallback(page_number: int) -> None:
        nonlocal page_fallback_rendered, page_ocr_fallback_rendered, page_layout_fallback_rendered, content_record_count
        overlay = detached_page_overlays.pop(page_number, None)
        if overlay is None:
            return
        layout = overlay["fallback_kind"] == "LAYOUT"
        rendered = render_page_overlay(overlay, page_number, layout=layout)
        append_block(chunks, rendered)
        page_fallback_rendered += 1
        page_layout_fallback_rendered += int(layout)
        page_ocr_fallback_rendered += int(not layout)
        content_record_count += int(has_wrapped_content(rendered))
        task_id = str(overlay["task_id"])
        rendered_page_fallback_task_ids.add(task_id)
        if has_wrapped_content(rendered):
            detached_page_dispositions[task_id] = {
                "page_number": page_number, "fallback_kind": overlay["fallback_kind"],
            }

    def emit_pending_pages_before(next_page: int | None = None) -> None:
        while pending_page_numbers and (next_page is None or pending_page_numbers[0] < next_page):
            page_number = pending_page_numbers.popleft()
            if page_number in detached_page_overlays:
                append_block(chunks, f"<!-- source-page: {page_number} -->")
                emit_document_units_for_page(page_number)
                emit_unanchored_page_fallback(page_number)

    def emit_detached_regions_for_page(page_number: int, section_id: str) -> None:
        nonlocal region_text_rendered, region_confirmed_image_rendered, region_unresolved_rendered
        nonlocal detached_region_rendered_count
        nonlocal content_record_count
        for ov in detached_regions_by_page.get(page_number, []):
            tid = str(ov.get("task_id") or "")
            if tid and tid in detached_region_rendered_task_ids:
                continue
            rendered, mode, has_content = render_detached_region_overlay(ov)
            if rendered:
                append_block(chunks, rendered)
                content_record_count += int(has_content)
            detached_region_rendered_count += 1
            if mode == MODE_REGION_UNRESOLVED:
                region_unresolved_rendered += 1
                disposition = "RENDERED_DETACHED_REGION_UNRESOLVED"
            elif mode == MODE_REGION_IMAGE_CONFIRMED:
                region_confirmed_image_rendered += 1
                disposition = "RENDERED_DETACHED_REGION_IMAGE_CONFIRMED"
            else:
                region_text_rendered += 1
                disposition = "RENDERED_DETACHED_REGION_TEXT_ENRICHMENT"
            if tid:
                detached_region_rendered_task_ids.add(tid)
                detached_region_overlay_dispositions[tid] = {
                    "disposition": disposition,
                    "page_number": page_number,
                    "section_id": section_id,
                    "source_id": ov.get("source_id"),
                    "anchor_status": ov.get("anchor_status"),
                }

    visited_ids: set[str] = set()
    for sec in doc["sections"]:
        if not isinstance(sec, dict):
            continue
        section_title = str(sec.get("section_title") or "").strip()
        section_id = str(sec.get("section_id") or "")
        section_pages = [int(page) for page in (sec.get("page_numbers") or [])]
        if section_pages:
            emit_pending_pages_before(min(section_pages))
            emit_document_units_for_page(section_pages[0])
        # 未解析的页面没有观测到标题，此处应保持无标题。
        if section_title:
            append_block(chunks, f"# {section_title}")
            rendered_section_count += 1
        current_page_marker = None
        first_native_paragraph_seen = False

        for rid_raw in sec.get("record_ids") or []:
            rid = str(rid_raw)
            record = records_by_id.get(rid)
            if not record or rid in visited_ids:
                continue
            visited_ids.add(rid)

            pages_tuple = tuple(record_pages(record))
            if pages_tuple and pages_tuple != current_page_marker:
                emit_pending_pages_before(pages_tuple[0])
                for source_page in pages_tuple:
                    emit_document_units_for_page(source_page)
                append_block(chunks, first_page_comment(record))
                for source_page in pages_tuple:
                    emit_unanchored_page_fallback(source_page)
                    emit_detached_regions_for_page(source_page, section_id)
                current_page_marker = pages_tuple

            for overlay in partial_before.get(rid, ()):
                emit_inline(overlay)
            for overlay in replacements_by_anchor.get(rid, ()):
                emit_inline(overlay, replacement=True)

            if rid in suppress_ids:
                record_dispositions[rid] = {
                    "disposition": "SUPPRESSED_BY_INLINE_CONTEXT_REPLACEMENT",
                    "section_id": section_id,
                    "page_numbers": list(pages_tuple),
                }
                continue

            vis = visibility(record)
            if vis.startswith("suppressed_"):
                suppressed_duplicate_count += 1
                record_dispositions[rid] = {
                    "disposition": "SUPPRESSED_BY_CANONICAL_VISIBILITY",
                    "visibility": vis,
                    "section_id": section_id,
                    "page_numbers": list(pages_tuple),
                }
                continue

            rtype = str(record.get("record_type") or "")
            mode = record_mode(record)
            rendered = ""
            disposition = ""
            rendered_fallback_task_id = None

            if mode in {MODE_PAGE_FALLBACK, MODE_PAGE_LAYOUT_FALLBACK}:
                # 一个 PAGE 回退任务可对应同一物理页上的多个原生 image_ref，
                # 例如一张由多幅图像组成的扫描页。
                # 规范文档可保留所有源引用，
                # 面向 LLM 的文档按回退任务将整页 OCR 结果只输出一次。
                fallback_task_ids = [
                    str(x)
                    for x in ((record.get("stage10_resolution") or {}).get("fallback_task_ids") or [])
                    if str(x).strip()
                ]
                primary_task_id = fallback_task_ids[0] if fallback_task_ids else ""

                if primary_task_id and primary_task_id in rendered_page_fallback_task_ids:
                    page_fallback_duplicate_source_suppressed += 1
                    record_dispositions[rid] = {
                        "disposition": "SUPPRESSED_DUPLICATE_PAGE_FALLBACK_SOURCE",
                        "section_id": section_id,
                        "page_numbers": list(pages_tuple),
                        "resolution_mode": mode,
                        "record_type": rtype,
                        "fallback_task_ids": fallback_task_ids,
                    }
                    continue

                rendered = render_page_fallback(record, page_overlay_by_task)
                page_fallback_rendered += 1
                if mode == MODE_PAGE_LAYOUT_FALLBACK:
                    disposition = "RENDERED_PAGE_LAYOUT_FALLBACK"
                    page_layout_fallback_rendered += 1
                else:
                    disposition = "RENDERED_PAGE_OCR_FALLBACK"
                    page_ocr_fallback_rendered += 1
                if primary_task_id:
                    rendered_page_fallback_task_ids.add(primary_task_id)
                    if primary_task_id in page_overlay_by_task and has_wrapped_content(rendered):
                        rendered_fallback_task_id = primary_task_id
            elif mode in {MODE_REGION_TEXT, MODE_REGION_IMAGE_CONFIRMED, MODE_REGION_UNRESOLVED, MODE_PRESERVED_VISUAL}:
                rendered, has_content = render_region_record(record, region_overlay_by_task)
                content_record_count += int(has_content)
                disposition = f"RENDERED_{mode}"
                if mode == MODE_REGION_TEXT:
                    region_text_rendered += 1
                elif mode == MODE_REGION_IMAGE_CONFIRMED:
                    region_confirmed_image_rendered += 1
                elif mode == MODE_REGION_UNRESOLVED:
                    region_unresolved_rendered += 1
                else:
                    preserved_visual_rendered += 1
                region_rendered = mode in {MODE_REGION_UNRESOLVED, MODE_REGION_IMAGE_CONFIRMED} or (
                    mode == MODE_REGION_TEXT
                    and "\n" in rendered
                )
                if region_rendered:
                    task_ids = (record.get("stage10_resolution") or {}).get("fallback_task_ids") or []
                    if task_ids and str(task_ids[0]) in region_overlay_by_task:
                        rendered_fallback_task_id = str(task_ids[0])
            elif mode in {MODE_INLINE_MEMBER, MODE_INLINE_COVERED}:
                # 这些 ID 通常已在 suppress_ids 中。
                # 即便未被列出也应省略，避免重复输出独立图像占位符。
                disposition = "SUPPRESSED_STANDALONE_INLINE_IMAGE_REF"
                record_dispositions[rid] = {
                    "disposition": disposition,
                    "section_id": section_id,
                    "page_numbers": list(pages_tuple),
                }
                continue
            elif rtype == "table_ref":
                rendered = render_table(record)
                disposition = "RENDERED_NATIVE_TABLE"
                table_rendered += 1
            elif rtype == "paragraph":
                text = clean_markdown_text(str(record.get("text") or ""))
                if not text:
                    disposition = "EMPTY_NATIVE_PARAGRAPH_SKIPPED"
                    record_dispositions[rid] = {
                        "disposition": disposition,
                        "section_id": section_id,
                        "page_numbers": list(pages_tuple),
                    }
                    continue
                # 保守的章节标题呈现规则。
                # - 只为上方规范章节的标题添加 Markdown 的井号标记。
                # - 原生段落保持正文形式。
                # - 只有首个原生段落可以因重复 PDF 章节标题而隐藏，
                #   例如 PDF 中“三、拟开展研究内容”与规范标题
                #   “第三章 拟展开研究内容”相对应。后续匹配的正文仍保留。
                is_first_native_paragraph = not first_native_paragraph_seen
                first_native_paragraph_seen = True
                if is_first_native_paragraph and heading_equivalent(text, section_title):
                    disposition = "SUPPRESSED_DUPLICATE_SECTION_HEADING"
                    suppressed_duplicate_count += 1
                    record_dispositions[rid] = {
                        "disposition": disposition,
                        "section_id": section_id,
                        "page_numbers": list(pages_tuple),
                    }
                    continue
                rendered = text
                disposition = "RENDERED_NATIVE_PARAGRAPH"
                paragraph_rendered += 1
            elif rtype == "image_ref":
                # 没有更具体规范处理结果的原生 image_ref 仍显式展示。
                page = record_page(record)
                rendered = f"【图示内容｜第{page}页】"
                disposition = "RENDERED_GENERIC_IMAGE_PLACEHOLDER"
                preserved_visual_rendered += 1
            elif rtype == "vector_ref":
                # 缺少文本通道的矢量或图示证据仍须保留。
                page = record_page(record)
                rendered = f"【图形/向量内容｜第{page}页】"
                disposition = "RENDERED_GENERIC_VECTOR_PLACEHOLDER"
                preserved_visual_rendered += 1
            else:
                text = clean_markdown_text(str(record.get("text") or ""))
                if text:
                    rendered = text
                    disposition = "RENDERED_OTHER_TEXT_RECORD"
                else:
                    disposition = "UNSUPPORTED_EMPTY_RECORD_SKIPPED"
                    record_dispositions[rid] = {
                        "disposition": disposition,
                        "section_id": section_id,
                        "page_numbers": list(pages_tuple),
                    }
                    continue

            if rendered:
                if disposition in {"RENDERED_NATIVE_PARAGRAPH", "RENDERED_OTHER_TEXT_RECORD"} or (
                    (rtype == "table_ref" or mode in {MODE_PAGE_FALLBACK, MODE_PAGE_LAYOUT_FALLBACK})
                    and has_wrapped_content(rendered)
                ):
                    content_record_count += 1
                positions: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
                for unit in anchor_units_by_record.get(rid, []):
                    first_part = str(unit["anchor"]["title_parts"][0])
                    match = rendered.find(first_part)
                    line_start = rendered.rfind("\n", 0, match) + 1 if match >= 0 else 0
                    positions[line_start].append(unit)
                for position in sorted(positions, reverse=True):
                    block = "\n".join(render_document_unit_boundary(unit) for unit in positions[position])
                    rendered = rendered[:position] + block + "\n" + rendered[position:]
                    emitted_document_unit_ids.update(str(unit["document_id"]) for unit in positions[position])
                append_block(chunks, rendered)
                rendered_record_count += 1
                record_dispositions[rid] = {
                    "disposition": disposition,
                    "section_id": section_id,
                    "page_numbers": list(pages_tuple),
                    "resolution_mode": mode,
                    "record_type": rtype,
                }
                if rendered_fallback_task_id is not None:
                    record_dispositions[rid]["rendered_fallback_task_id"] = rendered_fallback_task_id

            for overlay in partial_after.get(rid, ()):
                emit_inline(overlay)

        if section_pages:
            emit_pending_pages_before(max(section_pages) + 1)

    emit_pending_pages_before()

    # 某页可能只有质量证据补充的源视觉区域，没有能使常规页面循环访问该页
    # 的原生记录。将剩余区域追加到文末，明确标记位置未解析，
    # 避免猜测其阅读顺序锚点。
    remaining_detached = [
        ov for ov in detached_region_overlays
        if str(ov.get("task_id") or "") not in detached_region_rendered_task_ids
    ]
    if remaining_detached:
        append_block(chunks, "【未进入主结构流的区域识别补充｜正文相对位置未恢复】")
        for ov in sorted(remaining_detached, key=lambda x: (int(x.get("page_number", 0) or 0), str(x.get("task_id") or ""))):
            try:
                pn = int(ov.get("page_number"))
            except Exception:
                pn = 0
            if pn > 0:
                append_block(chunks, f"<!-- source-page: {pn} -->")
            emit_detached_regions_for_page(pn, "UNANCHORED_REGION_SUPPLEMENT")

    # 锚点未被访问或记录不可见时，仍保留已接受的局部识别。
    pending_inline = [
        overlay for overlay in (doc.get("fallback_overlays") or {}).get("inline_contexts") or []
        if isinstance(overlay, dict)
        and (task_id := str(overlay.get("task_id") or "")) not in rendered_inline_task_ids
        and inline_dispositions[task_id]["mode"] != "EMPTY_OVERLAY_SKIPPED"
    ]
    if pending_inline:
        append_block(chunks, "【局部识别补充】")
        for overlay in pending_inline:
            emit_inline(overlay)
            inline_dispositions[str(overlay["task_id"])] = {
                "mode": "UNANCHORED_SUPPLEMENT", "page_number": overlay.get("page_number"),
            }

    markdown = "\n".join(chunks)
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip() + "\n"

    # 覆盖与完整性校验。
    all_record_ids = set(records_by_id)
    accounted_record_ids = set(record_dispositions)
    unaccounted = sorted(all_record_ids - accounted_record_ids)

    summary = doc.get("summary") or {}
    expected_page = int(summary.get("page_fallback_count", 0))
    expected_page_ocr = int(summary.get("page_ocr_fallback_count", expected_page))
    expected_page_layout = int(summary.get("page_layout_fallback_count", 0))
    expected_region = int(summary.get("region_fallback_count", 0))
    expected_confirmed_image = int(summary.get("region_confirmed_image_count", 0))
    expected_detached_region = int(summary.get("detached_region_fallback_count", 0))
    expected_inline = int(summary.get("inline_context_count", 0))
    expected_terminal = int(summary.get("terminal_preserve_count", 0))
    expected_failures = int(summary.get("pipeline_failure_count", 0))

    inline_accounted = len(rendered_inline_task_ids)

    validation_errors: list[str] = []
    if duplicate_references:
        validation_errors.append(f"章节重复引用记录：{', '.join(sorted(duplicate_references))}")
    if unaccounted:
        validation_errors.append(f"unaccounted records: {len(unaccounted)}")
    if page_fallback_rendered != expected_page:
        validation_errors.append(f"PAGE fallback rendered={page_fallback_rendered}, expected={expected_page}")
    if page_ocr_fallback_rendered != expected_page_ocr:
        validation_errors.append(
            f"PAGE OCR fallback rendered={page_ocr_fallback_rendered}, expected={expected_page_ocr}"
        )
    if page_layout_fallback_rendered != expected_page_layout:
        validation_errors.append(
            f"PAGE layout fallback rendered={page_layout_fallback_rendered}, expected={expected_page_layout}"
        )
    rendered_regions = region_text_rendered + region_confirmed_image_rendered + region_unresolved_rendered
    if rendered_regions != expected_region:
        validation_errors.append(
            f"REGION rendered={rendered_regions}, expected={expected_region}"
        )
    if region_confirmed_image_rendered != expected_confirmed_image:
        validation_errors.append(
            f"confirmed images rendered={region_confirmed_image_rendered}, expected={expected_confirmed_image}"
        )
    if detached_region_rendered_count != expected_detached_region:
        validation_errors.append(
            f"detached REGION rendered={detached_region_rendered_count}, expected={expected_detached_region}"
        )
    if region_unresolved_rendered != expected_terminal:
        validation_errors.append(
            f"terminal region placeholders={region_unresolved_rendered}, expected={expected_terminal}"
        )
    if inline_accounted != expected_inline:
        validation_errors.append(f"INLINE overlays rendered={inline_accounted}, expected={expected_inline}")
    if expected_failures != 0:
        validation_errors.append(f"canonical document contains pipeline failures={expected_failures}")

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "stage": ARTIFACT_STAGE,
        "substage": ARTIFACT_SUBSTAGE,
        "name": "llm_ready_renderer",
        "version": VERSION,
        "artifact_role": ARTIFACT_ROLE,
        "source_file": doc.get("source_file"),
        "page_count": doc.get("page_count"),
        "canonical_sha256": canonical_digest(doc),
        "markdown_sha256": sha256(markdown.encode("utf-8")).hexdigest(),
        "status": "PASS" if not validation_errors else "FAIL",
        "principles": [
            "Render only from the canonical document; do not re-open the PDF and do not run OCR.",
            "Use canonical section order and record order as the semantic backbone.",
            "Only canonical/template-aligned section titles are emitted as Markdown headings; native paragraphs are never promoted to subheadings by numbering, length, font, or geometry heuristics.",
            "Whole-page OCR fallback replaces PAGE_FALLBACK_SOURCE records only on OCR_REQUIRED pages.",
            "Whole-page layout fallback replaces PAGE_LAYOUT_FALLBACK_SOURCE records only on LAYOUT_FALLBACK_REQUIRED pages and remains explicitly labeled as structure recovery.",
            "A whole-page fallback is serialized once per fallback task even when multiple native source records on that page share the same task.",
            "Region OCR is explicit enrichment; RapidOCR line-box geometry is preserved internally, while LLM-facing Markdown uses ordinary text for low-risk regions, coarse row grouping for manageable 2D regions, and bounded compact labels for dense complex diagrams; coordinates and semantic relations are never invented in Markdown.",
            "All injected fallback content uses explicit begin/end semantic boundaries so downstream LLMs do not infer scope from blank lines.",
            "Terminal-preserved regions remain explicit placeholders instead of synthesized text.",
            "Structured tables are serialized as plain readable text, not Markdown grid tables.",
            "Inline-context overlays may replace only fully-contained native fragments; partial overlaps remain native and receive an explicit supplement.",
            "Canonical visibility suppression is respected to avoid table/text duplication.",
            "Ground Truth and benchmark labels are not used at runtime.",
        ],
        "summary": {
            "section_count": rendered_section_count,
            "canonical_record_count": len(records),
            "record_disposition_count": len(record_dispositions),
            "rendered_record_count": rendered_record_count,
            "has_usable_content": bool(
                rendered_section_count or content_record_count
                or inline_replacement_count or inline_partial_supplement_count
            ),
            "paragraph_rendered_count": paragraph_rendered,
            "table_rendered_count": table_rendered,
            "page_fallback_rendered_count": page_fallback_rendered,
            "page_ocr_fallback_rendered_count": page_ocr_fallback_rendered,
            "page_layout_fallback_rendered_count": page_layout_fallback_rendered,
            "page_fallback_duplicate_source_suppressed_count": page_fallback_duplicate_source_suppressed,
            "region_text_enrichment_rendered_count": region_text_rendered,
            "region_confirmed_image_rendered_count": region_confirmed_image_rendered,
            "region_unresolved_placeholder_count": region_unresolved_rendered,
            "detached_region_rendered_count": detached_region_rendered_count,
            "preserved_visual_placeholder_count": preserved_visual_rendered,
            "inline_replacement_count": inline_replacement_count,
            "inline_partial_supplement_count": inline_partial_supplement_count,
            "inline_overlay_accounted_count": inline_accounted,
            "suppressed_duplicate_count": suppressed_duplicate_count,
            "unaccounted_record_count": len(unaccounted),
            "markdown_char_count": len(markdown),
            "ground_truth_used": False,
        },
        "expected_from_canonical": {
            "page_fallback_count": expected_page,
            "page_ocr_fallback_count": expected_page_ocr,
            "page_layout_fallback_count": expected_page_layout,
            "region_fallback_count": expected_region,
            "region_confirmed_image_count": expected_confirmed_image,
            "detached_region_fallback_count": expected_detached_region,
            "inline_context_count": expected_inline,
            "terminal_preserve_count": expected_terminal,
            "pipeline_failure_count": expected_failures,
        },
        "inline_overlay_dispositions": inline_dispositions,
        "rendered_inline_task_ids": sorted(rendered_inline_task_ids),
        "detached_region_overlay_dispositions": detached_region_overlay_dispositions,
        "validation": {
            "pass": not validation_errors,
            "errors": validation_errors,
            "unaccounted_record_ids": unaccounted,
        },
        "record_dispositions": record_dispositions,
    }
    if detached_page_dispositions:
        manifest["detached_page_fallback_dispositions"] = detached_page_dispositions
    return markdown, manifest
