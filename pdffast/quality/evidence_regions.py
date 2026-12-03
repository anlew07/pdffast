"""建立区域账本，并定位最终文本流未覆盖的原生词。"""

from __future__ import annotations

from collections import Counter
from statistics import median
from typing import Any

from .evidence_common import (
    ACCOUNTED_FINAL_FLOW,
    ACCOUNTED_NOISE,
    ACCOUNTED_TABLE,
    ACCOUNTED_TEXT,
    NON_TEXT_UNASSESSED,
    QUARANTINED_STRUCTURE_EVIDENCE,
    UNACCOUNTED_NATIVE,
    UNACCOUNTED_TABLE_REGION,
    bbox_matches,
    bbox_union,
    normalize_bbox,
)


def cluster_unaccounted_words(
    word_records: list[dict[str, Any]],
    page_width: float,
) -> list[dict[str, Any]]:
    residual = [
        item for item in word_records
        if item.get("accounting_status") == UNACCOUNTED_NATIVE
        and normalize_bbox(item.get("bbox")) is not None
    ]
    if not residual:
        return []

    heights = [
        bbox["bottom"] - bbox["top"]
        for item in residual
        if (bbox := normalize_bbox(item.get("bbox"))) is not None
    ]
    h = median(heights) if heights else 10.0
    line_tol = max(2.0, h * 0.65)
    gap_limit = max(h * 2.0, page_width * 0.035)

    # 先按视觉行聚合。
    ordered = sorted(
        residual,
        key=lambda item: (
            normalize_bbox(item["bbox"])["top"],
            normalize_bbox(item["bbox"])["x0"],
        ),
    )

    rows: list[list[dict[str, Any]]] = []
    for item in ordered:
        bbox = normalize_bbox(item["bbox"])
        cy = (bbox["top"] + bbox["bottom"]) / 2.0
        best_row = None
        best_delta = None
        for row in rows[-4:]:
            row_bbox = bbox_union(normalize_bbox(v["bbox"]) for v in row)
            row_cy = (row_bbox["top"] + row_bbox["bottom"]) / 2.0
            delta = abs(cy - row_cy)
            if delta <= line_tol and (best_delta is None or delta < best_delta):
                best_row = row
                best_delta = delta
        if best_row is None:
            rows.append([item])
        else:
            best_row.append(item)

    # 同一视觉行按较大的水平间隙切分。
    segments: list[dict[str, Any]] = []
    for row in rows:
        row = sorted(row, key=lambda item: normalize_bbox(item["bbox"])["x0"])
        current: list[dict[str, Any]] = []
        previous_bbox: dict[str, float] | None = None
        for item in row:
            bbox = normalize_bbox(item["bbox"])
            if (
                previous_bbox is not None
                and bbox["x0"] - previous_bbox["x1"] > gap_limit
            ):
                segments.append(make_residual_segment(current))
                current = []
            current.append(item)
            previous_bbox = bbox
        if current:
            segments.append(make_residual_segment(current))

    # 合并水平重叠且垂直距离较近的相邻视觉行。
    segments.sort(key=lambda item: (item["bbox"]["top"], item["bbox"]["x0"]))
    groups: list[list[dict[str, Any]]] = []
    vertical_limit = max(h * 2.2, 6.0)

    for seg in segments:
        merged = False
        for group in reversed(groups[-4:]):
            gb = bbox_union(item["bbox"] for item in group)
            sb = seg["bbox"]
            vertical_gap = sb["top"] - gb["bottom"]
            horizontal_overlap = max(0.0, min(gb["x1"], sb["x1"]) - max(gb["x0"], sb["x0"]))
            min_width = max(1.0, min(gb["x1"] - gb["x0"], sb["x1"] - sb["x0"]))
            overlap_ratio = horizontal_overlap / min_width
            if -h <= vertical_gap <= vertical_limit and overlap_ratio >= 0.20:
                group.append(seg)
                merged = True
                break
        if not merged:
            groups.append([seg])

    result: list[dict[str, Any]] = []
    for group in groups:
        words = [word for seg in group for word in seg["words"]]
        bbox = bbox_union(normalize_bbox(word["bbox"]) for word in words)
        result.append(
            {
                "bbox": bbox,
                "word_count": len(words),
                "word_indices": [int(word["word_index"]) for word in words],
                "text_preview": " ".join(str(word.get("text") or "") for word in words)[:300],
                "inside_image_word_count": sum(1 for word in words if word.get("inside_image_region")),
                "derivation": "clustered_unaccounted_stage1_words",
            }
        )

    return result


def make_residual_segment(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "bbox": bbox_union(normalize_bbox(item["bbox"]) for item in items),
        "words": list(items),
    }


def word_records_inside_region(
    word_records: list[dict[str, Any]],
    region_bbox: dict[str, float] | None,
) -> list[dict[str, Any]]:
    if region_bbox is None:
        return []
    result: list[dict[str, Any]] = []
    for word in word_records:
        bbox = normalize_bbox(word.get("bbox"))
        if bbox is None:
            continue
        if bbox_matches(bbox, region_bbox, min_coverage=0.45):
            result.append(word)
    return result


def resolved_region_status_from_words(words: list[dict[str, Any]]) -> str | None:
    if not words:
        return None
    statuses = [str(item.get("accounting_status") or "") for item in words]
    if any(status == UNACCOUNTED_NATIVE for status in statuses):
        return None
    unique = set(statuses)
    if unique == {ACCOUNTED_TEXT}:
        return ACCOUNTED_TEXT
    if unique == {ACCOUNTED_TABLE}:
        return ACCOUNTED_TABLE
    if unique == {ACCOUNTED_NOISE}:
        return ACCOUNTED_NOISE
    return ACCOUNTED_FINAL_FLOW


def finalize_regions_from_word_accounting(
    regions: list[dict[str, Any]],
    word_records: list[dict[str, Any]],
) -> None:
    """根据已归账的原始词更新区域清单，消解已被最终文本流完整覆盖的结构残留。"""
    historical_statuses = {
        UNACCOUNTED_NATIVE,
        UNACCOUNTED_TABLE_REGION,
        QUARANTINED_STRUCTURE_EVIDENCE,
    }

    for region in regions:
        if region.get("overlay"):
            continue
        old_status = str(region.get("accounting_status") or "")
        if old_status not in historical_statuses:
            continue

        bbox = normalize_bbox(region.get("bbox"))
        words = word_records_inside_region(word_records, bbox)
        new_status = resolved_region_status_from_words(words)
        if new_status is None:
            continue

        region["historical_accounting_status"] = old_status
        region["historical_accounting_source"] = region.get("accounting_source")
        region["accounting_status"] = new_status
        region["accounting_source"] = "stage7_final_word_accounting"
        region["final_accounting"] = {
            "method": "all_native_words_in_region_accounted",
            "word_count": len(words),
            "word_status_counts": dict(
                Counter(str(item.get("accounting_status") or "UNKNOWN") for item in words)
            ),
        }


def paragraph_source_block_ids(paragraph_page: dict[str, Any]) -> set[str]:
    result: set[str] = set()
    for paragraph in paragraph_page.get("paragraphs", []):
        if not isinstance(paragraph, dict):
            continue
        for block_id in paragraph.get("source_block_ids", []):
            if block_id:
                result.add(str(block_id))
    return result


def excluded_block_ids(reading_page: dict[str, Any]) -> set[str]:
    result: set[str] = set()
    for item in reading_page.get("excluded_noise_blocks", []):
        if not isinstance(item, dict):
            continue
        for key in ("block_id", "source_block_id"):
            value = item.get(key)
            if value:
                result.add(str(value))
    return result


def table_diagnostics_by_block(paragraph_page: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in paragraph_page.get("table_unit_diagnostics", []):
        if not isinstance(item, dict):
            continue
        block_id = item.get("block_id")
        if block_id:
            result[str(block_id)] = item
    return result


def dedupe_final_flow_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按首次出现顺序汇总通过不同来源索引匹配的最终文本记录。"""
    result: list[dict[str, Any]] = []
    seen_record_ids: set[str] = set()
    seen_object_ids: set[int] = set()

    for item in records:
        if not isinstance(item, dict):
            continue

        record_id = item.get("record_id")
        if record_id is not None and str(record_id):
            key = str(record_id)
            if key in seen_record_ids:
                continue
            seen_record_ids.add(key)
            result.append(item)
            continue

        # 缺少记录编号时按对象身份去重，避免合并不同证据。
        object_id = id(item)
        if object_id in seen_object_ids:
            continue
        seen_object_ids.add(object_id)
        result.append(item)

    return result


def build_structure_block_region(
    page_number: int,
    block: dict[str, Any],
    region_id: str,
    paragraph_block_ids: set[str],
    excluded_ids: set[str],
    table_diag: dict[str, dict[str, Any]],
    normalized_by_block: dict[tuple[int, str], list[dict[str, Any]]],
    normalized_by_table: dict[tuple[int, int], list[dict[str, Any]]],
    stage5_tables: dict[int, set[int]],
    stage5_logical: dict[tuple[int, int], list[dict[str, Any]]],
) -> dict[str, Any]:
    block_type = str(block.get("block_type") or "unknown")
    block_id = str(block.get("block_id") or "")
    source_block_id = str(block.get("source_block_id") or "")
    source_table_index = block.get("source_table_index")
    source_image_index = block.get("source_image_index")

    source_refs: list[str] = []
    if block_id:
        source_refs.append(f"stage4:block:{block_id}")
    if isinstance(source_table_index, int):
        source_refs.append(f"stage1:table:{page_number}:{source_table_index}")
    if isinstance(source_image_index, int):
        source_refs.append(f"stage1:image:{page_number}:{source_image_index}")

    stage6_records = []
    for candidate_id in (block_id, source_block_id):
        if candidate_id:
            stage6_records.extend(normalized_by_block.get((page_number, candidate_id), []))
    if isinstance(source_table_index, int):
        stage6_records.extend(normalized_by_table.get((page_number, source_table_index), []))

    # 同一条记录可能同时匹配原块、来源块和表格索引。
    stage6_records = dedupe_final_flow_records(stage6_records)

    accounting_status: str
    accounting_source: str
    table_info: dict[str, Any] | None = None

    if block_id in excluded_ids or (source_block_id and source_block_id in excluded_ids):
        accounting_status = ACCOUNTED_NOISE
        accounting_source = "stage6.2_excluded_noise_block"

    elif block_type == "text":
        if block_id in paragraph_block_ids or (source_block_id and source_block_id in paragraph_block_ids):
            accounting_status = ACCOUNTED_TEXT
            accounting_source = "stage6.3_paragraph_provenance"
        else:
            accounting_status = UNACCOUNTED_NATIVE
            accounting_source = "no_final_stage6_paragraph_provenance"

    elif block_type == "table":
        diag = table_diag.get(block_id, {})
        classification = str(diag.get("classification") or "")
        table_info = {
            "stage6_classification": classification or None,
            "stage6_diagnostic": diag or None,
            "stage5_physical_table_present": (
                isinstance(source_table_index, int)
                and source_table_index in stage5_tables.get(page_number, set())
            ),
            "stage5_logical_membership": (
                stage5_logical.get((page_number, int(source_table_index)), [])
                if isinstance(source_table_index, int)
                else []
            ),
            "stage6_non_text_record_ids": [
                item.get("record_id") for item in stage6_records if item.get("record_id")
            ],
            "stage6_table_materialization": [
                {
                    "record_id": item.get("record_id"),
                    "materialization_status": item.get("materialization_status"),
                    "effective_visibility": item.get("effective_visibility"),
                    "content_status": item.get("content_status"),
                }
                for item in stage6_records
                if isinstance(item, dict) and item.get("record_type") == "table_ref"
            ],
        }

        table_records = [
            item
            for item in stage6_records
            if isinstance(item, dict) and item.get("record_type") == "table_ref"
        ]
        has_materialized = any(
            str(item.get("effective_visibility") or "") == "visible"
            and str(item.get("materialization_status") or "")
            in {"materialized", "materialized_empty"}
            for item in table_records
        )
        has_suppressed_duplicate = any(
            str(item.get("materialization_status") or "") == "suppressed_duplicate"
            for item in table_records
        )
        has_unresolved = any(
            str(item.get("materialization_status") or "") == "unresolved_stage5_table"
            for item in table_records
        )

        if classification == "layout_container":
            accounting_status = ACCOUNTED_TEXT
            accounting_source = "stage6.3_layout_container_authority"
        elif has_suppressed_duplicate:
            accounting_status = ACCOUNTED_TEXT
            accounting_source = "stage6.6_table_suppressed_as_final_paragraph_duplicate"
        elif has_materialized:
            accounting_status = ACCOUNTED_TABLE
            accounting_source = "stage6.6_materialized_table"
        elif has_unresolved or classification == "data_table":
            accounting_status = UNACCOUNTED_TABLE_REGION
            accounting_source = "stage6.6_table_not_materialized_in_final_flow"
        else:
            accounting_status = UNACCOUNTED_TABLE_REGION
            accounting_source = "table_not_represented_in_stage6_final_flow"

    elif block_type in {"image", "vector"}:
        accounting_status = NON_TEXT_UNASSESSED
        accounting_source = "native_non_text_evidence_requires_stage8_assessment"

    else:
        accounting_status = NON_TEXT_UNASSESSED
        accounting_source = "unknown_stage4_block_type"

    return {
        "region_id": region_id,
        "region_origin": "stage4_block",
        "region_type": block_type,
        "bbox": normalize_bbox(block.get("bbox")),
        "accounting_status": accounting_status,
        "accounting_source": accounting_source,
        "source_refs": source_refs,
        "stage4": {
            "block_id": block.get("block_id"),
            "source_block_id": block.get("source_block_id"),
            "spatial_order": block.get("spatial_order"),
            "column": block.get("column"),
            "flow_role": block.get("flow_role"),
            "structure_confidence": block.get("structure_confidence"),
            "boundary_fragment": block.get("boundary_fragment"),
            "original_bbox": block.get("original_bbox"),
        },
        "source_table_index": source_table_index if isinstance(source_table_index, int) else None,
        "source_image_index": source_image_index if isinstance(source_image_index, int) else None,
        "table_evidence": table_info,
        "stage6_record_ids": [item.get("record_id") for item in stage6_records if item.get("record_id")],
    }


def build_regions_for_page(
    page_number: int,
    raw_page: dict[str, Any],
    structure_page: dict[str, Any],
    reading_page: dict[str, Any],
    paragraph_page: dict[str, Any],
    normalized_by_block: dict[tuple[int, str], list[dict[str, Any]]],
    normalized_by_table: dict[tuple[int, int], list[dict[str, Any]]],
    stage5_tables: dict[int, set[int]],
    stage5_logical: dict[tuple[int, int], list[dict[str, Any]]],
    residual_clusters: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    blocks = [item for item in structure_page.get("blocks", []) if isinstance(item, dict)]
    blocks.sort(
        key=lambda item: (
            int(item.get("spatial_order", 10**9) or 10**9),
            (normalize_bbox(item.get("bbox")) or {"top": 10**9})["top"],
            (normalize_bbox(item.get("bbox")) or {"x0": 10**9})["x0"],
        )
    )

    paragraph_ids = paragraph_source_block_ids(paragraph_page)
    excluded_ids = excluded_block_ids(reading_page)
    table_diag = table_diagnostics_by_block(paragraph_page)

    regions: list[dict[str, Any]] = []
    represented_images: set[int] = set()
    represented_tables: set[int] = set()

    for block in blocks:
        region_id = f"p{page_number:04d}_r{len(regions) + 1:03d}"
        region = build_structure_block_region(
            page_number,
            block,
            region_id,
            paragraph_ids,
            excluded_ids,
            table_diag,
            normalized_by_block,
            normalized_by_table,
            stage5_tables,
            stage5_logical,
        )
        regions.append(region)
        if isinstance(region.get("source_image_index"), int):
            represented_images.add(int(region["source_image_index"]))
        if isinstance(region.get("source_table_index"), int):
            represented_tables.add(int(region["source_table_index"]))

    # 区域账本保留结构提取中未进入正常块列表的候选。
    for candidate in structure_page.get("degenerate_candidates", []):
        if not isinstance(candidate, dict):
            continue
        region_id = f"p{page_number:04d}_r{len(regions) + 1:03d}"
        bbox = normalize_bbox(candidate.get("page_bbox")) or normalize_bbox(candidate.get("raw_bbox"))
        regions.append(
            {
                "region_id": region_id,
                "region_origin": "stage4_degenerate_candidate",
                "region_type": str(candidate.get("block_type") or "unknown"),
                "bbox": bbox,
                "accounting_status": QUARANTINED_STRUCTURE_EVIDENCE,
                "accounting_source": "stage4_degenerate_candidate",
                "source_refs": [f"stage4:degenerate:{candidate.get('candidate_id')}"] if candidate.get("candidate_id") else [],
                "stage4_degenerate": candidate,
            }
        )
        if isinstance(candidate.get("source_image_index"), int):
            represented_images.add(int(candidate["source_image_index"]))
        if isinstance(candidate.get("source_table_index"), int):
            represented_tables.add(int(candidate["source_table_index"]))

    # 补记结构提取过滤掉的小图和表格内图片，交给质量判定评估。
    for image_index, image in enumerate(raw_page.get("images", []) if isinstance(raw_page.get("images"), list) else []):
        if image_index in represented_images or not isinstance(image, dict):
            continue
        bbox = normalize_bbox(image)
        if bbox is None:
            continue
        region_id = f"p{page_number:04d}_r{len(regions) + 1:03d}"
        regions.append(
            {
                "region_id": region_id,
                "region_origin": "stage1_unrepresented_image",
                "region_type": "image",
                "bbox": bbox,
                "accounting_status": NON_TEXT_UNASSESSED,
                "accounting_source": "stage1_image_not_promoted_to_stage4_block",
                "source_refs": [f"stage1:image:{page_number}:{image_index}"],
                "source_image_index": image_index,
                "stage1_image": {
                    key: image.get(key)
                    for key in ("name", "width", "height", "srcsize", "bits", "colorspace", "imagemask")
                    if key in image
                },
            }
        )

    # 补记结构块及其退化候选中均未包含的原始表格。
    raw_tables = raw_page.get("table_candidates", [])
    if not isinstance(raw_tables, list):
        raw_tables = []
    for fallback_index, table in enumerate(raw_tables):
        if not isinstance(table, dict):
            continue
        table_index = table.get("table_index", fallback_index)
        try:
            table_index = int(table_index)
        except (TypeError, ValueError):
            table_index = fallback_index
        if table_index in represented_tables:
            continue
        bbox = normalize_bbox(table.get("bbox"))
        if bbox is None:
            continue
        region_id = f"p{page_number:04d}_r{len(regions) + 1:03d}"
        regions.append(
            {
                "region_id": region_id,
                "region_origin": "stage1_unrepresented_table_candidate",
                "region_type": "table",
                "bbox": bbox,
                "accounting_status": UNACCOUNTED_TABLE_REGION,
                "accounting_source": "stage1_table_not_promoted_to_stage4_or_stage6",
                "source_refs": [f"stage1:table:{page_number}:{table_index}"],
                "source_table_index": table_index,
            }
        )

    # 以未归账原始词的位置提供后续区域回退的定位依据。
    for cluster in residual_clusters:
        region_id = f"p{page_number:04d}_r{len(regions) + 1:03d}"
        regions.append(
            {
                "region_id": region_id,
                "region_origin": "stage7_residual_overlay",
                "region_type": "native_residual",
                "bbox": cluster.get("bbox"),
                "accounting_status": UNACCOUNTED_NATIVE,
                "accounting_source": "clustered_unaccounted_stage1_words",
                "overlay": True,
                "word_count": cluster.get("word_count"),
                "word_indices": cluster.get("word_indices"),
                "inside_image_word_count": cluster.get("inside_image_word_count"),
                "text_preview": cluster.get("text_preview"),
                "source_refs": [
                    f"stage1:word:{page_number}:{index}"
                    for index in cluster.get("word_indices", [])
                ],
            }
        )

    return regions
