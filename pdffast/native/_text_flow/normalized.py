"""
组装原生解析的规范化文本流。

按逻辑段落和页面内容引用生成记录与索引，写入恢复后的表格内容及来源关系。
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import Any

from .shared import (
    CROSS_PAGE_VERSION,
    NOISE_VERSION,
    NORMALIZED_FLOW_VERSION,
    PARAGRAPH_VERSION,
    PIPELINE_VERSION,
    READING_ORDER_VERSION,
    WORD_BREAK_REPAIR_STATUS,
    clean_text,
    normalize_bbox,
)
from .table_materialization import (
    build_table_display,
    logical_rows_starting_on_page,
    logical_table_by_fragment,
    materialize_rows,
    materialized_table_owned_word_indices,
    paragraph_fully_owned_by_recovered_table,
    physical_row_sources,
    raw_table_bbox,
    recovered_page_tables,
    recovered_table_owned_word_indices,
    recovered_table_page_map,
    removable_noise_occurrences,
    resolve_table_ref_index,
    suppress_confirmed_noise_table_residuals,
    suppress_table_duplicate_paragraph_runs,
    table_already_represented_by_paragraphs,
    table_bbox_intersection_area,
)


def text_sha256(
    text: str,
) -> str:
    return hashlib.sha256(
        text.encode(
            "utf-8"
        )
    ).hexdigest()


def document_structure(
    reading_page: dict[str, Any],
) -> dict[str, Any]:
    value = reading_page.get(
        "document_structure",
        {},
    )

    if not isinstance(
        value,
        dict,
    ):
        return {}

    return value


def section_title(
    structure: dict[str, Any],
) -> str | None:
    # 兼容章节对齐和页面结构的字段命名，不修改其内容。
    for key in (
        "section_title",
        "title",
        "canonical_title",
        "section_name",
    ):
        value = structure.get(
            key
        )

        if isinstance(
            value,
            str,
        ) and value.strip():
            return value.strip()

    return None


def make_section_key(
    structure: dict[str, Any],
    page_number: int,
) -> str:
    section_id = structure.get(
        "section_id"
    )

    if (
        isinstance(
            section_id,
            str,
        )
        and section_id.strip()
    ):
        return (
            "section:"
            + section_id.strip()
        )

    # 缺 section 时不静默丢页。
    return (
        f"unassigned:p{page_number:04d}"
    )


def logical_paragraph_maps(
    cross_page_result: dict[str, Any],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, str],
]:
    logical_by_id: dict[
        str,
        dict[str, Any]
    ] = {}

    source_to_logical: dict[
        str,
        str
    ] = {}

    for logical in cross_page_result.get(
        "logical_paragraphs",
        [],
    ):
        if not isinstance(
            logical,
            dict,
        ):
            continue

        logical_id = str(
            logical.get(
                "logical_paragraph_id"
            )
            or ""
        )

        if not logical_id:
            continue

        logical_by_id[
            logical_id
        ] = logical

        for paragraph_id in logical.get(
            "source_paragraph_ids",
            [],
        ):
            paragraph_id = str(
                paragraph_id
            )

            if not paragraph_id:
                continue

            # duplicate mapping 留给 integrity audit 检出；
            # 这里不覆盖第一个映射。
            source_to_logical.setdefault(
                paragraph_id,
                logical_id,
            )

    return (
        logical_by_id,
        source_to_logical,
    )


def mapping_integrity(
    paragraph_result: dict[str, Any],
    cross_page_result: dict[str, Any],
) -> dict[str, Any]:
    physical_ids: list[str] = []

    for page in paragraph_result.get(
        "pages",
        [],
    ):
        for paragraph in page.get(
            "paragraphs",
            [],
        ):
            paragraph_id = str(
                paragraph.get(
                    "paragraph_id"
                )
                or ""
            )

            if paragraph_id:
                physical_ids.append(
                    paragraph_id
                )

    logical_source_ids: list[str] = []

    for logical in cross_page_result.get(
        "logical_paragraphs",
        [],
    ):
        for paragraph_id in logical.get(
            "source_paragraph_ids",
            [],
        ):
            paragraph_id = str(
                paragraph_id
            )

            if paragraph_id:
                logical_source_ids.append(
                    paragraph_id
                )

    physical_set = set(
        physical_ids
    )
    logical_set = set(
        logical_source_ids
    )

    duplicate_logical_sources = sorted(
        paragraph_id
        for paragraph_id in logical_set
        if logical_source_ids.count(
            paragraph_id
        )
        > 1
    )

    missing_from_logical = sorted(
        physical_set
        - logical_set
    )

    unknown_in_logical = sorted(
        logical_set
        - physical_set
    )

    return {
        "physical_paragraph_count":
            len(
                physical_ids
            ),
        "logical_source_fragment_count":
            len(
                logical_source_ids
            ),
        "unique_physical_paragraph_count":
            len(
                physical_set
            ),
        "unique_logical_source_paragraph_count":
            len(
                logical_set
            ),
        "missing_from_logical":
            missing_from_logical,
        "unknown_in_logical":
            unknown_in_logical,
        "duplicate_logical_sources":
            duplicate_logical_sources,
        "status":
            (
                "pass"
                if (
                    not missing_from_logical
                    and not unknown_in_logical
                    and not duplicate_logical_sources
                    and len(physical_ids)
                    == len(physical_set)
                )
                else "fail"
            ),
    }


def make_paragraph_record(
    record_id: str,
    logical: dict[str, Any],
    first_page_structure: dict[str, Any],
    first_page_status: str,
    first_page_confidence: str,
) -> dict[str, Any]:
    text = str(
        logical.get(
            "text_with_page_boundaries",
            ""
        )
    )

    fragments = [
        item
        for item in logical.get(
            "fragments",
            [],
        )
        if isinstance(item, dict)
    ]

    first_fragment = (
        fragments[0]
        if fragments
        else {}
    )

    fragment_geometry = [
        {
            "page_number": item.get("page_number"),
            "paragraph_id": item.get("paragraph_id"),
            "bbox": item.get("bbox"),
            "source_reading_orders": item.get("source_reading_orders", []),
            "source_block_ids": item.get("source_block_ids", []),
            "source_word_indices": item.get("source_word_indices", []),
        }
        for item in fragments
    ]

    first_reading_orders = [
        int(value)
        for value in first_fragment.get(
            "source_reading_orders",
            [],
        )
        if isinstance(value, int)
    ]

    return {
        "record_id":
            record_id,
        "record_type":
            "paragraph",
        "logical_paragraph_id":
            logical.get(
                "logical_paragraph_id"
            ),
        "logical_status":
            logical.get(
                "status"
            ),
        "source_pages":
            logical.get(
                "source_pages",
                [],
            ),
        "source_paragraph_ids":
            logical.get(
                "source_paragraph_ids",
                [],
            ),
        "source_fragment_count":
            logical.get(
                "fragment_count",
                0,
            ),
        "section_id":
            first_page_structure.get(
                "section_id"
            ),
        "section_title":
            section_title(
                first_page_structure
            ),
        "zone_type":
            first_page_structure.get(
                "zone_type"
            ),
        "flow_role":
            logical.get(
                "flow_role"
            ),
        "column_role":
            logical.get(
                "column_role"
            ),
        "source_page_status":
            first_page_status,
        "source_page_confidence":
            first_page_confidence,

        # v0.6.6：保留 logical paragraph 在各物理页上的几何来源。
        # 单页 paragraph 可直接使用 bbox 参与 text/image/table 的统一排序。
        "bbox":
            first_fragment.get(
                "bbox"
            ),
        "source_fragment_geometry":
            fragment_geometry,
        "source_word_indices":
            first_fragment.get(
                "source_word_indices",
                [],
            ),
        "reading_order":
            (
                min(first_reading_orders)
                if first_reading_orders
                else None
            ),
        "effective_visibility":
            "visible",

        # 沿用跨页续接结果中的逻辑段落文本。
        # 规范化文本流 不 trim / replace / join / repair。
        "text":
            text,
        "text_sha256":
            text_sha256(
                text
            ),
        "text_preservation":
            "exact_from_stage64_logical_text",
        "page_boundary_join_mode":
            logical.get(
                "page_boundary_join_mode"
            ),
        "word_break_repair_completed":
            False,
    }


def make_non_text_record(
    record_id: str,
    page_number: int,
    unit: dict[str, Any],
    structure: dict[str, Any],
    page_status: str,
    page_confidence: str,
) -> dict[str, Any]:
    unit_type = str(
        unit.get(
            "unit_type"
        )
        or "object"
    )

    return {
        "record_id":
            record_id,
        "record_type":
            f"{unit_type}_ref",
        "source_page":
            page_number,
        "section_id":
            structure.get(
                "section_id"
            ),
        "section_title":
            section_title(
                structure
            ),
        "zone_type":
            structure.get(
                "zone_type"
            ),
        "source_page_status":
            page_status,
        "source_page_confidence":
            page_confidence,
        "block_id":
            unit.get(
                "block_id"
            ),
        "source_block_id":
            unit.get(
                "source_block_id"
            ),
        "source_table_index":
            unit.get(
                "source_table_index"
            ),
        "reading_order":
            unit.get(
                "reading_order"
            ),
        "flow_order":
            unit.get(
                "flow_order"
            ),
        "flow_role":
            unit.get(
                "flow_role"
            ),
        "column_role":
            unit.get(
                "column_role"
            ),
        "bbox":
            unit.get(
                "bbox"
            ),

        # 规范化文本流 不尝试自己恢复 table/image/vector 内容。
        # 结构化表格内容取自表格恢复结果。
        "content_status":
            "reference_only_no_text_synthesis",
    }


def build_normalized_text_flow_result(
    reading_result: dict[str, Any],
    paragraph_result: dict[str, Any],
    cross_page_result: dict[str, Any],
) -> dict[str, Any]:
    """将逻辑段落和非文本引用组成有序记录及索引。"""
    reading_pages = {
        int(page["page_number"]):
            page
        for page in reading_result.get(
            "pages",
            [],
        )
        if isinstance(
            page,
            dict,
        )
    }

    paragraph_pages = {
        int(page["page_number"]):
            page
        for page in paragraph_result.get(
            "pages",
            [],
        )
        if isinstance(
            page,
            dict,
        )
    }

    (
        logical_by_id,
        source_to_logical,
    ) = logical_paragraph_maps(
        cross_page_result
    )

    integrity = mapping_integrity(
        paragraph_result,
        cross_page_result,
    )

    records: list[
        dict[str, Any]
    ] = []

    emitted_logical_ids: set[
        str
    ] = set()

    page_index: list[
        dict[str, Any]
    ] = []

    section_order: list[str] = []
    sections_by_key: dict[
        str,
        dict[str, Any]
    ] = {}

    partial_source_pages: list[int] = []
    non_text_ref_count = 0

    for page_number in sorted(
        paragraph_pages
    ):
        page = paragraph_pages[
            page_number
        ]

        reading_page = reading_pages.get(
            page_number,
            {},
        )

        structure = document_structure(
            reading_page
        )

        section_key = make_section_key(
            structure,
            page_number,
        )

        if section_key not in sections_by_key:
            section_order.append(
                section_key
            )

            sections_by_key[
                section_key
            ] = {
                "section_key":
                    section_key,
                "section_id":
                    structure.get(
                        "section_id"
                    ),
                "section_title":
                    section_title(
                        structure
                    ),
                "zone_type":
                    structure.get(
                        "zone_type"
                    ),
                "page_numbers":
                    [],
                "record_ids":
                    [],
            }

        section_entry = sections_by_key[
            section_key
        ]

        section_entry[
            "page_numbers"
        ].append(
            page_number
        )

        page_status = str(
            page.get(
                "status",
                "unknown",
            )
        )

        page_confidence = str(
            page.get(
                "confidence",
                "unknown",
            )
        )

        if page_status != "completed":
            partial_source_pages.append(
                page_number
            )

        starts: list[str] = []
        continues: list[str] = []
        page_non_text_refs: list[str] = []

        # 哪些 logical paragraph 在本页有 fragment，但不是在本页开始。
        for logical_id, logical in logical_by_id.items():
            source_pages = [
                int(value)
                for value in logical.get(
                    "source_pages",
                    [],
                )
            ]

            if (
                page_number in source_pages
                and source_pages
                and source_pages[0]
                != page_number
            ):
                continues.append(
                    logical_id
                )

        for unit in page.get(
            "flow_units",
            [],
        ):
            if not isinstance(
                unit,
                dict,
            ):
                continue

            if (
                unit.get(
                    "unit_type"
                )
                == "paragraph"
            ):
                paragraph_id = str(
                    unit.get(
                        "paragraph_id"
                    )
                    or ""
                )

                logical_id = source_to_logical.get(
                    paragraph_id
                )

                if not logical_id:
                    # 不静默制造新文本；
                    # integrity 会把这种情况标 fail。
                    continue

                if logical_id in emitted_logical_ids:
                    continue

                logical = logical_by_id.get(
                    logical_id
                )

                if logical is None:
                    continue

                record_id = (
                    f"ntf{len(records) + 1:06d}"
                )

                record = make_paragraph_record(
                    record_id,
                    logical,
                    structure,
                    page_status,
                    page_confidence,
                )

                records.append(
                    record
                )

                emitted_logical_ids.add(
                    logical_id
                )

                starts.append(
                    logical_id
                )

                section_entry[
                    "record_ids"
                ].append(
                    record_id
                )

                continue

            record_id = (
                f"ntf{len(records) + 1:06d}"
            )

            record = make_non_text_record(
                record_id,
                page_number,
                unit,
                structure,
                page_status,
                page_confidence,
            )

            records.append(
                record
            )

            non_text_ref_count += 1

            page_non_text_refs.append(
                record_id
            )

            section_entry[
                "record_ids"
            ].append(
                record_id
            )

        page_index.append(
            {
                "page_number":
                    page_number,
                "status":
                    page_status,
                "confidence":
                    page_confidence,
                "section_id":
                    structure.get(
                        "section_id"
                    ),
                "section_title":
                    section_title(
                        structure
                    ),
                "zone_type":
                    structure.get(
                        "zone_type"
                    ),
                "logical_paragraphs_started":
                    starts,
                "logical_paragraphs_continued_from_previous_page":
                    sorted(
                        set(
                            continues
                        )
                    ),
                "non_text_record_ids":
                    page_non_text_refs,
            }
        )

    # logical paragraph 理论上都应通过 physical flow 被 emit。
    missing_logical_records = sorted(
        set(
            logical_by_id
        )
        - emitted_logical_ids
    )

    sections = [
        sections_by_key[
            key
        ]
        for key in section_order
    ]

    status = (
        "completed"
        if (
            integrity.get(
                "status"
            )
            == "pass"
            and not missing_logical_records
        )
        else "partial"
    )

    return {
        "stage":
            "6.6",
        "version":
            NORMALIZED_FLOW_VERSION,
        "pipeline_version":
            PIPELINE_VERSION,
        "source_file":
            paragraph_result.get(
                "source_file"
            ),
        "page_count":
            paragraph_result.get(
                "page_count"
            ),
        "status":
            status,

        # 规范化记录供后续质量检查和文档组装使用。
        "artifact_role":
            "native_parser_final_flow",
        "final_llm_document":
            False,

        "source_stage_versions": {
            "stage_6_1":
                NOISE_VERSION,
            "stage_6_2":
                READING_ORDER_VERSION,
            "stage_6_3":
                PARAGRAPH_VERSION,
            "stage_6_4":
                CROSS_PAGE_VERSION,
            "stage_6_5":
                WORD_BREAK_REPAIR_STATUS,
        },

        "text_policy": {
            "character_level_content_repair":
                False,
            "confirmed_noise_character_exclusion":
                True,
            "word_break_repair":
                False,
            "semantic_rewrite":
                False,
            "ocr":
                False,
            "quality_gate":
                False,
            "cross_page_newline":
                "preserved_from_stage_6_4",
        },

        "mapping_integrity":
            integrity,
        "missing_logical_records":
            missing_logical_records,

        "logical_paragraph_count":
            len(
                logical_by_id
            ),
        "emitted_logical_paragraph_count":
            len(
                emitted_logical_ids
            ),
        "record_count":
            len(
                records
            ),
        "non_text_reference_count":
            non_text_ref_count,
        "partial_source_pages":
            sorted(
                set(
                    partial_source_pages
                )
            ),

        "sections":
            sections,
        "page_index":
            page_index,
        "records":
            records,

        "stage_status": {
            "algorithm_baseline":
                NORMALIZED_FLOW_VERSION,
            "sealed":
                False,
            "scope":
                "native_final_flow_before_quality_gate",
            "text_mutation":
                "confirmed_noise_exclusion_only",
            "non_text_policy":
                "table_materialized_image_vector_reference_only",
            "stage5_table_recovery":
                "materialized_in_stage_6_6",
            "readable_renderer_policy":
                "pure_view_no_repair",
            "next_stage":
                "stage_7_native_evidence_manifest",
        },
    }


def record_start_page(
    record: dict[str, Any],
) -> int | None:
    if record.get("record_type") == "paragraph":
        pages = record.get("source_pages", [])

        if not pages:
            return None

        try:
            return int(pages[0])
        except (TypeError, ValueError):
            return None

    try:
        return int(record.get("source_page"))
    except (TypeError, ValueError):
        return None


def page_safe_for_non_text_insertion(
    records: list[dict[str, Any]],
) -> bool:
    """
    v0.3.1：正文沿用段落重建和跨页续接确定的顺序。

    本函数只判断“是否可以把 non-text 按几何插回正文骨架”，
    不再允许按 top/x 重新排序已有 paragraph。
    """
    paragraph_anchor_count = 0
    non_text_anchor_count = 0

    for record in records:
        if record.get("record_type") == "paragraph":
            pages = record.get("source_pages", [])

            # 跨页 logical paragraph 的几何横跨多个物理页，当前不在这里拆分。
            if isinstance(pages, list) and len(pages) > 1:
                return False

            column_role = str(record.get("column_role") or "")
            if column_role in {"left", "right"}:
                return False

            if normalize_bbox(record.get("bbox")) is not None:
                paragraph_anchor_count += 1
        else:
            column_role = str(record.get("column_role") or "")
            if column_role in {"left", "right"}:
                return False

            if normalize_bbox(record.get("bbox")) is not None:
                non_text_anchor_count += 1

    return (
        paragraph_anchor_count >= 1
        and non_text_anchor_count >= 1
    )


def non_text_insertion_slot(
    non_text_record: dict[str, Any],
    paragraph_entries: list[tuple[int, dict[str, Any]]],
) -> int | None:
    """
    在“不改变 paragraph 相对顺序”的前提下，为一个 non-text record
    选择插入槽位：0 表示第一个 paragraph 前，N 表示最后一个 paragraph 后。

    只使用几何关系；若 non-text 明显嵌在单个 paragraph bbox 内部，说明需要
    更细的 paragraph split 才能精确插入，此时返回 None，不做强猜。
    """
    bbox = normalize_bbox(non_text_record.get("bbox"))
    if bbox is None or not paragraph_entries:
        return None

    paragraph_bboxes: list[tuple[int, dict[str, float]]] = []

    for semantic_index, (_, record) in enumerate(paragraph_entries):
        paragraph_bbox = normalize_bbox(record.get("bbox"))
        if paragraph_bbox is not None:
            paragraph_bboxes.append((semantic_index, paragraph_bbox))

    if not paragraph_bboxes:
        return None

    # 如果 non-text 的纵向中心落在某个 paragraph 的内部，且上下都没有明显
    # paragraph gap，则当前粒度不足以安全地“切开 paragraph”。不猜。
    non_center_y = (bbox["top"] + bbox["bottom"]) / 2.0

    overlapping = [
        (index, paragraph_bbox)
        for index, paragraph_bbox in paragraph_bboxes
        if (
            paragraph_bbox["top"] < non_center_y < paragraph_bbox["bottom"]
            and table_bbox_intersection_area(bbox, paragraph_bbox) > 0
        )
    ]

    if overlapping:
        # 只有在 non-text 与 paragraph 真正有面积重叠时才视为不可安全插入；
        # 单纯 y 区间相交但 x 完全分离（例如左右字段）不阻止插入。
        return None

    before_candidates = [
        (index, paragraph_bbox)
        for index, paragraph_bbox in paragraph_bboxes
        if paragraph_bbox["bottom"] <= bbox["top"] + 1.0
    ]

    after_candidates = [
        (index, paragraph_bbox)
        for index, paragraph_bbox in paragraph_bboxes
        if paragraph_bbox["top"] >= bbox["bottom"] - 1.0
    ]

    nearest_before = (
        max(before_candidates, key=lambda item: item[1]["bottom"])
        if before_candidates
        else None
    )
    nearest_after = (
        min(after_candidates, key=lambda item: item[1]["top"])
        if after_candidates
        else None
    )

    if nearest_before is not None and nearest_after is not None:
        before_index, before_bbox = nearest_before
        after_index, after_bbox = nearest_after

        # 正常情况下两个几何邻居在 semantic skeleton 中也是前后关系。
        # 如果不是（例如表单 label/value 的 y 坐标交错），不重排正文，
        # 只选择距离更近的一侧作为插入锚点。
        if before_index < after_index:
            return before_index + 1

        gap_before = max(0.0, bbox["top"] - before_bbox["bottom"])
        gap_after = max(0.0, after_bbox["top"] - bbox["bottom"])

        if gap_before <= gap_after:
            return before_index + 1
        return after_index

    if nearest_before is not None:
        return nearest_before[0] + 1

    if nearest_after is not None:
        return nearest_after[0]

    return None


def apply_page_geometry_order(
    normalized: dict[str, Any],
) -> dict[str, Any]:
    """
    v0.3.1 final flow ordering：

    - 段落保持页内重建和跨页续接确定的相对顺序；
    - image/table/vector 只作为 non-text 插入 paragraph skeleton；
    - 不再把所有 records 用 (top, x0) 全量重排；
    - 几何证据不足时沿用已有的阅读顺序和段落顺序。

    这样既不会把 Page1 一类已修正的表单 label/value 顺序重新排坏，
    又能把 Page17 一类正文中间图片插回对应段落间隙。
    """
    records = [
        record
        for record in normalized.get("records", [])
        if isinstance(record, dict)
    ]

    grouped: dict[int, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    unassigned: list[tuple[int, dict[str, Any]]] = []

    for original_index, record in enumerate(records):
        page_number = record_start_page(record)

        if page_number is None:
            unassigned.append((original_index, record))
            continue

        grouped[page_number].append((original_index, record))

    reordered: list[dict[str, Any]] = []
    page_order_modes: dict[int, str] = {}

    for page_number in sorted(grouped):
        entries = grouped[page_number]
        page_records = [record for _, record in entries]

        if not page_safe_for_non_text_insertion(page_records):
            ordered_entries = list(entries)
            page_order_modes[page_number] = "preserve_stage63_semantic_order"
        else:
            paragraph_entries = [
                pair
                for pair in entries
                if pair[1].get("record_type") == "paragraph"
            ]
            non_text_entries = [
                pair
                for pair in entries
                if pair[1].get("record_type") != "paragraph"
            ]

            slots: list[list[tuple[int, dict[str, Any]]]] = [
                [] for _ in range(len(paragraph_entries) + 1)
            ]
            unresolved_non_text: list[tuple[int, dict[str, Any]]] = []

            paragraph_original_indices = [
                original_index
                for original_index, _ in paragraph_entries
            ]

            for pair in non_text_entries:
                original_index, record = pair
                slot = non_text_insertion_slot(
                    record,
                    paragraph_entries,
                )

                if slot is None:
                    # 无几何锚点或几何与 paragraph 内部重叠时，按原 record
                    # 在 paragraph skeleton 中的大致位置回退，不改变正文顺序。
                    slot = sum(
                        1
                        for value in paragraph_original_indices
                        if value < original_index
                    )
                    slot = max(0, min(len(paragraph_entries), slot))
                    unresolved_non_text.append(pair)

                slots[slot].append(pair)

            for slot_items in slots:
                slot_items.sort(
                    key=lambda pair: (
                        (
                            normalize_bbox(pair[1].get("bbox"))["top"]
                            if normalize_bbox(pair[1].get("bbox")) is not None
                            else float("inf")
                        ),
                        (
                            normalize_bbox(pair[1].get("bbox"))["x0"]
                            if normalize_bbox(pair[1].get("bbox")) is not None
                            else float("inf")
                        ),
                        pair[0],
                    )
                )

            ordered_entries: list[tuple[int, dict[str, Any]]] = []

            for index, paragraph_pair in enumerate(paragraph_entries):
                ordered_entries.extend(slots[index])
                ordered_entries.append(paragraph_pair)

            ordered_entries.extend(slots[len(paragraph_entries)])

            page_order_modes[page_number] = (
                "preserve_semantic_text_insert_non_text"
                if not unresolved_non_text
                else "preserve_semantic_text_insert_non_text_with_fallback"
            )

        for page_flow_order, (_, record) in enumerate(
            ordered_entries,
            start=1,
        ):
            record["page_flow_order"] = page_flow_order
            reordered.append(record)

    reordered.extend(
        record
        for _, record in sorted(unassigned)
    )

    normalized["records"] = reordered

    rank = {
        str(record.get("record_id")): index
        for index, record in enumerate(reordered)
        if record.get("record_id")
    }

    for section in normalized.get("sections", []):
        if not isinstance(section, dict):
            continue
        values = section.get("record_ids", [])
        if isinstance(values, list):
            values.sort(
                key=lambda record_id: rank.get(
                    str(record_id),
                    10**12,
                )
            )

    for page in normalized.get("page_index", []):
        if not isinstance(page, dict):
            continue

        try:
            page_number = int(page.get("page_number"))
        except (TypeError, ValueError):
            continue

        page["final_record_order_mode"] = page_order_modes.get(
            page_number,
            "preserve_stage63_semantic_order",
        )

        non_text_ids = page.get("non_text_record_ids", [])
        if isinstance(non_text_ids, list):
            non_text_ids.sort(
                key=lambda record_id: rank.get(
                    str(record_id),
                    10**12,
                )
            )

    return normalized


def records_by_start_page(
    normalized: dict[str, Any],
) -> dict[int, list[dict[str, Any]]]:
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)

    for record in normalized.get("records", []):
        if not isinstance(record, dict):
            continue

        if record.get("record_type") == "paragraph":
            pages = record.get("source_pages", [])
            if not pages:
                continue

            try:
                page_number = int(pages[0])
            except (TypeError, ValueError):
                continue
        else:
            try:
                page_number = int(record.get("source_page"))
            except (TypeError, ValueError):
                continue

        result[page_number].append(record)

    return dict(result)


def append_record_to_section(
    normalized: dict[str, Any],
    page_number: int,
    record_id: str,
) -> None:
    for section in normalized.get("sections", []):
        if not isinstance(section, dict):
            continue

        pages = section.get("page_numbers", [])

        if page_number not in pages:
            continue

        record_ids = section.setdefault("record_ids", [])

        if record_id not in record_ids:
            record_ids.append(record_id)

        return


def append_non_text_to_page_index(
    normalized: dict[str, Any],
    page_number: int,
    record_id: str,
) -> None:
    for page in normalized.get("page_index", []):
        if not isinstance(page, dict):
            continue

        try:
            current_page = int(page.get("page_number"))
        except (TypeError, ValueError):
            continue

        if current_page != page_number:
            continue

        values = page.setdefault("non_text_record_ids", [])

        if record_id not in values:
            values.append(record_id)

        return


def validate_table_recovery_identity(
    normalized: dict[str, Any],
    stage5: dict[str, Any],
) -> None:
    normalized_source = clean_text(normalized.get("source_file"))
    stage5_source = clean_text(stage5.get("source_file"))

    if (
        normalized_source
        and stage5_source
        and normalized_source != stage5_source
    ):
        raise ValueError(
            "Stage5 与 Stage6 source_file 不一致: "
            f"{stage5_source} != {normalized_source}"
        )

    stage5_page_count = stage5.get("page_count")
    normalized_page_count = normalized.get("page_count")

    try:
        stage5_count = int(stage5_page_count)
        normalized_count = int(normalized_page_count)
    except (TypeError, ValueError):
        return

    if stage5_count != normalized_count:
        raise ValueError(
            "Stage5 与 Stage6 page_count 不一致: "
            f"{stage5_count} != {normalized_count}"
        )


def finalize_native_flow(
    normalized: dict[str, Any],
    stage5: dict[str, Any],
    snapshot_pages: dict[int, dict[str, Any]],
    noise_result: dict[str, Any],
) -> dict[str, Any]:
    """
    将表格恢复结果并入规范化文本流。

    注意：
    - 这不是 readable renderer 的后处理；
    - readable_final.md 后面只消费本函数产出的 normalized result；
    - 不重新打开 PDF，不做 OCR，不做字符语义修复。
    """
    validate_table_recovery_identity(
        normalized,
        stage5,
    )

    stage5_pages = recovered_table_page_map(stage5)
    logical_map = logical_table_by_fragment(stage5)
    stage5_owned_words = recovered_table_owned_word_indices(stage5)
    noise_by_page = removable_noise_occurrences(noise_result)
    records_by_page = records_by_start_page(normalized)

    page_index_map = {
        int(page["page_number"]): page
        for page in normalized.get("page_index", [])
        if isinstance(page, dict)
        and page.get("page_number") is not None
    }

    materialized_count = 0
    suppressed_existing_count = 0
    appended_table_count = 0
    unresolved_table_count = 0
    logical_continuation_count = 0
    removed_noise_token_count = 0
    suppressed_paragraph_count = 0
    suppressed_stage5_owned_paragraph_count = 0
    suppressed_materialized_table_owned_paragraph_count = 0
    suppressed_confirmed_noise_table_residual_count = 0
    suppressed_physical_tables: list[dict[str, Any]] = []

    for page_number in sorted(
        set(page_index_map)
        | set(stage5_pages)
        | set(records_by_page)
    ):
        page_records = records_by_page.get(page_number, [])

        # 表格恢复已按几何证据将部分原始词归入单元格时，
        # 若一个 paragraph 的 provenance 被这些 ownership 100% 覆盖，则该 paragraph
        # 不应再次进入最终正文。partial overlap 不做任何字符级修改。
        for record in page_records:
            if (
                record.get("record_type") != "paragraph"
                or str(record.get("effective_visibility") or "visible") != "visible"
            ):
                continue

            fully_owned, ownership_evidence = (
                paragraph_fully_owned_by_recovered_table(
                    record,
                    stage5_owned_words,
                )
            )

            if not fully_owned:
                continue

            record["effective_visibility"] = (
                "suppressed_stage5_table_ownership"
            )
            record["suppression_reason"] = (
                "paragraph_source_words_fully_owned_by_stage5_table_recovery"
            )
            record["suppression_evidence"] = ownership_evidence
            suppressed_stage5_owned_paragraph_count += 1

        paragraph_texts = [
            str(record.get("text") or "")
            for record in page_records
            if record.get("record_type") == "paragraph"
            and str(record.get("effective_visibility") or "visible") == "visible"
            and str(record.get("text") or "").strip()
        ]

        idx = page_index_map.get(page_number, {})
        zone_type = str(idx.get("zone_type") or "")
        physical_tables = recovered_page_tables(
            stage5_pages.get(page_number, {})
        )

        physical_by_index: dict[int, dict[str, Any]] = {}

        for item in physical_tables:
            try:
                table_index = int(item.get("table_index"))
            except (TypeError, ValueError):
                continue

            physical_by_index[table_index] = item

        consumed: set[int] = set()

        # 先物化 文本流整理 已经存在的 table_ref。
        for record in page_records:
            if record.get("record_type") != "table_ref":
                continue

            table_index = resolve_table_ref_index(
                record,
                physical_tables,
                consumed,
                snapshot_pages,
                page_number,
            )

            if table_index is None:
                record["materialization_status"] = "unresolved_stage5_table"
                record["effective_visibility"] = "visible_unresolved"
                unresolved_table_count += 1
                continue

            physical = physical_by_index.get(table_index)

            if not isinstance(physical, dict):
                record["materialization_status"] = "unresolved_stage5_table"
                record["effective_visibility"] = "visible_unresolved"
                unresolved_table_count += 1
                continue

            consumed.add(table_index)
            record["source_table_index"] = table_index
            logical = logical_map.get((page_number, table_index))

            if logical is not None:
                rows, row_sources = logical_rows_starting_on_page(
                    logical,
                    page_number,
                )
                table_source = "stage5_cross_page_logical_table"
            else:
                raw_rows = physical.get("rows", [])
                rows = raw_rows if isinstance(raw_rows, list) else []
                row_sources = physical_row_sources(
                    page_number,
                    table_index,
                    len(rows),
                    physical,
                )
                table_source = "stage5_physical_table"

            duplicate, duplicate_evidence = (
                table_already_represented_by_paragraphs(
                    rows,
                    paragraph_texts,
                    zone_type,
                )
            )

            if duplicate:
                record["materialization_status"] = "suppressed_duplicate"
                record["effective_visibility"] = "suppressed_duplicate"
                record["suppression_reason"] = (
                    "table_already_represented_by_final_paragraphs"
                )
                record["suppression_evidence"] = duplicate_evidence
                record["table_source"] = table_source
                suppressed_existing_count += 1
                continue

            final_rows, table_text, removed = materialize_rows(
                rows,
                row_sources,
                snapshot_pages,
                noise_by_page,
            )

            removed_noise_token_count += removed

            display = build_table_display(
                final_rows,
                logical,
                page_number,
                snapshot_pages,
                noise_by_page,
            )

            record["table_source"] = table_source
            record["table_origin"] = physical.get("table_origin")
            record["table_rows"] = final_rows
            record["table_text"] = table_text
            record["table_display_mode"] = display["mode"]
            record["table_display_text"] = display["text"]
            record["table_display_diagnostics"] = display["diagnostics"]
            record["table_row_sources"] = row_sources
            record["confirmed_noise_tokens_removed"] = removed
            record["effective_visibility"] = "visible"

            if final_rows:
                record["materialization_status"] = "materialized"
                materialized_count += 1
            elif logical is not None:
                record["materialization_status"] = (
                    "logical_continuation_merged_to_previous_start_page"
                )
                logical_continuation_count += 1
            else:
                record["materialization_status"] = "materialized_empty"
                materialized_count += 1

        # 表格恢复识别了物理表但文本流中没有 table_ref：
        # 在 规范化文本流 做最后归并，而不是由 readable renderer 再兜底。
        for physical in physical_tables:
            try:
                table_index = int(physical.get("table_index"))
            except (TypeError, ValueError):
                continue

            if table_index in consumed:
                continue

            logical = logical_map.get((page_number, table_index))

            if logical is not None:
                rows, row_sources = logical_rows_starting_on_page(
                    logical,
                    page_number,
                )
                table_source = "stage5_cross_page_logical_table"

                # 续页没有从本页开始的 logical row，不额外制造空 record。
                if not rows:
                    continue
            else:
                raw_rows = physical.get("rows", [])
                rows = raw_rows if isinstance(raw_rows, list) else []
                row_sources = physical_row_sources(
                    page_number,
                    table_index,
                    len(rows),
                    physical,
                )
                table_source = "stage5_physical_table"

            duplicate, duplicate_evidence = (
                table_already_represented_by_paragraphs(
                    rows,
                    paragraph_texts,
                    zone_type,
                )
            )

            if duplicate:
                suppressed_physical_tables.append(
                    {
                        "page_number": page_number,
                        "table_index": table_index,
                        "reason": "table_already_represented_by_final_paragraphs",
                        "evidence": duplicate_evidence,
                    }
                )
                continue

            final_rows, table_text, removed = materialize_rows(
                rows,
                row_sources,
                snapshot_pages,
                noise_by_page,
            )

            if not final_rows:
                continue

            removed_noise_token_count += removed
            record_id = f"ntf{len(normalized.get('records', [])) + 1:06d}"

            display = build_table_display(
                final_rows,
                logical,
                page_number,
                snapshot_pages,
                noise_by_page,
            )

            record = {
                "record_id": record_id,
                "record_type": "table_ref",
                "source_page": page_number,
                "section_id": idx.get("section_id"),
                "section_title": idx.get("section_title"),
                "zone_type": idx.get("zone_type"),
                "source_page_status": idx.get("status"),
                "source_page_confidence": idx.get("confidence"),
                "block_id": physical.get("block_id"),
                "source_block_id": physical.get("source_block_id"),
                "source_table_index": table_index,
                "reading_order": None,
                "flow_order": None,
                "flow_role": "main",
                "column_role": None,
                "bbox": (
                    physical.get("bbox")
                    or raw_table_bbox(
                        snapshot_pages,
                        page_number,
                        table_index,
                    )
                ),
                "content_status": "materialized_stage5_native",
                "record_origin": "stage6_6_stage5_unreferenced_table_recovery",
                "table_source": table_source,
                "table_origin": physical.get("table_origin"),
                "table_rows": final_rows,
                "table_text": table_text,
                "table_display_mode": display["mode"],
                "table_display_text": display["text"],
                "table_display_diagnostics": display["diagnostics"],
                "table_row_sources": row_sources,
                "confirmed_noise_tokens_removed": removed,
                "materialization_status": "materialized",
                "effective_visibility": "visible",
            }

            normalized.setdefault("records", []).append(record)
            records_by_page.setdefault(page_number, []).append(record)
            append_record_to_section(
                normalized,
                page_number,
                record_id,
            )
            append_non_text_to_page_index(
                normalized,
                page_number,
                record_id,
            )

            appended_table_count += 1
            materialized_count += 1

        # 反向去重：table 已成为最终 authority 后，抑制同一区域内已经被 table
        # 表达的 native paragraph。允许最多 4 个相邻 paragraph 组成一个重复 run，
        # 避免表格底部被拆成两三段后漏删。
        suppressed_paragraph_count += (
            suppress_table_duplicate_paragraph_runs(
                records_by_page.get(page_number, [])
            )
        )

    # v0.3.5：只有最终真正物化、可见的 native table 才成为新的 word authority。
    # ownership 还必须满足“去除 confirmed noise 后的 raw word 文本已经被 table_text 表达”。
    # 这样既能抑制“正文片段 + 水印字符”混合 raw word 产生的残余 paragraph，
    # 又不会仅凭几何把 table extraction 没有表达出来的 native word 静默删除。
    materialized_table_owned_words = (
        materialized_table_owned_word_indices(
            normalized,
            snapshot_pages,
            noise_by_page,
        )
    )

    final_table_owned_words: dict[int, set[int]] = defaultdict(set)

    for page_number, indices in stage5_owned_words.items():
        final_table_owned_words[page_number].update(indices)

    for page_number, indices in materialized_table_owned_words.items():
        final_table_owned_words[page_number].update(indices)

    for record in normalized.get("records", []):
        if not isinstance(record, dict):
            continue
        if record.get("record_type") != "paragraph":
            continue
        if str(record.get("effective_visibility") or "visible") != "visible":
            continue

        fully_owned, ownership_evidence = (
            paragraph_fully_owned_by_recovered_table(
                record,
                final_table_owned_words,
            )
        )

        if not fully_owned:
            continue

        # 如果该 paragraph 只依赖旧版表格恢复给出的词归属，前面的 pass
        # 理论上已经处理；这里主要记录 materialized table authority 新增的覆盖。
        source_pages = [
            int(fragment.get("page_number"))
            for fragment in record.get("source_fragment_geometry", [])
            if isinstance(fragment, dict)
            and fragment.get("page_number") is not None
        ]

        uses_materialized_authority = any(
            materialized_table_owned_words.get(page_number)
            for page_number in source_pages
        )

        if not uses_materialized_authority:
            continue

        record["effective_visibility"] = (
            "suppressed_materialized_table_word_ownership"
        )
        record["suppression_reason"] = (
            "paragraph_source_words_already_represented_by_materialized_table_after_confirmed_noise_exclusion"
        )
        record["suppression_evidence"] = ownership_evidence
        suppressed_materialized_table_owned_paragraph_count += 1

    # v0.3.6：处理 raw-word bbox 被 confirmed watermark 拉伸后导致的极窄 ownership 漏判。
    # 只有 provenance、实际去噪、paragraph 精确文本、materialized table 文本、几何交集五者同时成立才 suppress。
    suppressed_confirmed_noise_table_residual_count += (
        suppress_confirmed_noise_table_residuals(
            normalized,
            snapshot_pages,
            noise_by_page,
        )
    )

    # v0.3.0：paragraph 已携带 bbox 后，对普通单栏页统一按几何重建最终 record 顺序。
    # 多栏页沿用已有的阅读顺序。
    normalized = apply_page_geometry_order(
        normalized
    )

    normalized["record_count"] = len(normalized.get("records", []))
    normalized["non_text_reference_count"] = sum(
        1
        for record in normalized.get("records", [])
        if isinstance(record, dict)
        and record.get("record_type") != "paragraph"
    )

    normalized["artifact_role"] = "native_parser_final_flow"
    normalized["stage66_table_finalization"] = {
        "status": "completed",
        "stage5_table_materialization": True,
        "readable_renderer_requires_upstream_repair": False,
        "materialized_table_record_count": materialized_count,
        "appended_unreferenced_stage5_table_count": appended_table_count,
        "suppressed_existing_table_ref_count": suppressed_existing_count,
        "suppressed_unreferenced_stage5_table_count": len(
            suppressed_physical_tables
        ),
        "unresolved_table_ref_count": unresolved_table_count,
        "logical_continuation_only_record_count": logical_continuation_count,
        "confirmed_noise_token_removal_count": removed_noise_token_count,
        "suppressed_table_overlap_paragraph_count": suppressed_paragraph_count,
        "suppressed_stage5_owned_paragraph_count":
            suppressed_stage5_owned_paragraph_count,
        "suppressed_materialized_table_owned_paragraph_count":
            suppressed_materialized_table_owned_paragraph_count,
        "suppressed_confirmed_noise_table_residual_count":
            suppressed_confirmed_noise_table_residual_count,
        "materialized_table_owned_word_count": sum(
            len(indices)
            for indices in materialized_table_owned_words.values()
        ),
        "suppressed_physical_tables": suppressed_physical_tables,
        "table_display_policy": (
            "single_page_local_header_matrix_markdown_else_structured_text_cross_page_always_structured"
        ),
    }

    normalized.setdefault("text_policy", {})[
        "table_noise_cleanup"
    ] = "stage6_1_confirmed_occurrence_plus_source_cell_geometry"
    normalized["text_policy"][
        "stage5_table_materialization"
    ] = True
    normalized["text_policy"][
        "table_display_serialization"
    ] = "llm_first_single_page_safe_markdown_else_structured_text"
    normalized["text_policy"][
        "paragraph_table_overlap_dedupe"
    ] = (
        "stage5_explicit_ownership_then_materialized_table_verified_word_ownership_then_confirmed_noise_residual_exact_match_then_geometry_plus_text_coverage"
    )
    normalized["text_policy"][
        "non_text_inline_order"
    ] = "preserve_semantic_text_insert_non_text_when_safe"
    normalized["text_policy"][
        "readable_renderer_mutates_content"
    ] = False

    normalized.setdefault("stage_status", {})[
        "scope"
    ] = "native_final_flow_before_quality_gate"
    normalized["stage_status"][
        "stage5_table_recovery"
    ] = "materialized_in_stage_6_6"
    normalized["stage_status"][
        "readable_renderer_policy"
    ] = "pure_view_no_repair"
    normalized["stage_status"][
        "next_stage"
    ] = "stage_7_native_evidence_manifest"

    return normalized
