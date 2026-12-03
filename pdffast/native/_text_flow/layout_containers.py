"""
处理用表格线框承载正文的布局容器。

正文顺序取自原始单元格文本。页面词的位置用于判断段落边界和确认重复文本。
"""

from __future__ import annotations

import re
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Any

from .paragraph_lines import (
    get_word_bbox,
    group_words_into_visual_lines,
    is_word_center_inside,
    layout_is_enumeration_line,
    layout_is_heading_like_line,
    layout_match_text,
    normalize_preserved_line,
    paragraph_bbox_area,
    paragraph_bbox_intersection_area,
)
from .shared import (
    bbox_intersection_area,
    clean_text,
    median_number,
    normalize_bbox,
)
from .watermark_cleanup import strip_confirmed_watermark_from_word


# 一些申报书会用“表格边框”包住一整块长正文。
# pdfplumber 将外框识别为表格几何，
# 文本流按容器中的正文顺序处理这类结构。
#
# 判定必须保守：
# - 行数/列数很少；
# - 非空 cell 很少；
# - 至少一个 cell 是明显长正文；
# - 长正文占绝大多数文本；
# - 一维容器（1 列）可以直接作为强证据；
# - 2 列情况仅在 semi_free/free 区域允许降级为 layout container。
#
# 按容器恢复正文，同时保留页面结构和表格恢复的原始表格证据。
LAYOUT_CONTAINER_MAX_ROWS = 3
LAYOUT_CONTAINER_MAX_COLUMNS = 2
LAYOUT_CONTAINER_MAX_NONEMPTY_CELLS = 4
LAYOUT_CONTAINER_MIN_TOTAL_CHARS = 300
LAYOUT_CONTAINER_MIN_LONGEST_CELL_CHARS = 250
LAYOUT_CONTAINER_MIN_LONGEST_SHARE = 0.60
LAYOUT_CONTAINER_SEMIFREE_ZONES = {
    "semi_free",
    "free",
}
LAYOUT_CONTAINER_TABLE_BBOX_IOU = 0.85

# layout_container 内部段落恢复：
# 沿用页面快照中 extracted_data 的文本顺序；


# raw words 只提供“首行缩进 / 行距”这种弱几何证据。
LAYOUT_PARAGRAPH_VISUAL_MATCH_MIN_SCORE = 0.52


LAYOUT_PARAGRAPH_INDENT_HEIGHT_RATIO = 1.30
LAYOUT_PARAGRAPH_LARGE_GAP_HEIGHT_RATIO = 0.80
LAYOUT_PARAGRAPH_ORDER_INVERSION_TOL_HEIGHT_RATIO = 0.50

# 布局容器已使用页面快照的 extracted_data 恢复正文时，
# 页面结构和阅读顺序中的原生文本可能在同一区域重复输出，
# 造成重复正文、以及水印碎片重新进入 logical flow。
#
# 只有同时满足“几何上主要位于 container 内 + 文本证据可证明已被
# extracted_data 表示”时才抑制 native text；不会只凭 bbox 相交删除。
LAYOUT_CONTAINER_NATIVE_TEXT_MIN_BBOX_COVERAGE = 0.60
LAYOUT_CONTAINER_NATIVE_TEXT_MIN_PREVIEW_CHARS = 8
LAYOUT_CONTAINER_NATIVE_TEXT_MIN_MATCH_COVERAGE = 0.80

# 常规 geometry coverage 不足时，不直接降低 0.60 全局阈值。
# 只有“文本几乎完全重复 + paragraph 确实与 container 相交
# + paragraph 起点位于 container 内”时，允许走强文本证据路径。
LAYOUT_CONTAINER_NATIVE_TEXT_STRONG_MATCH_COVERAGE = 0.97
LAYOUT_CONTAINER_NATIVE_TEXT_START_TOLERANCE = 1.5


def table_candidate_features(
    candidate: dict[str, Any],
) -> dict[str, Any]:
    extracted = candidate.get(
        "extracted_data"
    )

    if not isinstance(
        extracted,
        list,
    ):
        extracted = []

    rows = [
        row
        if isinstance(
            row,
            list,
        )
        else []
        for row in extracted
    ]

    row_count = len(rows)
    max_columns = max(
        (
            len(row)
            for row in rows
        ),
        default=0,
    )

    nonempty_texts: list[str] = []

    for row in rows:
        for cell in row:
            value = clean_text(
                cell
                if cell is not None
                else ""
            )

            if value:
                nonempty_texts.append(
                    value
                )

    lengths = [
        len(value)
        for value in nonempty_texts
    ]

    total_chars = sum(lengths)
    longest_cell_chars = max(
        lengths,
        default=0,
    )

    longest_share = (
        longest_cell_chars
        / total_chars
        if total_chars > 0
        else 0.0
    )

    return {
        "row_count": row_count,
        "max_columns": max_columns,
        "nonempty_cell_count":
            len(nonempty_texts),
        "total_chars": total_chars,
        "longest_cell_chars":
            longest_cell_chars,
        "longest_cell_share":
            round(
                longest_share,
                4,
            ),
        "cell_count":
            candidate.get(
                "cell_count"
            ),
        "source_table_index":
            candidate.get(
                "table_index"
            ),
    }


def bbox_iou(
    a: dict[str, Any],
    b: dict[str, Any],
) -> float:
    intersection = (
        paragraph_bbox_intersection_area(
            a,
            b,
        )
    )

    if intersection <= 0:
        return 0.0

    union = (
        paragraph_bbox_area(a)
        + paragraph_bbox_area(b)
        - intersection
    )

    if union <= 0:
        return 0.0

    return intersection / union


def match_table_candidate(
    raw_page: dict[str, Any],
    reading_item: dict[str, Any],
) -> dict[str, Any] | None:
    item_bbox = reading_item.get(
        "bbox"
    )

    if not isinstance(
        item_bbox,
        dict,
    ):
        return None

    best: dict[str, Any] | None = None
    best_iou = 0.0

    candidates = raw_page.get(
        "table_candidates",
        [],
    )

    if not isinstance(
        candidates,
        list,
    ):
        return None

    for candidate in candidates:
        if not isinstance(
            candidate,
            dict,
        ):
            continue

        candidate_bbox = normalize_bbox(
            candidate.get(
                "bbox"
            )
        )

        if candidate_bbox is None:
            continue

        iou = bbox_iou(
            item_bbox,
            candidate_bbox,
        )

        if iou > best_iou:
            best_iou = iou
            best = candidate

    if (
        best is None
        or best_iou
        < LAYOUT_CONTAINER_TABLE_BBOX_IOU
    ):
        return None

    copied = dict(best)
    copied[
        "_stage63_bbox_iou"
    ] = best_iou

    return copied


def classify_table_unit(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
    reading_item: dict[str, Any],
) -> dict[str, Any]:
    candidate = (
        match_table_candidate(
            raw_page,
            reading_item,
        )
    )

    if candidate is None:
        return {
            "reading_order":
                reading_item.get(
                    "reading_order"
                ),
            "block_id":
                reading_item.get(
                    "block_id"
                ),
            "classification":
                "data_table",
            "confidence":
                "conservative_default",
            "reason":
                "no_matching_stage1_table_candidate",
            "source_table_index": None,
        }

    features = (
        table_candidate_features(
            candidate
        )
    )

    document_structure = (
        reading_page.get(
            "document_structure",
            {}
        )
    )

    if not isinstance(
        document_structure,
        dict,
    ):
        document_structure = {}

    zone_type = str(
        document_structure.get(
            "zone_type"
        )
        or ""
    )

    low_dimensional = (
        features["row_count"]
        <= LAYOUT_CONTAINER_MAX_ROWS
        and features["max_columns"]
        <= LAYOUT_CONTAINER_MAX_COLUMNS
        and features[
            "nonempty_cell_count"
        ]
        <= LAYOUT_CONTAINER_MAX_NONEMPTY_CELLS
    )

    prose_dominant = (
        features["total_chars"]
        >= LAYOUT_CONTAINER_MIN_TOTAL_CHARS
        and features[
            "longest_cell_chars"
        ]
        >= LAYOUT_CONTAINER_MIN_LONGEST_CELL_CHARS
        and features[
            "longest_cell_share"
        ]
        >= LAYOUT_CONTAINER_MIN_LONGEST_SHARE
    )

    one_dimensional = (
        features["max_columns"]
        <= 1
    )

    sem_free_support = (
        zone_type
        in LAYOUT_CONTAINER_SEMIFREE_ZONES
    )

    layout_container = (
        low_dimensional
        and prose_dominant
        and (
            one_dimensional
            or sem_free_support
        )
    )

    classification = (
        "layout_container"
        if layout_container
        else "data_table"
    )

    reason = (
        "low_dimensional_prose_dominant"
        if layout_container
        else "table_structure_retained"
    )

    return {
        "reading_order":
            reading_item.get(
                "reading_order"
            ),
        "block_id":
            reading_item.get(
                "block_id"
            ),
        "classification":
            classification,
        "confidence":
            (
                "high"
                if layout_container
                else "conservative"
            ),
        "reason": reason,
        "zone_type":
            zone_type
            if zone_type
            else None,
        "bbox_iou":
            round(
                float(
                    candidate.get(
                        "_stage63_bbox_iou",
                        0.0,
                    )
                ),
                4,
            ),
        **features,
    }


def classify_table_units(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
) -> list[dict[str, Any]]:
    diagnostics: list[
        dict[str, Any]
    ] = []

    for item in reading_page.get(
        "reading_order",
        [],
    ):
        if not isinstance(
            item,
            dict,
        ):
            continue

        if (
            item.get(
                "block_type"
            )
            != "table"
        ):
            continue

        diagnostics.append(
            classify_table_unit(
                raw_page,
                reading_page,
                item,
            )
        )

    return diagnostics


def table_candidate_text_blob(
    candidate: dict[str, Any],
) -> str:
    extracted = candidate.get(
        "extracted_data"
    )

    if not isinstance(
        extracted,
        list,
    ):
        return ""

    parts: list[str] = []

    for row in extracted:
        if not isinstance(
            row,
            list,
        ):
            continue

        for cell in row:
            value = clean_text(
                cell
                if cell is not None
                else ""
            )

            if value:
                parts.append(
                    value
                )

    return "\n".join(
        parts
    )


def sequence_match_coverage(
    needle_text: str,
    haystack_text: str,
) -> float:
    """
    needle 中有多少字符能按顺序在 haystack 中匹配到。

    用 matching blocks 的覆盖率，而不是整体 ratio：
    container 文本通常远长于一个 native text block，
    整体 ratio 会被长度差稀释。
    """
    needle_norm = (
        layout_match_text(
            needle_text
        )
    )
    haystack_norm = (
        layout_match_text(
            haystack_text
        )
    )

    if not needle_norm or not haystack_norm:
        return 0.0

    matcher = SequenceMatcher(
        None,
        needle_norm,
        haystack_norm,
        autojunk=False,
    )

    matched = sum(
        block.size
        for block in matcher.get_matching_blocks()
    )

    return (
        matched
        / len(needle_norm)
    )


def layout_container_native_suppressions(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    layout_container 已成为正文权威来源后，
    抑制“同一区域内、而且文本已被 extracted_data 表示”的 native text。

    对逻辑文本流去重，保留页面快照和页面结构的原始证据。
    """
    reading_order = reading_page.get(
        "reading_order",
        [],
    )

    table_diagnostics = (
        classify_table_units(
            raw_page,
            reading_page,
        )
    )

    diagnostic_by_order = {
        int(item["reading_order"]):
            item
        for item in table_diagnostics
        if (
            item.get(
                "reading_order"
            )
            is not None
            and item.get(
                "classification"
            )
            == "layout_container"
        )
    }

    if not diagnostic_by_order:
        return []

    table_items_by_order = {
        int(item.get("reading_order", 0) or 0):
            item
        for item in reading_order
        if (
            isinstance(item, dict)
            and item.get(
                "block_type"
            )
            == "table"
        )
    }

    containers: list[
        dict[str, Any]
    ] = []

    for order, diagnostic in diagnostic_by_order.items():
        table_item = table_items_by_order.get(
            order
        )

        if table_item is None:
            continue

        candidate = (
            match_table_candidate(
                raw_page,
                table_item,
            )
        )

        if candidate is None:
            continue

        bbox = table_item.get(
            "bbox"
        )

        if not isinstance(
            bbox,
            dict,
        ):
            continue

        blob = (
            table_candidate_text_blob(
                candidate
            )
        )

        containers.append(
            {
                "reading_order": order,
                "block_id":
                    table_item.get(
                        "block_id"
                    ),
                "bbox": bbox,
                "text_blob": blob,
                "diagnostic": diagnostic,
            }
        )

    if not containers:
        return []

    exact_noise_texts = (
        find_exact_noise_texts(
            reading_page
        )
    )

    suppressions: list[
        dict[str, Any]
    ] = []

    for item in reading_order:
        if not isinstance(
            item,
            dict,
        ):
            continue

        if (
            item.get(
                "block_type"
            )
            != "text"
        ):
            continue

        item_bbox = item.get(
            "bbox"
        )

        if not isinstance(
            item_bbox,
            dict,
        ):
            continue

        item_area = (
            paragraph_bbox_area(
                item_bbox
            )
        )

        if item_area <= 0:
            continue

        preview = clean_text(
            item.get(
                "text_preview",
                "",
            )
        )

        for container in containers:
            overlap_area = (
                paragraph_bbox_intersection_area(
                    item_bbox,
                    container["bbox"],
                )
            )

            bbox_coverage = (
                overlap_area
                / item_area
            )

            if (
                bbox_coverage
                < LAYOUT_CONTAINER_NATIVE_TEXT_MIN_BBOX_COVERAGE
            ):
                continue

            # 已确认的独立水印 text unit：
            # 若它主要位于 layout_container 内，直接从 logical flow 去重。
            if (
                preview
                and preview
                in exact_noise_texts
            ):
                suppressions.append(
                    {
                        "reading_order":
                            int(
                                item.get(
                                    "reading_order",
                                    0,
                                )
                                or 0
                            ),
                        "block_id":
                            item.get(
                                "block_id"
                            ),
                        "container_reading_order":
                            container[
                                "reading_order"
                            ],
                        "container_block_id":
                            container[
                                "block_id"
                            ],
                        "reason":
                            "exact_confirmed_noise_inside_layout_container",
                        "bbox_coverage":
                            round(
                                bbox_coverage,
                                4,
                            ),
                        "preview":
                            preview,
                        "text_match_coverage":
                            None,
                    }
                )
                break

            if (
                len(
                    layout_match_text(
                        preview
                    )
                )
                < LAYOUT_CONTAINER_NATIVE_TEXT_MIN_PREVIEW_CHARS
            ):
                continue

            match_coverage = (
                sequence_match_coverage(
                    preview,
                    container[
                        "text_blob"
                    ],
                )
            )

            if (
                match_coverage
                < LAYOUT_CONTAINER_NATIVE_TEXT_MIN_MATCH_COVERAGE
            ):
                continue

            suppressions.append(
                {
                    "reading_order":
                        int(
                            item.get(
                                "reading_order",
                                0,
                            )
                            or 0
                        ),
                    "block_id":
                        item.get(
                            "block_id"
                        ),
                    "container_reading_order":
                        container[
                            "reading_order"
                        ],
                    "container_block_id":
                        container[
                            "block_id"
                        ],
                    "reason":
                        "text_already_represented_by_layout_container",
                    "bbox_coverage":
                        round(
                            bbox_coverage,
                            4,
                        ),
                    "preview":
                        preview,
                    "text_match_coverage":
                        round(
                            match_coverage,
                            4,
                        ),
                }
            )
            break

    return suppressions


def prepare_effective_text_units(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
) -> list[dict[str, Any]]:
    table_diagnostics = (
        classify_table_units(
            raw_page,
            reading_page,
        )
    )

    table_class_by_order = {
        int(item["reading_order"]):
            item
        for item in table_diagnostics
        if item.get(
            "reading_order"
        ) is not None
    }

    # 保留阅读单元，等段落建成后再依据实际段落去重。
    #
    # 原因：
    # 一个 reading unit 可能同时覆盖“应保留正文 + layout_container 已表示正文”，
    # 用 unit 的大 bbox / text_preview 做 suppression 过粗。
    #
    # 统一改为：
    # line -> paragraph 重建完成以后，
    # 再用实际 paragraph bbox + 实际 paragraph text 做 authority 去重。
    effective: list[
        dict[str, Any]
    ] = []

    for item in reading_page.get(
        "reading_order",
        [],
    ):
        if not isinstance(
            item,
            dict,
        ):
            continue

        block_type = item.get(
            "block_type"
        )

        if block_type == "text":
            copied = dict(item)
            copied[
                "stage63_source_kind"
            ] = "native_text"
            effective.append(
                copied
            )
            continue

        if block_type != "table":
            continue

        order = int(
            item.get(
                "reading_order",
                0,
            )
            or 0
        )

        diagnostic = (
            table_class_by_order.get(
                order,
                {},
            )
        )

        if (
            diagnostic.get(
                "classification"
            )
            != "layout_container"
        ):
            continue

        copied = dict(item)
        copied[
            "block_type"
        ] = "text"
        copied[
            "stage63_source_kind"
        ] = "layout_container"
        copied[
            "table_classification"
        ] = diagnostic

        # 让 empty-unit 风险逻辑知道：这个容器本身确实承载了文本。
        copied[
            "text_preview"
        ] = (
            "layout_container_text"
        )

        effective.append(
            copied
        )

    effective.sort(
        key=lambda item: int(
            item.get(
                "reading_order",
                0,
            )
            or 0
        )
    )

    return effective


def find_exact_noise_texts(
    reading_page: dict[str, Any],
) -> set[str]:
    """
    收集标记为 auto_remove 的水印文本。

    注意：
    - 这里只用于 layout_container 的“独立整行完全匹配”；
    - 不做 substring 删除；
    - 不删除混有正常正文的行。
    """
    values: set[str] = set()

    for region in reading_page.get(
        "ignored_noise_regions",
        [],
    ):
        if not isinstance(
            region,
            dict,
        ):
            continue

        value = clean_text(
            region.get(
                "text"
            )
        )

        if value:
            values.add(
                value
            )

    for excluded in reading_page.get(
        "excluded_noise_blocks",
        [],
    ):
        if not isinstance(
            excluded,
            dict,
        ):
            continue

        if (
            excluded.get(
                "reason"
            )
            not in {
                "standalone_auto_remove_watermark",
                "watermark",
            }
        ):
            continue

        value = clean_text(
            excluded.get(
                "text_preview"
            )
        )

        if value:
            values.add(
                value
            )

    return values


def is_exact_noise_line(
    line_text: str,
    noise_texts: set[str],
) -> bool:
    normalized = clean_text(
        line_text
    )

    if not normalized:
        return False

    return normalized in noise_texts


def layout_raw_visual_lines(
    raw_page: dict[str, Any],
    candidate_bbox: dict[str, Any],
    noise_texts: set[str],
) -> list[dict[str, Any]]:
    words = raw_page.get(
        "words",
        [],
    )

    if not isinstance(
        words,
        list,
    ):
        return []

    selected: list[
        dict[str, Any]
    ] = []

    for word in words:
        if not isinstance(
            word,
            dict,
        ):
            continue

        bbox = get_word_bbox(
            word
        )

        if bbox is None:
            continue

        if not is_word_center_inside(
            bbox,
            candidate_bbox,
            tolerance=1.5,
        ):
            continue

        copied = dict(word)
        selected.append(
            copied
        )

    visual_lines = (
        group_words_into_visual_lines(
            selected
        )
    )

    result: list[
        dict[str, Any]
    ] = []

    for index, line in enumerate(
        visual_lines,
        start=1,
    ):
        line_text = normalize_preserved_line(
            line.get(
                "text",
                "",
            )
        )

        if not line_text:
            continue

        if is_exact_noise_line(
            line_text,
            noise_texts,
        ):
            continue

        copied = dict(line)
        copied[
            "visual_line_index"
        ] = index
        copied[
            "match_text"
        ] = layout_match_text(
            line_text
        )
        result.append(
            copied
        )

    return result


def attach_layout_visual_evidence(
    records: list[dict[str, Any]],
    raw_page: dict[str, Any],
    candidate_bbox: dict[str, Any],
    noise_texts: set[str],
) -> dict[str, Any]:
    """
    extracted_data 决定内容顺序；
    raw visual lines 只提供段落边界弱证据。

    因为某些 PDF 的原生 y 顺序本身会错，所以：
    - 不用 visual y 重新排序内容；
    - 只做文本相似匹配；
    - 若同一 cell 的 visual y 出现明显逆序，则禁用该 cell 的“行距断段”；
    - 首行缩进仍可作为弱证据。
    """
    visual_lines = (
        layout_raw_visual_lines(
            raw_page,
            candidate_bbox,
            noise_texts,
        )
    )

    used_visual_indices: set[int] = set()

    matched_count = 0
    scores: list[float] = []

    for record in records:
        target = layout_match_text(
            record.get(
                "text",
                "",
            )
        )

        best_index: int | None = None
        best_score = 0.0

        if target:
            for index, visual in enumerate(
                visual_lines
            ):
                if index in used_visual_indices:
                    continue

                source = visual.get(
                    "match_text",
                    "",
                )

                if not source:
                    continue

                score = SequenceMatcher(
                    None,
                    target,
                    source,
                    autojunk=False,
                ).ratio()

                if score > best_score:
                    best_score = score
                    best_index = index

        if (
            best_index is None
            or best_score
            < LAYOUT_PARAGRAPH_VISUAL_MATCH_MIN_SCORE
        ):
            record[
                "visual_match_score"
            ] = round(
                best_score,
                4,
            )
            record[
                "visual_match_found"
            ] = False
            continue

        used_visual_indices.add(
            best_index
        )

        visual = visual_lines[
            best_index
        ]

        bbox = visual.get(
            "bbox",
            {},
        )

        record[
            "visual_match_found"
        ] = True
        record[
            "visual_match_score"
        ] = round(
            best_score,
            4,
        )
        record[
            "visual_line_index"
        ] = visual.get(
            "visual_line_index"
        )
        record[
            "visual_x0"
        ] = bbox.get(
            "x0"
        )
        record[
            "visual_top"
        ] = bbox.get(
            "top"
        )
        record[
            "visual_bottom"
        ] = bbox.get(
            "bottom"
        )
        record[
            "visual_median_word_height"
        ] = visual.get(
            "median_word_height"
        )

        matched_count += 1
        scores.append(
            best_score
        )

    # 每个 cell 单独判断 visual y 是否可信。
    by_cell: dict[
        str,
        list[dict[str, Any]]
    ] = defaultdict(list)

    for record in records:
        key = str(
            record.get(
                "layout_container_cell_key",
                "",
            )
        )
        by_cell[
            key
        ].append(
            record
        )

    unreliable_cells: list[str] = []

    for cell_key, cell_records in by_cell.items():
        inversion_count = 0
        previous: dict[str, Any] | None = None

        for record in cell_records:
            if not record.get(
                "visual_match_found"
            ):
                continue

            if previous is None:
                previous = record
                continue

            previous_top = float(
                previous.get(
                    "visual_top",
                    0.0,
                )
            )
            current_top = float(
                record.get(
                    "visual_top",
                    0.0,
                )
            )

            height_ref = max(
                1.0,
                float(
                    previous.get(
                        "visual_median_word_height",
                        8.0,
                    )
                    or 8.0
                ),
                float(
                    record.get(
                        "visual_median_word_height",
                        8.0,
                    )
                    or 8.0
                ),
            )

            tolerance = (
                height_ref
                * LAYOUT_PARAGRAPH_ORDER_INVERSION_TOL_HEIGHT_RATIO
            )

            if (
                current_top
                + tolerance
                < previous_top
            ):
                inversion_count += 1

            previous = record

        reliable = (
            inversion_count == 0
        )

        if not reliable:
            unreliable_cells.append(
                cell_key
            )

        for record in cell_records:
            record[
                "visual_sequence_reliable"
            ] = reliable
            record[
                "visual_order_inversion_count"
            ] = inversion_count

    return {
        "visual_line_count":
            len(
                visual_lines
            ),
        "matched_visual_line_count":
            matched_count,
        "visual_match_rate":
            round(
                (
                    matched_count
                    / len(records)
                    if records
                    else 0.0
                ),
                4,
            ),
        "median_visual_match_score":
            round(
                median_number(
                    scores
                )
                or 0.0,
                4,
            ),
        "unreliable_visual_order_cell_count":
            len(
                unreliable_cells
            ),
        "unreliable_visual_order_cells":
            unreliable_cells,
    }


def layout_container_break_reason(
    paragraph: dict[str, Any],
    previous: dict[str, Any],
    current: dict[str, Any],
) -> tuple[
    bool,
    str,
]:
    current_text = current.get(
        "text",
        "",
    )

    previous_text = previous.get(
        "text",
        "",
    )

    # 结构性标题单独成段。
    if layout_is_heading_like_line(
        current_text
    ):
        return (
            True,
            "layout_heading_line",
        )

    if layout_is_heading_like_line(
        previous_text
    ):
        return (
            True,
            "after_layout_heading",
        )

    # 新的编号项作为新段开始。
    if layout_is_enumeration_line(
        current_text
    ):
        return (
            True,
            "layout_enumeration_item",
        )

    # 如果上一行本身是编号项标题，下一行优先视作该 item 的正文，
    # 不因为缩进或视觉行距把它拆开。
    if layout_is_enumeration_line(
        previous_text
    ):
        return (
            False,
            "after_layout_enumeration",
        )

    # 首行缩进：对 layout_container 长正文非常常见。
    if current.get(
        "visual_match_found"
    ):
        baseline_x0 = median_number(
            [
                float(
                    line[
                        "visual_x0"
                    ]
                )
                for line in paragraph.get(
                    "lines",
                    []
                )[-4:]
                if (
                    line.get(
                        "visual_match_found"
                    )
                    and line.get(
                        "visual_x0"
                    )
                    is not None
                )
            ]
        )

        current_x0 = current.get(
            "visual_x0"
        )

        height_ref = float(
            current.get(
                "visual_median_word_height",
                8.0,
            )
            or 8.0
        )

        if (
            baseline_x0 is not None
            and current_x0 is not None
            and (
                float(current_x0)
                - baseline_x0
            )
            > (
                height_ref
                * LAYOUT_PARAGRAPH_INDENT_HEIGHT_RATIO
            )
        ):
            return (
                True,
                "layout_first_line_indent",
            )

    # 视觉顺序可靠时，大行距可作为自然段边界。
    if (
        previous.get(
            "visual_match_found"
        )
        and current.get(
            "visual_match_found"
        )
        and previous.get(
            "visual_sequence_reliable"
        )
        and current.get(
            "visual_sequence_reliable"
        )
    ):
        previous_top = float(
            previous.get(
                "visual_top",
                0.0,
            )
        )
        current_top = float(
            current.get(
                "visual_top",
                0.0,
            )
        )

        # 只有 visual y 确实向下推进才使用 gap。
        if current_top >= previous_top:
            gap = (
                float(
                    current.get(
                        "visual_top",
                        0.0,
                    )
                )
                - float(
                    previous.get(
                        "visual_bottom",
                        0.0,
                    )
                )
            )

            height_ref = max(
                1.0,
                float(
                    previous.get(
                        "visual_median_word_height",
                        8.0,
                    )
                    or 8.0
                ),
                float(
                    current.get(
                        "visual_median_word_height",
                        8.0,
                    )
                    or 8.0
                ),
            )

            if (
                gap
                > (
                    height_ref
                    * LAYOUT_PARAGRAPH_LARGE_GAP_HEIGHT_RATIO
                )
            ):
                return (
                    True,
                    "layout_large_visual_gap",
                )

    return (
        False,
        "layout_container_cell_continuation",
    )


def cell_bbox_from_candidate(
    candidate: dict[str, Any],
    row_index_zero: int,
    cell_index_zero: int,
) -> dict[str, float] | None:
    rows = candidate.get("rows")
    if not isinstance(rows, list):
        return None
    if not (0 <= row_index_zero < len(rows)):
        return None

    row = rows[row_index_zero]
    if not isinstance(row, dict):
        return None

    cells = row.get("cells")
    if not isinstance(cells, list):
        return None
    if not (0 <= cell_index_zero < len(cells)):
        return None

    cell = cells[cell_index_zero]
    if not isinstance(cell, dict):
        return None

    return normalize_bbox(cell)


def confirmed_watermark_word_rewrites(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    找出已由噪声几何证据确认污染的页面快照词，
    记录“原 raw word -> 去水印后的 word”。

    重要：
    - 不按固定字符值匹配；
    - 先由 confirmed watermark occurrence + char geometry 精确确认；
    - 后续 layout_container 只替换这个完整 raw word，不做全局 substring 清洗。
    """
    regions = [
        item
        for item in reading_page.get(
            "ignored_noise_regions",
            [],
        )
        if isinstance(item, dict)
    ]

    if not regions:
        return []

    rewrites: list[dict[str, Any]] = []

    for raw_word in raw_page.get("words", []):
        if not isinstance(raw_word, dict):
            continue

        original = normalize_preserved_line(
            raw_word.get("text")
        )

        if not original:
            continue

        cleaned_word, removed, rewritten = (
            strip_confirmed_watermark_from_word(
                raw_word,
                raw_page,
                regions,
            )
        )

        if not rewritten or int(removed or 0) <= 0:
            continue

        cleaned = (
            normalize_preserved_line(
                cleaned_word.get("text")
            )
            if isinstance(cleaned_word, dict)
            else ""
        )

        if cleaned == original:
            continue

        word_bbox = get_word_bbox(raw_word)
        if word_bbox is None:
            continue

        rewrites.append(
            {
                "original": original,
                "cleaned": cleaned,
                "bbox": word_bbox,
                "removed_count": int(removed or 0),
            }
        )

    return rewrites


def apply_confirmed_watermark_rewrites_to_cell(
    value: Any,
    cell_bbox: dict[str, float] | None,
    rewrites: list[dict[str, Any]],
) -> tuple[str, int]:
    """
    对 layout_container 的单个 extracted_data cell 做保守清洗。

    只允许使用：
    1) 已经由 char geometry 确认污染的 raw word；
    2) 该 raw word 与当前 cell geometry 相交；
    3) extracted_data 中能找到完整 original raw word。

    因此不会把某个水印字符值在整段文本里全局 replace。
    """
    text_value = (
        ""
        if value is None
        else str(value)
    )

    if not text_value or cell_bbox is None or not rewrites:
        return text_value, 0

    removed = 0

    for item in rewrites:
        word_bbox = item.get("bbox")
        if not isinstance(word_bbox, dict):
            continue

        if (
            bbox_intersection_area(
                word_bbox,
                cell_bbox,
            )
            <= 0
        ):
            continue

        original = str(
            item.get("original") or ""
        )
        cleaned = str(
            item.get("cleaned") or ""
        )

        if not original:
            continue

        # extracted_data 的 cell 按行保留；逐行做完整 raw-word 替换，
        # 只替换一次，避免误伤同 cell 内其它同值字符。
        raw_lines = text_value.splitlines()
        changed = False
        new_lines: list[str] = []

        for raw_line in raw_lines:
            normalized_line = (
                normalize_preserved_line(
                    raw_line
                )
            )

            if (
                not changed
                and original
                in normalized_line
            ):
                normalized_line = (
                    normalized_line.replace(
                        original,
                        cleaned,
                        1,
                    )
                )
                changed = True

            new_lines.append(
                normalized_line
            )

        if changed:
            text_value = "\n".join(
                new_lines
            )
            removed += int(
                item.get(
                    "removed_count",
                    1,
                )
                or 1
            )

    return text_value, removed


def layout_container_ordered_lines(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
    unit: dict[str, Any],
) -> tuple[
    list[dict[str, Any]],
    dict[str, Any],
]:
    """
    对 layout_container 不再重新按 raw word y/x 猜内部顺序。

    优先沿用页面快照中的 table_candidates.extracted_data：
    - 它已经按 table cell / cell 内换行给出了稳定顺序；
    - 从这些文本重建容器内的逻辑文本流；
    - 保留页面快照和页面结构的原始表格证据。

    每个非空 cell 作为一个 paragraph boundary。
    保留原始单元格的换行和断词。
    """
    candidate = (
        match_table_candidate(
            raw_page,
            unit,
        )
    )

    if candidate is None:
        return (
            [],
            {
                "status":
                    "no_matching_table_candidate",
                "line_count": 0,
                "cell_count": 0,
                "removed_exact_noise_line_count":
                    0,
                "removed_embedded_noise_count":
                    0,
            },
        )

    extracted = candidate.get(
        "extracted_data"
    )

    if not isinstance(
        extracted,
        list,
    ):
        return (
            [],
            {
                "status":
                    "no_extracted_data",
                "line_count": 0,
                "cell_count": 0,
                "removed_exact_noise_line_count":
                    0,
                "removed_embedded_noise_count":
                    0,
            },
        )

    noise_texts = (
        find_exact_noise_texts(
            reading_page
        )
    )

    embedded_noise_rewrites = (
        confirmed_watermark_word_rewrites(
            raw_page,
            reading_page,
        )
    )

    bbox = unit.get(
        "bbox"
    )

    if not isinstance(
        bbox,
        dict,
    ):
        return (
            [],
            {
                "status":
                    "invalid_unit_bbox",
                "line_count": 0,
                "cell_count": 0,
                "removed_exact_noise_line_count":
                    0,
                "removed_embedded_noise_count":
                    0,
            },
        )

    ordered_cells: list[
        tuple[
            int,
            int,
            list[str],
        ]
    ] = []

    removed_noise_lines: list[str] = []
    removed_embedded_noise_count = 0

    for row_index, row in enumerate(
        extracted,
        start=1,
    ):
        if not isinstance(
            row,
            list,
        ):
            continue

        for cell_index, cell in enumerate(
            row,
            start=1,
        ):
            if cell is None:
                continue

            cell_bbox = (
                cell_bbox_from_candidate(
                    candidate,
                    row_index - 1,
                    cell_index - 1,
                )
            )

            cleaned_cell, embedded_removed = (
                apply_confirmed_watermark_rewrites_to_cell(
                    cell,
                    cell_bbox,
                    embedded_noise_rewrites,
                )
            )

            removed_embedded_noise_count += int(
                embedded_removed
            )

            raw_lines = str(
                cleaned_cell
            ).splitlines()

            cleaned_lines: list[str] = []

            for raw_line in raw_lines:
                line = (
                    normalize_preserved_line(
                        raw_line
                    )
                )

                if not line:
                    continue

                if (
                    is_exact_noise_line(
                        line,
                        noise_texts,
                    )
                ):
                    removed_noise_lines.append(
                        line
                    )
                    continue

                cleaned_lines.append(
                    line
                )

            if cleaned_lines:
                ordered_cells.append(
                    (
                        row_index,
                        cell_index,
                        cleaned_lines,
                    )
                )

    total_line_count = sum(
        len(lines)
        for _, _, lines
        in ordered_cells
    )

    if total_line_count == 0:
        return (
            [],
            {
                "status":
                    "empty_after_filter",
                "line_count": 0,
                "cell_count":
                    len(
                        ordered_cells
                    ),
                "removed_exact_noise_line_count":
                    len(
                        removed_noise_lines
                    ),
                "removed_exact_noise_lines":
                    removed_noise_lines,
                "removed_embedded_noise_count":
                    removed_embedded_noise_count,
            },
        )

    top = float(
        bbox["top"]
    )
    bottom = float(
        bbox["bottom"]
    )
    x0 = float(
        bbox["x0"]
    )
    x1 = float(
        bbox["x1"]
    )

    usable_height = max(
        1.0,
        bottom - top,
    )

    synthetic_step = (
        usable_height
        / max(
            1,
            total_line_count,
        )
    )

    # 只用于保持 cell 内部顺序以及后续审计。
    # 不把 synthetic bbox 当作真实 PDF 几何。
    synthetic_height = max(
        1.0,
        min(
            synthetic_step * 0.8,
            10.0,
        ),
    )

    records: list[
        dict[str, Any]
    ] = []

    line_cursor = 0

    for (
        row_index,
        cell_index,
        cell_lines,
    ) in ordered_cells:
        cell_key = (
            f"r{row_index}c{cell_index}"
        )

        for line_in_cell, line_text in enumerate(
            cell_lines,
            start=1,
        ):
            line_top = (
                top
                + line_cursor
                * synthetic_step
            )

            line_bottom = min(
                bottom,
                line_top
                + synthetic_height,
            )

            if line_bottom <= line_top:
                line_bottom = (
                    line_top
                    + 1.0
                )

            records.append(
                {
                    "source_line_index":
                        line_in_cell,
                    "layout_container_row":
                        row_index,
                    "layout_container_cell":
                        cell_index,
                    "layout_container_cell_key":
                        cell_key,
                    "stage63_source_kind":
                        "layout_container_ordered_text",
                    "bbox": {
                        "x0": x0,
                        "top": line_top,
                        "x1": x1,
                        "bottom": line_bottom,
                    },
                    "word_count":
                        max(
                            1,
                            len(
                                re.findall(
                                    r"\S+",
                                    line_text,
                                )
                            ),
                        ),
                    "char_count":
                        len(
                            line_text
                        ),
                    "median_word_height":
                        synthetic_height,
                    "text":
                        line_text,
                    "source_word_indices":
                        [],
                    "synthetic_geometry":
                        True,
                }
            )

            line_cursor += 1

    visual_diagnostics = (
        attach_layout_visual_evidence(
            records,
            raw_page,
            bbox,
            noise_texts,
        )
    )

    return (
        records,
        {
            "status":
                "completed",
            "source_table_index":
                candidate.get(
                    "table_index"
                ),
            "cell_count":
                len(
                    ordered_cells
                ),
            "line_count":
                len(
                    records
                ),
            "removed_exact_noise_line_count":
                len(
                    removed_noise_lines
                ),
            "removed_exact_noise_lines":
                removed_noise_lines,
            "removed_embedded_noise_count":
                removed_embedded_noise_count,
            "noise_filter_mode":
                "confirmed_geometry_word_rewrite_plus_exact_whole_line",
            "uses_stage1_extracted_data":
                True,
            **visual_diagnostics,
        },
    )


def layout_container_authorities(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    构造 layout_container 的 authoritative text regions。

    authority 只来自：
    - 重建段落时已确认 classification == layout_container
    - 使用页面快照中对应表格候选的 extracted_data

    不修改任何源证据。
    """
    diagnostics = (
        classify_table_units(
            raw_page,
            reading_page,
        )
    )

    layout_orders = {
        int(item["reading_order"]):
            item
        for item in diagnostics
        if (
            item.get("reading_order") is not None
            and item.get(
                "classification"
            )
            == "layout_container"
        )
    }

    if not layout_orders:
        return []

    authorities: list[
        dict[str, Any]
    ] = []

    for item in reading_page.get(
        "reading_order",
        [],
    ):
        if not isinstance(item, dict):
            continue

        if item.get("block_type") != "table":
            continue

        order = int(
            item.get(
                "reading_order",
                0,
            )
            or 0
        )

        if order not in layout_orders:
            continue

        bbox = item.get("bbox")

        if not isinstance(
            bbox,
            dict,
        ):
            continue

        candidate = (
            match_table_candidate(
                raw_page,
                item,
            )
        )

        if candidate is None:
            continue

        text_blob = (
            table_candidate_text_blob(
                candidate
            )
        )

        if not text_blob:
            continue

        authorities.append(
            {
                "reading_order": order,
                "block_id":
                    item.get(
                        "block_id"
                    ),
                "bbox": bbox,
                "text_blob": text_blob,
                "source_table_index":
                    candidate.get(
                        "table_index"
                    ),
            }
        )

    return authorities


def paragraph_bbox_coverage(
    paragraph_bbox: dict[str, Any],
    container_bbox: dict[str, Any],
) -> float:
    paragraph_area = (
        paragraph_bbox_area(
            paragraph_bbox
        )
    )

    if paragraph_area <= 0:
        return 0.0

    overlap_area = (
        paragraph_bbox_intersection_area(
            paragraph_bbox,
            container_bbox,
        )
    )

    return (
        overlap_area
        / paragraph_area
    )


def paragraph_intersects_container(
    paragraph_bbox: dict[str, Any],
    container_bbox: dict[str, Any],
) -> bool:
    return (
        paragraph_bbox_intersection_area(
            paragraph_bbox,
            container_bbox,
        )
        > 0
    )


def paragraph_starts_in_container(
    paragraph_bbox: dict[str, Any],
    container_bbox: dict[str, Any],
) -> bool:
    """
    用 paragraph 顶边中点近似“正文起点”。

    这里只用于 strong-text authority 路径：
    - 文本必须 >= 0.97 高覆盖；
    - paragraph 与 container 还必须真实相交；
    - 因此这里不是单独的删除依据。
    """
    paragraph = normalize_bbox(
        paragraph_bbox
    )
    container = normalize_bbox(
        container_bbox
    )

    if (
        paragraph is None
        or container is None
    ):
        return False

    start_x = (
        paragraph["x0"]
        + paragraph["x1"]
    ) / 2.0

    start_y = paragraph["top"]

    tolerance = (
        LAYOUT_CONTAINER_NATIVE_TEXT_START_TOLERANCE
    )

    return (
        container["x0"] - tolerance
        <= start_x
        <= container["x1"] + tolerance
        and container["top"] - tolerance
        <= start_y
        <= container["bottom"] + tolerance
    )


def suppress_native_paragraphs_by_authority(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
    paragraphs: list[dict[str, Any]],
    page_number: int,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    set[int],
]:
    """
    根据布局容器的文本来源对重建段落去重。

    为什么放在 paragraph 之后：
    - 页面结构和阅读顺序中的阅读单元往往比实际段落大；
    - 用 unit bbox + text_preview 判断会把“局部重复”稀释掉，
      或者为了命中而不得不放宽阈值；
    - paragraph 已经拥有真实 text + 更精确 bbox，正适合做保守去重。

    删除规则：
    A. source == native_text 且整段文本完全等于 已确认的水印文本
       -> logical paragraph 删除。

    B1. 常规 authority 路径：
       - paragraph bbox coverage >= 0.60；
       - paragraph text coverage >= 0.80；
       -> logical duplicate 删除。

    B2. 强文本 authority 路径：
       - 不降低全局 bbox coverage 阈值；
       - paragraph text coverage >= 0.97；
       - paragraph 与 container 有真实几何交集；
       - paragraph 顶边中点（正文起点近似）位于 container 内；
       -> 即使粗 bbox 向 container 外延伸，也可判定 duplicate。

    layout_container_ordered_text 自己永远不在此处删除。
    """
    authorities = (
        layout_container_authorities(
            raw_page,
            reading_page,
        )
    )

    exact_noise_texts = (
        find_exact_noise_texts(
            reading_page
        )
    )

    kept: list[
        dict[str, Any]
    ] = []

    suppressions: list[
        dict[str, Any]
    ] = []

    suppressed_line_orders: set[int] = set()

    for paragraph in paragraphs:
        source_kinds = [
            str(value)
            for value in paragraph.get(
                "source_kinds",
                [],
            )
        ]

        # 只对纯 native paragraph 做 authority 去重。
        if source_kinds != ["native_text"]:
            kept.append(paragraph)
            continue

        paragraph_text = clean_text(
            paragraph.get(
                "text_with_linebreaks",
                "",
            )
        )

        paragraph_bbox = paragraph.get(
            "bbox"
        )

        suppression: dict[str, Any] | None = None

        # 规则 A：独占整段的已确认水印。
        if (
            paragraph_text
            and paragraph_text
            in exact_noise_texts
        ):
            suppression = {
                "paragraph_id":
                    paragraph.get(
                        "paragraph_id"
                    ),
                "reason":
                    "exact_confirmed_noise_paragraph",
                "text":
                    paragraph_text,
                "bbox_coverage":
                    None,
                "text_match_coverage":
                    None,
                "container_block_id":
                    None,
                "container_reading_order":
                    None,
            }

        # 规则 B：layout_container authority 覆盖。
        elif (
            paragraph_text
            and isinstance(
                paragraph_bbox,
                dict,
            )
            and len(
                layout_match_text(
                    paragraph_text
                )
            )
            >= LAYOUT_CONTAINER_NATIVE_TEXT_MIN_PREVIEW_CHARS
        ):
            for authority in authorities:
                bbox_coverage = (
                    paragraph_bbox_coverage(
                        paragraph_bbox,
                        authority["bbox"],
                    )
                )

                text_match_coverage = (
                    sequence_match_coverage(
                        paragraph_text,
                        authority[
                            "text_blob"
                        ],
                    )
                )

                intersects = (
                    paragraph_intersects_container(
                        paragraph_bbox,
                        authority["bbox"],
                    )
                )

                starts_inside = (
                    paragraph_starts_in_container(
                        paragraph_bbox,
                        authority["bbox"],
                    )
                )

                standard_match = (
                    bbox_coverage
                    >= LAYOUT_CONTAINER_NATIVE_TEXT_MIN_BBOX_COVERAGE
                    and text_match_coverage
                    >= LAYOUT_CONTAINER_NATIVE_TEXT_MIN_MATCH_COVERAGE
                )

                strong_text_match = (
                    text_match_coverage
                    >= LAYOUT_CONTAINER_NATIVE_TEXT_STRONG_MATCH_COVERAGE
                    and intersects
                    and starts_inside
                )

                if not (
                    standard_match
                    or strong_text_match
                ):
                    continue

                suppression = {
                    "paragraph_id":
                        paragraph.get(
                            "paragraph_id"
                        ),
                    "reason":
                        "paragraph_already_represented_by_layout_container",
                    "authority_mode":
                        (
                            "standard_geometry_text"
                            if standard_match
                            else "strong_text_start_inside"
                        ),
                    "text":
                        paragraph_text,
                    "bbox_coverage":
                        round(
                            bbox_coverage,
                            4,
                        ),
                    "text_match_coverage":
                        round(
                            text_match_coverage,
                            4,
                        ),
                    "intersects_container":
                        intersects,
                    "paragraph_starts_in_container":
                        starts_inside,
                    "container_block_id":
                        authority.get(
                            "block_id"
                        ),
                    "container_reading_order":
                        authority.get(
                            "reading_order"
                        ),
                }
                break

        if suppression is None:
            kept.append(paragraph)
            continue

        source_line_orders = [
            int(value)
            for value in paragraph.get(
                "source_line_orders",
                [],
            )
            if int(value) > 0
        ]

        suppression[
            "source_line_orders"
        ] = source_line_orders

        suppression[
            "source_reading_orders"
        ] = list(
            paragraph.get(
                "source_reading_orders",
                [],
            )
        )

        suppressions.append(
            suppression
        )

        suppressed_line_orders.update(
            source_line_orders
        )

    # logical paragraph IDs 重新连续编号，避免去重后出现 para005 -> para007。
    for index, paragraph in enumerate(
        kept,
        start=1,
    ):
        paragraph[
            "paragraph_id"
        ] = (
            f"p{page_number:04d}_para"
            f"{index:03d}"
        )

    return (
        kept,
        suppressions,
        suppressed_line_orders,
    )
