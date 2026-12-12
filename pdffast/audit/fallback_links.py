"""核对整页与区域回退的任务、源记录和渲染位置。"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from pdffast.canonical._assembly import map_qg_region_to_native_record
from pdffast.canonical.records import bbox_area, bbox_close, record_pages
from pdffast.fallback.predictions import is_image_only_prediction
from pdffast.render.fallback import (
    MODE_PAGE_FALLBACK,
    MODE_PAGE_LAYOUT_FALLBACK,
    MODE_REGION_IMAGE_CONFIRMED,
    MODE_REGION_TEXT,
    MODE_REGION_UNRESOLVED,
    PRESERVE_CONFIRMED_IMAGE,
)


def confirmed_image_source_matches(overlay: dict[str, Any], region: dict[str, Any]) -> bool:
    source = overlay.get("quality_gate_region") or {}
    probe = region.get("raster_probe")
    hints = probe.get("probe_hints") if isinstance(probe, dict) else None
    if not isinstance(hints, dict) or hints.get("source_photo_candidate") is not True:
        return False
    content = overlay.get("fallback_content")
    if not isinstance(content, dict) or not isinstance(source, dict):
        return False
    bbox = region.get("bbox")
    if (bbox_area(bbox) <= 0 or not bbox_close(overlay.get("source_bbox"), bbox, tol=0)
            or not bbox_close(source.get("bbox"), bbox, tol=0)):
        return False
    provider = content.get("provider")
    if not isinstance(provider, dict) or provider.get("name") != overlay.get("selected_provider"):
        return False
    try:
        image_only = is_image_only_prediction(content)
    except (AttributeError, TypeError):
        # 独立审计读取已保存的 JSON，损坏的识别通道记为未通过。
        return False
    return (
        image_only and region.get("region_type") == source.get("region_type") == "image"
        and source.get("region_id") == overlay.get("source_id")
        and source.get("source_refs") == region.get("source_refs")
        and source.get("source_image_index") == region.get("source_image_index")
        and overlay.get("terminal_fallback_applied") is False
        and overlay.get("pipeline_failure") is False
        and overlay.get("source_content_preserved") is True
        and bool(overlay.get("selected_provider"))
    )


def check_anchored_region_links(
    overlays: list[dict[str, Any]],
    region_record_ids: list[str],
    quality_regions: dict[str, dict[str, Any]],
    native_by_id: dict[str, dict[str, Any]],
    canonical_by_id: dict[str, dict[str, Any]],
    dispositions: dict[str, Any],
    *,
    check_rendered_tasks: bool,
) -> list[str]:
    errors: list[str] = []
    task_ids = {overlay.get("task_id") for overlay in overlays}
    if None in task_ids or "" in task_ids or len(task_ids) != len(overlays):
        errors.append("区域回退任务标识缺失或重复")
    anchors = [overlay for overlay in overlays if overlay.get("source_native_record_id")]
    if not anchors and not region_record_ids:
        return errors
    by_page: dict[int, list[str]] = defaultdict(list)
    for rid, record in native_by_id.items():
        for page in record_pages(record):
            by_page[page].append(rid)

    anchor_counts = Counter(overlay["source_native_record_id"] for overlay in anchors)
    if anchor_counts != Counter(region_record_ids):
        errors.append("区域回退与原生锚点未一一对应")

    for overlay in anchors:
        task_id = overlay.get("task_id")
        source_id = overlay.get("source_id")
        record_id = overlay["source_native_record_id"]
        page = overlay.get("page_number")
        source_region = quality_regions.get(source_id)
        record = canonical_by_id.get(record_id) or {}
        resolution = record.get("stage10_resolution") or {}
        mode = MODE_REGION_UNRESOLVED if overlay.get("terminal_fallback_applied") else MODE_REGION_TEXT
        if overlay.get("render_policy") == PRESERVE_CONFIRMED_IMAGE:
            mode = MODE_REGION_IMAGE_CONFIRMED
            if (record.get("record_type") != "image_ref"
                    or resolution.get("render_policy") != PRESERVE_CONFIRMED_IMAGE
                    or not confirmed_image_source_matches(overlay, source_region or {})):
                errors.append(f"已确认图像与原始图像来源不一致：{task_id}")
        if (
            not task_id or not source_region or source_region["page_number"] != page
            or source_region.get("action") != "REGION_FALLBACK_REQUIRED"
            or record_pages(record) != [page]
            or resolution.get("mode") != mode
            or resolution.get("source_region_id") != source_id
            or resolution.get("fallback_task_ids") != [task_id]
        ):
            errors.append(f"区域回退任务、来源区域和原生记录不一致：{task_id}")
            continue

        try:
            expected_record = map_qg_region_to_native_record(source_id, source_region, native_by_id, by_page)
        except ValueError:
            expected_record = None
        if expected_record != record_id:
            errors.append(f"区域回退没有挂在质量判定对应的原生记录上：{task_id}")
        if "fallback_content" in resolution and resolution["fallback_content"] != overlay.get("fallback_content"):
            errors.append(f"区域回退正文与选中结果不一致：{task_id}")

        if check_rendered_tasks or mode == MODE_REGION_IMAGE_CONFIRMED:
            entry = dispositions.get(record_id) or {}
            if entry.get("rendered_fallback_task_id") != task_id or entry.get("page_numbers") != [page]:
                errors.append(f"未在对应页和记录上渲染区域回退：{task_id}")
            if (mode == MODE_REGION_IMAGE_CONFIRMED) != (entry.get("disposition") == "RENDERED_REGION_IMAGE_CONFIRMED"):
                errors.append(f"已确认图像的渲染类型与任务不一致：{task_id}")
    return errors


def check_page_links(
    overlays: list[dict[str, Any]],
    records: list[dict[str, Any]],
    decisions: dict[int, str],
    dispositions: dict[str, Any],
    *,
    check_rendered_tasks: bool,
) -> list[str]:
    errors: list[str] = []
    by_task: dict[str, dict[str, Any]] = {}
    by_page: set[int] = set()
    page_decisions = {"OCR": "OCR_REQUIRED", "LAYOUT": "LAYOUT_FALLBACK_REQUIRED"}
    for overlay in overlays:
        task_id = overlay.get("task_id")
        page, kind = overlay.get("page_number"), overlay.get("fallback_kind")
        if not isinstance(task_id, str) or not task_id or task_id in by_task:
            errors.append(f"整页回退任务标识缺失或重复：{task_id}")
            continue
        if (
            type(page) is not int or page in by_page or not isinstance(kind, str)
            or kind not in page_decisions or decisions.get(page) != page_decisions[kind]
        ):
            errors.append(f"整页回退任务的页码或类型与质量判定不一致：{task_id}")
            continue
        by_task[task_id] = overlay
        by_page.add(page)

    linked: set[str] = set()
    emitted: Counter[str] = Counter()
    fallback_modes = {MODE_PAGE_FALLBACK: "OCR", MODE_PAGE_LAYOUT_FALLBACK: "LAYOUT"}
    for record in records:
        record_id = record["record_id"]
        resolution = record["stage10_resolution"]
        task_ids = resolution.get("fallback_task_ids") or []
        task_id = task_ids[0] if len(task_ids) == 1 and isinstance(task_ids[0], str) else None
        overlay = by_task.get(task_id) if task_id else None
        if (
            overlay is None or record_pages(record) != [overlay["page_number"]]
            or fallback_modes[resolution["mode"]] != overlay["fallback_kind"]
            or record_id not in (overlay.get("source_native_record_ids") or [])
        ):
            errors.append(f"整页回退记录引用了不同页或不存在的任务：record={record_id} task={task_id}")
            continue
        linked.add(task_id)
        if check_rendered_tasks:
            entry = dispositions.get(record_id) or {}
            rendered_task = entry.get("rendered_fallback_task_id")
            if rendered_task is not None:
                if rendered_task == task_id and entry.get("page_numbers") == [overlay["page_number"]]:
                    emitted[task_id] += 1
                else:
                    errors.append(f"整页回退写入页与任务不一致：{task_id}")

    for task_id, overlay in by_task.items():
        if overlay.get("render_without_native_anchor"):
            continue
        if task_id not in linked or (check_rendered_tasks and emitted[task_id] != 1):
            errors.append(f"整页回退没有在对应物理页完整输出一次：{task_id}")
    return errors
