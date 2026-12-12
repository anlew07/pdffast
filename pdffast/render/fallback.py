"""定位并呈现整页、区域和内联回退结果。"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from pdffast.canonical.records import finite_bbox, record_bbox_on_page, record_is_contained_on_page, record_pages
from pdffast.providers.normalizers.markdown import extract_formulas

from .markdown import (
    clean_markdown_text,
    neutralize_nested_markdown_headings,
    nonempty_text_channel,
    raw_or_content,
    record_page,
    table_content,
)
from .spatial import (
    _MACHINE_CODE_SUPPRESSION_MARKER,
    render_coarse_spatial_rows,
    render_complex_spatial_compact,
    render_machine_code_safety_block,
    spatial_render_strategy,
)

MODE_REGION_TEXT = "REGION_TEXT_ENRICHMENT"
MODE_REGION_UNRESOLVED = "REGION_PRESERVED_UNRESOLVED"
MODE_REGION_IMAGE_CONFIRMED = "REGION_IMAGE_CONFIRMED"
PRESERVE_CONFIRMED_IMAGE = "PRESERVE_CONFIRMED_IMAGE"
MODE_PRESERVED_VISUAL = "PRESERVED_NATIVE_VISUAL"
MODE_INLINE_MEMBER = "INLINE_CONTEXT_MEMBER"
MODE_INLINE_COVERED = "INLINE_CONTEXT_COVERED"
MODE_PAGE_FALLBACK = "PAGE_FALLBACK_SOURCE"
MODE_PAGE_LAYOUT_FALLBACK = "PAGE_LAYOUT_FALLBACK_SOURCE"

INLINE_REPLACEMENT_NOTE = "INLINE_CONTEXT_REPLACEMENT"
INLINE_PARTIAL_NOTE = "INLINE_CONTEXT_PARTIAL_SUPPLEMENT"


def _strip_native_caption_lines(overlay: dict[str, Any], records: list[dict[str, Any]]) -> tuple[str, list[str]] | None:
    content = overlay.get("fallback_content") or {}
    if any((content.get(k) or {}).get("items") for k in ("tables", "formulas", "relations")):
        return None
    edges = finite_bbox(overlay.get("source_bbox"))
    if edges is None:
        return None
    # Stage8 将裁图坐标舍入到小数点后四位，原生词仍保留全精度。
    x0, top, x1, bottom = edges
    crop = {"x0": x0 - 0.00005, "top": top - 0.00005, "x1": x1 + 0.00005, "bottom": bottom + 0.00005}
    # 同一裁图内的印刷标签和 OCR 行须一一对应。部分重叠的同名标签也会使来源不确定。
    by_text: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        if (record.get("record_type") == "paragraph"
                and not str(record.get("effective_visibility") or "").startswith("suppressed_")):
            by_text[" ".join(str(record.get("text") or "").split())].append(record)
    lines = raw_or_content(content).splitlines()
    labels = [" ".join(line.split()) for line in lines]
    counts = Counter(labels)
    retained, matched_ids = [], []
    for line, label in zip(lines, labels):
        candidates = by_text.get(label, [])
        if (label and counts[label] == 1 and len(candidates) == 1
                and record_is_contained_on_page(candidates[0], overlay["page_number"], crop)):
            matched_ids.append(candidates[0]["record_id"])
        else:
            retained.append(line)
    return ("\n".join(retained).strip(), matched_ids) if matched_ids else None


def is_recovered_native_table(record: dict[str, Any]) -> bool:
    if (record.get("record_type") != "table_ref"
            or str(record.get("effective_visibility") or "").startswith("suppressed_")):
        return False
    status = record.get("materialization_status")
    # 旧产物未记录物化状态时，沿用原生表格渲染的内容判定。
    return status == "materialized" or (status is None and bool(table_content(record)))


def build_inline_plan(doc: dict[str, Any], order_index: dict[str, int], records_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    inline_overlays = list((doc.get("fallback_overlays") or {}).get("inline_contexts") or [])
    replacements_by_anchor: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    partial_before: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    partial_after: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    suppress_ids: set[str] = set()
    overlay_dispositions: dict[str, dict[str, Any]] = {}

    overlaps = []
    protected_native_ids: set[str] = set()
    strip_captions: dict[str, tuple[str, list[str]]] = {}
    partial_record_ids: set[str] = set()
    for ov in inline_overlays:
        if not isinstance(ov, dict):
            continue
        tid = str(ov.get("task_id") or "")
        page = ov.get("page_number")
        if not raw_or_content(ov.get("fallback_content")):
            overlay_dispositions[tid] = {"mode": "EMPTY_OVERLAY_SKIPPED", "page_number": page}
            continue

        partial_ids = {
            rid for rid in map(str, ov.get("partially_overlapping_native_record_ids") or [])
            if rid in records_by_id and page in record_pages(records_by_id[rid])
        }
        full_ids = []
        for rid in map(str, ov.get("fully_contained_native_record_ids") or []):
            record = records_by_id.get(rid)
            if record is None:
                continue
            pages = record_pages(record)
            if record_is_contained_on_page(record, page, ov.get("source_bbox")):
                full_ids.append(rid)
                mode = (record.get("stage10_resolution") or {}).get("mode")
                if mode in {MODE_REGION_TEXT, MODE_REGION_IMAGE_CONFIRMED, MODE_REGION_UNRESOLVED}:
                    # 完全落入裁图的独立区域任务仍需在自己的锚点输出。
                    protected_native_ids.add(rid)
                if is_recovered_native_table(record):
                    protected_native_ids.add(rid)
            elif page in pages:
                # 旧产物的完全覆盖标记仍需与物理页片段和裁剪框核对。
                partial_ids.add(rid)
        if ov.get("context_mode") == "contiguous_pdf_image_strips":
            # 合裁可能完整覆盖原生标签。该标签须保留，即使 OCR 猜错或漏字。
            protected_native_ids.update(
                rid for rid in full_ids if records_by_id[rid].get("record_type") != "image_ref"
            )
            candidates = sorted(partial_ids | set(full_ids), key=order_index.__getitem__)
            filtered = _strip_native_caption_lines(ov, [records_by_id[rid] for rid in candidates])
            if filtered is not None:
                strip_captions[tid] = filtered
                protected_native_ids.update(filtered[1])
        overlaps.append((ov, full_ids, partial_ids))
        partial_record_ids.update(partial_ids)

    for ov, full_ids, partial_ids in overlaps:
        tid = str(ov.get("task_id") or "")
        page = ov.get("page_number")
        # 多个裁剪框引用同一记录时，保留被任一裁剪框部分覆盖的原文。
        partial_ids = sorted(partial_ids | (set(full_ids) & partial_record_ids), key=order_index.__getitem__)
        full_ids = [rid for rid in full_ids if rid not in partial_record_ids and rid not in protected_native_ids]
        if full_ids:
            anchor = min(full_ids, key=lambda rid: order_index.get(rid, 10**9))
            replacements_by_anchor[anchor].append(ov)
            suppress_ids.update(full_ids)
            overlay_dispositions[tid] = {
                "mode": INLINE_REPLACEMENT_NOTE,
                "page_number": ov.get("page_number"),
                "anchor_record_id": anchor,
                "suppressed_record_ids": full_ids,
                "partial_record_ids_preserved": partial_ids,
            }
            continue

        # 仅部分重叠的补充内容无权改写原生段落。
        # 将更丰富的上下文作为明确的补充内容放在附近，
        # 由几何位置决定放在所重叠原生记录的前面还是后面。
        if partial_ids:
            anchor = min(partial_ids, key=lambda rid: order_index.get(rid, 10**9))
            rec = records_by_id[anchor]
            obox = ov.get("source_bbox") or {}
            rbox = record_bbox_on_page(rec, page) or {}
            try:
                otop = float(obox.get("top"))
                rtop = float(rbox.get("top"))
                rbottom = float(rbox.get("bottom"))
                rel = (otop - rtop) / max(1.0, rbottom - rtop)
            except Exception:
                rel = 1.0
            if rel <= 0.20:
                partial_before[anchor].append(ov)
                position = "before"
            else:
                partial_after[anchor].append(ov)
                position = "after"
            overlay_dispositions[tid] = {
                "mode": INLINE_PARTIAL_NOTE,
                "page_number": ov.get("page_number"),
                "anchor_record_id": anchor,
                "position": position,
                "partial_record_ids_preserved": partial_ids,
            }
        else:
            # 缺少有效的原生锚点时，将内容加入延后列表并展示在章节末尾。
            overlay_dispositions[tid] = {
                "mode": "UNANCHORED_SUPPLEMENT",
                "page_number": ov.get("page_number"),
            }

    for tid, (remaining, caption_ids) in strip_captions.items():
        overlay_dispositions[tid]["matched_native_caption_ids"] = caption_ids
        if not remaining and len(caption_ids) == 1:
            overlay_dispositions[tid]["duplicate_native_record_id"] = caption_ids[0]
    return {
        "replacements_by_anchor": replacements_by_anchor,
        "partial_before": dict(partial_before),
        "partial_after": dict(partial_after),
        "suppress_ids": suppress_ids,
        "overlay_dispositions": overlay_dispositions,
        "strip_text_by_task": {tid: remaining for tid, (remaining, _) in strip_captions.items()},
    }


def _inline_formulas(content: dict[str, Any] | None) -> dict[str, Any]:
    formulas = (content or {}).get("formulas") if isinstance(content, dict) else None
    if not isinstance(formulas, dict) or formulas.get("availability") != "AVAILABLE":
        return {}
    by_latex = {}
    for item in formulas.get("items") or []:
        if isinstance(item, dict) and (latex := str(item.get("latex") or "").strip()):
            by_latex.setdefault(latex, item.get("kind"))
    return by_latex


def _with_strip_formulas(raw: str, formulas: dict[str, Any]) -> str:
    if not formulas:
        return raw
    present = {item["latex"] for item in extract_formulas(raw)}
    missing = [
        f"$$\n{latex}\n$$" if kind == "block" else f"${latex}$"
        for latex, kind in formulas.items() if latex not in present
    ]
    return "\n\n".join([raw, *missing])


def render_inline_replacement(overlay: dict[str, Any], text: str | None = None) -> str:
    content = overlay.get("fallback_content")
    raw = clean_markdown_text(raw_or_content(content) if text is None else text)
    if not raw:
        return ""
    if overlay.get("context_mode") == "contiguous_pdf_image_strips":
        raw = _with_strip_formulas(raw, _inline_formulas(content))
    tid = str(overlay.get("task_id") or "")
    page = overlay.get("page_number")
    return (
        f"<!-- inline-context-replacement: {tid}; page: {page} -->\n"
        f"【局部识别替换开始｜第{page}页】\n"
        f"{raw}\n"
        f"【局部识别替换结束】"
    )


def render_inline_partial_supplement(overlay: dict[str, Any], text: str | None = None) -> str:
    content = overlay.get("fallback_content")
    raw = clean_markdown_text(raw_or_content(content) if text is None else text)
    if not raw:
        return ""
    tid = str(overlay.get("task_id") or "")
    page = overlay.get("page_number")

    formulas = _inline_formulas(content)
    if overlay.get("context_mode") == "contiguous_pdf_image_strips":
        raw = _with_strip_formulas(raw, formulas)
    elif formulas:
        # 普通部分重叠保留原生文本，只补充公式以避免重复上下文。
        rendered_formula = "；".join(f"${latex}$" for latex in list(formulas)[:8])
        return (
            f"<!-- inline-context-supplement: {tid}; page: {page} -->\n"
            f"【局部公式/符号识别补充开始｜第{page}页】\n"
            f"{rendered_formula}\n"
            f"【局部公式/符号识别补充结束】"
        )

    return (
        f"<!-- inline-context-supplement: {tid}; page: {page} -->\n"
        f"【局部上下文识别补充开始｜第{page}页】\n"
        f"{raw}\n"
        f"【局部上下文识别补充结束】"
    )


def render_region_record(
    record: dict[str, Any], overlay_by_task: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, bool]:
    res = record.get("stage10_resolution") or {}
    mode = str(res.get("mode") or "")
    page = record_page(record)
    rtype = str(record.get("record_type") or "")

    # 优先使用规范文档来源信息中的区域 ID，其次使用稳定的原生记录 ID。
    # 运行时任务 ID 不作为语义 ID 输出。
    region_id = str(
        res.get("source_region_id")
        or record.get("source_id")
        or record.get("region_id")
        or record.get("record_id")
        or ""
    ).strip()
    region_meta = f"｜区域={region_id}" if region_id else ""

    if rtype == "vector_ref":
        noun = "图形/向量区域"
        start = "图形/向量区域文字识别开始"
        end = "图形/向量区域文字识别结束"
        unresolved = "图形/向量内容未解析"
        preserved = "图形/向量内容"
    elif rtype == "image_ref":
        noun = "图示区域"
        start = "图示文字识别开始"
        end = "图示文字识别结束"
        unresolved = "图示内容未解析"
        preserved = "图示内容"
    else:
        # 未来新增的非文本引用保留明确的类型，避免误标为图像。
        noun = "非文本区域"
        start = "非文本区域文字识别开始"
        end = "非文本区域文字识别结束"
        unresolved = "非文本区域未解析"
        preserved = "非文本区域"

    if mode == MODE_REGION_IMAGE_CONFIRMED:
        return f"【图示区域｜第{page}页{region_meta}｜保留原始图像】", False
    if mode == MODE_REGION_TEXT:
        fallback_content = res.get("fallback_content")
        if "fallback_content" not in res and overlay_by_task is not None:
            task_id = next(iter(res.get("fallback_task_ids") or []), None)
            fallback_content = overlay_by_task.get(task_id, {}).get("fallback_content")
        machine_code_block = render_machine_code_safety_block(
            fallback_content,
            page=page,
            region_meta=region_meta,
        )
        if machine_code_block:
            return machine_code_block, not machine_code_block.startswith(_MACHINE_CODE_SUPPRESSION_MARKER)
        text = clean_markdown_text(nonempty_text_channel(fallback_content))
        strategy = spatial_render_strategy(fallback_content)
        if strategy == "COARSE_2D_ROWS":
            spatial = render_coarse_spatial_rows(fallback_content)
            if spatial:
                spatial_start = (
                    "图示文字识别开始" if rtype == "image_ref"
                    else "图形/向量区域文字识别开始" if rtype == "vector_ref"
                    else "非文本区域文字识别开始"
                )
                spatial_end = (
                    "图示文字识别结束" if rtype == "image_ref"
                    else "图形/向量区域文字识别结束" if rtype == "vector_ref"
                    else "非文本区域文字识别结束"
                )
                return (
                    f"【{spatial_start}｜第{page}页{region_meta}"
                    f"｜二维布局粗略保留｜结构关系未恢复】\n"
                    f"{spatial}\n"
                    f"【{spatial_end}】"
                ), True
        elif strategy == "COMPLEX_COMPACT":
            compact, has_content = render_complex_spatial_compact(fallback_content)
            if compact:
                complex_start = (
                    "复杂图示开始" if rtype == "image_ref"
                    else "复杂图形/向量区域开始" if rtype == "vector_ref"
                    else "复杂非文本区域开始"
                )
                complex_end = (
                    "复杂图示结束" if rtype == "image_ref"
                    else "复杂图形/向量区域结束" if rtype == "vector_ref"
                    else "复杂非文本区域结束"
                )
                return (
                    f"【{complex_start}｜第{page}页{region_meta}｜结构关系未恢复】\n"
                    f"{compact}\n"
                    f"【{complex_end}】"
                ), has_content
        if not text:
            return (
                f"【{noun}｜第{page}页{region_meta}"
                f"｜OCR文本为空，原始区域已保留】"
            ), False
        return (
            f"【{start}｜第{page}页{region_meta}｜结构关系未恢复】\n"
            f"{text}\n"
            f"【{end}】"
        ), True
    if mode == MODE_REGION_UNRESOLVED:
        return (
            f"【{unresolved}｜第{page}页{region_meta}"
            f"｜原始区域已保留】"
        ), False
    if mode == MODE_PRESERVED_VISUAL:
        return (
            f"【{preserved}｜第{page}页{region_meta}"
            f"｜保留原始区域】"
        ), False
    return "", False


def render_detached_region_overlay(overlay: dict[str, Any]) -> tuple[str, str, bool]:
    """渲染仅有源文件证据、没有原生文本流锚点的区域。

    输出明确标识该区域未进入原生结构主流程。
    因此只展示恢复的文本，
    不推测它在原生段落间的具体阅读顺序位置。
    """
    page = overlay.get("page_number")
    qgr = overlay.get("quality_gate_region") or {}
    region_id = str(qgr.get("region_id") or overlay.get("source_id") or "").strip()
    region_type = str(qgr.get("region_type") or "").strip().lower()
    region_meta = f"｜区域={region_id}" if region_id else ""

    if region_type == "image":
        noun = "图示区域"
        start = "未进入主结构流的图示文字识别开始"
        end = "未进入主结构流的图示文字识别结束"
        unresolved = "未进入主结构流的图示内容未解析"
    elif region_type == "vector":
        noun = "图形/向量区域"
        start = "未进入主结构流的图形/向量文字识别开始"
        end = "未进入主结构流的图形/向量文字识别结束"
        unresolved = "未进入主结构流的图形/向量内容未解析"
    else:
        noun = "非文本区域"
        start = "未进入主结构流的非文本区域文字识别开始"
        end = "未进入主结构流的非文本区域文字识别结束"
        unresolved = "未进入主结构流的非文本区域未解析"

    note = "原始区域未进入原生文本流，正文相对位置未恢复"
    if bool(overlay.get("terminal_fallback_applied")):
        return (
            f"【{unresolved}｜第{page}页{region_meta}｜{note}】",
            MODE_REGION_UNRESOLVED, False,
        )
    if overlay.get("render_policy") == PRESERVE_CONFIRMED_IMAGE:
        return (
            f"【图示区域｜第{page}页{region_meta}｜保留原始图像｜{note}】",
            MODE_REGION_IMAGE_CONFIRMED, False,
        )

    fallback_content = overlay.get("fallback_content")
    machine_code_block = render_machine_code_safety_block(
        fallback_content,
        page=page,
        region_meta=region_meta,
        detached_note=note,
    )
    if machine_code_block:
        return machine_code_block, MODE_REGION_TEXT, not machine_code_block.startswith(_MACHINE_CODE_SUPPRESSION_MARKER)
    text = clean_markdown_text(nonempty_text_channel(fallback_content))
    strategy = spatial_render_strategy(fallback_content)
    if strategy == "COARSE_2D_ROWS":
        spatial = render_coarse_spatial_rows(fallback_content)
        if spatial:
            return (
                f"【未进入主结构流的{noun}文字识别开始｜第{page}页{region_meta}"
                f"｜二维布局粗略保留｜原始区域未进入原生文本流，正文相对位置与结构关系未恢复】\n"
                f"{spatial}\n"
                f"【未进入主结构流的{noun}文字识别结束】",
                MODE_REGION_TEXT, True,
            )
    elif strategy == "COMPLEX_COMPACT":
        compact, has_content = render_complex_spatial_compact(fallback_content)
        if compact:
            return (
                f"【未进入主结构流的复杂{noun}开始｜第{page}页{region_meta}"
                f"｜原始区域未进入原生文本流，正文相对位置与结构关系未恢复】\n"
                f"{compact}\n"
                f"【未进入主结构流的复杂{noun}结束】",
                MODE_REGION_TEXT, has_content,
            )
    if not text:
        return (
            f"【{noun}｜第{page}页{region_meta}｜OCR文本为空｜{note}】",
            MODE_REGION_TEXT, False,
        )
    return (
        f"【{start}｜第{page}页{region_meta}｜{note}】\n"
        f"{text}\n"
        f"【{end}】",
        MODE_REGION_TEXT, True,
    )


def render_page_fallback(record: dict[str, Any], page_overlay_by_task: dict[str, dict[str, Any]]) -> str:
    res = record.get("stage10_resolution") or {}
    tids = [str(x) for x in (res.get("fallback_task_ids") or []) if str(x)]
    page = record_page(record)
    mode = str(res.get("mode") or "")
    if not tids:
        if mode == MODE_PAGE_LAYOUT_FALLBACK:
            return f"【整页结构解析失败｜第{page}页｜解析结果缺失】"
        return f"【整页识别失败｜第{page}页｜OCR结果缺失】"

    ov = page_overlay_by_task.get(tids[0])
    if not ov:
        if mode == MODE_PAGE_LAYOUT_FALLBACK:
            return f"【整页结构解析失败｜第{page}页｜task={tids[0]}｜解析结果缺失】"
        return f"【整页识别失败｜第{page}页｜task={tids[0]}｜OCR结果缺失】"

    return render_page_overlay(ov, page, layout=mode == MODE_PAGE_LAYOUT_FALLBACK)


def render_page_overlay(overlay: dict[str, Any], page: int, *, layout: bool) -> str:
    if layout:
        # 优先使用服务商的原始 Markdown，其中可能保留明确的阅读顺序、表格和公式。
        # 将服务商的标题降为普通正文，
        # 最终 Markdown 只将规范文档的章节标题渲染为标题。
        text = clean_markdown_text(raw_or_content(overlay.get("fallback_content")))
        if not text:
            text = clean_markdown_text(nonempty_text_channel(overlay.get("fallback_content")))
        text = clean_markdown_text(neutralize_nested_markdown_headings(text))
        if not text:
            return f"【整页结构解析失败｜第{page}页｜未恢复可靠结构化内容】"
        return (
            f"【整页结构解析开始｜第{page}页｜结构由布局解析器恢复】\n"
            f"{text}\n"
            f"【整页结构解析结束】"
        )

    fallback_content = overlay.get("fallback_content")
    text_obj = (
        fallback_content.get("text")
        if isinstance(fallback_content, dict)
        else None
    )
    if not isinstance(text_obj, dict):
        text_obj = {}

    source_format = str(text_obj.get("source_format") or "")
    raw_markdown = str(text_obj.get("raw_content") or "").strip()

    # 保留支持 Markdown 的服务商明确输出的结构。
    # 纯 OCR 服务商继续使用规范化纯文本。
    if source_format in {"markdown", "html_markdown"} and raw_markdown:
        text = clean_markdown_text(
            neutralize_nested_markdown_headings(raw_markdown)
        )
    else:
        text = clean_markdown_text(nonempty_text_channel(fallback_content))

    if not text:
        return f"【整页识别失败｜第{page}页｜未恢复可靠文本】"
    # OCR 回退正文归入当前规范章节，无需新增 Markdown 标题。
    return (
        f"【整页识别开始｜第{page}页】\n"
        f"{text}\n"
        f"【整页识别结束】"
    )
