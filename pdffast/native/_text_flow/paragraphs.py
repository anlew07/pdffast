"""
沿页内阅读顺序把快照词重建为段落。

保留非文本引用和复杂页面的风险标记，并记录词分配、段落与布局容器的来源。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .form_labels import (
    reorder_multiline_form_labels,
    split_inline_multiline_form_labels,
)
from .layout_containers import (
    classify_table_units,
    layout_container_break_reason,
    layout_container_ordered_lines,
    prepare_effective_text_units,
    suppress_native_paragraphs_by_authority,
)
from .paragraph_lines import (
    get_word_bbox,
    group_words_into_visual_lines,
    is_word_center_inside,
    paragraph_bbox_area,
    paragraph_bbox_intersection_area,
    paragraph_bbox_union,
)
from .shared import (
    PARAGRAPH_VERSION,
    PIPELINE_VERSION,
    clean_text,
    median_number,
)
from .watermark_cleanup import strip_confirmed_watermark_from_word


# 设计原则：
# - 沿已有的阅读顺序处理文本单元；
# - 复杂布局继承阅读顺序的判断；
# - 内容来自页面快照的词；
# - 同页每个词最多分配给一个阅读单元，避免边界框重叠造成重复；
# - 使用几何规则重建视觉行和物理段落，并保留原始断词；
# - 阅读顺序的 partial 标记随段落结果保留。

PARAGRAPH_WORD_BBOX_TOLERANCE = 1.5
PARAGRAPH_WORD_MIN_OVERLAP_COVERAGE = 0.45


# 行间距明显大于正常行高时，认为是新段。
PARAGRAPH_BREAK_GAP_HEIGHT_RATIO = 0.90

# 跨阅读单元合段时使用更严格的几何条件。
PARAGRAPH_CROSS_UNIT_MAX_GAP_HEIGHT_RATIO = 0.55
PARAGRAPH_CROSS_UNIT_MAX_LEFT_SHIFT_HEIGHT_RATIO = 1.20

# 几何标题：
# 短、相对居中，或字号显著高于页面正文参考。
# 这里只作为“不要与正文粘在一起”的保护，不做语义标题识别。
PARAGRAPH_HEADING_MAX_CHAR_COUNT = 120
PARAGRAPH_HEADING_MAX_WIDTH_RATIO = 0.72
PARAGRAPH_HEADING_CENTER_TOL_RATIO = 0.12
PARAGRAPH_HEADING_FONT_RATIO = 1.18

# v0.3.12：仅“居中 + 较短”不再足以判定标题。
# 普通正文在窄版心/短行时也可能天然居中，旧逻辑会把整页正文逐行切段。
# 居中型标题需要同时满足更短、更窄，且字号至少略高于正文参考。
PARAGRAPH_CENTERED_HEADING_MAX_CHAR_COUNT = 60
PARAGRAPH_CENTERED_HEADING_MAX_WIDTH_RATIO = 0.58
PARAGRAPH_CENTERED_HEADING_MIN_FONT_RATIO = 1.05

# 行首明显缩进可作为新段弱证据。
PARAGRAPH_INDENT_BREAK_HEIGHT_RATIO = 1.15

# empty text unit 不能一律判整页 partial。
#
# 逻辑拆分或边界框重叠可能使一个原始词同时落入多个
# 阅读单元。为避免重复，只把这个词分配给最具体的单元。
# 因而另一个 unit 可能“空”，但文字并没有丢。
#
# 只有：
# - 空单元在页面快照中没有候选词；
# - 且它自身仍有非平凡 text_preview；
# - 且属于 main flow；
# 满足以上三项时，段落重建才新增风险标记。
PARAGRAPH_EMPTY_UNIT_RISK_MIN_CHARS = 4


def assign_words_to_text_units(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
) -> tuple[
    dict[int, list[dict[str, Any]]],
    dict[str, Any],
]:
    """
    把页面快照中的词唯一分配给阅读单元。

    为什么不能“每个 bbox 各自抓一次 words”：
    页面结构中的文本块边界框可能纵向重叠。
    如果每个 bbox 独立抓词，同一个 word 可能进入两个段落。

    因此：
    - 每个 word 找所有候选 text unit；
    - center inside 优先；
    - 再看 overlap coverage；
    - 多个候选时优先更小 bbox（更具体的 fragment）；
    - 一个 word 最终只能属于一个 reading unit。
    """
    text_units = [
        item
        for item in (
            prepare_effective_text_units(
                raw_page,
                reading_page,
            )
        )
        if isinstance(
            item.get(
                "bbox"
            ),
            dict,
        )
    ]

    assignments: dict[
        int,
        list[dict[str, Any]],
    ] = {
        int(item["reading_order"]): []
        for item in text_units
    }

    # v0.3.13：页面结构从 v0.2.4 起为原生文本块保存 source_word_indices。
    # 当本页 native text units 都带这个字段时，使用 provenance 作为 raw word ownership。
    # 早期页面结构缺少该字段时，按边界框分配词。
    native_text_units = [
        item
        for item in text_units
        if item.get("stage63_source_kind") == "native_text"
    ]

    provenance_mode = bool(native_text_units) and all(
        "source_word_indices" in item
        and isinstance(item.get("source_word_indices"), list)
        for item in native_text_units
    )

    provenance_orders_by_word: dict[int, set[int]] = defaultdict(set)

    if provenance_mode:
        for item in native_text_units:
            order = int(item["reading_order"])
            for value in item.get("source_word_indices", []):
                if isinstance(value, int) and value >= 0:
                    provenance_orders_by_word[value].add(order)

    provenance_claimed_word_count = 0
    provenance_unclaimed_word_count = 0

    raw_words = raw_page.get(
        "words",
        [],
    )

    if not isinstance(
        raw_words,
        list,
    ):
        raw_words = []

    valid_word_count = 0
    assigned_word_count = 0
    ambiguous_assignment_count = 0
    unassigned_word_count = 0
    watermark_removed_char_count = 0
    watermark_rewritten_word_count = 0
    watermark_dropped_word_count = 0

    ignored_noise_regions = [
        item
        for item in reading_page.get(
            "ignored_noise_regions",
            [],
        )
        if isinstance(
            item,
            dict,
        )
    ]

    candidate_word_count_by_order: dict[int, int] = {
        int(item["reading_order"]): 0
        for item in text_units
    }

    claimed_elsewhere_count_by_order: dict[int, int] = {
        int(item["reading_order"]): 0
        for item in text_units
    }

    winner_orders_by_loser: dict[
        int,
        set[int],
    ] = {
        int(item["reading_order"]): set()
        for item in text_units
    }

    for word_index, raw_word in enumerate(
        raw_words
    ):
        if not isinstance(
            raw_word,
            dict,
        ):
            continue

        (
            word,
            removed_chars,
            rewritten,
        ) = (
            strip_confirmed_watermark_from_word(
                raw_word,
                raw_page,
                ignored_noise_regions,
            )
        )

        watermark_removed_char_count += int(
            removed_chars
        )

        if rewritten:
            watermark_rewritten_word_count += 1

        if word is None:
            watermark_dropped_word_count += 1
            continue

        word_bbox = (
            get_word_bbox(
                word
            )
        )

        if word_bbox is None:
            continue

        value = clean_text(
            word.get(
                "text",
                "",
            )
        )

        if not value:
            continue

        valid_word_count += 1

        allowed_orders: set[int] | None = None

        if provenance_mode:
            allowed_orders = provenance_orders_by_word.get(
                word_index,
                set(),
            )

            # 页面结构中没有原生文本块声明归属的词，
            # 段落重建时也不能仅凭较大的边界框将它归到正文。
            if not allowed_orders:
                provenance_unclaimed_word_count += 1
                unassigned_word_count += 1
                continue

            provenance_claimed_word_count += 1

        word_area = (
            paragraph_bbox_area(
                word_bbox
            )
        )

        candidates: list[
            tuple[
                int,
                float,
                float,
                int,
                dict[str, Any],
            ]
        ] = []

        for unit in text_units:
            unit_order = int(
                unit.get("reading_order", 0)
                or 0
            )

            if (
                allowed_orders is not None
                and unit_order not in allowed_orders
            ):
                continue

            unit_bbox = unit[
                "bbox"
            ]

            center_inside = (
                is_word_center_inside(
                    word_bbox,
                    unit_bbox,
                    tolerance=PARAGRAPH_WORD_BBOX_TOLERANCE,
                )
            )

            overlap_area = (
                paragraph_bbox_intersection_area(
                    word_bbox,
                    unit_bbox,
                )
            )

            coverage = (
                overlap_area
                / word_area
                if word_area > 0
                else 0.0
            )

            if (
                allowed_orders is None
                and not (
                    center_inside
                    or coverage
                    >= PARAGRAPH_WORD_MIN_OVERLAP_COVERAGE
                )
            ):
                continue

            unit_area = (
                paragraph_bbox_area(
                    unit_bbox
                )
            )

            # 排序：
            # 1) center inside 优先；
            # 2) overlap coverage 高优先；
            # 3) bbox 小优先；
            # 4) reading order 早优先。
            candidates.append(
                (
                    0
                    if center_inside
                    else 1,
                    -coverage,
                    unit_area,
                    int(
                        unit[
                            "reading_order"
                        ]
                    ),
                    unit,
                )
            )

        if not candidates:
            unassigned_word_count += 1
            continue

        for candidate in candidates:
            candidate_order = int(
                candidate[4][
                    "reading_order"
                ]
            )
            candidate_word_count_by_order[
                candidate_order
            ] += 1

        candidates.sort(
            key=lambda item: (
                item[0],
                item[1],
                item[2],
                item[3],
            )
        )

        if len(candidates) > 1:
            ambiguous_assignment_count += 1

        winner = candidates[0][4]
        order = int(
            winner[
                "reading_order"
            ]
        )

        for candidate in candidates[1:]:
            loser_order = int(
                candidate[4][
                    "reading_order"
                ]
            )

            if loser_order == order:
                continue

            claimed_elsewhere_count_by_order[
                loser_order
            ] += 1

            winner_orders_by_loser[
                loser_order
            ].add(
                order
            )

        copied = dict(word)
        copied[
            "_stage63_word_index"
        ] = word_index

        assignments[
            order
        ].append(
            copied
        )

        assigned_word_count += 1

    # 布局容器使用页面快照的 extracted_data，单独恢复有序行。
    # 路径，不依赖 raw-word assignments；因此 empty-unit 风险只检查 native_text。
    empty_text_units = [
        int(item["reading_order"])
        for item in text_units
        if item.get("stage63_source_kind") == "native_text"
        and not assignments.get(
            int(item["reading_order"])
        )
    ]

    unit_by_order = {
        int(item["reading_order"]):
            item
        for item in text_units
    }

    empty_text_unit_details: list[
        dict[str, Any]
    ] = []

    shadowed_empty_orders: list[int] = []
    unsupported_empty_orders: list[int] = []
    risky_unsupported_empty_orders: list[int] = []
    placeholder_empty_orders: list[int] = []

    for order in empty_text_units:
        unit = unit_by_order[
            order
        ]

        candidate_count = int(
            candidate_word_count_by_order.get(
                order,
                0,
            )
            or 0
        )

        claimed_elsewhere = int(
            claimed_elsewhere_count_by_order.get(
                order,
                0,
            )
            or 0
        )

        preview = clean_text(
            unit.get(
                "text_preview",
                "",
            )
        )

        preview_char_count = len(
            preview
        )

        flow_role = str(
            unit.get(
                "flow_role",
                "main",
            )
        )

        if candidate_count > 0:
            classification = (
                "shadowed_by_overlapping_unit"
            )
            shadowed_empty_orders.append(
                order
            )
            stage63_risk = False

        elif preview_char_count == 0:
            classification = (
                "empty_placeholder"
            )
            placeholder_empty_orders.append(
                order
            )
            stage63_risk = False

        else:
            classification = (
                "no_stage1_word_support"
            )
            unsupported_empty_orders.append(
                order
            )

            stage63_risk = (
                flow_role == "main"
                and preview_char_count
                >= PARAGRAPH_EMPTY_UNIT_RISK_MIN_CHARS
            )

            if stage63_risk:
                risky_unsupported_empty_orders.append(
                    order
                )

        empty_text_unit_details.append(
            {
                "reading_order":
                    order,
                "block_id":
                    unit.get(
                        "block_id"
                    ),
                "source_block_id":
                    unit.get(
                        "source_block_id"
                    ),
                "logical_fragment":
                    unit.get(
                        "logical_fragment"
                    ),
                "column_role":
                    unit.get(
                        "column_role"
                    ),
                "flow_role":
                    flow_role,
                "stage63_source_kind":
                    unit.get(
                        "stage63_source_kind",
                        "native_text",
                    ),
                "text_preview":
                    preview
                    if preview
                    else None,
                "preview_char_count":
                    preview_char_count,
                "candidate_word_count":
                    candidate_count,
                "claimed_elsewhere_word_count":
                    claimed_elsewhere,
                "winner_reading_orders":
                    sorted(
                        winner_orders_by_loser.get(
                            order,
                            set(),
                        )
                    ),
                "classification":
                    classification,
                "stage63_risk":
                    stage63_risk,
            }
        )

    return (
        assignments,
        {
            "valid_raw_word_count":
                valid_word_count,
            "confirmed_watermark_removed_char_count":
                watermark_removed_char_count,
            "confirmed_watermark_rewritten_word_count":
                watermark_rewritten_word_count,
            "confirmed_watermark_dropped_word_count":
                watermark_dropped_word_count,
            "assigned_word_count":
                assigned_word_count,
            "unassigned_raw_word_count":
                unassigned_word_count,
            "ambiguous_candidate_word_count":
                ambiguous_assignment_count,
            "word_assignment_mode":
                (
                    "source_word_provenance"
                    if provenance_mode
                    else "bbox_fallback"
                ),
            "provenance_claimed_word_count":
                provenance_claimed_word_count,
            "provenance_unclaimed_word_count":
                provenance_unclaimed_word_count,
            "text_unit_count":
                len(text_units),
            "empty_text_unit_count":
                len(empty_text_units),
            "empty_text_unit_orders":
                empty_text_units,

            "shadowed_empty_text_unit_count":
                len(
                    shadowed_empty_orders
                ),
            "shadowed_empty_text_unit_orders":
                shadowed_empty_orders,

            "unsupported_empty_text_unit_count":
                len(
                    unsupported_empty_orders
                ),
            "unsupported_empty_text_unit_orders":
                unsupported_empty_orders,

            "risky_unsupported_empty_text_unit_count":
                len(
                    risky_unsupported_empty_orders
                ),
            "risky_unsupported_empty_text_unit_orders":
                risky_unsupported_empty_orders,

            "placeholder_empty_text_unit_count":
                len(
                    placeholder_empty_orders
                ),
            "placeholder_empty_text_unit_orders":
                placeholder_empty_orders,

            "empty_text_unit_details":
                empty_text_unit_details,

            "word_reuse_count":
                0,
        },
    )


def column_bounds(
    role: str,
    page_width: float,
) -> tuple[float, float]:
    mid = page_width / 2.0

    if role == "left":
        return (
            0.0,
            mid,
        )

    if role == "right":
        return (
            mid,
            page_width,
        )

    return (
        0.0,
        page_width,
    )


def estimate_page_font_reference(
    reading_page: dict[str, Any],
) -> float | None:
    values = [
        float(
            item[
                "median_font_size"
            ]
        )
        for item
        in reading_page.get(
            "reading_order",
            []
        )
        if (
            isinstance(
                item,
                dict,
            )
            and item.get(
                "block_type"
            )
            == "text"
            and item.get(
                "flow_role"
            )
            == "main"
            and item.get(
                "median_font_size"
            )
            is not None
            and float(
                item[
                    "median_font_size"
                ]
            )
            > 0
        )
    ]

    return (
        median_number(
            values
        )
    )


def is_geometric_heading_line(
    line: dict[str, Any],
    unit: dict[str, Any],
    page_width: float,
    page_font_reference: float | None,
    unit_line_count: int = 1,
) -> bool:
    text = clean_text(
        line.get(
            "text",
            "",
        )
    )

    if not text:
        return False

    if (
        len(text)
        > PARAGRAPH_HEADING_MAX_CHAR_COUNT
    ):
        return False

    bbox = line[
        "bbox"
    ]

    role = str(
        unit.get(
            "column_role"
        )
        or "span"
    )

    column_x0, column_x1 = (
        column_bounds(
            role,
            page_width,
        )
    )

    column_width = max(
        1.0,
        column_x1
        - column_x0,
    )

    line_width = max(
        1.0,
        float(
            bbox["x1"]
        )
        - float(
            bbox["x0"]
        ),
    )

    line_center = (
        float(
            bbox["x0"]
        )
        + float(
            bbox["x1"]
        )
    ) / 2.0

    column_center = (
        column_x0
        + column_x1
    ) / 2.0

    width_ratio = (
        line_width
        / column_width
    )

    center_delta_ratio = abs(
        line_center
        - column_center
    ) / column_width

    # v0.3.12：普通正文的某一视觉行也可能“居中且较短”。
    # 因此 centered_short 不再单独构成标题证据；必须再有字号证据。
    centered_short = (
        len(text)
        <= PARAGRAPH_CENTERED_HEADING_MAX_CHAR_COUNT
        and width_ratio
        <= PARAGRAPH_CENTERED_HEADING_MAX_WIDTH_RATIO
        and center_delta_ratio
        <= PARAGRAPH_HEADING_CENTER_TOL_RATIO
    )

    font_size = unit.get(
        "median_font_size"
    )

    large_font = False
    centered_font_support = False

    if (
        page_font_reference
        and page_font_reference > 0
        and font_size is not None
    ):
        font_ratio = (
            float(font_size)
            / page_font_reference
        )

        large_font = (
            font_ratio
            >= PARAGRAPH_HEADING_FONT_RATIO
        )

        # v0.3.14：不能让一个多行正文 text unit 的所有短行
        # 继承 unit 级字号后都变成 heading。居中型标题必须是
        # 独立单行 unit；large_font 也要求当前行本身较窄，
        # 作为保守的几何保护，避免普通正文被标题边界切碎。
        centered_font_support = (
            unit_line_count == 1
            and centered_short
            and font_ratio
            >= PARAGRAPH_CENTERED_HEADING_MIN_FONT_RATIO
        )

        large_font = (
            large_font
            and width_ratio <= PARAGRAPH_HEADING_MAX_WIDTH_RATIO
            and unit_line_count == 1
        )

    return bool(
        large_font
        or centered_font_support
    )


def make_line_records(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
) -> tuple[
    list[dict[str, Any]],
    dict[str, Any],
]:
    assignments, assignment_diag = (
        assign_words_to_text_units(
            raw_page,
            reading_page,
        )
    )

    page_width = float(
        raw_page.get(
            "width",
            0.0,
        )
        or 0.0
    )

    if page_width <= 0:
        page_width = 1.0

    page_font_reference = (
        estimate_page_font_reference(
            reading_page
        )
    )

    line_records: list[
        dict[str, Any]
    ] = []

    line_order = 0

    layout_container_diagnostics: list[
        dict[str, Any]
    ] = []

    effective_text_units = (
        prepare_effective_text_units(
            raw_page,
            reading_page,
        )
    )

    for unit in effective_text_units:
        reading_order = int(
            unit.get(
                "reading_order",
                0,
            )
            or 0
        )

        if (
            unit.get(
                "stage63_source_kind"
            )
            == "layout_container"
        ):
            (
                unit_lines,
                layout_diag,
            ) = (
                layout_container_ordered_lines(
                    raw_page,
                    reading_page,
                    unit,
                )
            )

            layout_diag = dict(
                layout_diag
            )
            layout_diag[
                "reading_order"
            ] = reading_order
            layout_diag[
                "block_id"
            ] = unit.get(
                "block_id"
            )

            layout_container_diagnostics.append(
                layout_diag
            )
        else:
            unit_lines = (
                group_words_into_visual_lines(
                    assignments.get(
                        reading_order,
                        [],
                    )
                )
            )

            (
                unit_lines,
                inline_form_splits,
            ) = (
                split_inline_multiline_form_labels(
                    unit_lines
                )
            )

            if inline_form_splits:
                assignment_diag.setdefault(
                    "inline_multiline_form_label_splits",
                    [],
                ).extend(
                    [
                        {
                            **item,
                            "reading_order":
                                reading_order,
                            "block_id":
                                unit.get(
                                    "block_id"
                                ),
                        }
                        for item
                        in inline_form_splits
                    ]
                )

            (
                unit_lines,
                form_reorders,
            ) = (
                reorder_multiline_form_labels(
                    unit_lines
                )
            )

            if form_reorders:
                assignment_diag.setdefault(
                    "multiline_form_label_reorders",
                    [],
                ).extend(
                    [
                        {
                            **item,
                            "reading_order":
                                reading_order,
                            "block_id":
                                unit.get(
                                    "block_id"
                                ),
                        }
                        for item
                        in form_reorders
                    ]
                )

        for local_index, line in enumerate(
            unit_lines,
            start=1,
        ):
            line_order += 1

            if (
                line.get(
                    "stage63_source_kind"
                )
                == "layout_container_ordered_text"
            ):
                is_heading = False
            else:
                is_heading = (
                    is_geometric_heading_line(
                        line,
                        unit,
                        page_width,
                        page_font_reference,
                        unit_line_count=len(unit_lines),
                    )
                )

            line_records.append(
                {
                    "line_order":
                        line_order,
                    "source_reading_order":
                        reading_order,
                    "source_line_index":
                        line.get(
                            "source_line_index",
                            local_index,
                        ),
                    "source_block_id":
                        unit.get(
                            "source_block_id"
                        ),
                    "block_id":
                        unit.get(
                            "block_id"
                        ),
                    "logical_fragment":
                        unit.get(
                            "logical_fragment"
                        ),
                    "column_role":
                        unit.get(
                            "column_role"
                        ),
                    "flow_role":
                        unit.get(
                            "flow_role",
                            "main",
                        ),
                    "stage63_source_kind":
                        line.get(
                            "stage63_source_kind",
                            unit.get(
                                "stage63_source_kind",
                                "native_text",
                            ),
                        ),
                    "layout_container_row":
                        line.get(
                            "layout_container_row"
                        ),
                    "layout_container_cell":
                        line.get(
                            "layout_container_cell"
                        ),
                    "layout_container_cell_key":
                        line.get(
                            "layout_container_cell_key"
                        ),
                    "synthetic_geometry":
                        bool(
                            line.get(
                                "synthetic_geometry",
                                False,
                            )
                        ),
                    "visual_match_found":
                        bool(
                            line.get(
                                "visual_match_found",
                                False,
                            )
                        ),
                    "visual_match_score":
                        line.get(
                            "visual_match_score"
                        ),
                    "visual_line_index":
                        line.get(
                            "visual_line_index"
                        ),
                    "visual_x0":
                        line.get(
                            "visual_x0"
                        ),
                    "visual_top":
                        line.get(
                            "visual_top"
                        ),
                    "visual_bottom":
                        line.get(
                            "visual_bottom"
                        ),
                    "visual_median_word_height":
                        line.get(
                            "visual_median_word_height"
                        ),
                    "visual_sequence_reliable":
                        line.get(
                            "visual_sequence_reliable"
                        ),
                    "visual_order_inversion_count":
                        line.get(
                            "visual_order_inversion_count"
                        ),
                    "median_font_size":
                        unit.get(
                            "median_font_size"
                        ),
                    "is_geometric_heading":
                        is_heading,
                    "bbox":
                        line["bbox"],
                    "word_count":
                        line["word_count"],
                    "char_count":
                        line["char_count"],
                    "median_word_height":
                        line[
                            "median_word_height"
                        ],
                    "text":
                        line["text"],
                    "source_word_indices":
                        line[
                            "source_word_indices"
                        ],
                }
            )

    (
        line_records,
        page_form_reorders,
    ) = (
        reorder_multiline_form_labels(
            line_records
        )
    )

    if page_form_reorders:
        for new_order, item in enumerate(
            line_records,
            start=1,
        ):
            item["line_order"] = new_order

        assignment_diag.setdefault(
            "multiline_form_label_reorders",
            [],
        ).extend(
            [
                {
                    **item,
                    "scope":
                        "page_cross_unit",
                }
                for item
                in page_form_reorders
            ]
        )

    assignment_diag[
        "page_cross_unit_form_label_reorder_count"
    ] = len(
        page_form_reorders
    )

    assignment_diag[
        "line_count"
    ] = len(
        line_records
    )

    assignment_diag[
        "multiline_form_label_reorder_count"
    ] = len(
        assignment_diag.get(
            "multiline_form_label_reorders",
            [],
        )
    )

    assignment_diag[
        "inline_multiline_form_label_split_count"
    ] = len(
        assignment_diag.get(
            "inline_multiline_form_label_splits",
            [],
        )
    )

    # native-text authority suppression 改到 paragraph 重建之后执行。
    assignment_diag[
        "layout_container_native_suppressions"
    ] = []

    assignment_diag[
        "layout_container_native_suppression_count"
    ] = 0

    assignment_diag[
        "layout_container_ordered_text_diagnostics"
    ] = (
        layout_container_diagnostics
    )

    assignment_diag[
        "layout_container_ordered_text_count"
    ] = sum(
        1
        for item
        in layout_container_diagnostics
        if item.get(
            "status"
        )
        == "completed"
    )

    assignment_diag[
        "layout_container_exact_noise_line_removed_count"
    ] = sum(
        int(
            item.get(
                "removed_exact_noise_line_count",
                0,
            )
            or 0
        )
        for item
        in layout_container_diagnostics
    )

    assignment_diag[
        "layout_container_embedded_noise_removed_count"
    ] = sum(
        int(
            item.get(
                "removed_embedded_noise_count",
                0,
            )
            or 0
        )
        for item
        in layout_container_diagnostics
    )

    return (
        line_records,
        assignment_diag,
    )


def line_gap(
    previous: dict[str, Any],
    current: dict[str, Any],
) -> float:
    return (
        float(
            current["bbox"]["top"]
        )
        - float(
            previous[
                "bbox"
            ]["bottom"]
        )
    )


def should_break_paragraph(
    paragraph: dict[str, Any],
    line: dict[str, Any],
) -> tuple[
    bool,
    str,
]:
    previous = paragraph[
        "lines"
    ][-1]

    previous_kind = str(
        previous.get(
            "stage63_source_kind",
            "native_text",
        )
    )

    current_kind = str(
        line.get(
            "stage63_source_kind",
            "native_text",
        )
    )

    layout_kind = (
        "layout_container_ordered_text"
    )

    if (
        previous_kind == layout_kind
        or current_kind == layout_kind
    ):
        if (
            previous_kind
            != current_kind
        ):
            return (
                True,
                "source_kind_change",
            )

        if (
            int(
                previous.get(
                    "source_reading_order",
                    0,
                )
                or 0
            )
            != int(
                line.get(
                    "source_reading_order",
                    0,
                )
                or 0
            )
        ):
            return (
                True,
                "layout_container_change",
            )

        if (
            previous.get(
                "layout_container_cell_key"
            )
            != line.get(
                "layout_container_cell_key"
            )
        ):
            return (
                True,
                "layout_container_cell_change",
            )

        # 同一个 layout-container cell 内：
        # 内容顺序仍完全服从 extracted_data；
        # 只利用通用结构标记 + 首行缩进 + 可靠视觉行距恢复自然段。
        return layout_container_break_reason(
            paragraph,
            previous,
            line,
        )

    if (
        line.get(
            "flow_role"
        )
        != paragraph.get(
            "flow_role"
        )
    ):
        return (
            True,
            "flow_role_change",
        )

    if (
        line.get(
            "column_role"
        )
        != paragraph.get(
            "column_role"
        )
    ):
        return (
            True,
            "column_change",
        )

    if (
        previous.get(
            "is_geometric_heading"
        )
        or line.get(
            "is_geometric_heading"
        )
    ):
        return (
            True,
            "geometric_heading_boundary",
        )

    previous_top = float(
        previous["bbox"]["top"]
    )
    current_top = float(
        line["bbox"]["top"]
    )

    # reading order 已经跨栏/跨区域时，y 会明显回跳。
    # 遇到这种列位置重置时结束当前段落。
    if (
        current_top
        + 1.0
        < previous_top
    ):
        return (
            True,
            "vertical_reset",
        )

    previous_height = max(
        1.0,
        float(
            previous[
                "median_word_height"
            ]
        ),
    )

    current_height = max(
        1.0,
        float(
            line[
                "median_word_height"
            ]
        ),
    )

    height_ref = (
        previous_height
        + current_height
    ) / 2.0

    gap = line_gap(
        previous,
        line,
    )

    if (
        gap
        > height_ref
        * PARAGRAPH_BREAK_GAP_HEIGHT_RATIO
    ):
        return (
            True,
            "large_line_gap",
        )

    previous_unit = int(
        previous.get(
            "source_reading_order",
            0,
        )
        or 0
    )

    current_unit = int(
        line.get(
            "source_reading_order",
            0,
        )
        or 0
    )

    if (
        previous_unit
        != current_unit
    ):
        if (
            gap
            > height_ref
            * PARAGRAPH_CROSS_UNIT_MAX_GAP_HEIGHT_RATIO
        ):
            return (
                True,
                "cross_unit_gap",
            )

        baseline_x0 = median_number(
            [
                float(
                    item[
                        "bbox"
                    ]["x0"]
                )
                for item
                in paragraph[
                    "lines"
                ][-3:]
            ]
        )

        if baseline_x0 is None:
            baseline_x0 = float(
                previous[
                    "bbox"
                ]["x0"]
            )

        left_shift = abs(
            float(
                line[
                    "bbox"
                ]["x0"]
            )
            - baseline_x0
        )

        if (
            left_shift
            > height_ref
            * PARAGRAPH_CROSS_UNIT_MAX_LEFT_SHIFT_HEIGHT_RATIO
        ):
            return (
                True,
                "cross_unit_alignment_change",
            )

    # 行首明显向右缩进：
    # 只作为新段证据，不把“向左回到正常边界”强行切段。
    baseline_x0 = median_number(
        [
            float(
                item[
                    "bbox"
                ]["x0"]
            )
            for item
            in paragraph[
                "lines"
            ][-3:]
        ]
    )

    if baseline_x0 is not None:
        indent = (
            float(
                line[
                    "bbox"
                ]["x0"]
            )
            - baseline_x0
        )

        if (
            indent
            > height_ref
            * PARAGRAPH_INDENT_BREAK_HEIGHT_RATIO
        ):
            return (
                True,
                "new_line_indent",
            )

    return (
        False,
        "continuous",
    )


def finalize_paragraph(
    paragraph: dict[str, Any],
    paragraph_index: int,
    page_number: int,
) -> dict[str, Any]:
    lines = paragraph[
        "lines"
    ]

    bbox = paragraph_bbox_union(
        [
            line["bbox"]
            for line in lines
        ]
    )

    source_reading_orders = list(
        dict.fromkeys(
            int(
                line[
                    "source_reading_order"
                ]
            )
            for line in lines
        )
    )

    source_block_ids = list(
        dict.fromkeys(
            str(
                line.get(
                    "source_block_id"
                )
                or line.get(
                    "block_id"
                )
                or ""
            )
            for line in lines
            if (
                line.get(
                    "source_block_id"
                )
                or line.get(
                    "block_id"
                )
            )
        )
    )

    source_word_indices = list(
        dict.fromkeys(
            int(value)
            for line in lines
            for value in line.get(
                "source_word_indices",
                [],
            )
            if isinstance(value, int) and value >= 0
        )
    )

    raw_lines = [
        line["text"]
        for line in lines
    ]

    source_kinds = list(
        dict.fromkeys(
            str(
                line.get(
                    "stage63_source_kind",
                    "native_text",
                )
            )
            for line in lines
        )
    )

    return {
        "paragraph_id":
            (
                f"p{page_number:04d}_para"
                f"{paragraph_index:03d}"
            ),
        "page_number":
            page_number,
        "flow_role":
            paragraph.get(
                "flow_role",
                "main",
            ),
        "column_role":
            paragraph.get(
                "column_role",
            ),
        "is_geometric_heading":
            bool(
                len(lines) == 1
                and lines[0].get(
                    "is_geometric_heading"
                )
            ),
        "line_count":
            len(lines),
        "word_count":
            sum(
                int(
                    line.get(
                        "word_count",
                        0,
                    )
                )
                for line in lines
            ),
        "source_reading_orders":
            source_reading_orders,
        "source_line_orders":
            [
                int(
                    line.get(
                        "line_order",
                        0,
                    )
                    or 0
                )
                for line in lines
                if int(
                    line.get(
                        "line_order",
                        0,
                    )
                    or 0
                ) > 0
            ],
        "source_kinds":
            source_kinds,
        "uses_synthetic_geometry":
            any(
                bool(
                    line.get(
                        "synthetic_geometry",
                        False,
                    )
                )
                for line in lines
            ),
        "source_block_ids":
            source_block_ids,
        "source_word_indices":
            source_word_indices,
        "bbox":
            bbox,
        "lines":
            raw_lines,

        # 保留真实行边界、断词、连字符和原有空格。
        "text_with_linebreaks":
            "\n".join(
                raw_lines
            ),
        "break_reason":
            paragraph.get(
                "break_reason",
                "page_start",
            ),
    }


def build_paragraphs(
    line_records: list[dict[str, Any]],
    page_number: int,
) -> list[dict[str, Any]]:
    paragraphs: list[
        dict[str, Any]
    ] = []

    current: dict[str, Any] | None = None

    for line in line_records:
        if current is None:
            current = {
                "flow_role":
                    line.get(
                        "flow_role",
                        "main",
                    ),
                "column_role":
                    line.get(
                        "column_role",
                    ),
                "lines":
                    [line],
                "break_reason":
                    "page_start",
            }
            continue

        should_break, reason = (
            should_break_paragraph(
                current,
                line,
            )
        )

        if not should_break:
            current[
                "lines"
            ].append(
                line
            )
            continue

        paragraphs.append(
            finalize_paragraph(
                current,
                len(paragraphs)
                + 1,
                page_number,
            )
        )

        current = {
            "flow_role":
                line.get(
                    "flow_role",
                    "main",
                ),
            "column_role":
                line.get(
                    "column_role",
                ),
            "lines":
                [line],
            "break_reason":
                reason,
        }

    if current is not None:
        paragraphs.append(
            finalize_paragraph(
                current,
                len(paragraphs)
                + 1,
                page_number,
            )
        )

    return paragraphs


def build_flow_units(
    reading_page: dict[str, Any],
    paragraphs: list[dict[str, Any]],
    table_unit_diagnostics: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    为后续 6.4~6.6 保留页内 logical flow。

    关键约束：
    - 段落按重建得到的逻辑顺序输出；
    - source_reading_order 只保留 provenance，不能再次把跨 text-unit 的几何重排撤销；
    - image / data_table / vector 仍作为 flow barrier，不能被文本重排跨越；
    - layout_container 属于 textual slot，因为它已经被内部 paragraphs 替代。

    这解决一种通用场景：左侧短 label 垂直居中于右侧多行 value 时，
    段落重建已把标签移到连续值之前，但若再按原始
    source_reading_order 排序，就会把正确顺序重新打乱。
    """
    layout_container_orders = {
        int(item["reading_order"])
        for item in table_unit_diagnostics
        if (
            item.get("classification") == "layout_container"
            and item.get("reading_order") is not None
        )
    }

    table_diagnostic_by_order = {
        int(item["reading_order"]): item
        for item in table_unit_diagnostics
        if item.get("reading_order") is not None
    }

    paragraph_rank: dict[str, int] = {}
    paragraph_by_id: dict[str, dict[str, Any]] = {}
    paragraphs_by_source_order: dict[int, set[str]] = defaultdict(set)
    covered_orders: set[int] = set()

    for rank, paragraph in enumerate(paragraphs):
        paragraph_id = str(paragraph["paragraph_id"])
        paragraph_rank[paragraph_id] = rank
        paragraph_by_id[paragraph_id] = paragraph

        for value in paragraph.get("source_reading_orders", []):
            order = int(value)
            paragraphs_by_source_order[order].add(paragraph_id)
            covered_orders.add(order)

    reading_items = [
        item
        for item in reading_page.get("reading_order", [])
        if isinstance(item, dict)
    ]

    def is_textual_slot(item: dict[str, Any]) -> bool:
        order = int(item.get("reading_order", 0) or 0)
        block_type = str(item.get("block_type") or "")

        if block_type == "text":
            return True

        return (
            block_type == "table"
            and order in layout_container_orders
            and order in covered_orders
        )

    def emit_paragraph(paragraph_id: str) -> None:
        if paragraph_id in emitted_paragraph_ids:
            return

        paragraph = paragraph_by_id.get(paragraph_id)
        if paragraph is None:
            return

        flow_units.append(
            {
                "unit_type": "paragraph",
                "paragraph_id": paragraph_id,
                "flow_role": paragraph.get("flow_role"),
                "column_role": paragraph.get("column_role"),
                "bbox": paragraph.get("bbox"),
                "source_reading_orders": paragraph.get("source_reading_orders"),
            }
        )
        emitted_paragraph_ids.add(paragraph_id)

    flow_units: list[dict[str, Any]] = []
    emitted_paragraph_ids: set[str] = set()

    index = 0
    while index < len(reading_items):
        item = reading_items[index]

        if is_textual_slot(item):
            # 收集由非文本对象分隔的连续 textual run。
            # 同一连续组内的段落按其逻辑顺序排列，
            # 而不是原始 source_reading_order。
            run_orders: list[int] = []
            end = index

            while end < len(reading_items) and is_textual_slot(reading_items[end]):
                run_orders.append(
                    int(reading_items[end].get("reading_order", 0) or 0)
                )
                end += 1

            run_paragraph_ids: set[str] = set()
            for order in run_orders:
                run_paragraph_ids.update(
                    paragraphs_by_source_order.get(order, set())
                )

            for paragraph_id in sorted(
                run_paragraph_ids,
                key=lambda value: paragraph_rank.get(value, 10**9),
            ):
                emit_paragraph(paragraph_id)

            index = end
            continue

        order = int(item.get("reading_order", 0) or 0)

        table_diag = table_diagnostic_by_order.get(order, {})

        flow_units.append(
            {
                "unit_type": str(item.get("block_type") or "object"),
                "reading_order": order,
                "block_id": item.get("block_id"),
                "source_block_id": item.get("source_block_id"),
                "source_table_index": (
                    table_diag.get("source_table_index")
                    if str(item.get("block_type") or "") == "table"
                    else None
                ),
                "column_role": item.get("column_role"),
                "flow_role": item.get("flow_role", "main"),
                "bbox": item.get("bbox"),
            }
        )
        index += 1

    # 缺少来源关系时，按重建得到的段落顺序输出，
    # 避免静默丢正文。
    for paragraph in paragraphs:
        emit_paragraph(str(paragraph["paragraph_id"]))

    for flow_order, unit in enumerate(flow_units, start=1):
        unit["flow_order"] = flow_order

    return flow_units


def build_page_paragraph_result(
    raw_page: dict[str, Any],
    reading_page: dict[str, Any],
) -> dict[str, Any]:
    page_number = int(
        reading_page[
            "page_number"
        ]
    )

    line_records, assignment_diag = (
        make_line_records(
            raw_page,
            reading_page,
        )
    )

    raw_paragraphs = (
        build_paragraphs(
            line_records,
            page_number,
        )
    )

    (
        paragraphs,
        paragraph_suppressions,
        suppressed_line_orders,
    ) = (
        suppress_native_paragraphs_by_authority(
            raw_page,
            reading_page,
            raw_paragraphs,
            page_number,
        )
    )

    if suppressed_line_orders:
        line_records = [
            line
            for line in line_records
            if int(
                line.get(
                    "line_order",
                    0,
                )
                or 0
            )
            not in suppressed_line_orders
        ]

        # logical line_order 重新连续编号。
        for index, line in enumerate(
            line_records,
            start=1,
        ):
            line[
                "line_order"
            ] = index

    assignment_diag[
        "pre_authority_paragraph_count"
    ] = len(
        raw_paragraphs
    )

    assignment_diag[
        "layout_container_native_suppressions"
    ] = paragraph_suppressions

    assignment_diag[
        "layout_container_native_suppression_count"
    ] = len(
        paragraph_suppressions
    )

    # 拆分统计，避免把“水印清理”误读成“layout authority 去重”。
    assignment_diag[
        "confirmed_noise_paragraph_removed_count"
    ] = sum(
        1
        for item in paragraph_suppressions
        if item.get("reason")
        == "exact_confirmed_noise_paragraph"
    )

    assignment_diag[
        "layout_authority_duplicate_removed_count"
    ] = sum(
        1
        for item in paragraph_suppressions
        if item.get("reason")
        == "paragraph_already_represented_by_layout_container"
    )

    assignment_diag[
        "layout_authority_standard_removed_count"
    ] = sum(
        1
        for item in paragraph_suppressions
        if item.get("authority_mode")
        == "standard_geometry_text"
    )

    assignment_diag[
        "layout_authority_strong_text_removed_count"
    ] = sum(
        1
        for item in paragraph_suppressions
        if item.get("authority_mode")
        == "strong_text_start_inside"
    )

    assignment_diag[
        "logical_line_count_after_authority_suppression"
    ] = len(
        line_records
    )

    table_unit_diagnostics = (
        classify_table_units(
            raw_page,
            reading_page,
        )
    )

    flow_units = (
        build_flow_units(
            reading_page,
            paragraphs,
            table_unit_diagnostics,
        )
    )

    source_status = str(
        reading_page.get(
            "status",
            "unknown",
        )
    )

    empty_text_units = int(
        assignment_diag.get(
            "empty_text_unit_count",
            0,
        )
        or 0
    )

    risky_unsupported_empty_units = int(
        assignment_diag.get(
            "risky_unsupported_empty_text_unit_count",
            0,
        )
        or 0
    )

    if (
        source_status
        != "resolved"
    ):
        status = "partial"
        confidence = "low"
        inherited_risk = True

    elif (
        risky_unsupported_empty_units
        > 0
    ):
        status = "partial"
        confidence = "low"
        inherited_risk = False

    else:
        status = "completed"
        confidence = str(
            reading_page.get(
                "confidence",
                "medium",
            )
        )
        inherited_risk = False

    return {
        "page_number":
            page_number,
        "status":
            status,
        "confidence":
            confidence,
        "source_reading_status":
            source_status,
        "source_reading_confidence":
            reading_page.get(
                "confidence"
            ),
        "inherited_reading_risk":
            inherited_risk,
        "line_count":
            len(line_records),
        "paragraph_count":
            len(paragraphs),
        "flow_unit_count":
            len(flow_units),
        "assignment_diagnostics":
            assignment_diag,
        "layout_container_count":
            sum(
                1
                for item
                in table_unit_diagnostics
                if item.get(
                    "classification"
                )
                == "layout_container"
            ),
        "data_table_count":
            sum(
                1
                for item
                in table_unit_diagnostics
                if item.get(
                    "classification"
                )
                == "data_table"
            ),
        "table_unit_diagnostics":
            table_unit_diagnostics,
        "lines":
            line_records,
        "paragraphs":
            paragraphs,
        "flow_units":
            flow_units,

        # 按逻辑顺序输出段落，保留页面快照和页面结构的原始证据。
        "source_evidence_modified":
            False,
        "cross_page_merge_completed":
            False,
        "word_break_repair_completed":
            False,
        "quality_gate_completed":
            False,
    }


def build_paragraph_result(
    snapshot_pages: dict[int, dict[str, Any]],
    reading_result: dict[str, Any],
) -> dict[str, Any]:
    """沿阅读顺序重建各页视觉行、物理段落和非文本引用。"""
    pages = [
        build_page_paragraph_result(
            snapshot_pages.get(
                int(
                    reading_page[
                        "page_number"
                    ]
                ),
                {},
            ),
            reading_page,
        )
        for reading_page
        in reading_result.get(
            "pages",
            []
        )
        if isinstance(
            reading_page,
            dict,
        )
    ]

    status_counts: dict[
        str,
        int,
    ] = defaultdict(int)

    total_lines = 0
    total_paragraphs = 0
    total_flow_units = 0
    total_empty_text_units = 0
    total_shadowed_empty_text_units = 0
    total_unsupported_empty_text_units = 0
    total_risky_unsupported_empty_text_units = 0
    total_placeholder_empty_text_units = 0
    total_layout_containers = 0
    total_data_tables = 0
    total_layout_container_ordered_text = 0
    total_layout_container_exact_noise_removed = 0
    total_layout_container_embedded_noise_removed = 0
    total_page_cross_unit_form_label_reorders = 0
    total_layout_container_native_suppressions = 0
    total_confirmed_noise_paragraph_removed = 0
    total_layout_authority_duplicate_removed = 0
    total_layout_authority_standard_removed = 0
    total_layout_authority_strong_text_removed = 0

    total_assigned_words = 0
    total_unassigned_words = 0
    total_ambiguous_candidate_words = 0
    inherited_risk_pages = 0

    for page in pages:
        status_counts[
            str(page["status"])
        ] += 1

        total_lines += int(
            page.get(
                "line_count",
                0,
            )
        )

        total_paragraphs += int(
            page.get(
                "paragraph_count",
                0,
            )
        )

        total_flow_units += int(
            page.get(
                "flow_unit_count",
                0,
            )
        )

        diagnostics = page.get(
            "assignment_diagnostics",
            {},
        )

        total_empty_text_units += int(
            diagnostics.get(
                "empty_text_unit_count",
                0,
            )
            or 0
        )

        total_shadowed_empty_text_units += int(
            diagnostics.get(
                "shadowed_empty_text_unit_count",
                0,
            )
            or 0
        )

        total_unsupported_empty_text_units += int(
            diagnostics.get(
                "unsupported_empty_text_unit_count",
                0,
            )
            or 0
        )

        total_risky_unsupported_empty_text_units += int(
            diagnostics.get(
                "risky_unsupported_empty_text_unit_count",
                0,
            )
            or 0
        )

        total_placeholder_empty_text_units += int(
            diagnostics.get(
                "placeholder_empty_text_unit_count",
                0,
            )
            or 0
        )

        total_layout_containers += int(
            page.get(
                "layout_container_count",
                0,
            )
            or 0
        )

        total_data_tables += int(
            page.get(
                "data_table_count",
                0,
            )
            or 0
        )

        total_layout_container_ordered_text += int(
            diagnostics.get(
                "layout_container_ordered_text_count",
                0,
            )
            or 0
        )

        total_layout_container_exact_noise_removed += int(
            diagnostics.get(
                "layout_container_exact_noise_line_removed_count",
                0,
            )
            or 0
        )

        total_layout_container_embedded_noise_removed += int(
            diagnostics.get(
                "layout_container_embedded_noise_removed_count",
                0,
            )
            or 0
        )

        total_page_cross_unit_form_label_reorders += int(
            diagnostics.get(
                "page_cross_unit_form_label_reorder_count",
                0,
            )
            or 0
        )

        total_layout_container_native_suppressions += int(
            diagnostics.get(
                "layout_container_native_suppression_count",
                0,
            )
            or 0
        )

        total_confirmed_noise_paragraph_removed += int(
            diagnostics.get(
                "confirmed_noise_paragraph_removed_count",
                0,
            )
            or 0
        )

        total_layout_authority_duplicate_removed += int(
            diagnostics.get(
                "layout_authority_duplicate_removed_count",
                0,
            )
            or 0
        )

        total_layout_authority_standard_removed += int(
            diagnostics.get(
                "layout_authority_standard_removed_count",
                0,
            )
            or 0
        )

        total_layout_authority_strong_text_removed += int(
            diagnostics.get(
                "layout_authority_strong_text_removed_count",
                0,
            )
            or 0
        )

        total_assigned_words += int(
            diagnostics.get(
                "assigned_word_count",
                0,
            )
            or 0
        )

        total_unassigned_words += int(
            diagnostics.get(
                "unassigned_raw_word_count",
                0,
            )
            or 0
        )

        total_ambiguous_candidate_words += int(
            diagnostics.get(
                "ambiguous_candidate_word_count",
                0,
            )
            or 0
        )

        if page.get(
            "inherited_reading_risk"
        ):
            inherited_risk_pages += 1

    return {
        "stage": "6.3",
        "version": PARAGRAPH_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "source_file":
            reading_result.get(
                "source_file"
            ),
        "page_count":
            len(pages),
        "status_counts":
            dict(status_counts),
        "line_count":
            total_lines,
        "paragraph_count":
            total_paragraphs,
        "flow_unit_count":
            total_flow_units,
        "empty_text_unit_count":
            total_empty_text_units,
        "shadowed_empty_text_unit_count":
            total_shadowed_empty_text_units,
        "unsupported_empty_text_unit_count":
            total_unsupported_empty_text_units,
        "risky_unsupported_empty_text_unit_count":
            total_risky_unsupported_empty_text_units,
        "placeholder_empty_text_unit_count":
            total_placeholder_empty_text_units,
        "layout_container_count":
            total_layout_containers,
        "data_table_count":
            total_data_tables,
        "layout_container_ordered_text_count":
            total_layout_container_ordered_text,
        "layout_container_exact_noise_line_removed_count":
            total_layout_container_exact_noise_removed,
        "layout_container_embedded_noise_removed_count":
            total_layout_container_embedded_noise_removed,
        "page_cross_unit_form_label_reorder_count":
            total_page_cross_unit_form_label_reorders,
        # 兼容旧字段：total suppression = noise + authority duplicate。
        "layout_container_native_suppression_count":
            total_layout_container_native_suppressions,

        "confirmed_noise_paragraph_removed_count":
            total_confirmed_noise_paragraph_removed,

        "layout_authority_duplicate_removed_count":
            total_layout_authority_duplicate_removed,

        "layout_authority_standard_removed_count":
            total_layout_authority_standard_removed,

        "layout_authority_strong_text_removed_count":
            total_layout_authority_strong_text_removed,

        "assigned_word_count":
            total_assigned_words,
        "unassigned_raw_word_count":
            total_unassigned_words,
        "ambiguous_candidate_word_count":
            total_ambiguous_candidate_words,
        "inherited_reading_risk_pages":
            inherited_risk_pages,
        "pages":
            pages,
        "cross_page_merge_completed":
            False,
        "word_break_repair_completed":
            False,
        "quality_gate_completed":
            False,
        "stage_status": {
            "algorithm_baseline":
                PARAGRAPH_VERSION,
            "sealed":
                False,
            "scope":
                "line_to_paragraph_reconstruction",
            "source_authority_policy": {
                "native_text":
                    "stage1_words",
                "data_table":
                    "preserve_table_flow_unit",
                "layout_container":
                    "stage1_table_extracted_data",
            },
        },
    }
